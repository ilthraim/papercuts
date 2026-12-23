#include "papercuts/papercuts.h"

#include "papercuts/utils.h"
#include <algorithm>
#include <iostream>
#include <memory>
#include <optional>
#include <set>
#include <span>
#include <stdexcept>
#include <string>
#include <vector>

#include "slang/parsing/TokenKind.h"
#include "slang/syntax/AllSyntax.h"
#include "slang/syntax/SyntaxFacts.h"
#include "slang/syntax/SyntaxKind.h"
#include "slang/syntax/SyntaxNode.h"
#include "slang/syntax/SyntaxPrinter.h"
#include "slang/syntax/SyntaxTree.h"
#include "slang/syntax/SyntaxVisitor.h"
#include "slang/text/SourceManager.h"
#include "slang/util/Util.h"

using namespace slang::syntax;
using namespace slang::parsing;

namespace papercuts {

namespace {
// How a packed range's bounds constrain a bit-shrink of that dimension.
struct RangeBounds {
    bool literal = false;                       // both bounds literal: `width` is exact
    int width = 0;                              // only set when `literal`
    const ExpressionSyntax* symbolic = nullptr; // the sole non-literal bound, if exactly one
};

// Classify `[a:b]`. The single non-literal bound is the MSB end in both
// `[W-1:0]` and `[0:W-1]`, so narrowing it is direction-correct either way; a
// range with two non-literal bounds has no inferable direction and is reported
// as neither literal nor symbolic (i.e. not shrinkable).
RangeBounds classifyRange(const RangeSelectSyntax& sel) {
    auto* left = sel.left->as_if<LiteralExpressionSyntax>();
    auto* right = sel.right->as_if<LiteralExpressionSyntax>();
    if (left && right) {
        int l = tokenToInt(left->literal), r = tokenToInt(right->literal);
        return {true, std::abs(l - r) + 1, nullptr};
    }
    if (!left && !right)
        return {};
    return {false, 0, left ? sel.right : sel.left};
}
// Whether the bit muxer can actually build a companion for this target. The
// companion's RHS names the retained bits: literal bounds, or a parameterized
// range that is the only packed dimension (named from its MSB end; describeDims).
// A target it cannot build keeps its RESERVED select (see insertMuxes), so the
// cuts after it keep their indices -- the select is a port that drives nothing.
// (A chosen cut on a multi-dimensional parameterized declaration is an error.)
// Names written by a blocking procedural assignment (`x = ...` or `x += ...` in an
// always/initial/final block). A companion wire `x_papercuts` follows the
// register, so a read placed after such a write in the same block would see the
// old value where the original sees the new one: the muxed design then differs
// from the original with every select off (opencores osdvu,
// `tx_clk_divider = tx_clk_divider - 1; if (!tx_clk_divider)`). Companion muxers
// leave such signals inert. Conservative: every identifier in the left-hand side
// counts, index expressions included.
class BlockingWriteCollector : public SyntaxVisitor<BlockingWriteCollector> {
    struct NameCollector : public SyntaxVisitor<NameCollector> {
        std::unordered_set<std::string>& out;
        explicit NameCollector(std::unordered_set<std::string>& out) : out(out) {}
        void handle(const IdentifierNameSyntax& n) { out.emplace(n.identifier.valueText()); }
        void handle(const IdentifierSelectNameSyntax& n) {
            out.emplace(n.identifier.valueText());
            visitDefault(n);
        }
    };

