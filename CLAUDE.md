# papercuts

Finds redundant RTL. Papercuts enumerates candidate rewrites of a SystemVerilog
design ("cuts"), proves each one formally equivalent to the original with a
sequential equivalence checker, and combines the cuts that pass, repairing the
set where they conflict. Two purposes, both live: measuring how much of a design
is redundant (research), and actually shrinking it (area reduction).

The README describes an older, smaller version of the tool. Trust this file and
the source over it.

## Layout

    cpp/src/papercuts.cpp        all cut + mux rewriting (~2k lines, the core)
    cpp/include/papercuts/       PapercutsRewriter CRTP base, all visitor classes
    cpp/bindings/bindings.cpp    nanobind surface -> papercuts.pypercuts
    python/papercuts/__main__.py CLI + pipeline driver
    python/papercuts/elaborator.py  re-emit SV from a live slang elaboration
    python/papercuts/deadcode.py    dead signal/bit/decl pruning
    python/papercuts/ec.py          equivalence-check orchestration
    python/papercuts/repair.py      final check of all proven cuts, repair, chain proofs
    python/papercuts/subset.py      subset closure: every subset of the kept cuts is valid
    python/papercuts/manifest.py    the mux manifest: what -m inserted, for external consumers
    python/papercuts/backends/      FV backends (jasper.py is the only one)
    python/papercuts/cegis/         cut selection by CEGIS, combinational spec (see below)
    python/papercuts/chipper.py     source splitting / $unit handling
    python/papercuts/status.py      live status file for in-progress runs

`concretizer.py`, `astdump.py`, and `stdump.py` are unreferenced. `concretizer.py`
imports `papercuts.pc_core`, which no longer exists — it is stale, not merely
unused. Don't extend them without checking whether they should just be deleted.

## Build and test

    cmake --build build-release -j 8              # incremental
    .venv/bin/python python/papercuts/tests/run_tests.py