    static bool inProcedure(const SyntaxNode& node) {
        for (const SyntaxNode* p = node.parent; p; p = p->parent) {
            switch (p->kind) {
                case SyntaxKind::AlwaysBlock:
                case SyntaxKind::AlwaysCombBlock:
                case SyntaxKind::AlwaysFFBlock:
                case SyntaxKind::AlwaysLatchBlock:
                case SyntaxKind::InitialBlock:
                case SyntaxKind::FinalBlock:
                    return true;
                case SyntaxKind::ContinuousAssign:
                    return false;
                default:
                    break;
            }
        }
        return false;
    }

public:
    std::unordered_set<std::string> names;
    void handle(const BinaryExpressionSyntax& node) {
        if (SyntaxFacts::isAssignmentOperator(node.kind) &&
            node.kind != SyntaxKind::NonblockingAssignmentExpression && inProcedure(node)) {
            NameCollector nc(names);
            node.left->visit(nc);
        }
        visitDefault(node);
    }
};

// A companion is a module-level wire with a continuous assign. A declarator in
// a function, task or procedural block cannot get one: the inserted `assign`
// lands inside the subroutine and the muxed source no longer compiles (opencores
// aes_cipher mix_col, video_systems_qnr assign_s).
bool atModuleScope(const DeclaratorSyntax& decl) {
    for (const SyntaxNode* p = decl.parent; p; p = p->parent) {
        switch (p->kind) {
            case SyntaxKind::FunctionDeclaration:
            case SyntaxKind::TaskDeclaration:
            case SyntaxKind::SequentialBlockStatement:
            case SyntaxKind::ParallelBlockStatement:
            case SyntaxKind::AlwaysBlock:
            case SyntaxKind::AlwaysCombBlock:
            case SyntaxKind::AlwaysFFBlock:
            case SyntaxKind::AlwaysLatchBlock:
            case SyntaxKind::InitialBlock:
            case SyntaxKind::FinalBlock:
                return false;
            case SyntaxKind::ModuleDeclaration:
                return true;
            default:
                break;
        }
    }
    return false;
}

std::unordered_set<std::string> blockingProceduralTargets(const std::shared_ptr<SyntaxTree>& tree) {
    BlockingWriteCollector c;
    tree->root().visit(c);
    return std::move(c.names);
}

bool canBuildCompanion(const BitShrinkTarget& target) {
    // An unpacked array (`reg [31:0] mem [0:63]`) would need a companion per
    // element; the packed-only companion built below reads `mem[31]` as a bit of
    // one vector, which is an element select and does not compile (opencores
    // cr_div). The select stays reserved and inert (mux invariant 8).
    if (!target.decl->dimensions.empty())
        return false;
    const DataTypeSyntax* type = nullptr;
    if (auto* dataDecl = target.decl->parent->as_if<DataDeclarationSyntax>())
        type = dataDecl->type;
    else if (auto* netDecl = target.decl->parent->as_if<NetDeclarationSyntax>())
        type = netDecl->type;
    if (!type)
        return false;

    const SyntaxList<VariableDimensionSyntax>* dims = nullptr;
    if (auto* intType = type->as_if<IntegerTypeSyntax>())
        dims = &intType->dimensions;
    else if (auto* impType = type->as_if<ImplicitTypeSyntax>())
        dims = &impType->dimensions;
    if (!dims || target.dimIndex < 0 || static_cast<size_t>(target.dimIndex) >= dims->size())
        return false;

    auto* dimSpec = (*dims)[target.dimIndex]->specifier->as_if<RangeDimensionSpecifierSyntax>();
    if (!dimSpec)
        return false;
    auto* dimSelect = dimSpec->selector->as_if<RangeSelectSyntax>();
    if (!dimSelect)
        return false;
    // A parameterized range is built symbolically (describeDims) when it is the
    // only packed dimension (a chosen cut on any other is an error, insertMuxes).
    auto bounds = classifyRange(*dimSelect);
    return bounds.literal || dims->size() == 1;
}
} // namespace

void ModuleNameRewriter::handle(const ModuleHeaderSyntax& node) {
    auto pstring = persistString(this->alloc, this->newName);
    auto newToken = this->makeToken(TokenKind::Identifier, pstring);

    this->replaceToken(node, 2, newToken, true);
}

std::shared_ptr<SyntaxTree> ModuleNameRewriter::renameModule(const std::shared_ptr<SyntaxTree> tree,
                                                             std::string newName) {
    this->newName = newName;
    return this->transform(tree);
}

void ModuleNameFinder::handle(const ModuleHeaderSyntax& node) {
    this->moduleName = std::string(node.name.valueText());
}

std::string ModuleNameFinder::getModuleName(const std::shared_ptr<SyntaxTree> tree) {
    visit(tree->root());
    if (moduleName.empty()) {
        throw std::runtime_error("No module declaration found in the syntax tree");
    }
    return moduleName;
}

SubmoduleRenamer::SubmoduleRenamer(const std::shared_ptr<SyntaxTree> tree, std::unordered_set<std::string> excluded)
    : tree(tree), excluded(std::move(excluded)) {
    ModuleNameFinder finder;
    this->moduleName = finder.getModuleName(tree);
}

void SubmoduleRenamer::handle(const HierarchyInstantiationSyntax& node) {
    // Leave excluded modules' instantiations untouched: they keep their original
    // module name (and #(...) overrides) so the verbatim excluded definition, which
    // is emitted under its original name, still resolves.
    if (excluded.contains(std::string(node.type.valueText()))) {
        return;
    }
    if (node.instances.size() == 1) { // if there's only one instance we can just rename without splitting it out
        auto newType =
            makeToken(TokenKind::Identifier,
                      persistString(alloc, moduleName + "_" + std::string(node.instances[0]->decl->name.valueText())));

        // The attribute list's elements come first in the flat child index
        // space, so the module type token sits right after them.
        replaceToken(node, node.attributes.getChildCount(), newType, true);
    }
    else {
        for (const auto& instance : node.instances) {
            std::string oldTriviaText;
            for (const auto& t : node.getFirstToken().trivia())
                oldTriviaText += t.getRawText();

            auto& newInst = parse(persistString(
                alloc, oldTriviaText + (node.attributes.size() > 0 ? listToString(node.attributes) + " " : "") +
                           moduleName + "_" + std::string(instance->decl->name.valueText()) +
                           (node.parameters ? node.parameters->toString() : "") + " " +
                           std::string(instance->decl->name.valueText()) + " (" + listToString(instance->connections) +
                           ");"));

            insertBefore(node, newInst);
            std::cout << "Inserted new instance: " << newInst.toString() << std::endl;
        }
        remove(node);
    }
}

std::shared_ptr<SyntaxTree> SubmoduleRenamer::renameSubmodules() {
    return this->transform(tree);
}

std::shared_ptr<SyntaxTree> renameSubmodules(const std::shared_ptr<SyntaxTree> tree,
                                             const std::vector<std::string>& excluded) {
    SubmoduleRenamer rewriter(tree, std::unordered_set<std::string>(excluded.begin(), excluded.end()));
    return rewriter.renameSubmodules();
}

InstanceTypeRenamer::InstanceTypeRenamer(std::unordered_map<std::string, std::string> renames)
    : renames(std::move(renames)) {}

void InstanceTypeRenamer::handle(const HierarchyInstantiationSyntax& node) {
    auto it = renames.find(std::string(node.type.valueText()));
    if (it == renames.end())
        return;
    // The module type is the first token after the attribute list's elements
    // in the flat child index space; instance names, parameter overrides and
    // port connections are left exactly as they are.
    replaceToken(node, node.attributes.getChildCount(), makeId(persistString(alloc, it->second)), true);
}

std::shared_ptr<SyntaxTree> InstanceTypeRenamer::apply(const std::shared_ptr<SyntaxTree> tree) {
    return this->transform(tree);
}

std::shared_ptr<SyntaxTree> renameInstanceTypes(const std::shared_ptr<SyntaxTree> tree,
                                                const std::map<std::string, std::string>& renames) {
    InstanceTypeRenamer rewriter({renames.begin(), renames.end()});
    return rewriter.apply(tree);
}

std::shared_ptr<SyntaxTree> renameModule(const std::shared_ptr<SyntaxTree> tree, std::string newName) {
    ModuleNameRewriter rewriter;
    return rewriter.renameModule(tree, newName);
}

std::string getModuleName(const std::shared_ptr<SyntaxTree> tree) {
    ModuleNameFinder finder;
    return finder.getModuleName(tree);
}

namespace {
// Case cuts prune an item so the selector falls through to whatever matches next.
// Modelling that with a select means reproducing the item's match condition, and
// casez/casex match on wildcards that no SystemVerilog operator reproduces exactly
// -- `==?` wildcards z only in its right operand, while casez wildcards z in both
// and casex wildcards x as well. A selector carrying x or z would therefore make
// the mux disagree with the cut it stands for, so refuse rather than emit
// something unsound. Ordinary `case` is unaffected, and so is cutting: the cutter
// removes an item regardless of the case flavour, and still does.
void rejectWildcardCases(const std::shared_ptr<SyntaxTree>& tree,
                         const std::vector<std::pair<const CaseStatementSyntax*, size_t>>& found) {
    auto& sm = tree->sourceManager();
    std::string offenders;
    const CaseStatementSyntax* last = nullptr;
    for (const auto& [caseStmt, itemIdx] : found) {
        if (caseStmt == last)
            continue; // one report per case statement, not per prunable item
        auto kind = caseStmt->caseKeyword.kind;
        if (kind != TokenKind::CaseZKeyword && kind != TokenKind::CaseXKeyword)
            continue;
        last = caseStmt;
        auto loc = caseStmt->caseKeyword.location();
        offenders += "\n  " + std::string(sm.getFileName(loc)) + ":" +
                     std::to_string(sm.getLineNumber(loc)) + ": " +
                     std::string(caseStmt->caseKeyword.valueText());
    }

    if (!offenders.empty()) {
        throw std::runtime_error(
            "mux insertion does not support casez/casex; their wildcard matching cannot be "
            "reproduced faithfully by a select. Re-run with case muxing disabled to reserve "
            "these selects and leave them inert, or rewrite as plain case:" + offenders);
    }
}
} // namespace

// MARK: MuxWirer
namespace {
// Module names instantiated in a tree, in source order, deduplicated.
class InstantiationCollector : public SyntaxVisitor<InstantiationCollector> {
public:
    std::vector<std::string> found;
    void handle(const HierarchyInstantiationSyntax& node) {
        std::string name(node.type.valueText());
        if (std::find(found.begin(), found.end(), name) == found.end())
            found.push_back(name);
        visitDefault(node);
    }
};
} // namespace

std::vector<std::string> getInstantiatedModules(const std::shared_ptr<SyntaxTree> tree) {
    InstantiationCollector IC;
    tree->root().visit(IC);
    return IC.found;
}

namespace {
// The select ports of a non-ANSI module (`module m(a, b); input a; ...`), as a
// stub module to take the nodes from: its port list holds the names to append,
// its one member the declaration. `input wire`, not a bare `input`: under
// `default_nettype none a bare one declares nothing and the port is an error.
std::string nonAnsiStub(const std::vector<std::string>& names) {
    std::string list;
    for (size_t i = 0; i < names.size(); ++i)
        list += (i ? ", " : "") + names[i];
    return "module pc_stub(" + list + ");\n    input wire " + list + ";\nendmodule\n";
}

// A comma to put after `last`: an escaped identifier (`\\y[0] `) ends at
// whitespace, which belongs to the NEXT token's trivia, so a bare comma after it
// would become part of the name.
Token commaAfter(Token last, Token comma, slang::BumpAllocator& alloc, const Trivia& space) {
    if (last.rawText().starts_with('\\'))
        return comma.withTrivia(alloc, std::span<const Trivia>{&space, 1});
    return comma;
}
} // namespace

void MuxWirer::handle(const ModuleDeclarationSyntax& node) {
    if (!extraPorts->empty() && node.header->ports == nullptr)
        throw std::logic_error("module " + std::string(node.header->name.valueText()) +
                               " has no port list to add select ports to");
    if (extraPorts->empty() || node.header->ports->kind != SyntaxKind::NonAnsiPortList) {
        visitDefault(node);
        return;
    }
    // Non-ANSI: the names go at the back of the list (positional instantiations
    // keep binding their ports), the declaration first in the body (a select must
    // be declared before the muxes read it). Instances inside are wired as usual.
    auto& stub = parse(nonAnsiStub(*extraPorts)).as<ModuleDeclarationSyntax>();
    auto& from = stub.header->ports->as<NonAnsiPortListSyntax>().ports;
    auto& into = node.header->ports->as<NonAnsiPortListSyntax>().ports;
    for (size_t i = 0; i < from.size(); ++i) {
        if (into.size() > 0 || i > 0)
            insertAtBack(into, *from[i],
                         commaAfter(i ? from[i - 1]->getLastToken() : into[into.size() - 1]->getLastToken(),
                                    makeComma(), alloc, SingleSpace));
        else
            insertAtBack(into, *from[i]);
    }
    insertAtFront(node.members, *stub.members[0]);
    visitDefault(node);
}

void MuxWirer::handle(const PortListSyntax& node) {
    if (extraPorts->empty())
        return;
    if (node.kind == SyntaxKind::WildcardPortList)
        throw std::logic_error("Papercuts does not support wildcard port lists");
    if (node.kind == SyntaxKind::NonAnsiPortList)
        return; // handled with its module

    auto& ansiNode = node.as<AnsiPortListSyntax>();
    std::string portStr = "input logic ";
    for (size_t i = 0; i < extraPorts->size(); ++i) {
        portStr += (*extraPorts)[i];
        if (i + 1 < extraPorts->size())
            portStr += ", ";
    }
    // Appended for the same reason InputAdder appends: a positional instantiation
    // of this module must keep binding its original ports.
    if (ansiNode.ports.size() > 0)
        insertAtBack(ansiNode.ports, parse(portStr), makeComma());
    else
        insertAtBack(ansiNode.ports, parse(portStr));
}

void MuxWirer::handle(const HierarchyInstantiationSyntax& node) {
    auto it = conns->find(std::string(node.type.valueText()));
    if (it == conns->end() || it->second.empty())
        return;

    for (auto* inst : node.instances) {
        // An instance connected positionally cannot take a named connection, and
        // the select ports sit at the end of the child's list, so append them in
        // the same order instead. A `.*` instance needs the explicit named form:
        // left to the wildcard, the child's pc_sel0 would bind to whatever pc_sel0
        // is visible in the parent -- which is the parent's OWN select of that
        // number, not the forwarded one.
        bool ordered = false;
        for (auto* c : inst->connections) {
            if (c->kind == SyntaxKind::OrderedPortConnection) {
                ordered = true;
                break;
            }
        }

        for (const auto& [port, signal] : it->second) {
            std::string text = ordered ? signal : "." + port + "(" + signal + ")";
            auto& conn = parse(text);
            if (inst->connections.size() > 0)
                insertAtBack(inst->connections, conn, makeComma());
            else
                insertAtBack(inst->connections, conn);
        }
    }
}

std::shared_ptr<SyntaxTree> MuxWirer::wire(
    const std::shared_ptr<SyntaxTree> tree, const std::vector<std::string>& extraPorts,
    const std::map<std::string, std::vector<std::pair<std::string, std::string>>>& conns) {
    this->extraPorts = &extraPorts;
    this->conns = &conns;
    auto out = transform(tree);
    // Re-parse so the result is a clean tree, as insertMuxes also returns.
    return SyntaxTree::fromText(SyntaxPrinter::printFile(*out), tree->sourceManager());
}

std::shared_ptr<SyntaxTree> wireMuxHierarchy(
    const std::shared_ptr<SyntaxTree> tree, const std::vector<std::string>& extraPorts,
    const std::map<std::string, std::vector<std::pair<std::string, std::string>>>& conns) {
    MuxWirer MW;
    return MW.wire(tree, extraPorts, conns);
}

std::shared_ptr<SyntaxTree> insertMuxes(const std::shared_ptr<SyntaxTree> tree, bool bitMux, bool ternaryMux,
                                        bool ifMux, bool caseMux, bool binopMux, bool constForceMux,
                                        bool binopsInConditionsOnly,
                                        const std::unordered_map<std::string, std::vector<std::pair<int, int>>>& symbolicRanges,
                                        bool shrinkWithIntermediate, std::vector<size_t>* insertedOut,
                                        const PortDirections& portDirections,
                                        const std::optional<std::vector<size_t>>& allow,
                                        const std::unordered_map<size_t, int>& amounts,
                                        bool constPriority, std::vector<size_t>* identityOut,
                                        const ConstIndices& constIndices) {
    std::shared_ptr<SyntaxTree> newTree = tree;
    std::vector<std::shared_ptr<SyntaxTree>> keepAlive;

    // The band widths come from the cutter itself, on the ORIGINAL tree and with
    // the same configuration, so `pc_sel<N>` is the control for cut N by
    // construction rather than by two counts happening to agree. Recounting here
    // is what broke: the cutter counts a parameterized bit-shrink as a cut and
    // clears the symbolic ranges under --shrink-with-intermediate, and a muxer
    // that reached either conclusion on its own shifted every later band.
    Papercutter cutter(tree, shrinkWithIntermediate, binopsInConditionsOnly, symbolicRanges, portDirections,
                       constIndices);
    auto bands = cutter.cutBands();  // ternary, if, bitshrink, case, binop, force-const

    // A family whose muxer is disabled -- or a target it cannot build -- still
    // reserves its select numbers, so the families after it stay on their cut
    // indices. Reserved selects become ports with nothing wired to them.
    size_t baseTernary = 0;
    size_t baseIf = baseTernary + bands[0];
    size_t baseBit = baseIf + bands[1];
    size_t baseCase = baseBit + bands[2];
    size_t baseBinop = baseCase + bands[3];
    size_t baseConstForce = baseBinop + bands[4];

    // The muxers collect their own targets, so they must see the same effective
    // symbolic ranges the cutter did -- it drops them entirely for the
    // intermediate-wire strategy.
    std::unordered_map<std::string, std::vector<std::pair<int, int>>> effectiveRanges =
        shrinkWithIntermediate
            ? std::unordered_map<std::string, std::vector<std::pair<int, int>>>{}
            : symbolicRanges;

    MuxContext context;
    context.constIndices = constIndices;
    context.muxCount = static_cast<int>(baseConstForce + bands[5]);
    if (static_cast<size_t>(context.muxCount) != cutter.getCutCount()) {
        throw std::logic_error("insertMuxes: reserved " + std::to_string(context.muxCount) +
                               " selects for " + std::to_string(cutter.getCutCount()) +
                               " cuts; the select bands and the cut bands have diverged");
    }

    // A chosen cut set, as cutIndex(indices, amounts) takes it. Anything a caller
    // could mean two ways is an error: an index past the cuts, an amount for a cut
    // that is not a bit-shrink or not chosen.
    size_t cuts = static_cast<size_t>(context.muxCount);
    if (allow) {
        context.allow.emplace();
        for (size_t i : *allow) {
            if (i >= cuts)
                throw std::out_of_range("insertMuxes: allowed cut " + std::to_string(i) + " of " +
                                        std::to_string(cuts));
            context.allow->insert(i);
        }
    }
    for (const auto& [i, amount] : amounts) {
        if (i < baseBit || i >= baseBit + bands[2])
            throw std::invalid_argument("insertMuxes: amount for cut " + std::to_string(i) +
                                        ", which is not a bit-shrink cut");
        if (!context.allowed(i))
            throw std::invalid_argument("insertMuxes: amount for cut " + std::to_string(i) +
                                        ", which is not allowed");
        if (amount < 1)
            throw std::invalid_argument("insertMuxes: amount " + std::to_string(amount) + " for cut " +
                                        std::to_string(i));
    }
    context.amounts = amounts;

    // Only for the wildcard check below; the band width above is the cutter's.
    auto caseNodes = CaseCollector().getFoundNodes(tree);

    // Case cuts prune an item; muxing that means reproducing the item's match, which
    // casez/casex wildcards make impossible to do faithfully. Reject up front rather
    // than emit an unsound mux -- but only when case muxing was actually asked for,
    // and only for a chosen cut: an unchosen casez is never rewritten.
    if (caseMux) {
        decltype(caseNodes) chosenCases;
        for (size_t i = 0; i < caseNodes.size(); ++i)
            if (context.allowed(baseCase + i))
                chosenCases.push_back(caseNodes[i]);
        rejectWildcardCases(tree, chosenCases);
    }

    ParentSetter PS;

    // Const priority: the force selects that gate binop and case selects, planned on
    // the original tree and checked below against what ConstForceMuxer inserts.
    std::unordered_map<std::string, std::vector<size_t>> forceSels;
    if (constPriority && constForceMux)
        forceSels = ConstForceMuxer::plannedSelects(tree, baseConstForce, context, &portDirections);

    // Ternary and `if` first, and together: they are the only passes that both read
    // and rewrite arbitrary expressions, so they have to run while the tree is still
    // the one their targets were collected from.
    if (ternaryMux || ifMux || binopMux || caseMux) {
        ExprMuxer EM;
        EM.initialize(newTree, ternaryMux, baseTernary, ifMux, baseIf, binopMux, baseBinop,
                      binopsInConditionsOnly, caseMux, baseCase, context, forceSels, &portDirections);
        auto transformed = EM.insertExprMuxes(newTree);
        context.insertedSelects.insert(context.insertedSelects.end(), EM.insertedSelects.begin(),
                                       EM.insertedSelects.end());
        keepAlive.push_back(newTree);
        newTree = transformed;
    }

    // Bit-shrink and const-force are declaration-level and keyed by declarator
    // pointer, so each is initialized on the tree it transforms. Nothing above
    // touches declarations, so their target sets and order are unaffected.
    PS.visit(newTree->root());
    if (bitMux) {
        BitMuxer BM(context);
        BM.initialize(newTree, baseBit, effectiveRanges, &portDirections);
        auto transformed = BM.insertBitShrinkMuxes(newTree);
        keepAlive.push_back(newTree);
        newTree = transformed;
    }

    if (constForceMux) {
        // Write sites are recognised by climbing to the enclosing assignment, so the
        // parent pointers must be live on this tree -- the pass above produced a
        // fresh one.
        PS.visit(newTree->root());
        ConstForceMuxer CFM(context);
        CFM.initialize(newTree, baseConstForce, &portDirections);
        auto transformed = CFM.insertConstForceMuxes(newTree);
        keepAlive.push_back(newTree);
        newTree = transformed;
        if (constPriority) {
            std::vector<size_t> planned, got;
            for (const auto& [_, sels] : forceSels)
                planned.insert(planned.end(), sels.begin(), sels.end());
            for (size_t s : context.insertedSelects)
                if (s >= baseConstForce)
                    got.push_back(s);
            std::sort(planned.begin(), planned.end());
            std::sort(got.begin(), got.end());
            got.erase(std::unique(got.begin(), got.end()), got.end());
            if (planned != got)
                throw std::logic_error("insertMuxes: the const-priority gates name " +
                                       std::to_string(planned.size()) + " force selects, but " +
                                       std::to_string(got.size()) + " were muxed");
        }
    }

    if (insertedOut) {
        auto sels = context.insertedSelects;
        std::sort(sels.begin(), sels.end());
        sels.erase(std::unique(sels.begin(), sels.end()), sels.end());
        *insertedOut = std::move(sels);
    }
    if (identityOut) {
        auto sels = context.identitySelects;
        std::sort(sels.begin(), sels.end());
        sels.erase(std::unique(sels.begin(), sels.end()), sels.end());
        *identityOut = std::move(sels);
    }

    InputAdder IA;
    {
        auto transformed = IA.addInputs(newTree, context.muxCount);
        keepAlive.push_back(newTree);
        newTree = transformed;
    }

    auto stabilized = SyntaxPrinter::printFile(*newTree);
    newTree = SyntaxTree::fromText(stabilized, tree->sourceManager());

    return newTree;
}

void InputAdder::handle(const ModuleDeclarationSyntax& node) {
    if (numInputs > 0 && node.header->ports == nullptr)
        throw std::logic_error("module " + std::string(node.header->name.valueText()) +
                               " has no port list to add select ports to");
    if (numInputs <= 0 || node.header->ports->kind != SyntaxKind::NonAnsiPortList) {
        visitDefault(node);
        return;
    }
    // Non-ANSI: as MuxWirer, names at the back of the list, the declaration first
    // in the body.
    std::vector<std::string> names;
    for (int i = 0; i < numInputs; i++)
        names.push_back("pc_sel" + std::to_string(i));
    auto& stub = parse(nonAnsiStub(names)).as<ModuleDeclarationSyntax>();
    auto& from = stub.header->ports->as<NonAnsiPortListSyntax>().ports;
    auto& into = node.header->ports->as<NonAnsiPortListSyntax>().ports;
    for (size_t i = 0; i < from.size(); ++i) {
        if (into.size() > 0 || i > 0)
            insertAtBack(into, *from[i],
                         commaAfter(i ? from[i - 1]->getLastToken() : into[into.size() - 1]->getLastToken(),
                                    makeComma(), alloc, SingleSpace));
        else
            insertAtBack(into, *from[i]);
    }
    insertAtFront(node.members, *stub.members[0]);
    visitDefault(node);
}

void InputAdder::handle(const PortListSyntax& node) {
    if (node.kind == SyntaxKind::WildcardPortList)
        throw std::logic_error("Papercuts does not support wildcard port lists");
    if (node.kind == SyntaxKind::NonAnsiPortList)
        return; // handled with its module

    // With no muxes to control there is nothing to add. Falling through would
    // splice a bare "input logic " into the list, which parses cleanly but
    // swallows the first existing port's name.
    if (numInputs <= 0)
        return;

    auto& ansiNode = node.as<AnsiPortListSyntax>();
    std::string newPortStr = "input logic ";
    for (int i = 0; i < numInputs; i++) {
        newPortStr += "pc_sel" + std::to_string(i);
        if (i != numInputs - 1)
            newPortStr += ", ";
    }
    // Appended, not prepended: a parent may connect this module positionally, and
    // ports added at the front would shift every one of those connections onto the
    // wrong port. At the back they are simply the last ports, which is also the
    // order wireMuxHierarchy appends their connections in.
    if (ansiNode.ports.size() > 0) {
        // An escaped identifier (`\\y[0] `) ends at whitespace, which belongs to the
        // NEXT token's trivia; a bare comma after it would become part of the name.
        Token comma = makeComma();
        Token last = ansiNode.ports[ansiNode.ports.size() - 1]->getLastToken();
        if (last.rawText().starts_with('\\'))
            comma = comma.withTrivia(alloc, std::span<const Trivia>{&SingleSpace, 1});
        insertAtBack(ansiNode.ports, parse(newPortStr), comma);
    }
    else
        insertAtBack(ansiNode.ports, parse(newPortStr));
}
std::shared_ptr<SyntaxTree> InputAdder::addInputs(std::shared_ptr<SyntaxTree> tree, int numInputs) {
    this->numInputs = numInputs;
    return transform(tree);
}

namespace {
// Trim ASCII whitespace off both ends of a string.
std::string trimWs(std::string s) {
    size_t b = s.find_first_not_of(" \t\r\n");
    if (b == std::string::npos)
        return std::string();
    size_t e = s.find_last_not_of(" \t\r\n");
    return s.substr(b, e - b + 1);
}

// Build the packed-range string for a declaration's shared type, narrowing every
// dimension named in `narrow` by that target's `amount` bits. e.g. dims [3:0][7:0]
// narrowed at dimIndex 1 by 1 -> "[3:0][6:0]". Dimensions not in `narrow` are
// emitted verbatim (via toString) so any bound form survives untouched.
//
// A literal range is recomputed arithmetically; a parameterized one is narrowed
// symbolically by subtracting from its non-literal bound ([WIDTH-1:0] -drop=2->
// [(WIDTH-1)-2:0]). The target's `width` clamps the drop either way -- over-dropping
// a symbolic range yields a reversed range like [-1:0], which is legal SV and
// silently *widens* the signal rather than erroring.
std::string buildPackedRanges(const SyntaxList<VariableDimensionSyntax>& dims,
                              const std::vector<BitShrinkTarget>& narrow);

// One packed dimension of a declaration targeted by the intermediate-wire
// strategy. Positions count significance, p = 0 the least significant and
// p = width-1 the most, and `index(p)` is the declared index there: the LEFT
// index is the MSB whichever way the range runs, so [7:0] has index(7) = 7 and
// [1:48] has index(47) = 1. Treating the numerically highest index as the MSB
// dropped the wrong end of an ascending range and rotated its bits even with
// every cut off (opencores des: `{K_sub[48], K_sub[1:47]}` for `[1:48]`).
// `inner` is how many bits one position at this dimension spans (the product of
// every dimension below it), and `drop` is how many positions this cut removes
// off the most-significant end (0 = dimension untouched).
struct IntermediateDim {
    int left, right, width, inner, drop;
    int index(int pos) const { return left >= right ? right + pos : right - pos; }
    // A parameterized dimension, the only packed one: `sym` is the text of its one
    // symbolic bound, "" for a literal range. Descending `[T:R]` has T symbolic (the
    // MSB, left); ascending `[L:T]` has it as the LSB (right). Its width differs per
    // instance (`width` is the narrowest one's, which only clamps the drop), so a
    // position is named from the MSB (left) end for the top part and from the right
    // bound for position 0: in every instance the retained part is
    // [msbIndex(drop):lsbIndex()] and the dropped [msbIndex(0):msbIndex(drop-1)], as
    // the cut's narrowed declaration ([(T)-k:R], [L+k:T]) is.
    std::string sym;
    bool symLeft = false; // the symbolic bound is the left one (descending)
    std::string msbIndex(int fromTop) const {
        if (!symLeft)
            return std::to_string(left + fromTop);  // ascending: left is literal and the MSB
        return fromTop == 0 ? "(" + sym + ")" : "(" + sym + ")-" + std::to_string(fromTop);
    }
    std::string lsbIndex() const { return symLeft ? std::to_string(right) : "(" + sym + ")"; }
    // Name of the select that gates this dimension's cut. Empty for the cutter,
    // which applies the cut unconditionally; the muxer fills it in so the dropped
    // bits become a choice between the shrunk value and the original.
    std::string select;
};

// Describe every packed dimension of a declaration, folding in the active cuts.
// Returns nullopt if any dimension is not a literal range -- intermediate mode
// clears symbolicRanges, so that should not happen, but a non-range dimension
// (wildcard/queue) must not be rebuilt blindly.
std::optional<std::vector<IntermediateDim>> describeDims(
        const SyntaxList<VariableDimensionSyntax>& dims,
        const std::vector<BitShrinkTarget>& targets,
        const std::vector<std::string>& selects = {}) {
    std::vector<IntermediateDim> out;
    for (size_t di = 0; di < dims.size(); ++di) {
        auto* spec = dims[di]->specifier->as_if<RangeDimensionSpecifierSyntax>();
        if (!spec)
            return std::nullopt;
        auto* sel = spec->selector->as_if<RangeSelectSyntax>();
        if (!sel)
            return std::nullopt;
        IntermediateDim d{};
        auto bounds = classifyRange(*sel);
        if (bounds.literal) {
            d.left = tokenToInt(sel->left->as<LiteralExpressionSyntax>().literal);
            d.right = tokenToInt(sel->right->as<LiteralExpressionSyntax>().literal);
            d.width = std::abs(d.left - d.right) + 1;
        } else {
            // Symbolic: only as the sole packed dimension, and cut (the target carries
            // the evaluated width the drop is clamped to). The collector takes a
            // symbolic left only descending and a symbolic right only ascending.
            auto t = std::find_if(targets.begin(), targets.end(),
                                  [&](const BitShrinkTarget& x) { return x.dimIndex == (int)di; });
            if (dims.size() != 1 || t == targets.end())
                return std::nullopt;
            d.symLeft = bounds.symbolic == sel->left;
            d.sym = trimWs(std::string(bounds.symbolic->toString()));
            d.width = t->width;
            if (d.symLeft) {
                d.right = tokenToInt(sel->right->as<LiteralExpressionSyntax>().literal);
                d.left = d.right + d.width - 1;
            } else {
                d.left = tokenToInt(sel->left->as<LiteralExpressionSyntax>().literal);
                d.right = d.left + d.width - 1;
            }
        }
        d.inner = 1;
        d.drop = 0;
        for (size_t ti = 0; ti < targets.size(); ++ti) {
            if (targets[ti].dimIndex == (int)di) {
                // Keep at least one position: never shrink a dimension away entirely.
                d.drop = std::clamp(targets[ti].amount, 1, std::max(1, d.width - 1));
                if (ti < selects.size())
                    d.select = selects[ti];
            }
        }
        out.push_back(d);
    }
    for (size_t i = 0; i < out.size(); ++i)
        for (size_t j = i + 1; j < out.size(); ++j)
            out[i].inner *= out[j].width;
    return out;
}

// `n` copies of `bit`, written plainly when there is only one so the common
// single-bit shrink still reads as `{1'b0, x[6:0]}`.
std::string fillBits(int n, const std::string& bit) {
    return n == 1 ? bit : "{" + std::to_string(n) + "{" + bit + "}}";
}

// The bit whose value the dropped high bits must take to sign-extend the
// retained value. Only meaningful for a cut on the outermost dimension, since an
// element or part-select of a packed array is unsigned regardless of the
// declaration's signing -- so a cut on any inner dimension puts zero-fill above
// that dimension's top retained position, making the retained value's MSB 0 and
// sign-extension degenerate into zero-extension. When that inner cut is gated by
// a select the degeneration is conditional too, so the bit becomes a mux.
std::string signFillBit(const std::string& name, const std::vector<IntermediateDim>& dims,
                        size_t level = 0, const std::string& prefix = "") {
    if (level == dims.size())
        return name + prefix; // a single bit

    const auto& d = dims[level];
    int top = d.width - 1;
    if (level > 0 && d.drop > 0) {
        std::string orig = signFillBit(name, dims, level + 1, prefix + "[" + std::to_string(d.index(top)) + "]");
        if (d.select.empty())
            return "1'b0";
        return "(" + d.select + " ? 1'b0 : " + orig + ")";
    }
    // At the outermost dimension the drop has already chosen the new top position;
    // deeper untouched dimensions keep theirs.
    if (!d.sym.empty())
        return signFillBit(name, dims, level + 1, prefix + "[" + d.msbIndex(level == 0 ? d.drop : 0) + "]");
    return signFillBit(name, dims, level + 1,
                       prefix + "[" + std::to_string(d.index(top - (level == 0 ? d.drop : 0))) + "]");
}

std::string buildIntermediateValue(const std::string& name,
                                   const std::vector<IntermediateDim>& dims, size_t level,
                                   const std::string& prefix, const std::string& fillBit);

// Render positions hi..lo (significance, hi >= lo) of dimension `level`,
// most-significant first. With no cut below them they are contiguous, so one
// range select covers the lot -- [index(hi):index(lo)] runs in the declared
// direction either way; if a deeper dimension is cut each position has to be
// rebuilt on its own.
std::string renderPositions(const std::string& name, const std::vector<IntermediateDim>& dims,
                            size_t level, const std::string& prefix, int hi, int lo,
                            bool cutBelow) {
    const auto& d = dims[level];
    if (!d.sym.empty()) {
        // hi is a top position (the kept part's or the whole top); lo is 0 or one
        // just above the kept part. Always a range: the narrowest instance's single
        // bit is several in a wider one.
        if (cutBelow)
            throw std::logic_error("renderPositions: a symbolic dimension with a cut below it");
        std::string l = lo == 0 ? d.lsbIndex() : d.msbIndex(d.width - 1 - lo);
        return name + prefix + "[" + d.msbIndex(d.width - 1 - hi) + ":" + l + "]";
    }
    if (!cutBelow) {
        if (hi == lo)
            return name + prefix + "[" + std::to_string(d.index(hi)) + "]";
        return name + prefix + "[" + std::to_string(d.index(hi)) + ":" + std::to_string(d.index(lo)) + "]";
    }
    std::string out;
    for (int p = hi; p >= lo; --p) {
        // Positions below the outermost dimension are unsigned, so they zero-fill.
        out += buildIntermediateValue(name, dims, level + 1,
                                      prefix + "[" + std::to_string(d.index(p)) + "]", "1'b0");
        if (p != lo)
            out += ", ";
    }
    // A lone position is already a self-contained expression; don't wrap it.
    return hi == lo ? out : "{" + out + "}";
}

// Build the value the companion signal takes: the original at its original width,
// with the bits each cut drops replaced by `fillBit` -- unconditionally for the
// cutter, or behind that dimension's select for the muxer.
std::string buildIntermediateValue(const std::string& name,
                                   const std::vector<IntermediateDim>& dims, size_t level,
                                   const std::string& prefix, const std::string& fillBit) {
    bool cutBelow = false;
    for (size_t i = level + 1; i < dims.size(); ++i)
        if (dims[i].drop > 0)
            cutBelow = true;

    const auto& d = dims[level];
    if (d.drop == 0 && !cutBelow)
        return name + prefix; // nothing cut at or below here; pass the subarray through

    int keepHigh = d.width - 1 - d.drop;
    std::string retained = renderPositions(name, dims, level, prefix, keepHigh, 0, cutBelow);
    if (d.drop == 0)
        return retained; // only deeper dimensions are cut, and those are applied already

    std::string fill = fillBits(d.drop * d.inner, fillBit);
    std::string dropped =
        d.select.empty()
            ? fill
            : "(" + d.select + " ? " + fill + " : " +
                  renderPositions(name, dims, level, prefix, d.width - 1, keepHigh + 1, cutBelow) + ")";
    return "{" + dropped + ", " + retained + "}";
}

std::string buildIntermediateRhs(const std::string& name,
                                 const std::vector<IntermediateDim>& dims, bool isSigned) {
    std::string fillBit = "1'b0";
    if (isSigned && dims[0].drop > 0)
        fillBit = signFillBit(name, dims);
    return buildIntermediateValue(name, dims, 0, "", fillBit);
}

std::optional<DeclShape> shapeOf(const DataDeclarationSyntax& node) {
    // The collector only accepts logic/reg/bit here, so the packed range is always
    // on an IntegerTypeSyntax.
    auto* intType = node.type->as_if<IntegerTypeSyntax>();
    if (!intType)
        return std::nullopt;

    DeclShape out;
    std::string mods = trimWs(listToString(node.modifiers));
    out.typeHead = (mods.empty() ? "" : mods + " ") + std::string(intType->keyword.valueText());
    if (intType->signing)
        out.typeHead += " " + std::string(intType->signing.valueText());
    out.dims = &intType->dimensions;
    out.isSigned = intType->signing && intType->signing.kind != TokenKind::UnsignedKeyword;
    return out;
}

std::optional<DeclShape> shapeOf(const NetDeclarationSyntax& node) {
    // logic/reg/bit (and `wire logic`) are IntegerTypeSyntax; a bare `wire [7:0]`
    // is ImplicitTypeSyntax. Both expose signing and the packed dimensions.
    Token keyword, signing;
    const SyntaxList<VariableDimensionSyntax>* dims = nullptr;
    if (auto* intType = node.type->as_if<IntegerTypeSyntax>()) {
        keyword = intType->keyword;
        signing = intType->signing;
        dims = &intType->dimensions;
    }
    else if (auto* impType = node.type->as_if<ImplicitTypeSyntax>()) {
        signing = impType->signing;
        dims = &impType->dimensions;
    }
    else {
        return std::nullopt;
    }

    DeclShape out;
    out.typeHead = std::string(node.netType.valueText());
    if (keyword)
        out.typeHead += " " + std::string(keyword.valueText());
    if (signing)
        out.typeHead += " " + std::string(signing.valueText());
    out.dims = dims;
    out.isSigned = signing && signing.kind != TokenKind::UnsignedKeyword;
    return out;
}

// The companion declaration and the continuous assignment that drives it, as
// source text. `selects` pairs positionally with `targets`; leave it empty for an
// unconditional shrink. Returns nullopt when a dimension is not a literal range.
struct IntermediateWire {
    std::string decl, assign;
};

std::optional<IntermediateWire> buildIntermediateWire(const std::string& trivia,
                                                      const DeclShape& shape, const std::string& name,
                                                      const std::vector<BitShrinkTarget>& targets,
                                                      const std::vector<std::string>& selects = {}) {
    auto described = describeDims(*shape.dims, targets, selects);
    if (!described)
        return std::nullopt;

    std::string newName = name + "_papercuts";
    IntermediateWire out;
    out.decl = trivia + shape.typeHead + " " + buildPackedRanges(*shape.dims, {}) + " " + newName + ";";
    out.assign = trivia + "assign " + newName + " = " +
                 buildIntermediateRhs(name, *described, shape.isSigned) + ";";
    return out;
}

// The literal range `[l:r]` with `t.amount` bits dropped off its most significant
// end, which is the LEFT one whichever way it runs: [7:0] -drop=2-> [5:0];
// [0:7] -drop=2-> [2:7]. Every kept bit keeps its index, so a read by index means
// what it meant (the old [0:7] -> [0:5] renamed every bit, and the narrow read
// could not be padded). Keeps at least one bit: never shrinks to a zero-width or
// reversed range.
std::pair<int, int> narrowLiteral(int l, int r, const BitShrinkTarget& t) {
    int drop = std::clamp(t.amount, 1, std::max(1, t.width - 1));
    l += l >= r ? -drop : drop;
    return {l, r};
}

std::string buildPackedRanges(const SyntaxList<VariableDimensionSyntax>& dims,
                              const std::vector<BitShrinkTarget>& narrow) {
    std::string out;
    for (size_t di = 0; di < dims.size(); ++di) {
        auto it = std::find_if(narrow.begin(), narrow.end(),
                               [&](const BitShrinkTarget& t) { return t.dimIndex == (int)di; });
        if (it == narrow.end()) {
            out += trimWs(std::string(dims[di]->toString()));
            continue;
        }

        auto& rsel = dims[di]->specifier->as<RangeDimensionSpecifierSyntax>().selector->as<RangeSelectSyntax>();
        // Keep at least one bit: never shrink to a zero-width or reversed range.
        int drop = std::clamp(it->amount, 1, std::max(1, it->width - 1));

        if (auto bounds = classifyRange(rsel); bounds.literal) {
            auto [l, r] = narrowLiteral(tokenToInt(rsel.left->as<LiteralExpressionSyntax>().literal),
                                        tokenToInt(rsel.right->as<LiteralExpressionSyntax>().literal), *it);
            out += "[" + std::to_string(l) + ":" + std::to_string(r) + "]";
        } else {
            // The left bound is the MSB: a symbolic left (descending) loses `drop`,
            // a literal left of an ascending range (symbolic right) gains it.
            bool symIsLeft = bounds.symbolic == rsel.left;
            std::string left = symIsLeft
                ? "(" + trimWs(std::string(rsel.left->toString())) + ")-" + std::to_string(drop)
                : std::to_string(tokenToInt(rsel.left->as<LiteralExpressionSyntax>().literal) + drop);
            out += "[" + left + ":" + trimWs(std::string(rsel.right->toString())) + "]";
        }
    }
    return out;
}
} // namespace

namespace {
// Packed dimensions of a declarator's (logic/reg/bit or net) type, or nullptr.
const SyntaxList<VariableDimensionSyntax>* packedDimsOf(const DeclaratorSyntax& decl) {
    const DataTypeSyntax* type = nullptr;
    if (auto* dataDecl = decl.parent->as_if<DataDeclarationSyntax>())
        type = dataDecl->type;
    else if (auto* netDecl = decl.parent->as_if<NetDeclarationSyntax>())
        type = netDecl->type;
    if (!type)
        return nullptr;
    if (auto* intType = type->as_if<IntegerTypeSyntax>())
        return &intType->dimensions;
    if (auto* impType = type->as_if<ImplicitTypeSyntax>())
        return &impType->dimensions;
    return nullptr;
}

// `(left, right)` of a literal range dimension (`[7:0]`), else nullopt.
std::optional<std::pair<int, int>> literalRangeOf(const VariableDimensionSyntax& dim) {
    auto* spec = dim.specifier ? dim.specifier->as_if<RangeDimensionSpecifierSyntax>() : nullptr;
    auto* sel = spec ? spec->selector->as_if<RangeSelectSyntax>() : nullptr;
    if (!sel || !classifyRange(*sel).literal)
        return std::nullopt;
    return std::make_pair(tokenToInt(sel->left->as<LiteralExpressionSyntax>().literal),
                          tokenToInt(sel->right->as<LiteralExpressionSyntax>().literal));
}

// The tokens of `n` with no trivia: the ConstIndices key (chipper removes every
// space from the same text; a comment inside the expression makes the two differ,
// which only loses the entry).
void tokenTextNoTrivia(const SyntaxNode& n, std::string& out) {
    for (size_t i = 0; i < n.getChildCount(); ++i) {
        if (auto* ch = n.childNode(i))
            tokenTextNoTrivia(*ch, out);
        else if (auto t = n.childToken(i))
            out += t.rawText();
    }
}

// Value of a constant index expression: a plain decimal literal (`3`), or one
// `constIndices` knows (`32'd58`, `W-1`; see ConstIndices). Else nullopt.
std::optional<int> literalIndexOf(const ExpressionSyntax* expr, const ConstIndices* constIndices) {
    if (!expr)
        return std::nullopt;
    auto* lit = expr->as_if<LiteralExpressionSyntax>();
    if (lit && lit->kind == SyntaxKind::IntegerLiteralExpression)
        return tokenToInt(lit->literal);
    if (!constIndices || constIndices->empty())
        return std::nullopt;
    std::string key;
    tokenTextNoTrivia(*expr, key);
    auto it = constIndices->find(key);
    if (it == constIndices->end())
        return std::nullopt;
    return it->second;
}
} // namespace

// Defined with the const-force cut logic further down. True when this identifier
// is written: (part of) the LHS of an assignment -- of ANY assignment operator,
// `<=` included -- or connected to an instance's output/inout port. A muxer
// must not redirect it onto a read-side companion, nor a cut substitute it.
static bool isAssignmentWriteTarget(const SyntaxNode& node, const PortDirections* ports);
// Defined with the narrow-mode read rewrite: a use that reads the value (not a
// write, not ++/--, not in an event control).
static bool isNarrowedRead(const SyntaxNode& node, const PortDirections* ports);

namespace {
// The value a constant packed select of a signal reads through its companion:
// `base` is the signal with any unpacked selects, `idx` the literal indices of
// each packed selector in order (a bit select has first == second; only the last
// may be a range). Positions of a cut dimension past its kept part read as
// `(select ? fill : original)`, and a cut below the last selected dimension is
// rebuilt position by position (renderPositions), so the result has the select's
// original width and, with every select low, its original bits. nullopt when an
// index is out of range or a range runs against its dimension; "" when no cut
// touches the selected bits (the read is left as written). Unsigned only.
std::optional<std::string> muxedSelectValue(const std::string& base, const std::vector<IntermediateDim>& dims,
                                            const std::vector<std::pair<int, int>>& idx) {
    size_t L = idx.size() - 1;
    if (idx.empty() || L >= dims.size())
        return std::nullopt;
    for (const auto& d : dims)
        if (!d.sym.empty())
            return std::nullopt;  // a symbolic dimension: which bits a constant index hits differs per instance
    auto pos = [&](const IntermediateDim& d, int v) { return d.left >= d.right ? v - d.right : d.right - v; };
    std::string prefix;
    std::vector<std::string> guards;  // selects of outer dims whose selected position was dropped
    for (size_t d = 0; d < L; ++d) {
        int p = pos(dims[d], idx[d].first);
        if (idx[d].first != idx[d].second || p < 0 || p >= dims[d].width)
            return std::nullopt;
        if (dims[d].drop > 0 && p > dims[d].width - 1 - dims[d].drop)
            guards.push_back(dims[d].select);
        prefix += "[" + std::to_string(idx[d].first) + "]";
    }
    const auto& dl = dims[L];
    int pa = pos(dl, idx[L].first), pb = pos(dl, idx[L].second);
    if (pa < pb || pb < 0 || pa >= dl.width)
        return std::nullopt;  // [a:b] must run MSB to LSB as the dimension does
    bool cutBelow = false;
    for (size_t j = L + 1; j < dims.size(); ++j)
        cutBelow |= dims[j].drop > 0;
    int keepHigh = dl.width - 1 - dl.drop;
    bool droppedHere = dl.drop > 0 && pa > keepHigh;
    if (guards.empty() && !droppedHere && !cutBelow)
        return "";
    std::vector<std::string> parts;
    if (droppedHere) {
        int lo = std::max(pb, keepHigh + 1);
        parts.push_back("(" + dl.select + " ? " + fillBits((pa - lo + 1) * dl.inner, "1'b0") + " : " +
                        renderPositions(base, dims, L, prefix, pa, lo, cutBelow) + ")");
    }
    if (pb <= keepHigh)
        parts.push_back(renderPositions(base, dims, L, prefix, std::min(pa, keepHigh), pb, cutBelow));
    std::string value = parts.size() == 1 ? parts[0] : "{" + parts[0] + ", " + parts[1] + "}";
    int width = (pa - pb + 1) * dl.inner;
    for (auto it = guards.rbegin(); it != guards.rend(); ++it)
        value = "(" + *it + " ? " + fillBits(width, "1'b0") + " : " + value + ")";
    return value;
}

template<typename F>
void walkSyntax(const SyntaxNode& n, F&& f) {
    f(n);
    for (size_t i = 0; i < n.getChildCount(); ++i)
        if (auto* ch = n.childNode(i))
            walkSyntax(*ch, f);
}

// Whether `n` is in a loop's header or condition: a `for` loop's initializers,
// stop expression or steps, or the expression of a while/repeat/do-while.
bool inLoopControl(const SyntaxNode& n) {
    const SyntaxNode* cur = &n;
    for (const SyntaxNode* p = n.parent; p; cur = p, p = p->parent) {
        if (p->kind == SyntaxKind::ForLoopStatement &&
            cur != static_cast<const SyntaxNode*>(p->as<ForLoopStatementSyntax>().statement))
            return true;
        if (p->kind == SyntaxKind::LoopStatement &&
            cur == static_cast<const SyntaxNode*>(p->as<LoopStatementSyntax>().expr))
            return true;
        if (p->kind == SyntaxKind::DoWhileStatement &&
            cur == static_cast<const SyntaxNode*>(p->as<DoWhileStatementSyntax>().expr))
            return true;
    }
    return false;
}

bool insideOf(const SyntaxNode& n, const SyntaxNode* scope) {
    for (const SyntaxNode* p = &n; p; p = p->parent)
        if (p == scope)
            return true;
    return false;
}
} // namespace

// MARK: BitMuxer
std::shared_ptr<SyntaxTree> BitMuxer::insertBitShrinkMuxes(const std::shared_ptr<SyntaxTree> tree) {
    if (!initialized) {
        throw std::logic_error("BitMuxer must be initialized before insertBitShrinkMuxes");
    }
    initialized = false; // Reset the initialized flag for the next time we want to use this BitMuxer
    return transform(tree);
}

void BitMuxer::initialize(const std::shared_ptr<SyntaxTree> tree, size_t baseSel,
                          const std::unordered_map<std::string, std::vector<std::pair<int, int>>>& symbolicRanges,
                          const PortDirections* ports) {
    this->ports = ports;
    this->baseSel = baseSel;
    targetsByDecl.clear();
    muxedNames.clear();

    // Same configuration Papercutter uses, so the muxer sees exactly the cuts the
    // cutter enumerates and select N stays the control for bit-shrink cut N. That
    // includes the symbolic ranges: without them a parameterized dimension is a cut
    // to the cutter and invisible here, and the two band widths diverge.
    BitShrinkCollector collector(symbolicRanges);
    shrinkNodes = collector.getFoundNodes(tree);
    auto blocking = blockingProceduralTargets(tree);
    readSiteRewrites.clear();
    std::map<const DeclaratorSyntax*, std::vector<size_t>> readSite;
    for (size_t i = 0; i < shrinkNodes.size(); ++i) {
        // `i` is the target's position in the cut order and fixes its select, so a
        // target that cannot be muxed still consumes its index. It must NOT reach
        // muxedNames, though: that set redirects reads onto the companion wire, and
        // redirecting onto a wire no declaration was emitted for produces source
        // that references an undeclared signal.
        if (!context.allowed(baseSel + i))
            continue;  // not chosen: reserved, inert, and no companion
        if (auto a = context.amounts.find(baseSel + i); a != context.amounts.end()) {
            // The cutter narrows by any amount that leaves a bit; so does the mux.
            if (a->second >= shrinkNodes[i].width)
                throw std::invalid_argument("insertMuxes: amount " + std::to_string(a->second) + " for cut " +
                                            std::to_string(baseSel + i) + " leaves no bit of a " +
                                            std::to_string(shrinkNodes[i].width) + "-bit dimension");
            shrinkNodes[i].amount = a->second;
        }
        // A parameterized range is muxed only as a signal's sole packed dimension;
        // with more dimensions (`logic [W-1:0][3:0] x`) the fill widths and the
        // per-element rebuild would be symbolic too. Not built: a chosen cut there is
        // an error, not an inert select (no freeze design has one).
        if (const auto* pd = packedDimsOf(*shrinkNodes[i].decl); pd && pd->size() > 1) {
            for (const auto* dim : *pd) {
                if (literalRangeOf(*dim))
                    continue;
                auto loc = shrinkNodes[i].decl->name.location();
                throw std::runtime_error(
                    "mux insertion does not support a bit-shrink of a multi-dimensional parameterized range: " +
                    std::string(shrinkNodes[i].decl->name.valueText()) + " (cut " + std::to_string(baseSel + i) +
                    ", line " + std::to_string(tree->sourceManager().getLineNumber(loc)) + ")");
            }
        }
        if (!canBuildCompanion(shrinkNodes[i]) || !atModuleScope(*shrinkNodes[i].decl) ||
            blocking.contains(std::string(shrinkNodes[i].decl->name.valueText()))) {
            readSite[shrinkNodes[i].decl].push_back(i);
            continue;
        }
        targetsByDecl[shrinkNodes[i].decl].push_back(i);
        muxedNames.insert(std::string(shrinkNodes[i].decl->name.valueText()));
    }
    // A declarator with one target on each side of that line cannot happen: every
    // condition above is a property of the declarator, not of the dimension.
    planReadSites(tree, readSite);

    initialized = true;
}

void BitMuxer::planReadSites(const std::shared_ptr<SyntaxTree>& tree,
                             const std::map<const DeclaratorSyntax*, std::vector<size_t>>& targets) {
    if (targets.empty())
        return;
    // Every declarator name in the tree: a name declared twice (a module signal and
    // a function local, two functions' locals) cannot be told apart by name.
    std::unordered_map<std::string, int> declared;
    walkSyntax(tree->root(), [&](const SyntaxNode& n) {
        if (n.kind == SyntaxKind::Declarator)
            declared[std::string(n.as<DeclaratorSyntax>().name.valueText())]++;
    });

    struct Site {
        const DeclaratorSyntax* decl;
        std::vector<size_t> idx;
        std::vector<IntermediateDim> dims;
        bool isSigned = false;
        size_t numUnpacked = 0;
        const SyntaxNode* scope = nullptr;
        std::string tmpl;
        bool ok = true;
        std::vector<std::pair<const SyntaxNode*, std::string>> rewrites;
    };
    std::unordered_map<std::string, Site> sites;
    for (const auto& [decl, idxs] : targets) {
        std::string name(decl->name.valueText());
        std::optional<DeclShape> shape;
        if (auto* dd = decl->parent->as_if<DataDeclarationSyntax>())
            shape = shapeOf(*dd);
        else if (auto* nd = decl->parent->as_if<NetDeclarationSyntax>())
            shape = shapeOf(*nd);
        if (!shape || declared[name] != 1)
            continue;
        std::vector<BitShrinkTarget> ts;
        std::vector<std::string> sels;
        for (size_t i : idxs) {
            ts.push_back(shrinkNodes[i]);
            sels.push_back("pc_sel" + std::to_string(baseSel + i));
        }
        auto dims = describeDims(*shape->dims, ts, sels);
        if (!dims)
            continue;  // a non-literal dimension: no template
        Site site{decl, idxs, *dims, shape->isSigned, decl->dimensions.size()};
        for (const SyntaxNode* p = decl->parent; p; p = p->parent) {
            if (p->kind == SyntaxKind::FunctionDeclaration || p->kind == SyntaxKind::TaskDeclaration ||
                p->kind == SyntaxKind::SequentialBlockStatement || p->kind == SyntaxKind::ParallelBlockStatement ||
                p->kind == SyntaxKind::GenerateBlock || p->kind == SyntaxKind::ModuleDeclaration) {
                site.scope = p;
                break;
            }
        }
        if (!site.scope)
            continue;
        std::string t = buildIntermediateRhs("@@", site.dims, site.isSigned);
        site.tmpl = site.isSigned ? "$signed(" + t + ")" : t;
        sites.emplace(name, std::move(site));
    }

    auto applyTemplate = [](const std::string& tmpl, const std::string& operand) {
        std::string text = tmpl;
        for (size_t pos = 0; (pos = text.find("@@", pos)) != std::string::npos; pos += operand.size())
            text.replace(pos, 2, operand);
        return text;
    };
    // Whether `n` sits under the left side of a plain blocking assignment, which
    // handle(SyntaxNode) never descends into: a read there would not be rewritten.
    auto inBlockingLhs = [](const SyntaxNode& n) {
        const SyntaxNode* cur = &n;
        for (const SyntaxNode* p = n.parent; p; cur = p, p = p->parent)
            if (p->kind == SyntaxKind::AssignmentExpression &&
                static_cast<const SyntaxNode*>(p->as<BinaryExpressionSyntax>().left) == cur)
                return true;
        return false;
    };
    // Names read inside selector expressions must not be read-site targets: the
    // whole select is replaced as text, so a read inside it would not be.
    auto selectorsRead = [&](const IdentifierSelectNameSyntax& n) {
        bool hit = false;
        for (auto* sel : n.selectors)
            walkSyntax(*sel, [&](const SyntaxNode& x) {
                if (x.kind == SyntaxKind::IdentifierName &&
                    sites.contains(std::string(x.as<IdentifierNameSyntax>().identifier.valueText())))
                    hit = true;
                if (x.kind == SyntaxKind::IdentifierSelectName &&
                    sites.contains(std::string(x.as<IdentifierSelectNameSyntax>().identifier.valueText())))
                    hit = true;
            });
        return hit;
    };

    walkSyntax(tree->root(), [&](const SyntaxNode& n) {
        if (n.kind != SyntaxKind::IdentifierName && n.kind != SyntaxKind::IdentifierSelectName)
            return;
        Token id = n.kind == SyntaxKind::IdentifierName ? n.as<IdentifierNameSyntax>().identifier
                                                        : n.as<IdentifierSelectNameSyntax>().identifier;
        auto it = sites.find(std::string(id.valueText()));
        if (it == sites.end() || !insideOf(n, it->second.scope))
            return;
        auto& site = it->second;
        if (n.parent && (n.parent->kind == SyntaxKind::ScopedName || n.parent->kind == SyntaxKind::MemberAccessExpression))
            return;  // another object's member, not this signal
        if (isAssignmentWriteTarget(n, ports)) {
            // `x += 1` reads x too; a plain or nonblocking write does not.
            const SyntaxNode* cur = &n;
            const SyntaxNode* p = n.parent;
            while (p && p->kind == SyntaxKind::ConcatenationExpression)
                cur = p, p = p->parent;
            if (p && p->kind != SyntaxKind::AssignmentExpression && p->kind != SyntaxKind::NonblockingAssignmentExpression &&
                BinaryExpressionSyntax::isKind(p->kind))
                site.ok = false;
            if (n.kind == SyntaxKind::IdentifierSelectName && selectorsRead(n.as<IdentifierSelectNameSyntax>()))
                site.ok = false;
            return;
        }
        if (!isNarrowedRead(n, ports)) {
            const SyntaxNode* p = n.parent;
            while (p && ExpressionSyntax::isKind(p->kind))
                p = p->parent;
            if (!(p && p->kind == SyntaxKind::SignalEventExpression))
                site.ok = false;  // ++/--: read and written in one
            return;               // a sensitivity entry stays as written
        }
        // A loop variable is never a bit-shrink target (BitShrinkCollector::loopVars),
        // so a muxed read in a loop header or condition means the two disagree.
        if (inLoopControl(n))
            throw std::logic_error("insertMuxes: bit-shrink target " + std::string(id.valueText()) +
                                   " is read in a loop header or condition; loop variables are not targets");
        if (inBlockingLhs(n)) {
            site.ok = false;
            return;
        }
        std::string trivia;
        for (const auto& t : n.getFirstToken().trivia())
            trivia += t.getRawText();
        if (n.kind == SyntaxKind::IdentifierName) {
            if (site.numUnpacked != 0) {
                site.ok = false;  // a whole unpacked array read at once
                return;
            }
            site.rewrites.emplace_back(&n, trivia + applyTemplate(site.tmpl, std::string(id.valueText())));
            return;
        }
        const auto& sn = n.as<IdentifierSelectNameSyntax>();
        if (selectorsRead(sn) || sn.selectors.size() < site.numUnpacked) {
            site.ok = false;
            return;
        }
        std::string base(id.valueText());
        for (size_t k = 0; k < site.numUnpacked; ++k)
            base += trimWs(std::string(sn.selectors[k]->toString()));
        if (sn.selectors.size() == site.numUnpacked) {
            site.rewrites.emplace_back(&n, trivia + applyTemplate(site.tmpl, base));
            return;
        }
        if (site.isSigned) {
            site.ok = false;  // a packed select of a signed signal: the fill is a sign bit
            return;
        }
        std::vector<std::pair<int, int>> idx;
        for (size_t k = site.numUnpacked; k < sn.selectors.size(); ++k) {
            auto* sel = sn.selectors[k]->selector;
            std::optional<int> a, b;
            if (auto* bit = sel ? sel->as_if<BitSelectSyntax>() : nullptr)
                a = b = literalIndexOf(bit->expr, &context.constIndices);
            else if (sel && sel->kind == SyntaxKind::SimpleRangeSelect) {
                a = literalIndexOf(sel->as<RangeSelectSyntax>().left, &context.constIndices);
                b = literalIndexOf(sel->as<RangeSelectSyntax>().right, &context.constIndices);
            }
            if (!a || !b || (k + 1 < sn.selectors.size() && *a != *b)) {
                site.ok = false;  // a variable or indexed select, or a range before the last
                return;
            }
            idx.emplace_back(*a, *b);
        }
        auto v = muxedSelectValue(base, site.dims, idx);
        if (!v) {
            site.ok = false;
            return;
        }
        if (!v->empty())
            site.rewrites.emplace_back(&n, trivia + *v);
    });

    for (auto& [name, site] : sites) {
        if (!site.ok)
            continue;
        std::string all;
        for (auto& [node, text] : site.rewrites) {
            readSiteRewrites[node] = text;
            all += text + " ";
        }
        // A select no read mentions controls nothing. Every read of the site was
        // written (site.ok), so none of them reaches the bits this select drops: the
        // muxed design is the cut for either value, and the select is an identity.
        for (size_t i : site.idx) {
            std::string sel = "pc_sel" + std::to_string(baseSel + i);
            bool used = false;
            for (size_t pos = 0; (pos = all.find(sel, pos)) != std::string::npos; pos += sel.size()) {
                if (pos + sel.size() < all.size() && std::isdigit(static_cast<unsigned char>(all[pos + sel.size()])))
                    continue;
                used = true;
                break;
            }
            (used ? context.insertedSelects : context.identitySelects).push_back(baseSel + i);
        }
    }
}

void BitMuxer::muxDeclaration(const SyntaxNode& node,
                              const SeparatedSyntaxList<DeclaratorSyntax>& declarators,
                              const DeclShape& shape) {
    std::string trivia;
    for (const auto& t : node.getFirstToken().trivia())
        trivia += t.getRawText();

    for (const auto* d : declarators) {
        auto it = targetsByDecl.find(d);
        if (it == targetsByDecl.end())
            continue;

        // One select per target, numbered by the target's position in the cut order.
        std::vector<BitShrinkTarget> targets;
        std::vector<std::string> selects;
        for (size_t idx : it->second) {
            targets.push_back(shrinkNodes[idx]);
            selects.push_back("pc_sel" + std::to_string(baseSel + idx));
        }

        auto wire = buildIntermediateWire(trivia, shape, std::string(d->name.valueText()), targets,
                                          selects);
        if (!wire)
            continue;
        insertAfter(node, parse(wire->decl));
        insertAfter(node, parse(wire->assign));
        for (size_t idx : it->second)
            context.insertedSelects.push_back(baseSel + idx);
    }
}

void BitMuxer::handle(const DataDeclarationSyntax& node) {
    if (auto shape = shapeOf(node))
        muxDeclaration(node, node.declarators, *shape);
    this->visitDefault(node);
}

void BitMuxer::handle(const NetDeclarationSyntax& node) {
    if (auto shape = shapeOf(node))
        muxDeclaration(node, node.declarators, *shape);
    this->visitDefault(node);
}

void BitMuxer::handle(const IdentifierNameSyntax& node) {
    if (auto it = readSiteRewrites.find(&node); it != readSiteRewrites.end()) {
        replace(node, parse(it->second));
        return;
    }
    // The companion carries the READ value; the original signal keeps its driver.
    // Every assignment operator counts, `<=` included: redirecting a procedural
    // write leaves the original undriven and gives the companion a second driver,
    // so the muxed design stops matching the original with all selects off.
    if (isAssignmentWriteTarget(node, ports)) {
        return;
    }

    std::string nodeName{node.identifier.valueText()};
    if (muxedNames.contains(nodeName)) {
        replaceToken(node, 0, makeId(persistString(alloc, nodeName + "_papercuts")), true);
    }
}

void BitMuxer::handle(const IdentifierSelectNameSyntax& node) {
    if (auto it = readSiteRewrites.find(&node); it != readSiteRewrites.end()) {
        replace(node, parse(it->second));
        return;
    }
    if (isAssignmentWriteTarget(node, ports)) {
        visitDefault(node);  // the target is written, but its selectors are read
        return;              // see handle(IdentifierNameSyntax)
    }

    std::string oldName{node.identifier.valueText()};
    if (muxedNames.contains(oldName)) {
        replaceToken(node, 0, makeId(persistString(alloc, oldName + "_papercuts")), true);
    }
    // Reads inside the selectors (`busreq[j - 1]`) are reads of their own signals.
    // Not descending left them on the original (ahb_arbiter's `j`).
    visitDefault(node);
}

void BitMuxer::handle(const SyntaxNode& node) {
    // Check to see if this is the left side of a declaration
    if (node.parent && node.parent->kind == SyntaxKind::AssignmentExpression &&
        &node == node.parent->as<BinaryExpressionSyntax>().left) {
        return; // If it is, we don't want to replace it
    }
    visitDefault(node);
}

// MARK: BitShrinker
BitShrinker::BitShrinker(const std::shared_ptr<SyntaxTree> tree) : tree(tree) {
    // Initialize the widthMap with the widths of all the nodes we want to shrink bits in
    BitShrinkCollector collector;
    this->shrinkNodes = collector.getFoundNodes(tree);
    this->cutCount = shrinkNodes.size();
}

std::vector<std::shared_ptr<SyntaxTree>> BitShrinker::shrinkAllBits() {
    std::vector<std::shared_ptr<SyntaxTree>> newTrees;
    nodesToShrink.clear();
    runMap.clear();

    for (const auto& t : shrinkNodes) {
        nodesToShrink.clear();
        runMap.clear();
        nodesToShrink.emplace(t.decl->name.valueText());
        runMap.emplace(t.decl, t.width);
        auto newTree = transform(tree);
        newTrees.emplace_back(newTree);
    }

    return newTrees;
}

std::shared_ptr<SyntaxTree> BitShrinker::shrinkBitsIndex(const std::vector<size_t>& indicesToShrink) {
    nodesToShrink.clear();
    runMap.clear();

    for (size_t i : indicesToShrink) {
        if (i >= cutCount) {
            throw std::out_of_range("Index out of range for shrinkBitsIndex");
        }
        nodesToShrink.emplace(shrinkNodes[i].decl->name.valueText());
        runMap.emplace(shrinkNodes[i].decl, shrinkNodes[i].width);
    }

    return transform(tree);
}

void BitShrinker::handle(const DeclaratorSyntax& node) {
    if (runMap.contains(&node)) {
        auto newName = std::string(node.name.valueText()) + "_papercuts";
        int newWidth = runMap[&node] - 1; // Get the width of the node and calculate the new width after shrinking
        auto& parentDecl = node.parent->as<DataDeclarationSyntax>();
        auto& type = parentDecl.type;

        auto& newDecl = factory.declarator(makeId(persistString(alloc, newName), SingleSpace),
                                           SyntaxList<VariableDimensionSyntax>{}, nullptr);

        auto declElem = std::span(alloc.emplace<TokenOrSyntax>(&newDecl), size_t{1});
        SeparatedSyntaxList<DeclaratorSyntax> declList(alloc, declElem);

        auto& newDataDecl = factory.dataDeclaration(SyntaxList<AttributeInstanceSyntax>{},
                                                    *deepClone(parentDecl.modifiers, alloc), *deepClone(*type, alloc),
                                                    declList, makeSemicolon());
        insertAfter(parentDecl, newDataDecl);

        std::string oldTriviaText;
        for (const auto& t : parentDecl.getFirstToken().trivia())
            oldTriviaText += t.getRawText();

        std::string assignText = oldTriviaText + "assign " + newName + " = {1'b0, " +
                                 std::string(node.name.valueText()) + "[" + std::to_string(newWidth - 1) + ":0]};";
        auto& newAssign = parse(assignText);

        insertAfter(parentDecl, newAssign);
    }
}

void BitShrinker::handle(const IdentifierNameSyntax& node) {
    // Check to see if this is the left side of a declaration
    if (node.parent && node.parent->kind == SyntaxKind::AssignmentExpression &&
        &node == node.parent->as<BinaryExpressionSyntax>().left) {
        return; // If it is, we don't want to replace it
    }

    if (nodesToShrink.contains(std::string(node.identifier.valueText()))) {
        replaceToken(node, 0, makeId(persistString(alloc, std::string(node.identifier.valueText()) + "_papercuts")),
                     true);
    }
}

void BitShrinker::handle(const IdentifierSelectNameSyntax& node) {
    // Check to see if this is the left side of a declaration
    if (node.parent && node.parent->kind == SyntaxKind::AssignmentExpression &&
        &node == node.parent->as<BinaryExpressionSyntax>().left) {
        return; // If it is, we don't want to replace it
    }

    if (nodesToShrink.contains(std::string(node.identifier.valueText()))) {
        replaceToken(node, 0, makeId(persistString(alloc, std::string(node.identifier.valueText()) + "_papercuts")),
                     true);
    }
}

void BitShrinker::handle(const SyntaxNode& node) {
    // Check to see if this is the left side of a declaration
    if (node.parent && node.parent->kind == SyntaxKind::AssignmentExpression &&
        &node == node.parent->as<BinaryExpressionSyntax>().left) {
        return; // If it is, we don't want to replace it
    }
    visitDefault(node);
}

void BitShrinkCollector::handle(const ModuleDeclarationSyntax& node) {
    // Scope the non-ANSI port names to this module (nested modules get their own).
    auto saved = std::move(nonAnsiPorts);
    auto savedLoops = std::move(loopVars);
    nonAnsiPorts.clear();
    loopVars.clear();
    for (const auto* member : node.members) {
        if (auto* port = member->as_if<PortDeclarationSyntax>()) {
            for (const auto* d : port->declarators)
                nonAnsiPorts.emplace(d->name.valueText());
        }
    }
    walkSyntax(node, [&](const SyntaxNode& n) {
        if (n.kind == SyntaxKind::IdentifierName && inLoopControl(n))
            loopVars.emplace(n.as<IdentifierNameSyntax>().identifier.valueText());
        else if (n.kind == SyntaxKind::IdentifierSelectName && inLoopControl(n))
            loopVars.emplace(n.as<IdentifierSelectNameSyntax>().identifier.valueText());
    });
    visitDefault(node);
    nonAnsiPorts = std::move(saved);
    loopVars = std::move(savedLoops);
}

void BitShrinkCollector::handle(const DeclaratorSyntax& node) {
    if (constants && constants->contains(node))
        return; // a constant function's local
    // The data/net redeclaration of a non-ANSI port; see nonAnsiPorts.
    if (nonAnsiPorts.contains(std::string(node.name.valueText())))
        return;
    // A loop variable; see loopVars.
    if (loopVars.contains(std::string(node.name.valueText())))
        return;
    // Pull the shared type off the declarator's parent. logic/reg/bit live in a
    // DataDeclarationSyntax; wire/tri/... live in a NetDeclarationSyntax.
    const DataTypeSyntax* type = nullptr;
    if (auto* dataDecl = node.parent->as_if<DataDeclarationSyntax>()) {
        auto kind = dataDecl->type->kind;
        if (kind != SyntaxKind::LogicType && kind != SyntaxKind::RegType && kind != SyntaxKind::BitType) {
            return; // Only the integer vector types carry a shrinkable packed range
        }
        type = dataDecl->type;
    } else if (auto* netDecl = node.parent->as_if<NetDeclarationSyntax>()) {
        if (netDecl->strength || netDecl->delay) {
            // Strength/delay can't be faithfully reproduced when we split and narrow, so skip.
            std::cout << "Skipping net with strength/delay: " << node.name.valueText() << std::endl;
            return;
        }
        type = netDecl->type;
    } else {
        return;
    }

    // logic/reg/bit (and `wire logic`) are IntegerTypeSyntax; a bare `wire [7:0]` is
    // ImplicitTypeSyntax. Both expose signing and the packed dimensions.
    Token signing;
    const SyntaxList<VariableDimensionSyntax>* dims = nullptr;
    if (auto* intType = type->as_if<IntegerTypeSyntax>()) {
        signing = intType->signing;
        dims = &intType->dimensions;
    } else if (auto* impType = type->as_if<ImplicitTypeSyntax>()) {
        signing = impType->signing;
        dims = &impType->dimensions;
    } else {
        return; // e.g. a named/struct net type we don't shrink
    }

    if (dims->size() == 0) {
        return;
    }
    // Emit one shrink target per packed dimension. Narrow mode shrinks each
    // dimension independently ([3:0][7:0] -> a cut for [3:0] and a cut for [7:0]);
    // single-dim mode only ever sees one dimension here.
    for (size_t di = 0; di < dims->size(); ++di) {
        // Non-range dimensions (wildcard/queue) are skipped per dimension rather
        // than throwing, so the other dimensions still yield cuts.
        auto* dimSpec = (*dims)[di]->specifier->as_if<RangeDimensionSpecifierSyntax>();
        if (!dimSpec)
            continue;
        auto* dimSelect = dimSpec->selector->as_if<RangeSelectSyntax>();
        if (!dimSelect)
            continue;

        // A literal range carries its own width; a parameterized one (`[WIDTH-1:0]`)
        // is only shrinkable when the caller supplied what it evaluates to.
        auto bounds = classifyRange(*dimSelect);
        int width = bounds.width;
        if (!bounds.literal) {
            // A parameterized bound is only shrinkable when the caller supplied the
            // range it evaluates to. symbolicRanges holds one (left, right) per
            // packed dimension, in declaration order (outermost first), so this
            // dimension's bounds are looked up by its index -- letting every
            // dimension of a multi-packed-dim vector be sized independently.
            if (!bounds.symbolic)
                continue;
            auto it = symbolicRanges.find(std::string(node.name.valueText()));
            if (it == symbolicRanges.end())
                continue;
            const auto& dimRanges = it->second;
            if (di >= dimRanges.size())
                continue; // no evaluated bounds supplied for this dimension
            auto [l, r] = dimRanges[di];
            // Enumerated: a symbolic left on a descending range (`[W-1:0]`, narrowed
            // to `[(W-1)-k:0]`) and a symbolic right on an ascending one (`[0:W-1]`,
            // narrowed at its literal left, `[k:W-1]`). Not a symbolic left that is
            // the LOW end, as in the `[-1:0]` a placeholder `parameter W = 0`
            // produces. Kept as it was when narrowing moved the numerically high end,
            // since widening the set would renumber every later cut.
            if ((bounds.symbolic == dimSelect->left) != (l > r))
                continue;
            width = std::abs(l - r) + 1;
        }

        if (width <= 1) {
            continue;
        }

        shrinkNodes.emplace_back(BitShrinkTarget{&node, width, static_cast<int>(di)});
    }
}

std::vector<BitShrinkTarget> BitShrinkCollector::getFoundNodes(
    const std::shared_ptr<SyntaxTree> tree) {
    ConstantContexts cc(tree->root());
    constants = &cc;
    tree->root().visit(*this);
    constants = nullptr;

    return this->shrinkNodes;
}

// MARK: ConstantContexts
namespace {
struct FunctionsAndCalls : public SyntaxVisitor<FunctionsAndCalls> {
    std::unordered_map<std::string, std::vector<const SyntaxNode*>> functions;
    std::vector<std::pair<const SyntaxNode*, std::string>> calls;
    void handle(const FunctionDeclarationSyntax& node) {
        if (auto* id = node.prototype->name->as_if<IdentifierNameSyntax>())
            functions[std::string(id->identifier.valueText())].push_back(&node);
        visitDefault(node);
    }
    void handle(const InvocationExpressionSyntax& node) {
        if (auto* id = node.left->as_if<IdentifierNameSyntax>())
            calls.emplace_back(&node, std::string(id->identifier.valueText()));
        visitDefault(node);
    }
};
} // namespace

ConstantContexts::ConstantContexts(const SyntaxNode& root) {
    FunctionsAndCalls fc;
    root.visit(fc);
    // A function called from a constant context is a constant function; calls in its
    // body are then in one too. To a fixed point.
    for (bool changed = true; changed;) {
        changed = false;
        for (const auto& [call, name] : fc.calls) {
            auto f = fc.functions.find(name);
            if (f == fc.functions.end() || !contains(*call))
                continue;
            for (const auto* decl : f->second)
                changed |= constFunctions.insert(decl).second;
        }
    }
}

bool ConstantContexts::contains(const SyntaxNode& node) const {
    for (const SyntaxNode* cur = &node; cur; cur = cur->parent) {
        switch (cur->kind) {
        case SyntaxKind::ParameterDeclaration:
        case SyntaxKind::TypeParameterDeclaration:
        case SyntaxKind::ParameterValueAssignment:
        case SyntaxKind::DefParam:
        case SyntaxKind::VariableDimension:
        case SyntaxKind::EnumType:
            return true;
        case SyntaxKind::FunctionDeclaration:
            if (constFunctions.contains(cur))
                return true;
            break;
        default:
            break;
        }
        const SyntaxNode* p = cur->parent;
        if (!p)
            break;
        switch (p->kind) {
        case SyntaxKind::IfGenerate:
            if (p->as<IfGenerateSyntax>().condition.get() == cur)
                return true;
            break;
        case SyntaxKind::CaseGenerate:
            if (p->as<CaseGenerateSyntax>().condition.get() == cur)
                return true;
            break;
        case SyntaxKind::StandardCaseItem:
            if (p->parent && p->parent->kind == SyntaxKind::CaseGenerate &&
                p->as<StandardCaseItemSyntax>().clause.get() != cur)
                return true;
            break;
        case SyntaxKind::LoopGenerate: {
            const auto& lg = p->as<LoopGenerateSyntax>();
            if (lg.initialExpr.get() == cur || lg.stopExpr.get() == cur || lg.iterationExpr.get() == cur)
                return true;
            break;
        }
        case SyntaxKind::MultipleConcatenationExpression:
            if (p->as<MultipleConcatenationExpressionSyntax>().expression.get() == cur)
                return true;
            break;
        case SyntaxKind::CastExpression:
            if (p->as<CastExpressionSyntax>().left.get() == cur)
                return true;
            break;
        case SyntaxKind::AscendingRangeSelect:
        case SyntaxKind::DescendingRangeSelect:
            if (p->as<RangeSelectSyntax>().right.get() == cur)
                return true;
            break;
        default:
            break;
        }
    }
    return false;
}

// MARK: ConstForceCollector
// Collect 1-bit scalar declarators (the complement of what BitShrinkCollector
// keeps: it bails on 0 dims / width<=1). Same type gate as bit-shrink; signing
// is irrelevant when substituting a constant.
// MARK: ConstForceMuxer
std::shared_ptr<SyntaxTree> ConstForceMuxer::insertConstForceMuxes(const std::shared_ptr<SyntaxTree> tree) {
    if (!initialized) {
        throw std::logic_error("ConstForceMuxer must be initialized before insertConstForceMuxes");
    }
    initialized = false;
    return transform(tree);
}

std::vector<ConstForceMuxer::Form> ConstForceMuxer::classify(const std::shared_ptr<SyntaxTree>& tree,
                                                             const PortDirections* ports) {
    // One form per const-force target, in cut order. A companion needs a continuous
    // assign at module scope, which a blocking-written signal (a later read in the
    // block sees the new value; the companion would not) or a block/function-local
    // one cannot have: those are muxed at each read instead, which is exactly the
    // cut -- the cutter substitutes the literal at every read of the name. Inert: a
    // name declared twice (the cutter keys forcing by name). A signal with no read is
    // not collected at all (ConstForceCollector::getFoundNodes). LoopControl: a read
    // in a loop's header or condition, where a
    // mux in either form would make the iteration count depend on a select (Jasper
    // cannot unroll it); choosing such a cut is an error (checkChosen).
    auto found = ConstForceCollector().getFoundNodes(tree, ports);
    auto blocking = blockingProceduralTargets(tree);  // see BlockingWriteCollector
    std::unordered_map<std::string, size_t> declared, reads;
    std::unordered_set<std::string> loopRead;
    for (const auto* d : found)
        ++declared[std::string(d->name.valueText())];
    walkSyntax(tree->root(), [&](const SyntaxNode& n) {
        if (n.kind != SyntaxKind::IdentifierName)
            return;
        std::string name{n.as<IdentifierNameSyntax>().identifier.valueText()};
        if (!declared.contains(name) || isAssignmentWriteTarget(n, ports))
            return;
        ++reads[name];
        if (inLoopControl(n))
            loopRead.insert(name);
    });
    std::vector<Form> out;
    for (const auto* d : found) {
        std::string name{d->name.valueText()};
        if (loopRead.contains(name))
            out.push_back(Form::LoopControl);
        else if (declared[name] > 1)
            out.push_back(Form::Inert);
        else if (blocking.contains(name) || !atModuleScope(*d))
            out.push_back(reads[name] ? Form::ReadSite : Form::Inert);
        else
            out.push_back(Form::Companion);
    }
    return out;
}

// A chosen const-force cut on a signal read in loop control cannot be muxed: an
// error, not an inert select, so the cut set is never silently narrowed.
static void checkChosen(ConstForceMuxer::Form form, const DeclaratorSyntax& decl, size_t sel0,
                        const MuxContext& context) {
    if (form == ConstForceMuxer::Form::LoopControl && (context.allowed(sel0) || context.allowed(sel0 + 1)))
        throw std::invalid_argument("insertMuxes: force-const cut " + std::to_string(sel0) + "/" +
                                    std::to_string(sel0 + 1) + " on `" + std::string(decl.name.valueText()) +
                                    "`, which a loop header or condition reads: its mux would make the "
                                    "iteration count depend on a select");
}

void ConstForceMuxer::initialize(const std::shared_ptr<SyntaxTree> tree, size_t baseSel,
                                 const PortDirections* ports) {
    this->ports = ports;
    this->baseSel = baseSel;
    selsByDecl.clear();
    muxedNames.clear();
    readSiteSels.clear();

    auto found = ConstForceCollector().getFoundNodes(tree, ports);
    declCount = found.size();
    auto forms = classify(tree, ports);
    for (size_t i = 0; i < found.size(); ++i) {
        checkChosen(forms[i], *found[i], baseSel + 2 * i, context);
        if (forms[i] == Form::Inert)
            continue;  // reserved, inert
        std::optional<size_t> s0 = baseSel + 2 * i, s1 = baseSel + 2 * i + 1;
        if (!context.allowed(*s0))
            s0.reset();
        if (!context.allowed(*s1))
            s1.reset();
        if (!s0 && !s1)
            continue;  // neither polarity chosen: no mux, reads stay on the signal
        std::string name(found[i]->name.valueText());
        if (forms[i] == Form::ReadSite) {
            readSiteSels[name] = {s0, s1};
            for (auto s : {s0, s1})
                if (s)
                    context.insertedSelects.push_back(*s);
            continue;
        }
        selsByDecl[found[i]] = {s0, s1};
        muxedNames.insert(name);
    }

    initialized = true;
}

std::unordered_map<std::string, std::vector<size_t>> ConstForceMuxer::plannedSelects(
    const std::shared_ptr<SyntaxTree>& tree, size_t baseSel, const MuxContext& context,
    const PortDirections* ports) {
    // The same choice initialize() makes, keyed by name (what the cutter's
    // readsForcedSignal matches on).
    std::unordered_map<std::string, std::vector<size_t>> out;
    auto found = ConstForceCollector().getFoundNodes(tree, ports);
    auto forms = classify(tree, ports);
    for (size_t i = 0; i < found.size(); ++i) {
        checkChosen(forms[i], *found[i], baseSel + 2 * i, context);
        if (forms[i] == Form::Inert)
            continue;
        for (size_t s : {baseSel + 2 * i, baseSel + 2 * i + 1})
            if (context.allowed(s))
                out[std::string(found[i]->name.valueText())].push_back(s);
    }
    return out;
}

void ConstForceMuxer::muxDeclaration(const SyntaxNode& node,
                                     const SeparatedSyntaxList<DeclaratorSyntax>& declarators,
                                     const DeclShape& shape) {
    std::string trivia;
    for (const auto& t : node.getFirstToken().trivia())
        trivia += t.getRawText();

    for (const auto* d : declarators) {
        auto it = selsByDecl.find(d);
        if (it == selsByDecl.end())
            continue;

        std::string name(d->name.valueText());
        std::string newName = name + "_papercuts";
        auto [s0, s1] = it->second;
        // Force-1 is checked first so the two selects can never disagree; with both
        // low the signal passes through untouched. A select not chosen is left out.
        std::string value = name;
        if (s0) {
            value = "pc_sel" + std::to_string(*s0) + " ? 1'b0 : " + value;
            context.insertedSelects.push_back(*s0);
        }
        if (s1) {
            value = "pc_sel" + std::to_string(*s1) + " ? 1'b1 : " + (s0 ? "(" + value + ")" : value);
            context.insertedSelects.push_back(*s1);
        }

        insertAfter(node, parse(trivia + shape.typeHead + " " +
                                buildPackedRanges(*shape.dims, {}) + " " + newName + ";"));
        insertAfter(node, parse(trivia + "assign " + newName + " = " + value + ";"));
    }
}

void ConstForceMuxer::handle(const DataDeclarationSyntax& node) {
    if (auto shape = shapeOf(node))
        muxDeclaration(node, node.declarators, *shape);
    this->visitDefault(node);
}

void ConstForceMuxer::handle(const NetDeclarationSyntax& node) {
    if (auto shape = shapeOf(node))
        muxDeclaration(node, node.declarators, *shape);
    this->visitDefault(node);
}

void ConstForceMuxer::handle(const IdentifierNameSyntax& node) {
    // The cut substitutes a literal at read sites only, so the companion signal is
    // redirected the same way -- writes keep driving the original.
    if (isAssignmentWriteTarget(node, ports))
        return;

    std::string name{node.identifier.valueText()};
    if (muxedNames.contains(name)) {
        replaceToken(node, 0, makeId(persistString(alloc, name + "_papercuts")), true);
        return;
    }
    // Read-site form: the read becomes `(s1 ? 1'b1 : (s0 ? 1'b0 : x))`, the cutter's
    // literal behind its select (force-1 wins, as in the cutter and the companion).
    auto it = readSiteSels.find(name);
    if (it == readSiteSels.end())
        return;
    auto [s0, s1] = it->second;
    // spelled as the companion's assign is: `(s1 ? 1'b1 : (s0 ? 1'b0 : x))`, with the
    // read's own leading trivia on the outer parenthesis
    ExpressionSyntax* inner = &makeIdentExpr(name, true);
    if (s0) {
        auto& t = makeTernary(makeIdentExpr("pc_sel" + std::to_string(*s0)), makeIntLiteral("1'b0", spaced()),
                              *inner);
        inner = s1 ? &makeParen(t, true) : &t;
    }
    ExpressionSyntax* top = inner;
    if (s1)
        top = &makeTernary(makeIdentExpr("pc_sel" + std::to_string(*s1)), makeIntLiteral("1'b1", spaced()), *inner);
    this->replace(node, factory.parenthesizedExpression(
                            makeToken(TokenKind::OpenParenthesis, "(", node.identifier.trivia()), *top,
                            makeToken(TokenKind::CloseParenthesis, ")")));
}

void ConstForceCollector::handle(const DeclaratorSyntax& node) {
    if (constants && constants->contains(node))
        return; // a constant function's local
    // An unpacked array (`wire logic w[8:0]`) is not one bit whatever its packed
    // type: forcing it is no cut (a literal in place of an array read does not
    // compile, nor does the muxed companion `w_papercuts = sel ? 1'b1 : w`;
    // opencores pid_controller). The cutter and the muxer share this collector,
    // so cut indices stay aligned.
    if (!node.dimensions.empty())
        return;
    const DataTypeSyntax* type = nullptr;
    if (auto* dataDecl = node.parent->as_if<DataDeclarationSyntax>()) {
        auto kind = dataDecl->type->kind;
        if (kind != SyntaxKind::LogicType && kind != SyntaxKind::RegType && kind != SyntaxKind::BitType)
            return;
        type = dataDecl->type;
    } else if (auto* netDecl = node.parent->as_if<NetDeclarationSyntax>()) {
        if (netDecl->strength || netDecl->delay)
            return;
        type = netDecl->type;
    } else {
        return;
    }

    const SyntaxList<VariableDimensionSyntax>* dims = nullptr;
    if (auto* intType = type->as_if<IntegerTypeSyntax>())
        dims = &intType->dimensions;
    else if (auto* impType = type->as_if<ImplicitTypeSyntax>())
        dims = &impType->dimensions;
    else
        return;

    if (dims->size() == 0) {
        foundNodes.push_back(&node); // bare scalar (`logic x;`) is 1 bit
        return;
    }
    if (dims->size() != 1)
        return;
    auto* dimSpec = (*dims)[0]->specifier->as_if<RangeDimensionSpecifierSyntax>();
    if (!dimSpec)
        return;
    auto* dimSelect = dimSpec->selector->as_if<RangeSelectSyntax>();
    if (!dimSelect)
        return;
    auto bounds = classifyRange(*dimSelect);
    if (bounds.literal && bounds.width == 1)
        foundNodes.push_back(&node); // `logic [0:0] x;`
}

std::vector<const DeclaratorSyntax*> ConstForceCollector::getFoundNodes(
    const std::shared_ptr<SyntaxTree> tree, const PortDirections* ports) {
    ConstantContexts cc(tree->root());
    constants = &cc;
    tree->root().visit(*this);
    constants = nullptr;
    // A signal no identifier reads is no cut: the cutter substitutes the literal at
    // reads only (Papercutter::handle(IdentifierNameSyntax), the same test as here),
    // so forcing it leaves the text as it was: FV counted it as a no-op (never checked),
    // while -m gave it a select left inert or wired to a companion nothing reads. In the
    // freeze designs: 77 signals elaborated (wires only driven by a child's output,
    // `reg [0:0] x` read only as `x[0:0]`, which the cutter does not substitute) and
    // 1,351 in situ (also non-ANSI `output x; reg x;` and never-read registers).
    std::unordered_set<std::string> read;
    walkSyntax(tree->root(), [&](const SyntaxNode& n) {
        if (n.kind == SyntaxKind::IdentifierName && !isAssignmentWriteTarget(n, ports))
            read.insert(std::string(n.as<IdentifierNameSyntax>().identifier.valueText()));
    });
    std::erase_if(foundNodes, [&](const DeclaratorSyntax* d) { return !read.contains(std::string(d->name.valueText())); });
    return this->foundNodes;
}

// MARK: ExprMuxer
std::shared_ptr<SyntaxTree> ExprMuxer::insertExprMuxes(const std::shared_ptr<SyntaxTree> tree) {
    if (!initialized)
        throw std::logic_error("ExprMuxer must be initialized before insertExprMuxes");
    initialized = false;
    return transform(tree);
}

// See ExprMuxer::initialize: at most this many binop targets inside a muxed binop.
static constexpr size_t kBinopNestLimit = 10;

void ExprMuxer::initialize(const std::shared_ptr<SyntaxTree> tree, bool ternaryMux,
                           size_t baseTernary, bool ifMux, size_t baseIf, bool binopMux,
                           size_t baseBinop, bool binopsInConditionsOnly, bool caseMux,
                           size_t baseCase, const MuxContext& context,
                           std::unordered_map<std::string, std::vector<size_t>> forceSels,
                           const PortDirections* ports) {
    this->forceSels = std::move(forceSels);
    this->ports = ports;
    // A select that is not allowed is absent; a target with none left gets no mux.
    auto pick = [&](size_t sel) { return context.allowed(sel) ? std::optional<size_t>(sel) : std::nullopt; };
    ternarySel.clear();
    ifSel.clear();
    binopSel.clear();
    binopTooDeep.clear();
    caseSel.clear();

    if (ternaryMux) {
        TernaryCollector TC;
        auto nodes = TC.getFoundNodes(tree);
        for (size_t i = 0; i < nodes.size(); ++i) {
            SelPair p{pick(baseTernary + 2 * i), pick(baseTernary + 2 * i + 1)};
            if (p.first || p.second)
                ternarySel[nodes[i]] = p;
        }
    }
    if (ifMux) {
        IfCollector IC;
        auto nodes = IC.getFoundNodes(tree);
        for (size_t i = 0; i < nodes.size(); ++i) {
            SelPair p{pick(baseIf + 2 * i), pick(baseIf + 2 * i + 1)};
            if (p.first || p.second)
                ifSel[nodes[i]] = p;
        }
    }
    if (binopMux) {
        // The collector emits keep-left then, unless this is a shift, keep-right for
        // each node, so the two selects of a node are adjacent and keep-left is first.
        BinopCollector BC(binopsInConditionsOnly);
        auto found = BC.getFoundNodes(tree);
        for (size_t i = 0; i < found.size(); ++i) {
            const auto& [node, keepLeft] = found[i];
            if (keepLeft)
                binopSel[node] = {pick(baseBinop + i), std::nullopt};
            else
                binopSel[node].second = pick(baseBinop + i);
        }
        // Only muxed binops repeat their operands, so only they count toward the
        // nesting limit below.
        std::erase_if(binopSel, [](const auto& e) { return !e.second.first && !e.second.second; });
        // A binop mux repeats both operands (`sel ? L : (sel2 ? R : L op R)`), so
        // muxing every level of a nested chain doubles it per level: a 25-deep
        // `|` chain in an HLS if-condition grew past 300 GB (hls gemm, jacobi_1d;
        // opencores ae18). A target with more than kBinopNestLimit other targets
        // in its operands gets no mux; its selects stay reserved and inert
        // (invariant 8), the targets inside it keep theirs.
        std::unordered_map<const SyntaxNode*, size_t> below;
        std::function<size_t(const SyntaxNode&)> count = [&](const SyntaxNode& n) -> size_t {
            if (auto it = below.find(&n); it != below.end())
                return it->second;
            size_t c = 0;
            for (size_t i = 0; i < n.getChildCount(); ++i) {
                if (auto* ch = n.childNode(i)) {
                    c += count(*ch);
                    if (ch->kind != SyntaxKind::Unknown && BinaryExpressionSyntax::isKind(ch->kind) &&
                        binopSel.contains(&ch->as<BinaryExpressionSyntax>()))
                        c += 1;
                }
            }
            below[&n] = c;
            return c;
        };
        for (const auto& [node, _] : binopSel)
            if (count(*node) > kBinopNestLimit)
                binopTooDeep.insert(node);
    }
    if (caseMux) {
        CaseCollector CC;
        auto found = CC.getFoundNodes(tree);
        // A case with no allowed item is left a case: it is not rewritten to a chain.
        for (size_t i = 0; i < found.size(); ++i)
            if (auto sel = pick(baseCase + i))
                caseSel[found[i].first][found[i].second] = *sel;
    }

    initialized = true;
}

ExpressionSyntax& ExprMuxer::muxPredicate(const ConditionalPredicateSyntax& pred, const SelPair& sels) {
    // The original predicate expression is reused as a node, so a mux nested inside
    // it still resolves when the tree is cloned. Logical operators, not bitwise: a
    // condition is true when ANY bit is set, and `!sel0 & (cond)` with a multi-bit
    // cond kept only bit 0 (`if (tx_bits_remaining)` false at 4; opencores osdvu).
    // Keep-false outermost: with both selects on the false branch wins, which is
    // what the cutter writes (selectCuts emplaces the lower, keep-false index first).
    ExpressionSyntax* value = &makeParen(*pred.conditions[0]->expr, true);
    if (sels.second)
        value = &makeBinary(SyntaxKind::LogicalOrExpression, makeIdentExpr("pc_sel" + std::to_string(*sels.second)),
                            TokenKind::DoubleOr, "||", *value);
    if (sels.first)
        value = &makeBinary(SyntaxKind::LogicalAndExpression,
                            makeNot(makeIdentExpr("pc_sel" + std::to_string(*sels.first))),
                            TokenKind::DoubleAnd, "&&", sels.second ? makeParen(*value, true) : *value);
    return makeParen(*value);
}

std::vector<size_t> ExprMuxer::forcedReads(const SyntaxNode& node) const {
    // Papercutter::readsForcedSignal's walk: a bare identifier read (not a write
    // target) whose name is a forced signal.
    std::vector<size_t> out;
    if (forceSels.empty())
        return out;
    std::function<void(const SyntaxNode&)> walk = [&](const SyntaxNode& n) {
        if (n.kind == SyntaxKind::IdentifierName) {
            const auto& id = n.as<IdentifierNameSyntax>();
            auto it = forceSels.find(std::string(id.identifier.valueText()));
            if (it != forceSels.end() && !isAssignmentWriteTarget(id, ports))
                out.insert(out.end(), it->second.begin(), it->second.end());
        }
        for (size_t i = 0; i < n.getChildCount(); ++i)
            if (auto* ch = n.childNode(i))
                walk(*ch);
    };
    walk(node);
    std::sort(out.begin(), out.end());
    out.erase(std::unique(out.begin(), out.end()), out.end());
    return out;
}

ExpressionSyntax& ExprMuxer::gatedSelect(size_t sel, const std::vector<size_t>& gates) {
    ExpressionSyntax& s = makeIdentExpr("pc_sel" + std::to_string(sel));
    if (gates.empty())
        return s;
    ExpressionSyntax* any = nullptr;
    for (size_t g : gates) {
        auto& id = makeIdentExpr("pc_sel" + std::to_string(g), any != nullptr);
        any = any ? &makeBinary(SyntaxKind::LogicalOrExpression, *any, TokenKind::DoubleOr, "||", id) : &id;
    }
    return makeParen(makeBinary(SyntaxKind::LogicalAndExpression, s, TokenKind::DoubleAnd, "&&",
                                makeNot(makeParen(*any))));
}

void ExprMuxer::handle(const ConditionalExpressionSyntax& node) {
    if (auto it = ternarySel.find(&node); it != ternarySel.end()) {
        replace(*node.predicate, makeConditionalPredicate(muxPredicate(*node.predicate, it->second)));
        for (auto sel : {it->second.first, it->second.second})
            if (sel)
                insertedSelects.push_back(*sel);
    }
    visitDefault(node);
}

void ExprMuxer::handle(const ConditionalStatementSyntax& node) {
    if (auto it = ifSel.find(&node); it != ifSel.end()) {
        replace(*node.predicate, makeConditionalPredicate(muxPredicate(*node.predicate, it->second)));
        for (auto sel : {it->second.first, it->second.second})
            if (sel)
                insertedSelects.push_back(*sel);
    }
    visitDefault(node);
}

void ExprMuxer::handle(const CaseStatementSyntax& node) {
    auto found = caseSel.find(&node);
    if (found == caseSel.end()) {
        visitDefault(node);
        return;
    }

    // A case cut removes an item, sending the selector to whatever matches NEXT --
    // not straight to the default. Only a priority chain reproduces that, so the
    // statement becomes an if/else-if chain over the same items in the same order,
    // each guarded by its select. The collector guarantees a default, which becomes
    // the final else, so the chain always terminates. casez/casex are rejected
    // before we get here: `==?` cannot reproduce their wildcard matching.
    const auto& selForItem = found->second;
    // Const priority drops every cut of a case whose selector reads a forced signal.
    auto caseGates = forcedReads(*node.expr);

    SyntaxNode* tail = nullptr;
    for (auto* item : node.items) {
        if (item->kind == SyntaxKind::DefaultCaseItem)
            tail = item->as<DefaultCaseItemSyntax>().clause;
    }

    size_t outermost = node.items.size();
    for (size_t i = 0; i < node.items.size(); ++i) {
        if (node.items[i]->kind != SyntaxKind::DefaultCaseItem) {
            outermost = i;
            break;
        }
    }

    // Built back to front, so each iteration's else clause is the chain so far.
    for (size_t r = node.items.size(); r-- > 0;) {
        // Lists now propagate const to their elements; the operands are reused
        // (never mutated) in the replacement, as they were under the old API.
        auto* item = const_cast<CaseItemSyntax*>(node.items[r]);
        if (item->kind != SyntaxKind::StandardCaseItem)
            continue;
        auto& std_item = item->as<StandardCaseItemSyntax>();

        // (expr === E0) || (expr === E1) || ... -- the selector node is reused once
        // per comparison, which composes fine (each occurrence resolves on its own).
        ExpressionSyntax* match = nullptr;
        for (auto* e : std_item.expressions) {
            auto& cmp = makeParen(makeBinary(SyntaxKind::CaseEqualityExpression, *node.expr,
                                             TokenKind::TripleEquals, "===", *e));
            match = match ? &makeBinary(SyntaxKind::LogicalOrExpression, *match, TokenKind::DoubleOr,
                                        "||", cmp)
                          : &cmp;
        }
        if (!match)
            continue;

        ExpressionSyntax* guard = match;
        if (auto sel = selForItem.find(r); sel != selForItem.end()) {
            guard = &makeBinary(SyntaxKind::LogicalAndExpression,
                                makeNot(gatedSelect(sel->second, caseGates)),
                                TokenKind::DoubleAnd, "&&", makeParen(*match, true));
            insertedSelects.push_back(sel->second);
        }

        // The default's statement is the original node, reused as is (copying it would lose
        // the muxes nested in it), with whatever leading trivia it had: none after
        // `default:text_o <= 0;`, and `else` would run into it (`elsetext_o`; in situ
        // only, the elaborator prints a space). Tokens carry only leading trivia, so the
        // separator goes in the token's own text. A keyword token prints from its kind,
        // not its text, so that one is a raw-text token: it is only printed (nothing
        // inspects an else clause's keyword), and the printed text parses as `else`.
        bool bare = tail && tail->getFirstToken().trivia().empty();
        ElseClauseSyntax* elseClause =
            tail ? &factory.elseClause(bare ? makeToken(TokenKind::Identifier, "else ", spaced())
                                            : makeToken(TokenKind::ElseKeyword, "else", spaced()),
                                       *tail)
                 : nullptr;

        // `unique`/`priority` qualifies the whole chain, so it belongs on the
        // outermost `if` only.
        tail = &factory.conditionalStatement(
            nullptr, SyntaxList<AttributeInstanceSyntax>{},
            r == outermost ? node.uniqueOrPriority : Token{},
            makeToken(TokenKind::IfKeyword, "if", spaced()),
            makeToken(TokenKind::OpenParenthesis, "(", spaced()), makeConditionalPredicate(*guard),
            makeToken(TokenKind::CloseParenthesis, ")"), std_item.clause->as<StatementSyntax>(),
            elseClause);
    }

    if (tail)
        replace(node, *tail);
    // Descend so cuts nested in the item statements and in the selector still apply.
    visitDefault(node);
}

void ExprMuxer::handle(const BinaryExpressionSyntax& node) {
    if (auto it = binopSel.find(&node); it != binopSel.end() && !binopTooDeep.contains(&node)) {
        auto [selL, selR] = it->second;

        // The operator is rebuilt rather than reused: splicing `node` itself back in
        // as an operand of its own replacement would make resolveReplacement chase
        // the replacement in a cycle. Its operands, though, are reused as nodes, so
        // a binop nested in either side keeps its own selects -- and keep-left then
        // yields the cut form of the left operand, which is what composing the two
        // cuts means.
        auto& original = makeParen(makeBinary(node.kind, *node.left, node.operatorToken, *node.right));

        // Innermost first: keep-right when its select is set, else the original;
        // then keep-left outermost. A select that is not allowed is left out. Under
        // const priority each is gated off while a force select is on for a signal
        // its DROPPED operand reads (keep-right drops the left one). The cutter
        // resolves the pair first (keep-left wins) and applies priority after, so a
        // keep-left dropped by priority leaves the binop uncut rather than falling
        // back to keep-right: keep-right is then gated by keep-left's select too.
        auto gatesL = selL ? forcedReads(*node.right) : std::vector<size_t>{};
        auto gatesR = selR ? forcedReads(*node.left) : std::vector<size_t>{};
        if (selL && !gatesL.empty())
            gatesR.push_back(*selL);
        ExpressionSyntax* value = &original;
        if (selR) {
            value = &makeParen(makeTernary(gatedSelect(*selR, gatesR),
                                           makeParen(*node.right, true), original));
            insertedSelects.push_back(*selR);
        }
        if (selL) {
            value = &makeParen(makeTernary(gatedSelect(*selL, gatesL),
                                           makeParen(*node.left, true), *value));
            insertedSelects.push_back(*selL);
        }
        replace(node, *value);
    }
    // Descend regardless: nested replacements are registered here and resolved into
    // the reused operands when the tree is cloned.
    visitDefault(node);
}

// MARK: TernaryRemover

TernaryRemover::TernaryRemover(const ::std::shared_ptr<SyntaxTree> tree) : tree(tree) {
    TernaryCollector collector;
    ternaryNodes = collector.getFoundNodes(tree);
    cutCount = ternaryNodes.size() * 2;
}

void TernaryRemover::handle(const ConditionalExpressionSyntax& node) {
    if (nodesToChange.contains(&node)) {
        auto replacement = nodesToChange[&node] ? node.left : node.right;
        this->replace(node, *replacement);
    }
    visitDefault(node);
}

std::shared_ptr<SyntaxTree> TernaryRemover::removeTernaryIndex(const std::vector<size_t>& indicesToRemove) {
    nodesToChange.clear();

    for (size_t i : indicesToRemove) {
        if (i >= cutCount) {
            throw std::out_of_range("Index out of range for removeTernaryIndex");
        }
        size_t nodeIndex = i / 2;
        bool removeLeft = (i % 2 != 0);
        nodesToChange.emplace(ternaryNodes[nodeIndex], removeLeft);
    }

    return transform(tree);
}

std::vector<std::shared_ptr<SyntaxTree>> TernaryRemover::removeAllTernaries() {
    std::vector<std::shared_ptr<SyntaxTree>> newTrees;

    nodesToChange.clear();

    for (const auto& node : ternaryNodes) {
        nodesToChange.clear();
        this->nodesToChange.emplace(node, false);
        auto newTree = transform(tree);
        newTrees.emplace_back(newTree);
        nodesToChange.clear();
        this->nodesToChange.emplace(node, true);
        newTree = transform(tree);
        newTrees.emplace_back(newTree);
    }

    return newTrees;
}

void TernaryCollector::handle(const ConditionalExpressionSyntax& node) {
    if (constants && constants->contains(node))
        return; // and everything under it
    this->foundNodes.emplace_back(&node);
    this->visitDefault(node);
}

std::vector<const ConditionalExpressionSyntax*> TernaryCollector::getFoundNodes(
    const std::shared_ptr<SyntaxTree> tree) {
    ConstantContexts cc(tree->root());
    constants = &cc;
    tree->root().visit(*this);
    constants = nullptr;

    return this->foundNodes;
}

// MARK: IfRemover
IfRemover::IfRemover(const ::std::shared_ptr<SyntaxTree> tree) : tree(tree) {
    IfCollector collector;
    ifNodes = collector.getFoundNodes(tree);
    cutCount = ifNodes.size() * 2;
}

void IfRemover::handle(const ConditionalStatementSyntax& node) {
    if (nodesToChange.contains(&node)) {
        if (nodesToChange[&node]) { // If true, replace with the true branch of the if statement
            if (node.elseClause == nullptr) {
                this->remove(node);
            }
            else {
                auto replacement = node.elseClause->clause;
                this->replace(node, *replacement);
            }
        }
        else {
            auto replacement = node.statement;
            this->replace(node, *replacement);
        }
    }
}

std::shared_ptr<SyntaxTree> IfRemover::removeIfIndex(const std::vector<size_t>& indicesToRemove) {
    nodesToChange.clear();

    for (size_t i : indicesToRemove) {
        if (i >= cutCount) {
            throw std::out_of_range("Index out of range for removeIfIndex");
        }
        size_t nodeIndex = i / 2;
        bool keepTrueBranch = (i % 2 != 0);
        nodesToChange.emplace(ifNodes[nodeIndex], keepTrueBranch);
    }

    return transform(tree);
}

std::vector<std::shared_ptr<SyntaxTree>> IfRemover::removeAllIfs() {
    std::vector<std::shared_ptr<SyntaxTree>> newTrees;

    this->nodesToChange.clear();

    for (const auto& node : ifNodes) {
        nodesToChange.clear();
        nodesToChange.emplace(node, false);
        auto newTree = transform(tree);
        newTrees.emplace_back(newTree);
        nodesToChange.clear();
        nodesToChange.emplace(node, true);
        newTree = transform(tree);
        newTrees.emplace_back(newTree);
    }

    return newTrees;
}

namespace {
// Every identifier referenced under a node.
class IdentifierNameCollector : public SyntaxVisitor<IdentifierNameCollector> {
public:
    std::unordered_set<std::string> names;
    void handle(const IdentifierNameSyntax& node) {
        names.insert(std::string(node.identifier.valueText()));
        visitDefault(node);
    }
    void handle(const IdentifierSelectNameSyntax& node) {
        names.insert(std::string(node.identifier.valueText()));
        visitDefault(node);
    }
};

// Signals qualified by an edge in an event list, one entry per edge event.
class EdgeSignalCollector : public SyntaxVisitor<EdgeSignalCollector> {
public:
    std::vector<std::string> names;
    void handle(const SignalEventExpressionSyntax& node) {
        if (node.edge) {
            IdentifierNameCollector inc;
            node.expr->visit(inc);
            for (const auto& n : inc.names)
                names.push_back(n);
        }
        visitDefault(node);
    }
};
} // namespace

void IfCollector::handle(const ProceduralBlockSyntax& node) {
    // Only this block's own event list decides; its body is visited with whatever
    // that list says, and restored afterwards so sibling blocks are unaffected.
    std::vector<std::string> edges;
    if (auto* timed = node.statement->as_if<TimingControlStatementSyntax>()) {
        EdgeSignalCollector esc;
        timed->timingControl->visit(esc);
        edges = std::move(esc.names);
    }

    auto saved = asyncEdgeSignals;
    asyncEdgeSignals.clear();
    if (edges.size() >= 2)  // one edge is an ordinary synchronous block
        asyncEdgeSignals.insert(edges.begin(), edges.end());
    this->visitDefault(node);
    asyncEdgeSignals = std::move(saved);
}

void IfCollector::handle(const ConditionalStatementSyntax& node) {
    if (constants && constants->contains(node))
        return;
    if (!asyncEdgeSignals.empty()) {
        IdentifierNameCollector inc;
        node.predicate->visit(inc);
        for (const auto& n : inc.names) {
            if (asyncEdgeSignals.contains(n)) {
                // The asynchronous reset test: not a cut site in any form. Keep
                // descending, though -- the ifs inside it are ordinary cuts.
                this->visitDefault(node);
                return;
            }
        }
    }
    this->foundNodes.emplace_back(&node);
    this->visitDefault(node);
}

std::vector<const ConditionalStatementSyntax*> IfCollector::getFoundNodes(const std::shared_ptr<SyntaxTree> tree) {
    ConstantContexts cc(tree->root());
    constants = &cc;
    tree->root().visit(*this);
    constants = nullptr;

    return this->foundNodes;
}

// MARK: CaseRemover
CaseRemover::CaseRemover(const ::std::shared_ptr<SyntaxTree> tree) : tree(tree) {
    CaseCollector collector;
    caseNodes = collector.getFoundNodes(tree);
    cutCount = caseNodes.size();
}

void CaseRemover::handle(const CaseStatementSyntax& node) {
    if (nodesToChange.contains(&node)) {
        for (size_t idx : nodesToChange[&node]) {
            this->remove(*node.items[idx]);
        }
    }
    visitDefault(node);
}

std::shared_ptr<SyntaxTree> CaseRemover::removeCaseIndex(const std::vector<size_t>& indicesToRemove) {
    nodesToChange.clear();

    for (size_t i : indicesToRemove) {
        if (i >= cutCount) {
            throw std::out_of_range("Index out of range for removeCaseIndex");
        }
        nodesToChange[caseNodes[i].first].insert(caseNodes[i].second);
    }

    return transform(tree);
}

std::vector<std::shared_ptr<SyntaxTree>> CaseRemover::removeAllCases() {
    std::vector<std::shared_ptr<SyntaxTree>> newTrees;

    nodesToChange.clear();

    for (const auto& node : caseNodes) {
        nodesToChange.clear();
        nodesToChange[node.first].insert(node.second);
        auto newTree = transform(tree);
        newTrees.emplace_back(newTree);
    }

    return newTrees;
}

void CaseCollector::handle(const CaseStatementSyntax& node) {
    if (constants && constants->contains(node))
        return;
    bool hasDefault = false;
    for (auto item : node.items) {
        if (item->kind == SyntaxKind::DefaultCaseItem) {
            hasDefault = true;
            break;
        }
    }

    if (hasDefault) {
        for (size_t i = 0; i < node.items.size(); i++) {
            if (node.items[i]->kind != SyntaxKind::DefaultCaseItem) {
                this->foundNodes.emplace_back(&node, i);
            }
        }
    }

    this->visitDefault(node);
}

std::vector<std::pair<const CaseStatementSyntax*, size_t>> CaseCollector::getFoundNodes(
    const std::shared_ptr<SyntaxTree> tree) {
    ConstantContexts cc(tree->root());
    constants = &cc;
    tree->root().visit(*this);
    constants = nullptr;

    return this->foundNodes;
}

// MARK: BinopRemover

// Operators whose operands can be dropped to test for a dead operand: bitwise
// (&, |, ^, ~^), logical (&&, ||), and shifts (<<, >>, <<<, >>>). Excludes
// assignments (left is an lvalue), comparisons/equality (1-bit result), and the
// property operators (->, <->). Arithmetic (+, -, *, /, %, **) is deliberately
// excluded: reducing an arithmetic operand rarely isolates dead logic.
static bool isReducibleBinop(SyntaxKind kind) {
    switch (kind) {
        case SyntaxKind::BinaryAndExpression:
        case SyntaxKind::BinaryOrExpression:
        case SyntaxKind::BinaryXorExpression:
        case SyntaxKind::BinaryXnorExpression:
        case SyntaxKind::LogicalAndExpression:
        case SyntaxKind::LogicalOrExpression:
        case SyntaxKind::LogicalShiftLeftExpression:
        case SyntaxKind::LogicalShiftRightExpression:
        case SyntaxKind::ArithmeticShiftLeftExpression:
        case SyntaxKind::ArithmeticShiftRightExpression:
            return true;
        default:
            return false;
    }
}

// Short, stable operator tag for a reducible binary expression, embedded in the
// cut type string (e.g. "binop(mul,keep-left)") so per-type logging can tell
// which operator a cut tried to prune. Kept terse and vendor-neutral; anything
// not in the reducible set collapses to the generic "binop".
static std::string_view binopName(SyntaxKind kind) {
    switch (kind) {
        case SyntaxKind::BinaryAndExpression: return "and";
        case SyntaxKind::BinaryOrExpression: return "or";
        case SyntaxKind::BinaryXorExpression: return "xor";
        case SyntaxKind::BinaryXnorExpression: return "xnor";
        case SyntaxKind::LogicalAndExpression: return "land";
        case SyntaxKind::LogicalOrExpression: return "lor";
        case SyntaxKind::LogicalShiftLeftExpression: return "shl";
        case SyntaxKind::LogicalShiftRightExpression: return "shr";
        case SyntaxKind::ArithmeticShiftLeftExpression: return "ashl";
        case SyntaxKind::ArithmeticShiftRightExpression: return "ashr";
        default: return "binop";
    }
}

// Shifts only get a keep-left cut (a<<b -> a, i.e. shift amount was 0); keeping
// the right operand makes the result the shift count and near-always falsifies.
static bool isShiftBinop(SyntaxKind kind) {
    switch (kind) {
        case SyntaxKind::LogicalShiftLeftExpression:
        case SyntaxKind::LogicalShiftRightExpression:
        case SyntaxKind::ArithmeticShiftLeftExpression:
        case SyntaxKind::ArithmeticShiftRightExpression:
            return true;
        default:
            return false;
    }
}

BinopRemover::BinopRemover(const ::std::shared_ptr<SyntaxTree> tree) : tree(tree) {
    BinopCollector collector;
    binopNodes = collector.getFoundNodes(tree);
    cutCount = binopNodes.size();
}

void BinopRemover::handle(const BinaryExpressionSyntax& node) {
    if (nodesToChange.contains(&node)) {
        auto replacement = nodesToChange[&node] ? node.left : node.right;
        this->replace(node, *replacement);
    }
    visitDefault(node);
}

std::shared_ptr<SyntaxTree> BinopRemover::removeBinopIndex(const std::vector<size_t>& indicesToRemove) {
    nodesToChange.clear();

    for (size_t i : indicesToRemove) {
        if (i >= cutCount) {
            throw std::out_of_range("Index out of range for removeBinopIndex");
        }
        nodesToChange.emplace(binopNodes[i].first, binopNodes[i].second);
    }

    return transform(tree);
}

std::vector<std::shared_ptr<SyntaxTree>> BinopRemover::removeAllBinops() {
    std::vector<std::shared_ptr<SyntaxTree>> newTrees;

    nodesToChange.clear();

    for (const auto& node : binopNodes) {
        nodesToChange.clear();
        nodesToChange.emplace(node.first, node.second);
        auto newTree = transform(tree);
        newTrees.emplace_back(newTree);
    }

    return newTrees;
}

void BinopCollector::handle(const BinaryExpressionSyntax& node) {
    if (constants && constants->contains(node))
        return;
    // In conditions-only mode, skip binops that aren't inside a conditional's
    // predicate (predicateDepth tracks ConditionalPredicateSyntax nesting). We
    // still descend so nested binops -- including those deeper in a condition,
    // e.g. the `a & b` in `if ((a & b) | c)` -- are reached.
    if (isReducibleBinop(node.kind) && (!conditionsOnly || predicateDepth > 0)) {
        this->foundNodes.emplace_back(&node, true); // keep-left
        if (!isShiftBinop(node.kind)) {
            this->foundNodes.emplace_back(&node, false); // keep-right
        }
    }
    this->visitDefault(node);
}

// A ConditionalPredicateSyntax is the condition of an `if` statement or a
// ternary (`?:`) -- the only two grammar nodes that own one. Mark its whole
// subtree as "inside a condition" so conditions-only mode can gate on it.
void BinopCollector::handle(const ConditionalPredicateSyntax& node) {
    predicateDepth++;
    this->visitDefault(node);
    predicateDepth--;
}

std::vector<std::pair<const BinaryExpressionSyntax*, bool>> BinopCollector::getFoundNodes(
    const std::shared_ptr<SyntaxTree> tree) {
    ConstantContexts cc(tree->root());
    constants = &cc;
    tree->root().visit(*this);
    constants = nullptr;

    return this->foundNodes;
}

// MARK: Papercutter

Papercutter::Papercutter(const std::shared_ptr<SyntaxTree> tree, bool shrinkWithIntermediate,
                         bool binopsInConditionsOnly,
                         std::unordered_map<std::string, std::vector<std::pair<int, int>>> symbolicRanges,
                         PortDirections portDirections, ConstIndices constIndices)
    : tree(tree), shrinkWithIntermediate(shrinkWithIntermediate),
      binopsInConditionsOnly(binopsInConditionsOnly), constIndices(std::move(constIndices)),
      portDirections(std::move(portDirections)) {

    // Both strategies handle signed decls, nets and multi-packed-dim vectors.
    // Parameterized ranges remain narrow-only: the intermediate wire has to name
    // the retained bits explicitly, which needs a literal width.
    if (shrinkWithIntermediate)
        symbolicRanges.clear();
    evaluatedRanges = symbolicRanges;
    BitShrinkCollector BSC(std::move(symbolicRanges));
    shrinkNodes = BSC.getFoundNodes(tree);
    cutCount += shrinkNodes.size();
    BSRCount = shrinkNodes.size();

    TernaryCollector TC;
    ternaryNodes = TC.getFoundNodes(tree);
    cutCount += ternaryNodes.size() * 2;
    TRCount = ternaryNodes.size() * 2;

    IfCollector IC;
    ifNodes = IC.getFoundNodes(tree);
    cutCount += ifNodes.size() * 2;
    IRCount = ifNodes.size() * 2;

    CaseCollector CC;
    caseNodes = CC.getFoundNodes(tree);
    cutCount += caseNodes.size();
    CRCount = caseNodes.size();

    BinopCollector BC(binopsInConditionsOnly);
    binopNodes = BC.getFoundNodes(tree);
    cutCount += binopNodes.size();
    BRCount = binopNodes.size();

    ConstForceCollector CFC;
    constForceNodes = CFC.getFoundNodes(tree, &this->portDirections); // the parameter was moved from
    cutCount += constForceNodes.size() * 2; // force-0 and force-1 per signal
    CFRCount = constForceNodes.size() * 2;
}

std::vector<std::shared_ptr<SyntaxTree>> Papercutter::cutAll() {
    std::vector<std::shared_ptr<SyntaxTree>> newTrees;

    auto ternaryRemoveTrees = removeAllTernaries();
    newTrees.insert(newTrees.end(), ternaryRemoveTrees.begin(), ternaryRemoveTrees.end());

    auto ifRemoveTrees = removeAllIfs();
    newTrees.insert(newTrees.end(), ifRemoveTrees.begin(), ifRemoveTrees.end());

    auto bitShrinkTrees = shrinkAllBits();
    newTrees.insert(newTrees.end(), bitShrinkTrees.begin(), bitShrinkTrees.end());

    auto caseRemoveTrees = removeAllCases();
    newTrees.insert(newTrees.end(), caseRemoveTrees.begin(), caseRemoveTrees.end());

    auto binopRemoveTrees = removeAllBinops();
    newTrees.insert(newTrees.end(), binopRemoveTrees.begin(), binopRemoveTrees.end());

    auto constForceTrees = removeAllConstForces();
    newTrees.insert(newTrees.end(), constForceTrees.begin(), constForceTrees.end());

    return newTrees;
}

void Papercutter::selectCuts(const std::vector<size_t>& indicesToCut,
                             const std::unordered_map<size_t, int>& amounts) {
    for (size_t i : indicesToCut) {
        if (i >= cutCount) {
            throw std::out_of_range("Index out of range for cutIndex");
        }

        if (i < TRCount) {
            size_t nodeIndex = (i) / 2;
            bool removeLeft = ((i) % 2 != 0);
            ternaryNodesToChange.emplace(ternaryNodes[nodeIndex], removeLeft);
        }
        else if (i < TRCount + IRCount) {
            size_t nodeIndex = (i - TRCount) / 2;
            bool keepTrueBranch = ((i - TRCount) % 2 != 0);
            ifNodesToChange.emplace(ifNodes[nodeIndex], keepTrueBranch);
        }
        else if (i < TRCount + IRCount + BSRCount) {
            size_t nodeIndex = i - TRCount - IRCount;
            BitShrinkTarget t = shrinkNodes[nodeIndex];  // copy so we can set the amount
            auto ai = amounts.find(i);
            if (ai != amounts.end())
                t.amount = ai->second;
            nodesToShrink.emplace(t.decl->name.valueText());
            runMap[t.decl].push_back(t);
        }
        else if (i < TRCount + IRCount + BSRCount + CRCount) {
            size_t nodeIndex = i - TRCount - IRCount - BSRCount;
            caseNodesToChange[caseNodes[nodeIndex].first].insert(caseNodes[nodeIndex].second);
        }
        else if (i < TRCount + IRCount + BSRCount + CRCount + BRCount) {
            size_t nodeIndex = i - TRCount - IRCount - BSRCount - CRCount;
            binopNodesToChange.emplace(binopNodes[nodeIndex].first, binopNodes[nodeIndex].second);
        }
        else {
            size_t rel = i - TRCount - IRCount - BSRCount - CRCount - BRCount;
            bool polarity = (rel % 2 != 0); // even -> force 0, odd -> force 1
            constForceActive[std::string(constForceNodes[rel / 2]->name.valueText())] = polarity;
        }
    }
    if (constPriority && !constForceActive.empty())
        applyConstPriority();

    if (shrinkWithIntermediate)
        return;
    for (const auto& [decl, targets] : runMap) {
        const auto* dims = packedDimsOf(*decl);
        if (!dims)
            continue;
        NarrowedSignal sig;
        sig.numUnpacked = decl->dimensions.size();
        std::optional<DeclShape> shape;
        if (auto* dd = decl->parent->as_if<DataDeclarationSyntax>())
            shape = shapeOf(*dd);
        else if (auto* nd = decl->parent->as_if<NetDeclarationSyntax>())
            shape = shapeOf(*nd);
        sig.isSigned = shape && shape->isSigned;
        auto evaluated = evaluatedRanges.find(std::string(decl->name.valueText()));
        for (size_t di = 0; di < dims->size(); ++di) {
            auto range = literalRangeOf(*(*dims)[di]);
            // A parameterized dimension (`[W-1:0]`): use the bounds it evaluates to.
            // For a definition with differently-sized instances that is the
            // narrowest one; the check still verifies every rewritten select.
            sig.symbolic.push_back(!range);
            if (!range && evaluated != evaluatedRanges.end() && di < evaluated->second.size())
                range = evaluated->second[di];
            sig.origDims.push_back(range);
            auto it = std::find_if(targets.begin(), targets.end(),
                                   [&](const BitShrinkTarget& t) { return t.dimIndex == (int)di; });
            sig.narrowed.push_back(it != targets.end());
            if (range && it != targets.end())
                sig.newDims.push_back(narrowLiteral(range->first, range->second, *it));
            else
                sig.newDims.push_back(range);
        }
        // The companion's value, as the intermediate-wire strategy would assign it
        // (buildIntermediateRhs), applied to whatever is read: every retained
        // position is selected by its original index, which the narrowed
        // declaration still has, since a cut drops the MSB (left) end in either
        // direction (narrowLiteral; a lone parameterized range is named from that
        // end, so it holds in every instance).
        if (auto described = describeDims(*dims, targets)) {
            std::string t = buildIntermediateRhs("@@", *described, sig.isSigned);
            sig.readTemplate = sig.isSigned ? "$signed(" + t + ")" : t;
        }
        narrowedSignals[std::string(decl->name.valueText())] = std::move(sig);
    }
}

std::shared_ptr<SyntaxTree> Papercutter::cutIndex(std::vector<size_t> indicesToCut,
                                                  std::unordered_map<size_t, int> amounts) {

    clearState();

    selectCuts(indicesToCut, amounts);

    auto newTree = transform(tree);

    // Stabilize before the finishing pass
    auto stabilized = SyntaxPrinter::printFile(*newTree);
    newTree = SyntaxTree::fromText(stabilized, tree->sourceManager());

    // The finishing pass only redirects identifiers to their `_papercuts` wires,
    // so it is needed for the intermediate-wire strategy alone. Narrow mode never
    // renames anything, so its pass-1 output is already final.
    if (shrinkWithIntermediate) {
        auto finalNodesToShrink = nodesToShrink;
        clearState();
        // Need to restore parents here
        auto parentSetter = ParentSetter();
        parentSetter.visit(newTree->root());
        nodesToShrink = finalNodesToShrink; // Restore the nodesToShrink state for a finishing pass on identifier names
        newTree = transform(newTree); // Do a finishing pass to replace identifier names with the _papercuts versions for any ifs/ternarys that were cut

        // Stabilize the final result too, so callers always get a single-buffer tree.
        stabilized = SyntaxPrinter::printFile(*newTree);
        newTree = SyntaxTree::fromText(stabilized, tree->sourceManager());
    }

    return newTree;
}

// Serialize a single cut (or set of cuts) straight to text. This is the fast
// path for cut enumeration: it returns the same string a caller would get from
// print_tree(cutIndex(indices)), but skips the intermediate re-parse that
// cutIndex performs to hand back a live SyntaxTree cause we only need the text.
std::string Papercutter::cutIndexText(std::vector<size_t> indicesToCut,
                                      std::unordered_map<size_t, int> amounts) {

    clearState();

    selectCuts(indicesToCut, amounts);

    auto newTree = transform(tree);

    auto stabilized = SyntaxPrinter::printFile(*newTree);

    if (shrinkWithIntermediate) {
        // Re-parse into a private SourceManager: the tree only serves to print the
        // text again, and the design tree's own SourceManager lives as long as the
        // design -- re-parsing into it kept one copy of the module per cut, and
        // the no-op scan of a 74k-cut design passed 64 GB. `scratch` is declared
        // before the trees that read it, so they are destroyed first.
        slang::SourceManager scratch;
        auto reparsed = SyntaxTree::fromText(stabilized, scratch);
        auto finalNodesToShrink = nodesToShrink;
        clearState();
        auto parentSetter = ParentSetter();
        parentSetter.visit(reparsed->root());
        nodesToShrink = finalNodesToShrink;
        auto shrunk = transform(reparsed);
        stabilized = SyntaxPrinter::printFile(*shrunk);
    }

    return stabilized;
}

std::vector<std::pair<std::string, size_t>> Papercutter::cutInfo() {
    // Describe every cut in the SAME order cutAll() produces its trees, so that
    // index i here corresponds 1:1 to cutAll()[i] (and to cutIndex({i})).
    // Line numbers are relative to the tree this Papercutter was constructed
    // from (the concretized per-module source).
    std::vector<std::pair<std::string, size_t>> info;
    info.reserve(cutCount);

    auto& sm = tree->sourceManager();
    auto lineOf = [&](const SyntaxNode& node) -> size_t {
        return sm.getLineNumber(node.sourceRange().start());
    };

    // Ternaries: 2 cuts per node (matches removeAllTernaries + cutIndex mapping).
    //   even index -> nodesToChange=false -> keep node.right (false branch)
    //   odd index  -> nodesToChange=true  -> keep node.left  (true branch)
    for (const auto* node : ternaryNodes) {
        size_t line = lineOf(*node);
        info.emplace_back("ternary(keep-false)", line);
        info.emplace_back("ternary(keep-true)", line);
    }

    // Ifs: 2 cuts per node. Same even/odd polarity as ternaries above.
    //   even index -> keepTrueBranch=false -> keep the else clause (false branch)
    //   odd index  -> keepTrueBranch=true  -> keep the true branch (statement)
    for (const auto* node : ifNodes) {
        size_t line = lineOf(*node);
        info.emplace_back("if(keep-false)", line);
        info.emplace_back("if(keep-true)", line);
    }

    // Bit shrinks: 1 cut per shrinkable packed dimension (a multi-dim vector
    // contributes one entry per dimension). Line is the declarator's name.
    for (const auto& t : shrinkNodes) {
        info.emplace_back("bitshrink", sm.getLineNumber(t.decl->name.location()));
    }

    // Cases: 1 cut per prunable item (prune the item, falling through to default).
    for (const auto& pair : caseNodes) {
        info.emplace_back("case(prune-item)", lineOf(*pair.first->items[pair.second]));
    }

    // Binops: keep one operand (shifts keep-left only). The operator is tagged
    // (e.g. "binop(mul,keep-left)") so logging can split successes by which
    // operator was pruned, not just which side was kept.
    for (const auto& pair : binopNodes) {
        std::string op(binopName(pair.first->kind));
        std::string side = pair.second ? "keep-left" : "keep-right";
        info.emplace_back("binop(" + op + "," + side + ")", lineOf(*pair.first));
    }

    // Const-force: 2 cuts per 1-bit scalar (force reads to 0, then to 1).
    for (const auto* decl : constForceNodes) {
        size_t line = sm.getLineNumber(decl->name.location());
        info.emplace_back("force-const(0)", line);
        info.emplace_back("force-const(1)", line);
    }

    return info;
}

std::vector<std::pair<size_t, size_t>> Papercutter::cutPairs() {
    // Same bands, same order, as cutInfo(). Bit-shrink and case contribute one cut
    // per site, so they pair with nothing.
    std::vector<std::pair<size_t, size_t>> pairs;
    size_t base = 0;
    for (size_t i = 0; i < ternaryNodes.size(); ++i)
        pairs.emplace_back(base + 2 * i, base + 2 * i + 1);
    base += ternaryNodes.size() * 2;
    for (size_t i = 0; i < ifNodes.size(); ++i)
        pairs.emplace_back(base + 2 * i, base + 2 * i + 1);
    base += ifNodes.size() * 2;
    base += shrinkNodes.size();
    base += caseNodes.size();
    // Binops carry one entry per (node, side); a shift has keep-left only, so pair
    // consecutive entries only when they belong to the same node.
    for (size_t i = 0; i + 1 < binopNodes.size(); ++i) {
        if (binopNodes[i].first == binopNodes[i + 1].first) {
            pairs.emplace_back(base + i, base + i + 1);
            ++i;
        }
    }
    base += binopNodes.size();
    for (size_t i = 0; i < constForceNodes.size(); ++i)
        pairs.emplace_back(base + 2 * i, base + 2 * i + 1);
    return pairs;
}

namespace {
std::string jsonString(const std::string& s) {
    std::string out = "\"";
    for (char c : s) {
        if (c == '"' || c == '\\')
            out += '\\';
        if (static_cast<unsigned char>(c) < 0x20)
            continue;
        out += c;
    }
    return out + "\"";
}

std::string jsonList(const std::vector<size_t>& v) {
    std::string out = "[";
    for (size_t k = 0; k < v.size(); ++k)
        out += (k ? "," : "") + std::to_string(v[k]);
    return out + "]";
}

std::string jsonNames(const std::optional<std::set<std::string>>& names) {
    if (!names)
        return "null";
    std::string out = "[";
    bool first = true;
    for (const auto& n : *names) {
        out += (first ? "" : ",") + jsonString(n);
        first = false;
    }
    return out + "]";
}

// The signals an assignment's LHS writes: the root name of each target, or
// nullopt for a target shape not handled here.
bool lhsRoots(const SyntaxNode& e, std::set<std::string>& out) {
    switch (e.kind) {
        case SyntaxKind::IdentifierName:
            out.insert(std::string(e.as<IdentifierNameSyntax>().identifier.valueText()));
            return true;
        case SyntaxKind::IdentifierSelectName:
            out.insert(std::string(e.as<IdentifierSelectNameSyntax>().identifier.valueText()));
            return true;
        case SyntaxKind::ElementSelectExpression:
            return lhsRoots(*e.as<ElementSelectExpressionSyntax>().left, out);
        case SyntaxKind::ParenthesizedExpression:
            return lhsRoots(*e.as<ParenthesizedExpressionSyntax>().expression, out);
        case SyntaxKind::ConcatenationExpression:
            for (auto* x : e.as<ConcatenationExpressionSyntax>().expressions)
                if (!lhsRoots(*x, out))
                    return false;
            return true;
        default:
            return false;
    }
}

// Every signal a statement (an if, a case) writes, or false when it does anything
// besides assignments, ++/-- and control flow (a call, an event trigger, ...).
bool statementWrites(const SyntaxNode& n, std::set<std::string>& out) {
    if (auto* bin = n.as_if<BinaryExpressionSyntax>(); bin && SyntaxFacts::isAssignmentOperator(bin->kind))
        return lhsRoots(*bin->left, out) && statementWrites(*bin->right, out);
    if (n.kind == SyntaxKind::PostincrementExpression || n.kind == SyntaxKind::PostdecrementExpression)
        return lhsRoots(*n.as<PostfixUnaryExpressionSyntax>().operand, out);
    if (n.kind == SyntaxKind::UnaryPreincrementExpression || n.kind == SyntaxKind::UnaryPredecrementExpression)
        return lhsRoots(*n.as<PrefixUnaryExpressionSyntax>().operand, out);
    if (n.kind == SyntaxKind::InvocationExpression || n.kind == SyntaxKind::BlockingEventTriggerStatement ||
        n.kind == SyntaxKind::NonblockingEventTriggerStatement || n.kind == SyntaxKind::ProceduralAssignStatement ||
        n.kind == SyntaxKind::ProceduralForceStatement)
        return false;
    for (size_t i = 0; i < n.getChildCount(); ++i)
        if (auto* ch = n.childNode(i); ch && !statementWrites(*ch, out))
            return false;
    return true;
}

// Identifier reads below `n`, as Papercutter::readsForcedSignal sees them.
void readNames(const SyntaxNode& n, const PortDirections* ports, std::set<std::string>& out) {
    if (n.kind == SyntaxKind::IdentifierName && !isAssignmentWriteTarget(n, ports))
        out.insert(std::string(n.as<IdentifierNameSyntax>().identifier.valueText()));
    for (size_t i = 0; i < n.getChildCount(); ++i)
        if (auto* ch = n.childNode(i))
            readNames(*ch, ports, out);
}
} // namespace

std::string Papercutter::cutStructure() {
    std::unordered_map<const SyntaxNode*, size_t> ternaryAt, ifAt;
    for (size_t k = 0; k < ternaryNodes.size(); ++k)
        ternaryAt[ternaryNodes[k]] = k;
    for (size_t k = 0; k < ifNodes.size(); ++k)
        ifAt[ifNodes[k]] = k;
    const size_t baseIf = TRCount, baseBit = baseIf + IRCount, baseCase = baseBit + BSRCount,
                 baseBinop = baseCase + CRCount, baseConst = baseBinop + BRCount;
    std::unordered_map<const SyntaxNode*, std::unordered_map<size_t, size_t>> caseAt; // stmt -> item -> cut
    for (size_t k = 0; k < caseNodes.size(); ++k)
        caseAt[caseNodes[k].first][caseNodes[k].second] = baseCase + k;
    std::unordered_map<const SyntaxNode*, std::vector<std::pair<size_t, bool>>> binopAt; // expr -> (cut, keepLeft)
    for (size_t k = 0; k < binopNodes.size(); ++k)
        binopAt[binopNodes[k].first].emplace_back(baseBinop + k, binopNodes[k].second);

    // Cuts that delete `node` when applied alone, nearest enclosing site first.
    auto deletedBy = [&](const SyntaxNode& node) {
        std::vector<size_t> out;
        const SyntaxNode* c = &node;
        for (const SyntaxNode* a = node.parent; a; c = a, a = a->parent) {
            if (auto t = ternaryAt.find(a); t != ternaryAt.end()) {
                const auto& x = a->as<ConditionalExpressionSyntax>();
                size_t b = 2 * t->second;  // even keeps the false branch, odd the true one
                if (c != x.left.get())
                    out.push_back(b + 1);
                if (c != x.right.get())
                    out.push_back(b);
            }
            else if (auto f = ifAt.find(a); f != ifAt.end()) {
                const auto& x = a->as<ConditionalStatementSyntax>();
                size_t b = baseIf + 2 * f->second;
                if (c != x.statement.get())
                    out.push_back(b + 1);
                if (c != x.elseClause)
                    out.push_back(b);
            }
            else if (auto bo = binopAt.find(a); bo != binopAt.end()) {
                const auto& x = a->as<BinaryExpressionSyntax>();
                for (auto [cut, keepLeft] : bo->second)
                    if ((keepLeft && c == x.right.get()) || (!keepLeft && c == x.left.get()))
                        out.push_back(cut);
            }
            else if (auto cs = caseAt.find(a); cs != caseAt.end()) {
                const auto& x = a->as<CaseStatementSyntax>();
                for (size_t k = 0; k < x.items.size(); ++k)
                    if (c == x.items[k])
                        if (auto it = cs->second.find(k); it != cs->second.end())
                            out.push_back(it->second);
            }
        }
        return out;
    };

    // The signals whose logic holds `node`: see cutStructure() in papercuts.h.
    auto writesOf = [&](const SyntaxNode& node) -> std::optional<std::set<std::string>> {
        std::set<std::string> out;
        auto under = [&](const SyntaxNode& stmt) -> std::optional<std::set<std::string>> {
            if (!statementWrites(stmt, out))
                return std::nullopt;
            return out;
        };
        if (node.kind == SyntaxKind::ConditionalStatement || node.kind == SyntaxKind::CaseStatement)
            return under(node);
        const SyntaxNode* c = &node;
        for (const SyntaxNode* a = node.parent; a; c = a, a = a->parent) {
            if (auto* bin = a->as_if<BinaryExpressionSyntax>(); bin && SyntaxFacts::isAssignmentOperator(bin->kind)) {
                if (!lhsRoots(*bin->left, out))
                    return std::nullopt;
                return out;
            }
            if (a->kind == SyntaxKind::ConditionalStatement &&
                c == a->as<ConditionalStatementSyntax>().predicate.get())
                return under(*a);
            if (a->kind == SyntaxKind::CaseStatement) // the selector, or an item's labels
                return under(*a);
            if (a->kind == SyntaxKind::EqualsValueClause && a->parent && a->parent->kind == SyntaxKind::Declarator)
                return std::set<std::string>{std::string(a->parent->as<DeclaratorSyntax>().name.valueText())};
            if (a->kind == SyntaxKind::StandardCaseItem && c != a->as<StandardCaseItemSyntax>().clause.get())
                return under(*a->parent);
            if (a->kind == SyntaxKind::ExpressionStatement || a->kind == SyntaxKind::NamedPortConnection ||
                a->kind == SyntaxKind::OrderedPortConnection || a->kind == SyntaxKind::ModuleDeclaration)
                return std::nullopt;
        }
        return std::nullopt;
    };

    // The reads each force-const cut substitutes: one transform with every
    // candidate signal forced, recording what handle(IdentifierNameSyntax) replaces.
    std::vector<std::pair<std::string, const SyntaxNode*>> log;
    clearState();
    for (const auto* d : constForceNodes)
        constForceActive[std::string(d->name.valueText())] = false;
    constReadLog = &log;
    transform(tree);
    constReadLog = nullptr;
    clearState();
    std::unordered_map<std::string, std::vector<const SyntaxNode*>> readsOf;
    for (const auto& [name, n] : log)
        readsOf[name].push_back(n);

    // Const priority, per signal: binop cuts whose dropped operand reads it, and
    // every item cut of a case whose selector reads it.
    std::unordered_map<std::string, std::vector<size_t>> overrides;
    if (constPriority) {
        for (size_t k = 0; k < binopNodes.size(); ++k) {
            std::set<std::string> names;
            const auto* x = binopNodes[k].first;
            readNames(binopNodes[k].second ? *x->right : *x->left, &portDirections, names);
            for (const auto& n : names)
                overrides[n].push_back(baseBinop + k);
        }
        for (size_t k = 0; k < caseNodes.size(); ++k) {
            std::set<std::string> names;
            readNames(*caseNodes[k].first->expr, &portDirections, names);
            for (const auto& n : names)
                overrides[n].push_back(baseCase + k);
        }
    }

    std::vector<std::string> recs;
    recs.reserve(cutCount);
    auto rec = [&](size_t site, const SyntaxNode& node, const std::optional<std::set<std::string>>& w,
                   const std::string& extra = "") {
        recs.push_back("{\"site\":" + std::to_string(site) + ",\"deleted_by\":" + jsonList(deletedBy(node)) +
                       ",\"writes\":" + jsonNames(w) + extra + "}");
    };
    for (size_t k = 0; k < ternaryNodes.size(); ++k)
        for (int h = 0; h < 2; ++h)
            rec(2 * k, *ternaryNodes[k], writesOf(*ternaryNodes[k]));
    for (size_t k = 0; k < ifNodes.size(); ++k)
        for (int h = 0; h < 2; ++h)
            rec(baseIf + 2 * k, *ifNodes[k], writesOf(*ifNodes[k]));
    for (size_t k = 0; k < shrinkNodes.size(); ++k)
        rec(baseBit + k, *shrinkNodes[k].decl,
            std::set<std::string>{std::string(shrinkNodes[k].decl->name.valueText())});
    for (size_t k = 0; k < caseNodes.size(); ++k)
        rec(baseCase + k, *caseNodes[k].first->items[caseNodes[k].second], writesOf(*caseNodes[k].first));
    for (size_t k = 0; k < binopNodes.size(); ++k) {
        size_t site = (k > 0 && binopNodes[k - 1].first == binopNodes[k].first) ? baseBinop + k - 1 : baseBinop + k;
        rec(site, *binopNodes[k].first, writesOf(*binopNodes[k].first));
    }
    for (size_t k = 0; k < constForceNodes.size(); ++k) {
        std::string name{constForceNodes[k]->name.valueText()};
        std::string reads = "[";
        bool first = true;
        for (const auto* r : readsOf[name]) {
            reads += std::string(first ? "" : ",") + "{\"deleted_by\":" + jsonList(deletedBy(*r)) +
                     ",\"writes\":" + jsonNames(writesOf(*r)) + "}";
            first = false;
        }
        reads += "]";
        std::string extra = ",\"signal\":" + jsonString(name) + ",\"reads\":" + reads +
                            ",\"overrides\":" + jsonList(overrides[name]);
        for (int h = 0; h < 2; ++h)
            rec(baseConst + 2 * k, *constForceNodes[k], std::nullopt, extra);
    }
    if (recs.size() != cutCount)
        throw std::logic_error("cutStructure: " + std::to_string(recs.size()) + " records for " +
                               std::to_string(cutCount) + " cuts");
    std::string out = "[";
    for (size_t k = 0; k < recs.size(); ++k)
        out += (k ? ",\n" : "\n") + recs[k];
    return out + "\n]";
}

std::vector<size_t> Papercutter::cutShrinkWidths() {
    // Aligned 1:1 with cutInfo()/cutAll() indices. Only bitshrink cuts carry a
    // meaningful width (the current bit width of their targeted packed dimension);
    // every other cut type reports 0. Callers use width-1 as the upper bound for
    // an iterative multi-bit shrink of that dimension.
    std::vector<size_t> widths(cutCount, 0);
    // The bitshrink band sits after ternaries and ifs (see selectCuts), one entry
    // per shrinkNodes target.
    for (size_t j = 0; j < shrinkNodes.size(); ++j) {
        size_t globalIdx = TRCount + IRCount + j;
        widths[globalIdx] = static_cast<size_t>(shrinkNodes[j].width);
    }
    return widths;
}

std::vector<std::shared_ptr<SyntaxTree>> Papercutter::shrinkAllBits() {
    std::vector<std::shared_ptr<SyntaxTree>> newTrees;
    nodesToShrink.clear();
    runMap.clear();

    for (const auto& t : shrinkNodes) {
        nodesToShrink.clear();
        runMap.clear();
        nodesToShrink.emplace(t.decl->name.valueText());
        runMap[t.decl].push_back(t);
        auto newTree = transform(tree);
        newTrees.emplace_back(newTree);
    }
    clearState();
    return newTrees;
}

std::vector<std::shared_ptr<SyntaxTree>> Papercutter::removeAllTernaries() {
    std::vector<std::shared_ptr<SyntaxTree>> newTrees;

    ternaryNodesToChange.clear();

    for (const auto& node : ternaryNodes) {
        ternaryNodesToChange.clear();
        this->ternaryNodesToChange.emplace(node, false);
        auto newTree = transform(tree);
        newTrees.emplace_back(newTree);
        ternaryNodesToChange.clear();
        this->ternaryNodesToChange.emplace(node, true);
        newTree = transform(tree);
        newTrees.emplace_back(newTree);
    }
    clearState();
    return newTrees;
}

std::vector<std::shared_ptr<SyntaxTree>> Papercutter::removeAllIfs() {
    std::vector<std::shared_ptr<SyntaxTree>> newTrees;

    this->ifNodesToChange.clear();

    for (const auto& node : ifNodes) {
        ifNodesToChange.clear();
        ifNodesToChange.emplace(node, false);
        auto newTree = transform(tree);
        newTrees.emplace_back(newTree);
        ifNodesToChange.clear();
        ifNodesToChange.emplace(node, true);
        newTree = transform(tree);
        newTrees.emplace_back(newTree);
    }
    clearState();
    return newTrees;
}

std::vector<std::shared_ptr<SyntaxTree>> Papercutter::removeAllCases() {
    std::vector<std::shared_ptr<SyntaxTree>> newTrees;

    caseNodesToChange.clear();

    for (const auto& node : caseNodes) {
        caseNodesToChange.clear();
        caseNodesToChange[node.first].insert(node.second);
        auto newTree = transform(tree);
        newTrees.emplace_back(newTree);
    }
    clearState();
    return newTrees;
}

std::vector<std::shared_ptr<SyntaxTree>> Papercutter::removeAllBinops() {
    std::vector<std::shared_ptr<SyntaxTree>> newTrees;

    binopNodesToChange.clear();

    for (const auto& node : binopNodes) {
        binopNodesToChange.clear();
        binopNodesToChange.emplace(node.first, node.second);
        auto newTree = transform(tree);
        newTrees.emplace_back(newTree);
    }
    clearState();
    return newTrees;
}

std::vector<std::shared_ptr<SyntaxTree>> Papercutter::removeAllConstForces() {
    std::vector<std::shared_ptr<SyntaxTree>> newTrees;

    for (const auto* decl : constForceNodes) {
        for (bool polarity : {false, true}) {
            constForceActive.clear();
            constForceActive[std::string(decl->name.valueText())] = polarity;
            newTrees.emplace_back(transform(tree));
        }
    }
    clearState();
    return newTrees;
}


void Papercutter::emitIntermediateWires(const SyntaxNode& decl,
                                        const SeparatedSyntaxList<DeclaratorSyntax>& declarators,
                                        const DeclShape& shape) {
    std::string trivia;
    for (const auto& t : decl.getFirstToken().trivia())
        trivia += t.getRawText();

    for (const auto* d : declarators) {
        if (!runMap.contains(d))
            continue;
        auto wire = buildIntermediateWire(trivia, shape, std::string(d->name.valueText()), runMap[d]);
        if (!wire)
            continue; // non-literal or non-range dimension; leave the signal alone
        insertAfter(decl, parse(wire->decl));
        insertAfter(decl, parse(wire->assign));
    }
}

void Papercutter::handle(const DataDeclarationSyntax& node) {
    if (shrinkWithIntermediate) {
        if (auto shape = shapeOf(node))
            emitIntermediateWires(node, node.declarators, *shape);
        // Descend regardless so cuts nested in an initializer are still applied.
        visitDefault(node);
        return;
    }

    // Narrow (default) mode: shrink each targeted declarator by rebuilding this
    // declaration in place. The packed range ([7:0]) lives on the shared type, so
    // when several signals share one declaration (e.g. `logic [2:0] a, b;`) we
    // split it: the non-shrunk declarators stay together at the original width and
    // each shrunk declarator becomes its own narrowed declaration. This keeps
    // per-signal cuts independent even though they share a type.
    std::vector<const DeclaratorSyntax*> targeted;
    std::vector<const DeclaratorSyntax*> kept;
    for (const auto* decl : node.declarators) {
        if (runMap.contains(decl))
            targeted.push_back(decl);
        else
            kept.push_back(decl);
    }

    if (targeted.empty()) {
        visitDefault(node);
        return;
    }

    // Only declarators the collector accepted (unsigned logic/reg/bit) ever land
    // in runMap, so the shared type is guaranteed narrow-able. It may carry more
    // than one packed dimension (e.g. `logic [3:0][7:0] x;`); each targeted cut
    // names the specific dimension to narrow via runMap.
    auto& intType = node.type->as<IntegerTypeSyntax>();
    auto& dims = intType.dimensions;

    // Leading trivia (newline + indentation) of the whole declaration, reused so
    // each emitted declaration lands on its own indented line.
    std::string trivia;
    for (const auto& t : node.getFirstToken().trivia())
        trivia += t.getRawText();

    std::string mods = trimWs(listToString(node.modifiers));
    std::string modsOut = mods.empty() ? "" : mods + " ";

    std::string typeHead = std::string(intType.keyword.valueText());
    if (intType.signing)
        typeHead += " " + std::string(intType.signing.valueText());

    std::string origRange = buildPackedRanges(dims, {});

    // Preserve source order: kept declarators first (original width), then one
    // narrowed declaration per shrunk declarator.
    std::vector<std::string> repls;
    if (!kept.empty()) {
        std::string s = trivia + modsOut + typeHead + " " + origRange + " ";
        for (size_t i = 0; i < kept.size(); ++i) {
            s += trimWs(std::string(kept[i]->toString()));
            if (i + 1 < kept.size())
                s += ", ";
        }
        s += ";";
        repls.push_back(s);
    }
    for (const auto* d : targeted) {
        // runMap[d] holds the dimensions to narrow for this declarator (usually
        // one; more if the caller combined several dim-cuts of the same signal).
        repls.push_back(trivia + modsOut + typeHead + " " + buildPackedRanges(dims, runMap[d]) + " " +
                        trimWs(std::string(d->toString())) + ";");
    }

    for (const auto& r : repls)
        insertBefore(node, parse(r));
    remove(node);
}

void Papercutter::handle(const NetDeclarationSyntax& node) {
    if (shrinkWithIntermediate) {
        // The companion signal keeps the original net type, so a continuous
        // assignment drives it exactly as the design drives the original.
        // Strength/delay nets were rejected by the collector.
        if (auto shape = shapeOf(node))
            emitIntermediateWires(node, node.declarators, *shape);
        // Descend regardless so initializer expression cuts still fire.
        visitDefault(node);
        return;
    }

    // Same split-and-narrow rewrite as handle(DataDeclarationSyntax): kept
    // declarators stay at the original width, each shrunk one becomes its own
    // narrowed net declaration.
    std::vector<const DeclaratorSyntax*> targeted;
    std::vector<const DeclaratorSyntax*> kept;
    for (const auto* decl : node.declarators) {
        if (runMap.contains(decl))
            targeted.push_back(decl);
        else
            kept.push_back(decl);
    }

    if (targeted.empty()) {
        visitDefault(node);
        return;
    }

    // Only narrow-able declarators reach runMap, so the packed dimensions live on
    // an IntegerTypeSyntax (`wire logic [7:0]`) or ImplicitTypeSyntax (bare
    // `wire [7:0]`), and there may be more than one (`wire [3:0][7:0]`). Nets with
    // strength/delay were skipped by the collector.
    Token keyword, signing;
    const SyntaxList<VariableDimensionSyntax>* dims = nullptr;
    if (auto* intType = node.type->as_if<IntegerTypeSyntax>()) {
        keyword = intType->keyword;
        signing = intType->signing;
        dims = &intType->dimensions;
    } else {
        auto& impType = node.type->as<ImplicitTypeSyntax>();
        signing = impType.signing;
        dims = &impType.dimensions;
    }

    std::string trivia;
    for (const auto& t : node.getFirstToken().trivia())
        trivia += t.getRawText();

    std::string typeHead = std::string(node.netType.valueText());
    if (keyword)
        typeHead += " " + std::string(keyword.valueText());
    if (signing)
        typeHead += " " + std::string(signing.valueText());

    std::string origRange = buildPackedRanges(*dims, {});

    std::vector<std::string> repls;
    if (!kept.empty()) {
        std::string s = trivia + typeHead + " " + origRange + " ";
        for (size_t i = 0; i < kept.size(); ++i) {
            s += trimWs(std::string(kept[i]->toString()));
            if (i + 1 < kept.size())
                s += ", ";
        }
        s += ";";
        repls.push_back(s);
    }
    for (const auto* d : targeted) {
        repls.push_back(trivia + typeHead + " " + buildPackedRanges(*dims, runMap[d]) + " " +
                        trimWs(std::string(d->toString())) + ";");
    }

    for (const auto& r : repls)
        insertBefore(node, parse(r));
    remove(node);
}

void Papercutter::handle(const DeclaratorSyntax& node) {
    // Bit-shrink is applied at the declaration level in both modes -- narrowed in
    // place by handle(DataDeclarationSyntax)/handle(NetDeclarationSyntax), or given
    // a companion wire there by emitIntermediateWires. This handler exists only to
    // guarantee we still descend into the declarator's children, so that expression
    // cuts living inside an initializer -- e.g. the `sel ? a : b` in
    // `wire w = sel ? a : b;` or the `a & b` in `wire v = a & b;` -- are reached and
    // actually applied. Overriding handle() takes over dispatch for this node, so
    // without an explicit visitDefault the initializer subtree is never visited:
    // such cuts were collected (they show up in cut_info) but silently applied to
    // nothing.
    visitDefault(node);
}

void Papercutter::handle(const BinaryExpressionSyntax& node) {
    if (binopNodesToChange.contains(&node)) {
        auto replacement = binopNodesToChange[&node] ? node.left : node.right;
        this->replace(node, *replacement);
    }
    // we don't want to replace the assignment of a node we're shrinking
    if (auto leftNode = node.left->as_if<IdentifierNameSyntax>()) {
        if (std::string(leftNode->identifier.valueText()).find("_papercuts") != std::string::npos) {
            return; // If the left side of this assignment is a node we're shrinking, we don't want to replace it
        }
        else visitDefault(node);
    }
    else visitDefault(node);

}

// Whether `cur` is the whole expression of a port connection, and if so the
// direction of the child's port: "in", "out", "inout", "ref", or nullopt when the
// connection cannot be resolved (no map, module or port unknown).
struct ConnectionDirection {
    bool isConnection = false;
    std::optional<std::string> dir;
};
static ConnectionDirection connectionDirection(const SyntaxNode* cur, const PortDirections* ports) {
    const SyntaxNode* p = cur->parent;
    // a connection's expression sits inside property/sequence wrappers
    while (p && (p->kind == SyntaxKind::ParenthesizedExpression || p->kind == SyntaxKind::SimpleSequenceExpr ||
                 p->kind == SyntaxKind::SimplePropertyExpr)) {
        cur = p;
        p = p->parent;
    }
    if (!p || (p->kind != SyntaxKind::NamedPortConnection && p->kind != SyntaxKind::OrderedPortConnection))
        return {};
    ConnectionDirection out{true, std::nullopt};
    const SyntaxNode* conn = p;
    const SyntaxNode* inst = conn->parent;
    while (inst && inst->kind != SyntaxKind::HierarchicalInstance)
        inst = inst->parent;
    const SyntaxNode* instantiation = inst ? inst->parent : nullptr;
    while (instantiation && instantiation->kind != SyntaxKind::HierarchyInstantiation)
        instantiation = instantiation->parent;
    if (!inst || !instantiation || !ports)
        return out;
    auto def = ports->find(std::string(instantiation->as<HierarchyInstantiationSyntax>().type.valueText()));
    if (def == ports->end())
        return out;
    const auto& list = def->second;
    if (conn->kind == SyntaxKind::NamedPortConnection) {
        std::string name{conn->as<NamedPortConnectionSyntax>().name.valueText()};
        for (const auto& [port, dir] : list)
            if (port == name)
                out.dir = dir;
        return out;
    }
    size_t idx = 0;
    for (auto* c : inst->as<HierarchicalInstanceSyntax>().connections) {
        if (c == conn) {
            if (idx < list.size())
                out.dir = list[idx].second;
            return out;
        }
        ++idx;
    }
    return out;
}

// True when `cur` is the whole expression of a port connection whose port is not
// an input. The connection's direction is the child's, so it comes from `ports`
// (PortDirections); a connection that cannot be resolved counts as a write.
static bool isOutputConnection(const SyntaxNode* cur, const PortDirections* ports) {
    auto c = connectionDirection(cur, ports);
    return c.isConnection && c.dir != "in";
}

// True when this identifier sits in a write position -- the LHS of any
// assignment, or a connection to an instance's output/inout port -- climbing out
// of enclosing concatenations/streams first ({a, x} = ..., .y({a, x})). Such
// occurrences must not be substituted with a constant or redirected onto a
// read-side companion: the child's port would drive the companion (a second
// driver) and leave the original undriven.
static bool isAssignmentWriteTarget(const SyntaxNode& node, const PortDirections* ports) {
    const SyntaxNode* cur = &node;
    const SyntaxNode* parent = node.parent;
    while (parent && (parent->kind == SyntaxKind::ConcatenationExpression ||
                      parent->kind == SyntaxKind::StreamingConcatenationExpression)) {
        cur = parent;
        parent = parent->parent;
    }
    if (auto* bin = parent ? parent->as_if<BinaryExpressionSyntax>() : nullptr)
        return SyntaxFacts::isAssignmentOperator(bin->kind) &&
               static_cast<const SyntaxNode*>(bin->left) == cur;
    return isOutputConnection(cur, ports);
}

namespace {
// A write that covers a narrowed dimension below the ones it selects (`pk = v`
// with pk's inner dimension narrowed) is truncated as a whole flattened vector,
// so every element takes other bits than before; the companion, keeping the
// original declaration, does not. Writing element by element (`pk[1] = v`)
// truncates each element by itself and is fine.
template<typename Sig>
bool reshapingWrite(const Sig& sig, size_t packedSelected) {
    for (size_t d = packedSelected + 1; d < sig.narrowed.size(); ++d)
        if (sig.narrowed[d])
            return true;
    return false;
}
} // namespace

// A use of a signal that reads its value: not a write target (any assignment
// LHS, an output/inout connection), not the operand of ++/--, and not inside an
// event control, where padding would only restate the sensitivity.
static bool isNarrowedRead(const SyntaxNode& node, const PortDirections* ports) {
    if (isAssignmentWriteTarget(node, ports))
        return false;
    const SyntaxNode* p = node.parent;
    if (p && (p->kind == SyntaxKind::PostincrementExpression || p->kind == SyntaxKind::PostdecrementExpression ||
              p->kind == SyntaxKind::UnaryPreincrementExpression ||
              p->kind == SyntaxKind::UnaryPredecrementExpression))
        return false;
    while (p && ExpressionSyntax::isKind(p->kind))
        p = p->parent;
    return !(p && p->kind == SyntaxKind::SignalEventExpression);
}

bool Papercutter::readsForcedSignal(const SyntaxNode& node) const {
    if (node.kind == SyntaxKind::IdentifierName) {
        const auto& id = node.as<IdentifierNameSyntax>();
        if (constForceActive.contains(std::string(id.identifier.valueText())) &&
            !isAssignmentWriteTarget(id, &portDirections))
            return true;
    }
    for (size_t i = 0; i < node.getChildCount(); ++i)
        if (auto* ch = node.childNode(i); ch && readsForcedSignal(*ch))
            return true;
    return false;
}

void Papercutter::applyConstPriority() {
    std::erase_if(binopNodesToChange, [&](const auto& kv) {
        const auto* dropped = kv.second ? kv.first->right.get() : kv.first->left.get();
        return readsForcedSignal(*dropped);
    });
    // Ternary and if cuts keep priority (see constPriority).
    std::erase_if(caseNodesToChange, [&](const auto& kv) { return readsForcedSignal(*kv.first->expr); });
}

// The token that follows `node` in its tree (an invalid Token at the very end).
// Read from the tree, not the source buffer: a tree a cut already rewrote holds
// tokens whose locations no longer say what follows them.
static Token tokenAfter(const SyntaxNode& node) {
    const SyntaxNode* cur = &node;
    for (const SyntaxNode* p = cur->parent; p; cur = p, p = p->parent) {
        size_t n = p->getChildCount(), i = 0;
        while (i < n && p->childNode(i) != cur)
            ++i;
        if (i == n)
            throw std::logic_error("tokenAfter: a node is not among its parent's children");
        for (++i; i < n; ++i) {
            if (auto* c = p->childNode(i)) {
                if (auto t = c->getFirstToken())
                    return t;
            } else if (auto t = p->childToken(i)) {
                return t;
            }
        }
    }
    return Token();
}

// A literal put where `node` was, as written, would run into the next token:
// `x[3]? a : b` with x[3] read as zero gives `1'b0? a : b`, which lexes as the
// one literal `1'b0?` (`?` is a binary digit) and does not parse. Then it is
// parenthesized; otherwise left bare, so no other cut's text changes.
static std::string literalInPlaceOf(const SyntaxNode& node, const std::string& lit) {
    Token t = tokenAfter(node);
    if (!t || !t.trivia().empty() || t.rawText().empty())
        return lit;
    char c = t.rawText()[0];
    bool joins = std::isalnum(static_cast<unsigned char>(c)) || c == '_' || c == '?' || c == '$' || c == '\'';
    return joins ? "(" + lit + ")" : lit;
}

void Papercutter::handle(const IdentifierNameSyntax& node) {
    // Const-force substitutes matching reads with a 1-bit literal (the declaration
    // and its driver stay intact), in either bit-shrink mode. It once ran only in
    // narrow mode, so under --shrink-with-intermediate (always on for cegis-comb)
    // every force-const cut came out identical to the source.
    if (!constForceActive.empty()) {
        auto it = constForceActive.find(std::string(node.identifier.valueText()));
        if (it != constForceActive.end() && !isAssignmentWriteTarget(node, &portDirections)) {
            if (constReadLog)
                constReadLog->emplace_back(it->first, &node);
            std::string lit = literalInPlaceOf(node, it->second ? "1'b1" : "1'b0");
            if (lit.front() == '(') {
                std::string trivia;
                for (const auto& t : node.identifier.trivia())
                    trivia += t.getRawText();
                this->replace(node, parse(trivia + lit));
            } else {
                this->replace(node, makeIntLiteral(persistString(alloc, lit), node.identifier.trivia()));
            }
            return;
        }
    }
    // Narrow mode reads a narrowed signal as the companion's value: its declared
    // width, the dropped bits filled (see NarrowedSignal::readTemplate). Writes are
    // left alone; an assignment truncates to the narrowed declaration by itself --
    // except inside an LHS concatenation, where the narrower operand shifts every
    // operand to its left, which the companion does not do.
    if (!shrinkWithIntermediate) {
        std::string name{node.identifier.valueText()};
        auto it = narrowedSignals.find(name);
        if (it != narrowedSignals.end() && !(node.parent && (node.parent->kind == SyntaxKind::ScopedName ||
                                                             node.parent->kind == SyntaxKind::MemberAccessExpression))) {
            const auto& sig = it->second;
            if (isNarrowedRead(node, &portDirections)) {
                if (sig.readTemplate && sig.numUnpacked == 0) {
                    replaceWithNarrowedRead(node, name, sig);
                    return;
                }
                narrowGapsList.push_back("read: " + name);
            } else if (node.parent && node.parent->kind == SyntaxKind::ConcatenationExpression) {
                narrowGapsList.push_back("concatenation write: " + name);
            } else if (sig.numUnpacked == 0 && reshapingWrite(sig, 0)) {
                narrowGapsList.push_back("inner-dimension write: " + name);
            }
        }
        visitDefault(node);
        return;
    }
    // The companion carries the READ value; the original keeps its driver. Every
    // write counts -- any assignment operator, `<=` included, and an instance
    // output connection -- exactly as BitMuxer decides it, so this cut is the
    // rewrite the mux models. Checking only `=` redirected `r[3] <= b` onto the
    // companion (vtr__multiclock_reader_writer under cegis-comb).
    if (isAssignmentWriteTarget(node, &portDirections)) {
        return;
    }

    if (nodesToShrink.contains(std::string(node.identifier.valueText()))) {
        replaceToken(node, 0, makeId(persistString(alloc, std::string(node.identifier.valueText()) + "_papercuts")),
                     true);
    }
}

void Papercutter::handle(const IdentifierSelectNameSyntax& node) {
    // Narrow mode never renames reads; identifier redirection is wire-mode only.
    // It does fix up constant selects into the bits a shrink dropped. Descend
    // anyway so cuts nested in select-index expressions are still reached.
    if (!shrinkWithIntermediate) {
        std::string name{node.identifier.valueText()};
        auto it = narrowedSignals.find(name);
        if (it != narrowedSignals.end() && !(node.parent && (node.parent->kind == SyntaxKind::ScopedName ||
                                                             node.parent->kind == SyntaxKind::MemberAccessExpression))) {
            const auto& sig = it->second;
            const auto& sels = node.selectors;
            bool read = isNarrowedRead(node, &portDirections);
            if (sels.size() <= sig.numUnpacked) {
                // An element of an unpacked array reads as the companion's element.
                if (read && sels.size() == sig.numUnpacked && sig.readTemplate) {
                    replaceWithNarrowedRead(node, trimWs(std::string(node.toString())), sig);
                    return;
                }
                if (read)
                    narrowGapsList.push_back("read: " + name);
                else if (node.parent && node.parent->kind == SyntaxKind::ConcatenationExpression)
                    narrowGapsList.push_back("concatenation write: " + name);
                else if (reshapingWrite(sig, 0))
                    narrowGapsList.push_back("inner-dimension write: " + name);
            } else if (read) {
                // A packed select. A constant one is rewritten below with zeros for
                // the dropped bits, which is the companion's value except where the
                // companion sign-fills (a signed outermost cut); a variable one into
                // a narrowed dimension reads X past the new bound where the
                // companion reads the fill.
                for (size_t d = 0; d + sig.numUnpacked < sels.size() && d < sig.narrowed.size(); ++d) {
                    if (!sig.narrowed[d])
                        continue;
                    auto* sel = sels[sig.numUnpacked + d]->selector;
                    bool constant = false;
                    int hi = 0;
                    if (auto* bit = sel ? sel->as_if<BitSelectSyntax>() : nullptr) {
                        auto i = literalIndexOf(bit->expr, &constIndices);
                        constant = i.has_value();
                        hi = i.value_or(0);
                    } else if (sel && sel->kind == SyntaxKind::SimpleRangeSelect) {
                        auto& r = sel->as<RangeSelectSyntax>();
                        auto a = literalIndexOf(r.left, &constIndices), b = literalIndexOf(r.right, &constIndices);
                        constant = a && b;
                        hi = constant ? std::max(*a, *b) : 0;
                    }
                    if (!constant)
                        narrowGapsList.push_back("variable select: " + name);
                    else if (sig.isSigned && d == 0)
                        narrowGapsList.push_back("signed select: " + name);
                    else if (d < sig.symbolic.size() && sig.symbolic[d] && sig.newDims[d] && sig.origDims[d] &&
                             sig.origDims[d]->first >= sig.origDims[d]->second &&
                             hi > std::max(sig.newDims[d]->first, sig.newDims[d]->second))
                        // Into the bits the NARROWEST instance drops, at a descending
                        // range's symbolic top: zero-filled by its width, where a wider
                        // instance keeps them. (An ascending one drops at its literal
                        // left end, the same indices in every instance.)
                        narrowGapsList.push_back("symbolic select: " + name);
                }
            } else if (node.parent && node.parent->kind == SyntaxKind::ConcatenationExpression) {
                narrowGapsList.push_back("concatenation write: " + name);
            } else if (reshapingWrite(sig, sels.size() - sig.numUnpacked)) {
                narrowGapsList.push_back("inner-dimension write: " + name);
            }
            rewriteNarrowedSelect(node, sig);
        }
        visitDefault(node);
        return;
    }
    // The companion carries the READ value; the original keeps its driver. Every
    // write counts -- any assignment operator, `<=` included, and an instance
    // output connection -- exactly as BitMuxer decides it, so this cut is the
    // rewrite the mux models. Checking only `=` redirected `r[3] <= b` onto the
    // companion (vtr__multiclock_reader_writer under cegis-comb).
    if (isAssignmentWriteTarget(node, &portDirections)) {
        return;
    }

    if (nodesToShrink.contains(std::string(node.identifier.valueText()))) {
        replaceToken(node, 0, makeId(persistString(alloc, std::string(node.identifier.valueText()) + "_papercuts")),
                     true);
    }
}

void Papercutter::handle(const SyntaxNode& node) {
    // Check to see if this is the left side of a declaration
    if (node.parent && node.parent->kind == SyntaxKind::AssignmentExpression &&
        &node == node.parent->as<BinaryExpressionSyntax>().left) {
        return; // If it is, we don't want to replace it
    }
    visitDefault(node);
}

void Papercutter::handle(const ConditionalExpressionSyntax& node) {
    if (ternaryNodesToChange.contains(&node)) {
        auto replacement = ternaryNodesToChange[&node] ? node.left : node.right;
        this->replace(node, *replacement);
    }
    visitDefault(node);
}

void Papercutter::handle(const ConditionalStatementSyntax& node) {
    if (ifNodesToChange.contains(&node)) {
        if (!ifNodesToChange[&node]) {
            if (node.elseClause == nullptr) {
                // Nothing runs: an empty `begin end`. Not remove(): that only works
                // on a list element, and an `if` can also fill a single-statement
                // slot (`else if`, a bare always body, a bare then-branch), where
                // removing it leaves a null child. Not `;` either: a label on it is
                // illegal, and a block keeps the if's label and attributes.
                Token head = node.uniqueOrPriority ? node.uniqueOrPriority : node.ifKeyword;
                this->replace(node, factory.blockStatement(
                                        SyntaxKind::SequentialBlockStatement, node.label, node.attributes,
                                        makeToken(TokenKind::BeginKeyword, "begin", head.trivia()), nullptr,
                                        SyntaxList<SyntaxNode>{}, makeToken(TokenKind::EndKeyword, "end", spaced()),
                                        nullptr));
            }
            else {
                auto replacement = node.elseClause->clause;
                this->replace(node, *replacement);
            }
        }
        else {
            auto replacement = node.statement;
            this->replace(node, *replacement);
        }
    }
    this->visitDefault(node);
}

void Papercutter::handle(const CaseStatementSyntax& node) {
    if (caseNodesToChange.contains(&node)) {
        for (size_t idx : caseNodesToChange[&node]) {
            this->remove(*node.items[idx]);
        }
    }
    this->visitDefault(node);
}

// A read of a narrowed signal (`x`, or `a[i]` of an unpacked array) becomes the
// companion's value: NarrowedSignal::readTemplate with `@@` standing for the
// operand. It is the declared width again, so the read means what it meant
// before the cut in every context, with the dropped bits filled as the companion
// fills them. That also writes out the extension a bare connection to an input
// port relied on, which Fusion Compiler needs: it folds a [0:0] net driven only
// by a constant into a scalar and then refuses to link it to a bus port
// (LNK-042, rs_decoder). The replacement is visited again, and every select in
// it is in range of the narrowed declaration, so nothing is rewritten twice.
void Papercutter::replaceWithNarrowedRead(const SyntaxNode& node, const std::string& operand,
                                          const NarrowedSignal& sig) {
    std::string text = *sig.readTemplate;
    for (size_t pos = 0; (pos = text.find("@@", pos)) != std::string::npos; pos += operand.size())
        text.replace(pos, 2, operand);
    std::string trivia;
    for (const auto& t : node.getFirstToken().trivia())
        trivia += t.getRawText();
    replace(node, parse(trivia + text));
}

// A narrowed declaration drops the high indices of a packed dimension, but a
// constant select written against the original range (`x[3:0]`, `x[3]`) still
// names them, which the formal tool rejects as out of range. Give the dropped bits
// the same meaning a narrowed bare `x` has: they read as 0 and writes to them are
// discarded. Concretely, for the select on a narrowed dimension:
//   read,  entirely dropped  -> a zero of the select's original width
//   read,  partly dropped    -> the kept part, zero-padded back to its width
//   write, partly dropped    -> clamped to the kept part (an assignment truncates)
//   write, entirely dropped  -> the statement/continuous assign is removed
// Anything else (non-constant or indexed `+:` selects, writes inside an LHS
// concatenation, ...) is left alone; a cut whose source is then still illegal
// simply fails its check as before.
void Papercutter::rewriteNarrowedSelect(const IdentifierSelectNameSyntax& node, const NarrowedSignal& sig) {
    const auto& sels = node.selectors;
    if (sels.size() <= sig.numUnpacked)
        return; // no packed dimension is selected
    size_t lastDim = sels.size() - 1 - sig.numUnpacked;
    if (lastDim >= sig.origDims.size())
        return;

    enum { Keep, Clamp, Dead } action = Keep;
    std::pair<int, int> clamped; // the kept part of the last selector, in its orientation
    bool padFirst = true; // the dropped bits were the selector's left (most significant) end
    for (size_t d = 0; d <= lastDim; ++d) {
        if (!sig.narrowed[d])
            continue;
        if (!sig.newDims[d] || !sig.origDims[d])
            return; // symbolic dimension: indices can't be compared
        // A cut drops the left (MSB) end: the indices above the kept ones for a
        // descending dimension, below them for an ascending one.
        int keptHi = std::max(sig.newDims[d]->first, sig.newDims[d]->second);
        int keptLo = std::min(sig.newDims[d]->first, sig.newDims[d]->second);
        bool dropHigh = sig.origDims[d]->first >= sig.origDims[d]->second;
        auto* selector = sels[sig.numUnpacked + d]->selector;
        if (!selector)
            return;
        int hi, lo;
        bool descending = true;
        if (auto* bit = selector->as_if<BitSelectSyntax>()) {
            auto i = literalIndexOf(bit->expr, &constIndices);
            if (!i)
                return;
            hi = lo = *i;
        } else if (selector->kind == SyntaxKind::SimpleRangeSelect) {
            auto& rsel = selector->as<RangeSelectSyntax>();
            auto a = literalIndexOf(rsel.left, &constIndices), b = literalIndexOf(rsel.right, &constIndices);
            if (!a || !b)
                return;
            hi = std::max(*a, *b);
            lo = std::min(*a, *b);
            descending = *a >= *b;
        } else {
            return;
        }
        if (dropHigh ? lo > keptHi : hi < keptLo) {
            action = Dead;
            break;
        }
        if (dropHigh ? hi > keptHi : lo < keptLo) {
            if (d != lastDim)
                return; // clamping a non-final select would reshape what follows it
            action = Clamp;
            int a = dropHigh ? keptHi : hi, b = dropHigh ? lo : keptLo; // the kept part, high to low
            clamped = descending ? std::make_pair(a, b) : std::make_pair(b, a);
            // The selector's left index is its MSB: the pad goes there if the dropped
            // indices are on that side.
            padFirst = descending == dropHigh;
        }
    }
    if (action == Keep)
        return;

    // Width of the last selector and of every packed dimension below it, as the
    // expression had originally (what its context was sized against).
    int selWidth = 1;
    auto* last = sels.back()->selector;
    if (last && last->kind == SyntaxKind::SimpleRangeSelect) {
        auto& rsel = last->as<RangeSelectSyntax>();
        auto a = literalIndexOf(rsel.left, &constIndices), b = literalIndexOf(rsel.right, &constIndices);
        if (!a || !b)
            return;
        selWidth = std::abs(*a - *b) + 1;
    } else if (!last || !last->as_if<BitSelectSyntax>()) {
        return;
    }
    int innerWidth = 1;
    for (size_t d = lastDim + 1; d < sig.origDims.size(); ++d) {
        if (!sig.origDims[d] || (action == Clamp && sig.narrowed[d]))
            return; // unknown width, or the padding would not be a contiguous high slice
        innerWidth *= std::abs(sig.origDims[d]->first - sig.origDims[d]->second) + 1;
    }

    std::string trivia;
    for (const auto& t : node.getFirstToken().trivia())
        trivia += t.getRawText();
    std::string clampedText;
    if (action == Clamp) {
        clampedText = std::string(node.identifier.valueText());
        for (size_t k = 0; k + 1 < sels.size(); ++k)
            clampedText += trimWs(std::string(sels[k]->toString()));
        clampedText += "[" + std::to_string(clamped.first) + ":" + std::to_string(clamped.second) + "]";
    }

    if (isAssignmentWriteTarget(node, &portDirections)) {
        auto* bin = node.parent ? node.parent->as_if<BinaryExpressionSyntax>() : nullptr;
        bool directLhs = bin && static_cast<const SyntaxNode*>(bin->left) == &node;
        const SyntaxNode* conn = node.parent;
        while (conn && (conn->kind == SyntaxKind::SimpleSequenceExpr || conn->kind == SyntaxKind::SimplePropertyExpr))
            conn = conn->parent;
        bool directPort = conn && (conn->kind == SyntaxKind::NamedPortConnection ||
                                   conn->kind == SyntaxKind::OrderedPortConnection);
        if (action == Clamp && (directLhs || directPort)) {
            replace(node, parse(trivia + clampedText));
        } else if (action == Dead && directPort) {
            // An output port that only drives dropped bits: leave it unconnected,
            // `u(a, , c)` or `.o()`, so the write goes nowhere. The common case in
            // --in-situ sources, whose instances keep positional port lists.
            if (auto* named = conn->as_if<NamedPortConnectionSyntax>()) {
                replace(*conn, factory.namedPortConnection(named->attributes, named->dot, named->name,
                                                           named->openParen, nullptr, named->closeParen));
            } else {
                auto& ordered = conn->as<OrderedPortConnectionSyntax>();
                replace(*conn, factory.emptyPortConnection(ordered.attributes, Token()));
            }
        } else if (action == Dead && directLhs) {
            const SyntaxNode* stmtNode = bin->parent;
            if (auto* stmt = stmtNode ? stmtNode->as_if<ExpressionStatementSyntax>() : nullptr) {
                // An empty block, as for an if cut with nothing left to run: it
                // fills any statement slot and keeps the label and attributes.
                replace(*stmt, factory.blockStatement(
                                   SyntaxKind::SequentialBlockStatement, stmt->label, stmt->attributes,
                                   makeToken(TokenKind::BeginKeyword, "begin", stmt->getFirstToken().trivia()),
                                   nullptr, SyntaxList<SyntaxNode>{},
                                   makeToken(TokenKind::EndKeyword, "end", spaced()), nullptr));
            } else if (auto* ca = stmtNode ? stmtNode->as_if<ContinuousAssignSyntax>() : nullptr) {
                if (ca->assignments.size() == 1)
                    remove(*ca);
            }
        }
        return;
    }

    int width = selWidth * innerWidth;
    if (action == Dead) {
        std::string lit = literalInPlaceOf(node, std::to_string(width) + "'b0");
        if (lit.front() == '(')
            replace(node, parse(trivia + lit));
        else
            replace(node, makeIntLiteral(persistString(alloc, lit), node.getFirstToken().trivia()));
        return;
    }
    int keptWidth = (std::abs(clamped.first - clamped.second) + 1) * innerWidth;
    std::string pad = std::to_string(width - keptWidth) + "'b0";
    replace(node, parse(trivia + "{" + (padFirst ? pad + ", " + clampedText : clampedText + ", " + pad) + "}"));
}

} // namespace papercuts