`build-release/` (Release) is the tree the working `.so` files come from.
`build/` is configured with the Sanitize preset (Debug, ASAN+UBSAN): it also
writes into `python/`, and an ASAN-linked module does not import in a plain
Python (pyslang's stub step fails on `__asan_option_detect_stack_use_after_return`).
Use it only deliberately. Both presets in CMakePresets.json name `build` as the
binary dir; `build-release` was configured by hand.

The suite is a plain runner, not pytest: each `test_*.py` exposes `run()` and
raises on failure. Every test must pass (`PASSED: N/N`); the count grows as
tests are added, so don't treat a specific number as the target.

### Dev environment

There is no editable install and there are no symlinks. One line in
site-packages puts the source tree on the path:

    site-packages/papercuts-dev.pth   ->  /usr/scratch/emiller76/rewriting/papercuts/python

so `import papercuts` and `import pyslang` both resolve into `python/`. The build
writes the compiled pieces there itself: `pypercuts.abi3.so` straight into
`python/papercuts/` (`LIBRARY_OUTPUT_DIRECTORY`), and the whole `python/pyslang/`
package (`__init__.py`, `pyslang.abi3.so` imported as `pyslang.pyslang`, stubs),
which `copy_pyslang` deletes and re-creates on every build. `cmake --build build-release`
+ restarting the process is the whole C++ loop; `.py` edits are live.

**Don't `pip install -e .`** scikit-build-core's editable mode installs an import
hook at the front of `sys.meta_path` with a fixed module-to-file map. It shadows
the `.pth`, survives rebuilds, and once the files it names change it breaks every
import of `pyslang` -- including nanobind's stub generator mid-build ("cannot
open shared object file"). If one sneaks back in: `pip uninstall -y papercuts`
and re-create the `.pth`. The venv also needs `nanobind` and `nanobind-backend`
(build: stub generation; runtime: both extensions use nanobind's split-mode
runtime).

`pypercuts` statically links slang; `pyslang` carries its own copy. They must
come from the same build and the same nanobind, or `SyntaxTree` objects crossing
between them are mismatched. The build guarantees both; don't mix in a pyslang
from anywhere else (e.g. PyPI).

slang is a fork, pinned by SHA in CMakeLists.txt: github.com/ilthraim/slang,
branch `papercuts` @ 3ceae7d (tag `papercuts-2026-09`) = upstream baf26c1 plus two
commits, each with a test: `resolveReplacement` (see mux invariant 3) and an
`ASTContext(Symbol)` binding overload (see Gotchas). The fork's `master` mirrors
upstream untouched. To bump: rebase `papercuts` onto a newer upstream commit,
tag the result `papercuts-<date>`, pin that SHA. Never move or delete a pin tag
-- it is the only thing keeping an old pin's commits alive on GitHub. Don't bump
casually: the last bump (346 upstream commits, pybind11 -> nanobind, syntax lists
no longer nodes) needed code changes on both the C++ and Python sides.

## Pipeline

Elaborate (unroll generates, resolve params, flatten, concretize) -> optional
dead-code prune -> FV gate proving the elaborated design still equals the
original -> optional mux insertion -> enumerate cuts -> check each cut ->
combine every proven cut -> final check of the whole combined design ->
repair and/or chain proof as needed. Stages are traceable from the
`status(...)` calls in `__main__.py`.

### Final check, repair, chain (`repair.py`, `--method fv`)

This is what the paper describes (Implementation, Repair and Chain Proofs);
keep the two in step. There are no per-module consolidated checks any more:
each cut is proven with every other module golden, so only the whole-design
check covers cuts together.
- Every check here compares against the elaborated design (`concrete_sources`,
  proven equal to the original by the gate), never against the original
  directly, so no renames are needed. All run under the `-j` semaphore with
  `stop_at_first_cex`.
- Final check of all proven cuts, limit `--fv-time-limit`. Proven: done.
- Counterexample: repair. `ddmin` shrinks the failing set to a minimal conflict
  (a round's subsets checked at once, first failing one in order taken, so the
  result is sequential ddmin's); `hitting_set` (z3) picks the fewest cuts
  meeting every conflict; the rest is checked whole again. Only a cex ever makes
  a conflict; a timeout counts as not failing.
- No verdict (repaired or not): `chain`. Slow cuts (own check > `--chain-slow-cut`)
  first, one per group; the rest in groups of `--chain-group-size`. Step i checks
  S(i-1) (a lib dir under `outputs/final/libs/`) against S(i); all steps run at
  once. A group not proven is halved; a single cut gets max(900, 3x own time),
  one retry at max(3600, 2x that), then is DROPPED, which changes every later
  step's start. A single cut with a cex, once every earlier step is proven,
  becomes a conflict (ddmin over the cuts before it, that cut pinned) and the
  repair loop continues. Without `--fv-time-limit` the chain never runs.
- Each cut the repair dropped is added back alone to the final set (a step check
  against it) to show whether dropping it was needed.
- Checks are memoized by both sides' text and in-flight checks are joined, so a
  chain rerun after a new conflict only redoes steps whose start or end moved.
  Nothing is cancelled (cancelling would orphan Jasper); `finalize` drains every
  running check before it returns.
- "error"/"unmapped" from any of these checks is fatal (`FinalCheckError`).
- Outputs: `consolidated_sources/` holds the FINAL (kept) design,
  `final_check.json` the kept/dropped cuts, conflicts, add-backs and proof;
  results.jsonl rows have phase `final`. `scripts/repair_cuts.py` is the older
  standalone version, which repairs an existing run's `outputs/` and is kept
  for that.

### Subset closure (`subset.py`, `--subset-closure`)

The final check proves the kept (repaired) set valid as a whole. A
design-space search over the cuts (turning any of them on or off) needs every
SUBSET valid too. That is a different claim: a cut can be right only beside
another. `--subset-closure` (off by default) runs as the last phase, after the
final check, on the kept set:
- The kept cuts are muxed (`build_muxed`, bit-shrinks at their final amounts)
  into `outputs/subset/`. Each select becomes a no-reset `p <= p` register: a
  free constant, so one SEC proof covers every on/off setting at once.
- A free select whose value reaches a register's reset value, or that gives a
  register a fixed start the original leaves random, hides a mismatch from
  Jasper's reset analysis. Such selects are PINNED (tied to a constant). A
  Yosys+slang structural filter (reset held active) finds the candidates; a
  setup-only scan from nothing pinned, to a fixed point, finds the ones to pin.
- Chain drop: step 0 proves the elaborated design == pinned cuts at 1, the rest
  off; step k frees the next group (`--chain-group-size`, `--chain-group-limit`).
  A group not proven is halved. A single select not proven within
  `--chain-retry-limit` is a candidate, and per round only the EARLIEST
  candidate is dropped (later ones may fail because of it).
- pin-0: the same with the pinned cuts at 0 (a scan, then one check
  pin-1 version == pin-0 version). Pinned cuts go on or off TOGETHER; mixed
  subsets of them are not certified.
- Engines: scans and groups run at `--jasper-engines`; step 0, single selects
  and the pin-0 check run UNCAPPED, two at a time. Under a cap Jasper's proof
  strategy drops engines (WPF015), and nussinov's step 0 proved or timed out at
  random on identical input (3 s uncapped).
- Errors, never fallbacks: step 0 or the pin-0 check not proven, a pin-0 scan
  find, "error"/"unmapped", or a proof leaning on a pairing it should not (a
  shared select left unmapped, an imp reset_x no base run explains).
- A kept cut with no select: an identity one (mux invariant 10) is kept free
  without a select (`"identity": true` in `kept`, `"select": null`); any other
  (the muxer cannot vary it: an unpacked array read whole, say) is dropped
  before the closure starts and listed under `unmuxable` (user decision
  2026-12-13; making those muxable is open).
- `consolidated_sources/` stays the full kept set; the result is only in
  `outputs/subset_closure.json` (pinned/kept/dropped with module, index, type,
  line, select), plus a closure column in `papercuts.log`.
- `--subset-closure-from DIR` reruns only the closure on an earlier run's
  `final_check.json`, with that run's arguments: the elaborated design must be
  identical (the gate is carried over), and DIR must not be `./outputs`. Every
  kept index must also name the same cut (type, line) as in that run
  (`final_check.json` "kept_cuts", written since 2026-12-16, else that run's
  `papercuts.results.jsonl`): a papercuts change can renumber cuts on identical
  text (302e982 did, for force-const), and the closure would then certify cuts that
  run never checked. A mismatch or a missing record is an error, not a remap.
  test_resume_numbering.py.
- Needs `-e`, `--method fv`, the jg backend, `--clock`, `--reset` as a signal
  or its negation, and yosys with the slang plugin.
- In situ (`--in-situ`) the golden side is the original split into `orig/`, step 0
  compares against it directly (there is no gate), and `--subset-closure-from`
  compares `orig/` instead of `concrete_sources/`. Nothing assumes the elaborator's
  printing: `set_selects` edits the muxed top by pyslang source offsets (ANSI or
  non-ANSI, the body `input wire pc_sel...;` removed, the hold registers' always
  blocks last, after the clock's declaration), and the structural filter's wrapper
  takes the top's port widths from Yosys at default parameters
  (`top_ports_yosys`). One child definition holds the cuts of every instance, so
  the structural filter can find more candidates than elaborated (a cut in a
  reset branch and one in its else branch, test_subset_closure.py). In situ was
  validated with Jasper on 2026-12-14 (rewriting repo, `runs/subset_closure/insitu`).
  On 8 designs with proven cuts, every closure was certified (1 unmuxable drop, in
  qnr). Random kept subsets were written as cutter text and checked whole against
  `orig/`: 80/80 proved. Each negative control gave a cex.
- Tests: `test_subset_closure.py` (no Jasper: fake checker, structural toy);
  `test_subset_closure_jasper.py` runs only with `PAPERCUTS_JASPER_TESTS=1`.
  Validated against the research prototype on 7 designs (rewriting repo,
  `runs/subset_closure/validate.py`): identical pinned/kept/dropped.

The FV gate is the backstop for the whole elaboration front end: elaboration and
pruning are allowed to be aggressive because the gate proves the result
equivalent on every run. Keep it that way — don't add an elaboration step that
bypasses it.

## FV backends

The pipeline talks to a formal tool only through `ECBackend` (`backends/base.py`)
and a tool-neutral `Run` (`utils.py`). Keep Jasper syntax out of both:
- Each side is a `Design`: top, a library dir with one `<definition>.sv` per
  definition, and override files that win over the library at every depth.
  The backend resolves the files itself (Jasper uses `-y`). No `is_top`, no paths
  pointing at a particular tool.
- `Run.renames` holds `Rename(kind, golden, candidate)` from `elaborator.gate_renames`.
  `ec.jasper_map_script` turns it into `check_sec` Tcl.
- Clocks are a LIST everywhere (`utils.clock_list`): `--clock` repeats, the backend
  holds `clock: list[str]`, Jasper gets one `clock c1 c2` (same rate, in phase) in
  both scripts, and the manifest (version 2) records the list. Declare every clock:
  an undeclared one is a plain input that toggles at most every other cycle, and
  cuts on its logic proved wrongly (rs_decoder clock2, ssp_uart). A bare string is
  one clock (old callers and saved configs pass one), never iterated.
- Limits are `time_limit_s` (`--fv-time-limit`) and `stop_at_first_cex`.
  Tool-specific flags belong in the backend's `add_cli_args`
  (`--jasper-bbox-array`, `--jasper-engines`).
- A backend implements `_check` / `_check_from_power_up` and returns one of
  `utils.VERDICTS`. `ECBackend.check` records it, so only `proven` is valid,
  and a verdict outside the vocabulary raises.
- `ec.jasper_args` maps a `Run` to the script's positional arguments. It
  refuses any shape the script cannot express: overrides on the golden side,
  different libraries, or more than one override. `test_jasper_args.py` pins
  that mapping for every kind of check the pipeline makes.
- Both compile contexts run `elaborate -top <top>` (argument 12). Never let
  Jasper infer the top: it takes the first uninstantiated module, and an
  in-situ joint file keeps modules the top never instantiates (ch_intrinsics
  elaborated `DFF` as the spec top and errored).

## Cuts

Six families, `CUT_FAMILIES` in `__main__.py`:

    bitshrink, ternary, if, case, binop, force-const

**No cut in an elaboration-time constant expression** (`ConstantContexts`, used by
every collector, so cutter and muxer agree): parameter values (port list,
localparam, `#(...)` override, defparam), declaration dimensions and enum values,
generate if/case conditions and case-generate items, loop-generate headers,
replication counts, indexed part-select widths (not bases), cast widths, and the
bodies of functions called from any of them (by name, transitively; their locals
are not bit-shrink or force targets either). Only in situ does this remove cuts:
elaboration folds them all. Before 2026-12-13 the in-situ muxed source of 7 of 102
freeze designs did not compile (a select in a localparam, a dimension, a generate
condition, a constant function). `test_constant_contexts.py`.

**The index ordering contract.** `Papercutter::cutInfo()` must emit descriptions
in exactly the order `cutAll()` produces trees, so index `i` means the same cut
everywhere. The order is *not* the `CUT_FAMILIES` order:

    ternary (2/node) -> if (2/node) -> bitshrink (1/packed dim)
      -> case (1/prunable item) -> binop (2/node, 1 for shifts)
      -> force-const (2/signal)

Ternary and if both use even = keep-false, odd = keep-true. `cutWidths()` hard
codes the bitshrink band as `TRCount + IRCount + j`. Anything that changes family
ordering or per-node cut counts has to be changed in `cutInfo`, `cutAll`,
`cutIndex`, `cutWidths`, and the mux base offsets together.

## Mux insertion (`-m`)

Adds `pc_sel<N>` input ports so each cut can be toggled at verification time
instead of materializing a separate source per cut. These invariants, all of them
load-bearing and none obvious from reading a single function:

**1. Selects are 1-to-1 with cut indices.** `pc_sel<i>` toggles cut `i`. The base
offsets in `insertMuxes` come from `Papercutter::cutBands()` on the *original*
tree, with the same configuration the cutter will be given:

    baseTernary=0, baseIf=+ternary, baseBit=+if, baseCase=+bit,
    baseBinop=+case, baseConstForce=+binop

One place decides each band's width, and `insertMuxes` throws if the reserved
select count does not equal `cutCount`. This is not belt-and-braces: when the
muxer counted for itself it disagreed with the cutter over a parameterized
bit-shrink (which the cutter counts and the muxer cannot build, and which the
cutter drops entirely under `--shrink-with-intermediate`), and every select after
that band silently stopped matching its cut index. Pass the cutter's exact
`symbolicRanges` and `shrinkWithIntermediate` to `insert_muxes`, or that
divergence comes straight back. Never recompute an offset from a
partially-rewritten tree either.

**2. One collect-then-rewrite pass, never sequential re-collection.** Every mux
emits `|`, `&`, and `?:` — which are themselves binop and ternary cut targets. A
second collecting pass would count the tool's own output and misalign every
select after it. This is why `ExprMuxer` handles ternary, if, binop, and case in
a single pass rather than one visitor per family.

**3. Build replacements with the factories; never splice a node into its own
replacement.** slang's `resolveReplacement` (the fork's addition, in
`source/syntax/SyntaxRewriter.cpp`) ends with `rep->visit(*this)`, recursing into
the replacement so nested replacements compose correctly. That recursion is what
makes reusing original operand nodes work — and it is also why splicing `node`
verbatim into its own replacement cycles. `ExprMuxer::handle(BinaryExpression)`
rebuilds the operator for exactly this reason.

**4. Re-run `ParentSetter` between passes.** Each rewrite returns a new tree with
stale parent pointers; the next pass needs them. `insertMuxes` calls
`PS.visit(newTree->root())` between ExprMuxer -> BitMuxer -> ConstForceMuxer.
Skipping it produces silently wrong rewrites, not a crash.

**5. Select reservation is unconditional; only validation is gated.** Disabling a
family with `--only-families` still reserves its select indices so the remaining
ones stay aligned. Those selects are inert, not absent.

**6. The muxed copy is renamed.** Every muxed module is written as
`<name><--mux-suffix>` (default `_muxed`), and instantiations of modules that
were also muxed follow the rename (`rename_instance_types`, C++
`InstanceTypeRenamer`). Without this the muxed copy cannot be elaborated beside
the original, which is exactly what an external checker needs to build a miter
of the two. A module that was NOT muxed (excluded, or not a cut target) keeps
its name and is shared by both hierarchies -- it holds no cuts, so the copies
are identical. Renaming happens AFTER `wire_mux_hierarchy`, whose connection map
is keyed by the original child names. `--mux-suffix ''` restores the old
behaviour; a suffix that collides with an existing module name is rejected.

**7. The manifest is the contract, not the naming convention.** `-m` writes
`outputs/mux_manifest.json`: per module, every cut with its index, type, line,
select port and whether a control was actually inserted; the mutually exclusive
pairs; the forwarded ports; the golden/muxed file lists; and the run's
`--clock`/`--reset`, verbatim, so a consumer's own checks use the same signals. It is built where
the muxer's report (`insert_muxes_report`) meets the cutter's own lists
(`cut_info`, `cut_pairs`), so it cannot drift from the source it describes, and
`check_manifest` fails the run if it does. That check also reads the muxed
source that was just written: one select port per cut, every `inserted` cut
referenced in the body, every reserved one referenced nowhere but the port list.
It is cheap, always on, and catches a slipped band, a mux that failed to build,
and a count that drifted. Consumers must read it rather than
re-derive any of that: "pc_sel<N> is cut N", "a module is <name>_muxed", "two
cuts on one line are a pair" have each been wrong at least once.

**8. Reserved is not inserted.** Every index below the port count becomes a port
so cut indices stay aligned, but a family disabled by `--only-families`, or a
target the muxer cannot build, leaves its select driving nothing. The manifest
marks those `inserted: false`. A consumer that treats one as a cut claims a
rewrite nothing ever exercised. The bit-shrink band is where this bit hardest:
`cutInfo` counts a parameterized packed range as a cut, and until the same
`symbolicRanges` map reached `insertMuxes` the two sides disagreed on that
band's width, sliding every later family's selects off their cut index. Pass the
module's symbolic ranges to BOTH or neither.

**9. A chosen cut set muxes that set and nothing else.** `insert_muxes(allow=,
amounts=)` (CLI: `-m --mux-cuts FILE`, `{module: {"cuts": [...], "amounts":
{"i": bits}}}`) takes a cut set the way `cut_index(indices, amounts)` does. Every
select outside it is reserved and inert, like a disabled family: no mux, no
companion, no case-to-if rewrite. A pair with one half chosen gets a one-select
mux, and a bit-shrink mux drops the cut's own amount (the manifest records it as
`amount`). This is what the subset-closure check needs: with all selects free,
the muxed design ranges over exactly the subsets of the chosen set, and setting
the selects of T gives `cut_index_text(T, amounts)` (test_mux_allow.py, by
yosys). An amount for an unchosen or non-bit-shrink cut, or one that leaves no
bit, is an error. A cut-target module left out of the file gets no mux. casez/casex
are rejected only when one of their cuts is chosen.
Colliding cuts resolve as the cutter resolves them, for every subset
(test_mux_priority.py): both halves of a ternary/if keep the FALSE branch (the
predicate is `!s_false && (s_true || cond)`); a binop keeps left, a force-const
forces 1. Under const priority (`insert_muxes(constPriority=)`, which must equal the
cutter's `const_priority`; off under cegis-comb) a binop select is gated off while a
force select is on for a signal its dropped operand reads, and so is every item
select of a case whose selector reads one. The cutter picks a binop's half before
applying priority, so a keep-left dropped by priority leaves the binop uncut, and
keep-right is gated by keep-left's select as well. The gates' force selects are
planned on the original tree and must equal what ConstForceMuxer inserts (a
logic_error otherwise).

**10. A bit-shrink the companion cannot carry is muxed at its reads.** The
companion `x_papercuts` needs a continuous assign at module scope. A signal
written by a blocking assignment in a procedure (a read later in the block sees
the new value; the companion would not), one declared in a function or block,
and an unpacked array cannot have one. BitMuxer::planReadSites instead rewrites
each read in place to the companion's value: the read template (the narrow-mode
one, with the selects in it) for bare and element reads, the dropped bits behind
their select for a constant packed select. Writes are left alone. A target with
any read that cannot be written that way stays inert: a whole-array read, a
variable packed select, `+=`/`++`, a read in a blocking LHS, a name declared
twice. A target whose reads all need no rewrite (every read lies in the kept
bits, or there is none) is an IDENTITY select, not inert: the muxed design is
the cut whatever the select, so the cut is carried without a control
(`MuxContext::identitySelects`, `insert_muxes_report(identity=True)`, manifest
`"identity": true` with `inserted: false`). Until 2026-12-13 it was inert, and
the in-situ closure on opencores qnr died on a kept one (a function-local
`reg [24:0] tmp` read only as `tmp[23:20]`; the same in elaborated mode).
A loop variable (read in a `for` header or a while/repeat/do-while
condition) is not a bit-shrink target at all (BitShrinkCollector::loopVars, both
modes): unrolled, it is no hardware, and muxed its iteration count would depend on
a select, which Jasper cannot unroll (VERI-2568 on ahb_arbiter). A muxed read in
loop control is therefore a logic_error. BitMuxer descends into
every select's indices, so a read in another signal's index (`busreq[j - 1]`) is
muxed too; before, it was skipped for companion targets as well.
test_mux_readsite.py proves the muxed design equals the narrow cut, by yosys.
Force-const works the same way (ConstForceMuxer::classify): a blocking-written or
block-local signal gets no companion; each read of the name becomes
`(s1 ? 1'b1 : (s0 ? 1'b0 : x))`, which is the cut exactly (the cutter substitutes
the literal at every read of the name). Inert: a name declared twice. A signal
nothing reads is not a cut at all (`ConstForceCollector`, shared by cutter and
muxer): forcing it changes no text. Until 2026-12-14 those were enumerated: FV
counted them as no-ops (byte-identical to the baseline, never sent to Jasper) while
the muxer left the select inert or wired it to a companion nothing reads, yet marked
`inserted`, so -m and FV disagreed on the cut list (freeze designs: 154 cuts
elaborated, 2,702 in situ, e.g. non-ANSI `output x; reg x;` read only by the
parent, wires only driven by a child's output, dead registers). A read as `x[0:0]`
or `x[0]` does not count: the cutter substitutes bare-name reads only, so forcing
such a signal is a no-op too (open: substitute select reads). test_force_const_noread.py.
A CHOSEN force-const cut on a signal a loop header or condition reads is an
std::invalid_argument (with no allow-list every cut is chosen), in either form: the
mux would make the iteration count depend on a select. test_mux_force_readsite.py.

Other things worth knowing:

- **A case's default becomes the chain's final `else`** with its statement reused
  as is. Written `default:q <= 0;` (no space, in situ) the `else` would run into it
  (`elseq`), so then the keyword is a raw-text `"else "` token: slang prints a
  keyword token from its kind, not its text. 7 of 102 freeze designs' in-situ muxed
  sources did not compile before (2026-12-13; `-m` never compiles its output).
- **A substituted literal is parenthesized when the next token would run into
  it** (`literalInPlaceOf`, for a narrowed dead read and a force-const read).
  `t[3]? a : b` gave `1'b0? a : b`, which lexes as the one literal `1'b0?` (`?` is
  a binary digit; `'d` fails the same way): 3 in-situ freeze bit-shrink cuts did
  not parse (2026-12-19). The next token is found in the tree, not the source
  buffer; a literal with whitespace (or punctuation) after it stays bare: in the
  bit-shrink sweep no other cut changed. test_literal_runon.py.
- **casez/casex are rejected by design**, not unimplemented. Wildcard matching
  can't be reproduced faithfully by a select. `rejectWildcardCases` reports them.
- **A companion wire carries reads, never writes.** Bit-shrink and const-force
  add `<sig>_papercuts` and redirect reads onto it; the original keeps its
  driver. `isAssignmentWriteTarget` decides that, and it must recognise EVERY
  assignment operator -- checking only `AssignmentExpression` missed `<=`, so a
  procedurally assigned register had its write redirected onto the companion,
  leaving the original undriven and the companion with two drivers. The muxed
  design then differed from the original with all selects off.
  A connection to an instance's output or inout port is a write too, and only
  the child's port direction says so: `isAssignmentWriteTarget` resolves
  connections through `PortDirections` (built by
  `chipper.definition_port_directions`, passed to BOTH the cutter and
  `insert_muxes`). Without it `.out(x)` became `.out(x_papercuts)` in the muxed
  copy and `.out(1'b0)` in a const-force cut. A module missing from the map
  counts as written, so its connections are left alone.
- **Narrow mode reads a narrowed signal as its companion wire's value** (62767c1).
  Every read (bare name, or unpacked-array element) becomes the declared-width
  value the intermediate-wire companion carries: `{2'b0, x[5:0]}`, signed
  `$signed({{2{sx[5]}}, sx[5:0]})`, inner-dimension cuts rebuilt per element. So a
  narrowed cut means exactly what its mux means (the subset-closure check proves
  the mux). This also covers the old input-port padding (`.in2(x)`; Fusion Compiler
  LNK-042 -> DES-220 on rs_decoder). Writes still truncate. What cannot be
  expressed is reported by `Papercutter.narrow_gaps()`, not approximated: variable
  select into a narrowed dim, narrowed operand of an LHS concat, constant select
  into dropped bits of a signed signal, whole-vector write past a narrowed inner
  dim, a multi-dimensional parameterized declaration, and a constant select into
  the bits a descending parameterized dim drops in its NARROWEST instance
  ("symbolic select": the cutter zero-fills by that width, a wider instance keeps
  them). Freeze designs (elaborated): 74 of 8,586 bitshrink cuts had a gap before
  ascending ranges were fixed. `test_narrow_reads.py` proves narrow ==
  intermediate by yosys, ascending ranges included.
- **A constant select is one the compilation knows, not only a plain literal**
  (2026-12-19). `chipper.definition_const_indices` maps each definition's select
  index text (spaces removed: `32'd58`, `2*(1+8+7)-1`, `in0_WIDTH-1`) to slang's
  value, only when EVERY elaborated occurrence of that text in the definition
  (all instances, all generate iterations, port connections included, which
  belong to the module that writes them) has one known value; a branch dead
  for the instance is evaluated from its parameters (slang folds nothing there).
  `literalIndexOf` uses it in the narrow rewrite, the gap report and the read-site
  muxer alike: `ConstIndices`, given to `Papercutter(const_indices=)` and
  `insert_muxes(constIndices=)` -- both or neither, like the symbolic ranges.
  Before, `ap_CS_fsm[32'd58]` (every HLS FSM select), `x[W-1]` and `x[2*7+1]` stayed
  as written and named dropped bits: of 7,333 in-situ freeze bit-shrink cuts, 156
  had an out-of-range select at 1 bit; 36 remain (a genvar index 16, a write in an
  LHS or port concatenation 16, a parameter that differs between instances 4).
  Elaborated sources keep `32'd1` too. Text with a comment inside does not match
  its key (a miss, never a wrong value). test_const_indices.py.
- **"oor": a bit-shrink cut whose text keeps an out-of-range select** (`oor.py`).
  Before each bit-shrink check (and iterative probe) slang compiles the golden
  library with the cut's text and lists the IndexOOB/RangeOOB diagnostics the
  unchanged design does not have. The cut is still checked. Failed: verdict
  "oor" in results.jsonl / papercuts.log, the backend's own in `fv_verdict`,
  slang's messages in `oor`; a probe that stops an iterative shrink this way is
  recorded as `oor_stop`. PROVEN despite them: fatal once the running checks
  finish (the tools disagree about what the text means). Backends still return
  only `VERDICTS`; "oor" is the pipeline's label, so nothing here reads tool
  output. --method fv only. test_oor.py.
- **A cut drops the MSB end, which is the LEFT bound in either direction**
  (`narrowLiteral`): `[7:0]` -> `[5:0]`, `[0:7]` -> `[2:7]`, so every kept bit
  keeps its index and the read template and constant-select rewrite apply to
  ascending ranges too. Until 2026-12-13 an ascending range narrowed at its right
  end (`[0:7]` -> `[0:5]`), renaming every kept bit, and its reads were gaps; the
  paper-freeze cut text of ascending bit-shrinks (des, des3, cavlc,
  bubblesortmodule) is that older form. `rewriteNarrowedSelect` drops above the
  kept indices for a descending dim and below them for an ascending one.
- **Parameterized ranges (in situ).** A parameterized range that is a signal's
  only packed dimension (all 1,446 parameterized signals of the freeze designs;
  enumerated as a descending `[T:R]` with T symbolic, or an ascending `[L:T]`) is
  built symbolically by `describeDims`, for the narrow cut's read template and the
  mux alike: positions are named from the MSB (left) end for the top part and
  from the right bound for position 0, e.g. `{(s ? fill : x[(T):(T)-(k-1)]),
  x[(T)-k:R]}`, so the value is right in every instance whatever W it has; the
  drop k is clamped by the narrowest instance (`symbolic_ranges`), as the cut's
  `[(T)-k:R]` / `[L+k:T]` declaration is. Before 2026-12-13 such a select was inert
  and the narrow cut read the signal at its narrowed width (a read gap), so this
  CHANGED the in-situ cut text of those cuts. Constant packed selects on it are
  not muxed at read sites (`muxedSelectValue`); the companion path covers them. A
  CHOSEN bit-shrink on a declaration with more than one packed dimension where any
  is parameterized is an error (`std::runtime_error`, like casez), not an inert
  select. `test_mux_symbolic.py` (W=4 and W=6 instances, both directions, by yosys).
- **Ports are appended, not prepended.** A parent may connect a module
  positionally; front-inserted ports would shift every such connection.
  `InputAdder` also returns early on zero selects — falling through splices a
  bare `input logic ` that parses fine and swallows the next port's name.
- **Non-ANSI modules** (`module m(a, b); input a; ...`; the original source
  under `--in-situ`, 83 of the 108 freeze designs) get their selects, own and
  forwarded alike, as names at the back of the port list plus an
  `input wire pc_sel...;` declaration FIRST in the body (a select must be
  declared before a mux reads it; `wire` so `` `default_nettype none`` accepts
  it). `InputAdder`/`MuxWirer::handle(ModuleDeclarationSyntax)`. A module with no
  port list (`module m;`) and selects to add is an error; a wildcard port list
  too. `check_manifest` counts those body declarations as port list, finds the
  header end by balanced parentheses (`)` and `;` may be on different lines) and
  blanks comments first (a `D(4);` comment above the module once ended the
  "header"). `test_mux_nonansi.py`.
- `wire_mux_hierarchy` forwards child selects up as `pc_sel_<module>_<i>` and
  handles both named and positional instantiation.
- Excluded and non-cut-target modules are skipped by the mux pass.
- `test_mux_alignment.py` verifies alignment by bit-level constant folding, not
  textual comparison. Textual comparison gives false failures — `{x[7], x[6:0]}`
  is `x`, nested concats flatten. Don't "simplify" it back to string matching.

## CEGIS cut selection (`cegis/`)

This is an alternative to checking each cut with Jasper. From the mux
manifest, `cegis.selection.select_cuts` builds a golden-vs-muxed miter and
finds the largest set of cuts that, together, leave the logic between the
registers unchanged. The spec is: if all matched registers are equal, then the
outputs are equal and the next states are equal. That is sound but stricter
than SEC. Cuts that are valid only through reachability or cancellation come
out off.

`--method cegis-comb` (with `-e`; it implies `-m`) runs it in place of checking
each cut and consolidating per module. See `cegis_phase` in `__main__.py`.
- The backend still runs both gates.
- No-op cuts are held off. Their cut source would not reproduce what their mux
  does.
- After the loop, each cut is also checked on its own, unless
  `--no-cegis-individual`. In `papercuts.log`, `valid` is that individual
  validity and `set` is membership of the selected set. Neither implies the
  other: a maximum set can contain dominated cuts, such as a cut inside a branch
  another cut deletes.
- The set is applied to every module, and the backend checks the WHOLE
  consolidated design once (`consolidated_sources/joint/`). The check is joint
  because the set is only valid jointly. A failed joint check is fatal, because
  it means the cut and mux paths, or the two checkers, disagree.
- `--iterative-bitshrink` is not available under this method. Its default is
  now None, which resolves to on under `fv`.

Search variants, all off by default (`runs/smt_class` drives them):
- `CombCegis(core_levels=...)` / `--cegis-core-levels`: minimal cores (`core_min.py`).
  It uses smt_ec's deletion algorithm but builds the CNF from `_cex_formula`, not from a
  second bit-blaster, because the spec also compares next states.
- `learn_cores=False`: counterexamples only, the ablation baseline.
- `steer` (`steer.py`): chooses among tied maxima. `hint` keeps the running optimizer;
  `lex` rebuilds it on every call because soft constraints cannot be retracted.
- `farm()`: more valid sets after the search. It changes the synthesizer, so call it
  only once the search's result is safe.
- `baseline.exact_k_search`, `exhaustive.py`: the old search and brute-force ground truth.

The loop always writes `outputs/cegis/trace.jsonl`, one line per verifier call
(`trace.py`). `features.py` holds the independence claim: the spec is a conjunction
over sinks, so selects that share no sink cannot interact. It does not hold on a
two-frame design or where a constraint reads a select (`decomposable`).

The code was copied from the smt_ec research tree (rewriting repo) on
2026-10-23. From then on the two copies are maintained separately.

- **Two Yosys builds.** The yosys-slang front end (`read_slang` ... `dffunmap`)
  runs in the oss-cad-suite `yosys` binary, which the slang plugin is built
  against, and writes RTLIL. pyosys (`pip install pyosys`, 0.70) reads that
  RTLIL, pairs the X sources and writes the BTOR2. See `netlist.build_btor`.
- **X must mean what it means to Jasper.** This was measured with `pcjg.tcl`:
  - Every X source is a free value.
  - `check_sec -setup` auto-maps the spec's X sources onto the imp's by the
    signal they are assigned to, so golden == golden.
  - Replacing an X with any constant is a cex.
  - Division by zero is an X too. In yosys it is all-ones.

  `xpair.pair_x` reproduces this. Without it, each copy gets its own anonymous
  X, so golden != golden and the run dies with `MiterMismatch`; and a cut to
  all-ones on divide-by-zero passes, which Jasper rejects. `CombCegis` refuses
  a BTOR2 that still has anonymous `_anon` inputs.
- **X keys skip names that only one copy has.** The muxed copy's
  `<sig>_papercuts` companions are plain aliases of `<sig>` on their untouched
  bits. Keying on them left every X near a bit-mux unpaired (demo_filters,
  xtea). Flip-flops have to be traced bit by bit, or a registered `default: 'x`
  becomes ambiguous (xtea `state`). `test_cegis_xpair.py` pins both.

## Gotchas

- **`SLANG_ASSERT` is a no-op unless `SLANG_ASSERT_ENABLED` is defined.**
  `add_compile_definitions(SLANG_ASSERT_ENABLED)` in CMakeLists.txt sets it for
  every build path, including the scikit-build wheel; CMakePresets.json also
  passes it in `CMAKE_CXX_FLAGS`. Don't remove either — an assertions-off build
  silently skips slang's own preconditions, and papercuts' output is a proof.
- **`AnalysisManager::analyze` requires a frozen compilation.** `analyze_dead`
  calls `comp.freeze()`; `compute_dead_bits` does not, and is correct only
  because `prune_dead` always calls `analyze_dead` first on the same
  compilation. Undocumented ordering coupling, now enforced by the assert above.
- Dead-code pruning is best-effort by design: on failure it returns the last good
  result rather than aborting. A skipped prune costs speed, never soundness.
  The flip side: the `getattr(x, "attr", default)` and `except Exception:
  continue` idioms in `deadcode.py` / `elaborator.py` / `chipper.py` turn a
  pyslang API change into a silent no-op, not an error. After any slang bump
  the test suite is the only thing that notices (the nanobind bump made
  `getDrivers()` return `ValueDriver`s instead of tuples, and bit-level pruning
  quietly switched itself off).
- **Syntax lists are not `SyntaxNode`s** (upstream slang, since the nanobind
  bump). A list's elements occupy their owning node's *flat* child index space:
  an empty attribute list contributes zero children, so the token after it moves
  down. Never hardcode a child index -- compute it (`HierarchyInstantiation`'s
  type token is at `attributes.getChildCount()`, not 1; a hardcoded 1 made
  `rename_instance_types` silently do nothing). Python side: `CompilationUnit`
  members are `root.members`, not `root[0]`.
- **Scope-bearing symbols are not `Scope`s in Python.** nanobind allows one base
  class, so `InstanceBodySymbol` etc. are bound as `Symbol` with Scope's methods
  copied on; `isinstance(body, Scope)` is False and a `Scope` parameter rejects
  them. `ASTContext(body, LookupLocation.max)` works only because of the fork's
  `ASTContext(Symbol)` overload -- `elaborator.py`'s constant folder depends on it.
- **Stub `Optional`s are incomplete.** Generated stubs type a nullable pointer
  as the bare type (`Diagnostic.symbol -> ast.Symbol`, but it can be `None`).
  Keep the `None` checks.
- **Jasper black-boxes large arrays, and an unmatched black-box input is compared
  with nothing.** A cut deleting a memory's only write used to come back proven
  (mips_16 data_mem). `ec._sec_verdict` now reports `unmapped` and the
  cut is rejected, which is fatal for a CEGIS joint check (a write that can never
  fire hits this too: mkPktMerge `we2`). `--jasper-bbox-array` models the array.
- JasperGold is on PATH on this shared server, but the license is shared — don't
  launch FV runs without asking. Run one pipeline at a time: four `-e` runs at
  `-j 6` each pushed the load average past 90. Killing a run means killing its
  Jasper children too (processes whose cwd is under that run's `outputs/`), not
  just the Python driver.
- `outputs/` is written relative to the CWD (hardcoded `./outputs`), so run from a
  scratch directory unless you mean to overwrite the last run's artifacts.
- `outputs/` gets large and is gitignored. `muxed_sources/` is still written and
  consumed by nothing.
