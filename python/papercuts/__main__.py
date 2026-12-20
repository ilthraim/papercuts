# General TODOs:
# - Change from using CST to AST for rewrites?

from __future__ import annotations

import argparse
import asyncio
import dataclasses
import fnmatch
import json
import os
import re
import shutil
import subprocess
import time
from dataclasses import dataclass, field

from pyslang.syntax import SyntaxTree

from papercuts import chipper
from papercuts.backends import discover_backends, get_backend
from papercuts.deadcode import prune_dead_source
from papercuts.elaborator import (
    ElaborationError,
    EmitError,
    build_compilation_from,
    elaborate_design,
    gate_renames,
    make_parse_env,
)
from papercuts.manifest import build_manifest, check_manifest, write_manifest
from papercuts.oor import OorCheck
from papercuts.pypercuts import (
    Papercutter,
    get_instantiated_modules,
    insert_muxes_report,
    rename_instance_types,
    rename_module,
    wire_mux_hierarchy,
)
from papercuts.repair import ChainLimits, Checker, CutSet, FinalCheckError, finalize
from papercuts.status import StatusWriter
from papercuts.utils import Design, Run, clock_list, print_tree, set_verbose, status

CUT_FAMILIES = ("bitshrink", "ternary", "if", "case", "binop", "force-const")


def cut_family(ctype: str) -> str:
    """Family name for a cut type string, e.g. 'binop(and,keep-left)' -> 'binop'."""
    return ctype.split("(", 1)[0]


def child_port_directions(tree: SyntaxTree, port_directions: dict) -> dict:
    """The entries of `port_directions` for the modules `tree` instantiates: the
    only ones the cutter and muxer look up (by the instantiation's type name, as
    get_instantiated_modules reports it). The binding copies the whole map into
    C++ on every call, so passing all of it cost each module time in proportion to
    the design: opencores pairing's 17718 concretized modules took ~40 ms each,
    twice over (ISSUES.md 111)."""
    return {c: port_directions[c] for c in get_instantiated_modules(tree) if c in port_directions}


def forwarded_selects(modules, kids: dict[str, list[str]], own: dict[str, int]) -> dict[str, list[tuple[str, int]]]:
    """{module: every (module, select) it must carry for the modules below it},
    each child's own selects before what that child forwards, first-seen order,
    deduplicated. A dict dedups in O(1); a list membership test made this
    quadratic in the selects carried (opencores pairing: 17718 modules; ISSUES.md
    115)."""
    fwd: dict[str, list[tuple[str, int]]] = {}

    def forwarded(name: str, stack: tuple[str, ...] = ()) -> list[tuple[str, int]]:
        if name in fwd:
            return fwd[name]
        if name in stack:
            raise SystemExit(f"module instantiation cycle: {' -> '.join(stack + (name,))}")
        out: dict[tuple[str, int], None] = {}
        for child in kids.get(name, []):
            for entry in [(child, i) for i in range(own.get(child, 0))] + forwarded(child, stack + (name,)):
                out.setdefault(entry, None)
        fwd[name] = list(out)
        return fwd[name]

    for name in modules:
        forwarded(name)
    return fwd


# MARK: Mux construction
@dataclass
class MuxBuild:
    """The muxed design written by `build_muxed`, as the manifest needs it."""

    files: dict[str, str]                         # module -> its muxed file
    inserted: dict[str, set[int]]                 # module -> selects a control was emitted for
    amounts: dict[str, dict[int, int]]            # module -> bit-shrink amounts muxed
    forwarded: dict[str, list[tuple[str, int]]]   # module -> (module, select) it carries for those below
    renames: dict[str, str]                       # module -> its muxed name ({} with no suffix)
    identity: dict[str, set[int]]                 # module -> chosen selects whose mux is the identity


def build_muxed(conc_trees, targets: set[str], *, fams: set[str],
                chosen: "dict[str, tuple[list[int], dict[int, int]]] | None",
                symbolic_ranges: dict, port_directions: dict, binops_in_conditions_only: bool,
                shrink_with_intermediate: bool, const_priority: bool, suffix: str, mux_dir: str,
                const_indices: dict) -> MuxBuild:
    """Mux the `targets` modules of `conc_trees`, wire the selects up the
    hierarchy, rename the muxed copies, and write them to `mux_dir`.

    `chosen` (--mux-cuts, and the subset closure's kept set): per module, the cuts
    to mux and their bit-shrink amounts; None muxes every cut. The cutter options
    must be exactly what each module's Papercutter gets: insert_muxes builds one
    internally to take the cut bands from, so a difference here is a difference in
    what pc_sel<N> means."""
    os.makedirs(mux_dir, exist_ok=True)
    muxed: dict[str, SyntaxTree] = {}
    # Selects a control was actually emitted for, per module. The rest of
    # 0..N-1 are reserved ports that drive nothing; the manifest reports them
    # as `inserted: false` so no consumer mistakes one for a testable cut.
    inserted_by: dict[str, set[int]] = {}
    identity_by: dict[str, set[int]] = {}
    amounts: dict[str, dict[int, int]] = {}
    for tree, name in conc_trees:
        # An excluded or non-target module is never cut, so it has no selects to
        # insert -- muxing it would only burn time rebuilding a module that is
        # kept verbatim.
        if name not in targets:
            continue
        rewrite, inserted, identity = insert_muxes_report(
            SyntaxTree.fromText(print_tree(tree)),
            "bitshrink" in fams, "ternary" in fams, "if" in fams,
            caseMux="case" in fams,
            binopMux="binop" in fams,
            constForceMux="force-const" in fams,
            binopsInConditionsOnly=binops_in_conditions_only,
            symbolicRanges=symbolic_ranges.get(name, {}),
            shrinkWithIntermediate=shrink_with_intermediate,
            portDirections=child_port_directions(tree, port_directions),
            allow=None if chosen is None else chosen.get(name, ([], {}))[0],
            amounts={} if chosen is None else chosen.get(name, ([], {}))[1],
            # The cutter's const priority (pc.const_priority), which the muxes
            # reproduce: a force select gates the binop/case cuts it drops.
            constPriority=const_priority,
            # The same known select indices as the module's Papercutter.
            constIndices=const_indices.get(name, {}),
            identity=True,
        )
        muxed[name] = rewrite
        inserted_by[name] = set(inserted)
        identity_by[name] = set(identity)
        amounts[name] = {} if chosen is None else chosen.get(name, ([], {}))[1]

    # Wire the selects up the hierarchy. A cut belongs to a module DEFINITION,
    # so every instance of a module shares one set of selects: a parent forwards
    # one signal per (module, cut index), not one per instance. Each module
    # therefore gains an input port for every select of every module beneath it,
    # named pc_sel_<module>_<i>, and passes it down; a module's own selects keep
    # the plain pc_sel<i> names. At the top that leaves one flat, uniquely named
    # port per (module, cut) in the whole design.
    def mux_select_count(t) -> int:
        # Ports are always created for 0..N-1, including reserved ones, so the
        # highest index that appears is the count.
        nums = [int(m) for m in re.findall(r"\bpc_sel(\d+)\b", print_tree(t))]
        return max(nums) + 1 if nums else 0

    own = {n: mux_select_count(t) for n, t in muxed.items()}
    kids = {n: [c for c in get_instantiated_modules(t) if c in muxed]
            for n, t in muxed.items()}

    fwd = forwarded_selects(muxed, kids, own)

    # Rename the muxed copy so it can be elaborated next to the original: a
    # miter instantiates both, and two definitions of one name collide. Only
    # MUXED modules are renamed. A child that was never muxed (excluded or not
    # a cut target) keeps its name and is shared by both hierarchies, which is
    # correct -- it holds no cuts, so the two copies of it are identical.
    files: dict[str, str] = {}
    renames = {n: f"{n}{suffix}" for n in muxed} if suffix else {}
    clashes = sorted(set(renames.values()) & {n for _, n in conc_trees})
    if clashes:
        raise SystemExit(
            f"--mux-suffix {suffix!r} collides with existing module(s): {', '.join(clashes)}. "
            "Choose another suffix."
        )

    for name, tree_ in muxed.items():
        extra = [f"pc_sel_{m}_{i}" for m, i in fwd[name]]
        conns = {}
        for child in kids.get(name, []):
            # The child's own selects bind to this module's forwarded signals;
            # anything the child forwards in turn passes straight through.
            pairs = [(f"pc_sel{i}", f"pc_sel_{child}_{i}") for i in range(own.get(child, 0))]
            pairs += [(f"pc_sel_{m}_{i}", f"pc_sel_{m}_{i}") for m, i in fwd[child]]
            if pairs:
                conns[child] = pairs
        if extra or conns:
            # Wiring is keyed by the ORIGINAL child names, so it has to happen
            # before the rename.
            tree_ = wire_mux_hierarchy(tree_, extra, conns)
        if renames:
            child_renames = {c: renames[c] for c in kids.get(name, []) if c in renames}
            tree_ = rename_module(tree_, renames[name])
            if child_renames:
                tree_ = rename_instance_types(tree_, child_renames)
        muxed_path = f"{mux_dir}/{renames.get(name, name)}.sv"
        with open(muxed_path, "w") as f:
            f.write(print_tree(tree_))
        files[name] = muxed_path
    return MuxBuild(files, inserted_by, amounts, fwd, renames, identity_by)


# MARK: Module context
@dataclass
class ModuleCuts:
    """All enumerated cuts for a single (concretized) module."""

    name: str                  # module name
    tree: SyntaxTree           # concretized source tree (pre-cut)
    pc: Papercutter | None     # cutter used to generate each cut on demand + consolidate (None if excluded)
    is_top: bool
    cut_infos: list            # per-index (type, line) from pc.cut_info()
    cur_dir: str
    shrink_widths: list = field(default_factory=list)  # per-index dim width (0 if not a bitshrink cut)
    baseline: str = ""         # serialized pre-cut source; a cut equal to it is a no-op
    runs: list[Run] = field(default_factory=list)
    excluded: bool = False     # kept in the golden source but never cut
    noops: list[int] = field(default_factory=list)  # cut indices identical to source (never FVed)


# MARK: papercuts.log
RESULTS_FILENAME = "papercuts.results.jsonl"

def append_result(path: str, rec: dict) -> None:
    """Append one result record as a JSON line and flush it to disk."""
    with open(path, "a") as f:
        f.write(json.dumps(rec) + "\n")
        f.flush()

def write_papercuts_log(
    log_path: str,
    modules: list[ModuleCuts],
    checked: bool,
    fv_gate: str | None = None,
    prune_stats=None,
    cegis: list[str] | None = None,
    joint: Run | None = None,
    final=None,
    closure: dict | None = None,
) -> None:
    """Write a text summary of every papercut that was tried.

    One row per cut: module, index, type, source line, and valid (Y/N). When
    equivalence checking was not requested, validity is unknown and shown as '-'.

    ``final`` (--method fv, a repair.FinalResult) is the final check of every
    proven cut: its first verdict, the cuts dropped and why, and the proof.

    Under --method cegis-comb, ``cegis`` holds the run's header lines, rows gain
    a `set` column (Y: in the selected set), valid is the cut's validity on its
    own under the combinational spec ('-' not checked, 'U' untested: its select
    drives nothing).

    ``joint`` is the one check of the whole consolidated design under
    --method cegis-comb.

    ``closure`` (--subset-closure): {cut: "free" | "pinned" | "dropped" | "unmuxable"} for the
    kept cuts; rows gain a `closure` column ('-' for a cut not kept).
    """
    total = sum(len(m.runs) for m in modules)
    valid = sum(1 for m in modules for r in m.runs if r.valid)
    noop = sum(len(m.noops) for m in modules)
    in_set = sum(1 for m in modules for r in m.runs if r.in_set)

    rows = []
    for m in modules:
        if m.excluded:
            # Kept in the golden source but never cut
            rows.append((m.name, "-", "excluded", "-", "X", "-", "-"))
            continue
        for run in m.runs:
            ctype, line = m.cut_infos[run.index]
            if not checked or run.verdict == "not-checked":
                v = "-"
            elif run.verdict == "untested":
                v = "U"
            else:
                v = "Y" if run.valid else "N"
                # Report number of bits removed
                if run.valid and ctype.startswith("bitshrink") and run.shrink_amount > 1:
                    v = f"Y(-{run.shrink_amount}b)"
            rows.append((m.name, run.index, ctype, line, v, "Y" if run.in_set else "N",
                         (closure or {}).get((m.name, run.index), "-")))
        # Cuts that are byte-identical to elaborated source should not occur, and are errored accordingly
        for idx in m.noops:
            ctype, line = m.cut_infos[idx]
            rows.append((m.name, idx, ctype, line, "ERR", "-", "-"))

    # Column widths for aligned output (account for both sections' module names).
    mod_names = [r[0] for r in rows]
    w_mod = max([len("module")] + [len(n) for n in mod_names], default=len("module"))
    w_type = max([len("type")] + [len(r[2]) for r in rows], default=len("type"))

    with open(log_path, "w") as f:
        f.write(
            f"# papercuts summary: {total} cuts tried, {valid} valid, "
            f"{noop} no-op errors\n"
        )
        if fv_gate is not None:
            f.write(f"# elaboration-vs-original FV gate: {fv_gate}\n")
        if prune_stats is not None:
            f.write(
                f"# dead-code prune: removed {prune_stats.signals} signal(s), "
                f"{prune_stats.bits} dead bit(s), {prune_stats.decls} decl(s) "
                f"in {prune_stats.iters} iteration(s)\n"
            )
        for line in cegis or []:
            f.write(f"# {line}\n")
        set_head = "  set" if cegis is not None else ""
        closure_head = "  closure" if closure is not None else ""
        f.write(
            f"# {'module':<{w_mod}}  {'idx':>4}  {'type':<{w_type}}  {'line':>6}  valid{set_head}{closure_head}\n"
        )
        for mod, idx, ctype, line, v, s, c in rows:
            set_col = f"  {s:>5}" if cegis is not None else ""
            closure_col = f"  {c:<7}" if closure is not None else ""
            f.write(
                f"  {mod:<{w_mod}}  {idx:>4}  {ctype:<{w_type}}  {line:>6}  {v:<5}{set_col}{closure_col}\n".rstrip()
                + "\n"
            )

        # Per-type success breakdown (only meaningful once checks have run). This
        # is the final, authoritative version of the live papercuts.stats.log:
        # planned/proven/failed per cut sub-type, then rolled up per family, with
        # a failure-verdict tally so a disproven cut reads differently from an
        # errored/timed-out one.
        if checked:
            by_type: dict[str, dict] = {}
            for m in modules:
                if m.excluded:
                    continue
                for run in m.runs:
                    ct = m.cut_infos[run.index][0]
                    a = by_type.setdefault(
                        ct, {"planned": 0, "proven": 0, "failed": 0, "in_set": 0, "verdicts": {}}
                    )
                    a["planned"] += 1
                    a["in_set"] += bool(run.in_set)
                    if run.valid:
                        a["proven"] += 1
                    else:
                        a["failed"] += 1
                        vd = run.verdict or "unknown"
                        a["verdicts"][vd] = a["verdicts"].get(vd, 0) + 1

            if by_type:
                fam: dict[str, dict] = {}
                verdicts: dict[str, int] = {}
                for ct, a in by_type.items():
                    fkey = ct.split("(", 1)[0]
                    fa = fam.setdefault(fkey, {"planned": 0, "proven": 0, "failed": 0, "in_set": 0})
                    fa["planned"] += a["planned"]
                    fa["proven"] += a["proven"]
                    fa["failed"] += a["failed"]
                    fa["in_set"] += a["in_set"]
                    for k, v in a["verdicts"].items():
                        verdicts[k] = verdicts.get(k, 0) + v

                wt = max([len("type")] + [len(t) for t in by_type])
                wf = max([len("family")] + [len(t) for t in fam])
                # Under cegis-comb, proven/failed are each cut on its own and
                # `in set` is membership of the selected set.
                set_h = f"  {'in set':>6}" if cegis is not None else ""

                def set_c(a):
                    return f"  {a['in_set']:>6}" if cegis is not None else ""

                f.write("\n# success by type\n")
                f.write(
                    f"# {'type':<{wt}}  {'planned':>7}  {'proven':>6}  {'failed':>6}{set_h}\n"
                )
                for ct, a in sorted(by_type.items()):
                    f.write(
                        f"  {ct:<{wt}}  {a['planned']:>7}  {a['proven']:>6}  "
                        f"{a['failed']:>6}{set_c(a)}\n"
                    )
                f.write(f"# {'family':<{wf}}  {'planned':>7}  {'proven':>6}  {'failed':>6}{set_h}\n")
                for fkey, a in sorted(fam.items()):
                    f.write(
                        f"  {fkey:<{wf}}  {a['planned']:>7}  {a['proven']:>6}  "
                        f"{a['failed']:>6}{set_c(a)}\n"
                    )
                if verdicts:
                    f.write(
                        "# failed by verdict: "
                        + ", ".join(f"{k} {v}" for k, v in sorted(verdicts.items()))
                        + "\n"
                    )

        if final is not None:
            n = len(final.kept) + len(final.dropped)
            f.write(f"\n# final check of all {n} proven cuts: {final.first_verdict}\n")
            if final.conflicts:
                f.write(f"# repaired: {len(final.conflicts)} conflict(s)\n")
                for c in final.conflicts:
                    f.write("  conflict: " + " ".join(f"{m}#{i}" for m, i in c) + "\n")
            for (m, i), why in final.dropped:
                back = final.added_back.get(f"{m}#{i}")
                f.write(f"  dropped {m}#{i} ({why}" + (f"; added back alone: {back}" if back else "") + ")\n")
            how = (f"a chain of {len(final.proof['steps'])} checks" if final.proof["kind"] == "chain"
                   else "one check")
            f.write(f"# final design ({len(final.kept)} cuts kept): PROVEN by {how}\n")

        if joint is not None:
            result = "PROVEN" if joint.valid else f"FAILED ({joint.verdict})"
            applied = in_set if cegis is not None else valid
            f.write(f"\n# joint check of the consolidated design ({applied} cuts applied): {result}\n")


# MARK: cut plan
def write_cut_plan(plan_path: str, modules: list[ModuleCuts]) -> None:
    """Write the planned equivalence tests (one row per cut to be checked).

    Emitted after enumeration but before any FV run, so the full test plan --
    every cut and its type -- is visible up front, independent of whether -e is
    used. No-op cuts (byte-identical to the elaborated source) are never checked,
    so they are excluded from the rows and only counted in the header.
    """
    planned = [
        (m.name, run.index, m.cut_infos[run.index][0], m.cut_infos[run.index][1])
        for m in modules
        for run in m.runs
    ]
    n_noop = sum(len(m.noops) for m in modules)
    excluded = [m.name for m in modules if m.excluded]

    # Per-type tally in first-seen order.
    tally: dict[str, int] = {}
    for _, _, ctype, _ in planned:
        tally[ctype] = tally.get(ctype, 0) + 1

    w_mod = max([len("module")] + [len(n) for n, *_ in planned], default=len("module"))
    w_type = max([len("type")] + [len(t) for *_, t, _ in planned], default=len("type"))

    with open(plan_path, "w") as f:
        header = (
            f"# papercuts cut plan: {len(planned)} planned tests across "
            f"{len(modules)} modules"
        )
        if n_noop:
            header += f" ({n_noop} no-op cut(s) excluded)"
        f.write(header + "\n")
        if tally:
            f.write("# by type: " + ", ".join(f"{t} {c}" for t, c in tally.items()) + "\n")
        if excluded:
            f.write(f"# excluded modules (never cut): {', '.join(excluded)}\n")
        f.write(f"# {'module':<{w_mod}}  {'idx':>4}  {'type':<{w_type}}  {'line':>6}\n")
        for mod, idx, ctype, line in planned:
            f.write(f"  {mod:<{w_mod}}  {idx:>4}  {ctype:<{w_type}}  {line:>6}\n")


# MARK: CEGIS method
async def cegis_phase(args, modules: list[ModuleCuts], manifest_path: str, *, backend, tracker,
                      ctree_dir: str, consolidated_dir: str, top_name: str, output_dir: str,
                      results_path: str, log_path: str, fv_gate, prune_stats) -> None:
    """--method cegis-comb, in place of checking each cut and consolidating per module.

    1. no-ops: a cut whose source is byte-identical to the baseline is a cutter
       bug, as under fv; its select is held off, since applying the cut would
       not reproduce what its mux did
    2. the CEGIS loop on the muxed design picks the set (papercuts.cegis), and
       each cut is also checked on its own for the statistics
    3. every module gets its share of the set applied (and is re-pruned), and
       the backend checks the WHOLE consolidated design against the golden one
       once. Per-module checks would be wrong here: the set is valid jointly, and
       one module's share of it need not be valid alone. The check starts from
       every shared power-up state with no reset (ECBackend.check_from_power_up):
       that is what the spec proves, and a reset-based check can fail on the
       backend's own reset analysis instead.

    A failed joint check is fatal. The set was proven on the muxed design, so a
    consolidated design that is not equivalent means the cut and mux paths
    disagree, or the BTOR2 and the backend read the design differently.
    """
    from papercuts.cegis.comb import AnonymousX, MiterMismatch
    from papercuts.cegis.netlist import DesignAssertsPresent, DesignMalformed
    from papercuts.cegis.selection import select_cuts
    from papercuts.cegis.xpair import XPairingError
    from papercuts.manifest import Manifest, ManifestError

    man = Manifest.load(manifest_path)
    by_id: dict[str, tuple[ModuleCuts, Run]] = {}
    for mod in modules:
        for run in mod.runs:
            by_id[f"{mod.name}#{run.index}"] = (mod, run)
    testable = {c.id for c in man.testable}
    stray = sorted(testable - set(by_id))
    if stray:
        raise SystemExit(f"FATAL: the manifest marks cuts testable that the pipeline did not schedule: "
                         f"{stray[:10]}")

    # 1. no-ops
    noop_ids = []
    for cid, (mod, run) in by_id.items():
        if mod.pc.cut_index_text([run.index]) == mod.baseline:
            ctype, line = mod.cut_infos[run.index]
            run.noop = True
            mod.noops.append(run.index)
            noop_ids.append(cid)
            append_result(results_path, {
                "ts": time.time(), "phase": "cuts", "method": "cegis-comb", "module": mod.name,
                "idx": run.index, "type": ctype, "line": line, "valid": False, "verdict": "noop",
                "in_set": False,
            })
            status(f"WARNING: {mod.name} idx={run.index} {ctype} L{line} is a NO-OP (identical to "
                   f"the source); its select is held off")
    for mod in modules:
        mod.runs = [r for r in mod.runs if not getattr(r, "noop", False)]
    by_id = {cid: v for cid, v in by_id.items() if cid not in set(noop_ids)}

    # 2. select
    tracker.set_phase("cuts")
    for cid, (mod, run) in by_id.items():
        tracker.register(id(run), "cuts", f"{mod.name}_pc{run.index}", mod.cut_infos[run.index][0], flush=False)
    tracker.flush()
    n_individual = [0]

    def on_event(kind, **f):
        if kind == "stage":
            extra = ", ".join(f"{k}={v}" for k, v in f.items() if k != "name")
            status(f"CEGIS {f['name']}" + (f" ({extra})" if extra else ""))
        elif kind == "iteration" and f["it"] % 10 == 0:
            status(f"CEGIS iteration {f['it']}: {f['on']} cuts on")
        elif kind == "done":
            status(f"CEGIS converged: {f['on']} cuts in the set, {f['total_s']}s")
        elif kind == "individual":
            n_individual[0] += 1
            if n_individual[0] % 100 == 0:
                status(f"CEGIS individual checks: {n_individual[0]} done")

    sel_task = object()
    tracker.start(id(sel_task), "cegis", "select")
    t0 = time.time()
    try:
        sel = await asyncio.to_thread(
            select_cuts, man, f"{output_dir}/cegis", solver=args.cegis_solver, timeout=args.cegis_timeout,
            individual=args.cegis_individual, pin_off=[c for c in noop_ids if c in testable],
            verbose=args.verbose, on_event=on_event,
            slang_args=("--ignore-initial",) if args.cegis_ignore_initial else (),
            core_levels=args.cegis_core_levels, trace_path=f"{output_dir}/cegis/trace.jsonl")
    except (DesignAssertsPresent, DesignMalformed, MiterMismatch, ManifestError, AnonymousX,
            XPairingError) as e:
        tracker.finish(id(sel_task), "error", False)
        raise SystemExit(f"FATAL: CEGIS cut selection: {type(e).__name__}: {e}")
    tracker.finish(id(sel_task), "proven", True)
    sel_s = time.time() - t0

    on = set(sel.ids)
    control_ids = {c.id for c in sel.control_net}
    for cid, (mod, run) in by_id.items():
        ctype, line = mod.cut_infos[run.index]
        run.in_set = cid in on
        if cid not in testable or cid in control_ids:
            # control-net cuts were never searched: the model cannot see them
            run.valid, run.verdict = False, "untested"
        elif sel.individual is None:
            run.valid, run.verdict = False, "not-checked"
        else:
            run.valid = sel.individual[cid]
            run.verdict = "proven" if run.valid else "cex"
        tracker.finish(id(run), run.verdict, run.valid)
        append_result(results_path, {
            "ts": time.time(), "phase": "cuts", "method": "cegis-comb", "module": mod.name,
            "idx": run.index, "type": ctype, "line": line, "valid": run.valid, "verdict": run.verdict,
            "in_set": run.in_set, "how": (sel.individual_how or {}).get(cid),
        })
    untested = sum(1 for cid in by_id if cid not in testable)
    summary = [
        f"method cegis-comb: {len(on)} cuts in the selected set, of {len(by_id) - untested - len(control_ids)} "
        f"searched ({untested} untested: their select drives nothing; {len(control_ids)} untested: they reach "
        f"a clock or asynchronous control, which the model cannot see); selection {sel_s:.1f}s",
        "valid = the cut on its own under the combinational spec (registers equal => outputs and "
        "next states equal)" + ("" if sel.individual is not None else "; not checked (--no-cegis-individual)"),
        f"power-up: {'holds' if sel.base_ok else 'DOES NOT HOLD'} ({sel.base_evidence})",
        f"registers compared: {len(sel.registers)}"
        + (f"; not compared: {', '.join(sel.registers_dropped)}" if sel.registers_dropped else ""),
        f"X sources: {sel.xpair.summary()}",
    ]
    for line in summary:
        status(line)

    # Machine-readable twin of the header above, for batch reports. Rewritten
    # after the joint check, so a run that dies there still leaves the rest.
    with open(sel.btor) as f:
        ops = [ln.split()[1] for ln in f if ln[:1].isdigit()]
    by_family: dict[str, dict] = {}
    for cid, (mod, run) in by_id.items():
        fam = by_family.setdefault(cut_family(mod.cut_infos[run.index][0]),
                                   {"planned": 0, "valid": 0, "in_set": 0, "untested": 0})
        fam["planned"] += 1
        fam["valid"] += bool(run.valid)
        fam["in_set"] += bool(run.in_set)
        fam["untested"] += run.verdict == "untested"
    record = {
        "top": top_name, "mode": "in-situ" if args.in_situ else "elaborated",
        "cuts": len(by_id) + len(noop_ids), "noops": len(noop_ids), "untested": untested,
        "control_net": len(control_ids), "searched": len(by_id) - untested - len(control_ids), "in_set": len(on),
        "individually_valid": None if sel.individual is None else sum(sel.individual.values()),
        "by_family": by_family,
        "iterations": len(sel.stats), "loop_s": sel.total_s, "individual_s": sel.individual_s,
        "selection_s": sel_s, "base_ok": sel.base_ok,
        "registers": len(sel.registers), "registers_dropped": sel.registers_dropped,
        "btor": {"nodes": len(ops), "inputs": ops.count("input"), "states": ops.count("state")},
        "xpair": dataclasses.asdict(sel.xpair), "joint": None,
    }

    def write_record():
        with open(f"{output_dir}/cegis/summary.json", "w") as f:
            json.dump(record, f, indent=1)

    write_record()
    write_papercuts_log(log_path, modules, checked=True, fv_gate=fv_gate, prune_stats=prune_stats,
                        cegis=summary)

    # 3. consolidate the set and check the whole design
    status(f"Consolidating the selected set ({len(on)} cuts)...")
    texts = []
    for mod in modules:
        if mod.excluded:
            text = print_tree(mod.tree)
        else:
            working = sorted(r.index for r in mod.runs if r.in_set)
            text = print_tree(mod.pc.cut_index(working)) if working else print_tree(mod.tree)
            if args.prune_dead and not args.in_situ:
                text, _ = prune_dead_source(text, mod.name, fold_constants=args.fold_constants)
        with open(f"{consolidated_dir}/{mod.name}.sv", "w") as f:
            f.write(text)
        texts.append(text)
    joint = _joint_run(texts, consolidated_dir, ctree_dir, top_name)
    joint_dir = joint.work_dir

    status("Verifying the whole consolidated design (from power-up, no reset)...")
    tracker.set_phase("consolidate")
    tracker.start(id(joint), "consolidate", "joint")
    t0 = time.time()
    try:
        await backend.check_from_power_up(joint)
    finally:
        tracker.finish(id(joint), joint.verdict, joint.valid)
        append_result(results_path, {
            "ts": time.time(), "phase": "consolidate", "method": "cegis-comb", "module": top_name,
            "idx": -1, "type": "joint", "line": None, "valid": joint.valid, "verdict": joint.verdict,
            "applied": len(on), "elapsed": round(time.time() - t0, 3),
        })
    write_papercuts_log(log_path, modules, checked=True, fv_gate=fv_gate, prune_stats=prune_stats,
                        cegis=summary, joint=joint)
    record["joint"] = {"valid": joint.valid, "verdict": joint.verdict, "s": round(time.time() - t0, 3)}
    write_record()
    if not joint.valid:
        raise SystemExit(
            f"FATAL: the consolidated design {_failed_as(joint.verdict)} the golden one (verdict={joint.verdict}), "
            f"although the selected set was proven on the muxed design. The cut and mux paths disagree, "
            f"or the CEGIS model and the backend read the design differently. See {joint_dir}.")
    status(f"Consolidated design PROVEN ({len(on)} cuts); results written to {log_path}")


def _joint_run(texts: list[str], consolidated_dir: str, ctree_dir: str, top_name: str) -> Run:
    """Write every consolidated module to one file and return the check of that
    whole design against the golden one."""
    joint_dir = f"{consolidated_dir}/joint"
    os.makedirs(joint_dir, exist_ok=True)
    joint_path = f"{joint_dir}/{top_name}_consolidated.sv"
    with open(joint_path, "w") as f:
        f.write("\n".join(texts))
    golden = Design(top_name, ctree_dir)
    return Run(golden=golden, candidate=golden.override(top_name, joint_path), work_dir=joint_dir, index=-1,
               rewrite_path=joint_path)


def _oor_proven(mname, run, ctype, line, amount, oor) -> str:
    """A cut slang finds out-of-range selects in, which the formal tool proved anyway:
    the two front ends disagree about what the cut's text means, so neither verdict
    can be trusted. Fatal once the running checks have finished (raising inside a
    check task would leave the others' formal-tool processes orphaned)."""
    return (f"{mname} cut {run.index} ({ctype} L{line}, {amount} bit(s)) was PROVEN by the formal tool, but "
            f"slang finds out-of-range selects in its text that the unchanged design does not have:\n    "
            + "\n    ".join(oor) + f"\n  ({run.rewrite_path})")


def _failed_as(verdict) -> str:
    """How a failed check relates the two designs. Only a cex shows them unequal;
    an `error` verdict means the backend never got to a proof (an elaborated
    file Jasper could not compile was reported as "not equivalent")."""
    if verdict == "cex":
        return "is not equivalent to"
    if verdict == "error":
        return "could not be checked (backend error, no proof ran) against"
    if verdict == "unmapped":
        return "was proven only with a compared point (a black-box input) left unpaired against"
    return "was not proven equal to"


# MARK: Main
async def main():
    parser = argparse.ArgumentParser(description="Process a SystemVerilog file.")

    parser.add_argument("input_files", help="The input SystemVerilog files to process", nargs="+")
    parser.add_argument("-e", "--check-equivalence", action="store_true")
    parser.add_argument("-m", "--mux-rewrites", action="store_true")
    parser.add_argument(
        "--mux-suffix",
        default="_muxed",
        help="Suffix appended to every muxed module's name (default: _muxed), so the "
        "muxed copy can be elaborated alongside the original -- which is what a miter "
        "needs. Pass an empty string to emit the muxed copy under the original names.",
    )
    parser.add_argument(
        "--mux-cuts",
        metavar="FILE",
        default=None,
        help="With -m, mux only a chosen cut set: a JSON file {module: {\"cuts\": [index, ...], "
        "\"amounts\": {\"index\": bits}}}, indices as cut_info enumerates them, amounts for "
        "bit-shrink cuts (default 1), as cut_index takes them. A cut-target module left out gets "
        "no mux. Every other select stays a port that drives nothing (inserted: false).",
    )
    parser.add_argument(
        "-j",
        "--max-jobs",
        type=int,
        default=32,
        help="Maximum number of equivalence-check jobs to run in parallel (default: 32)",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="Print concretization/cut debug output (off by default)",
    )
    parser.add_argument(
        "--shrink-with-intermediate",
        action="store_true",
        help="Use the legacy bit-shrink strategy: introduce an intermediate "
        "'<signal>_papercuts' wire with its MSB forced to 0 and redirect reads "
        "to it. The default instead narrows the declaration in place "
        "(e.g. 'logic [7:0] x;' -> 'logic [6:0] x;'). Always on under --method "
        "cegis-comb, whose bit-shrink muxes model exactly this form.",
    )
    parser.add_argument(
        "--const-priority",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="When cuts are combined (consolidation, cut sets), an active force-const cut wins over a binop "
        "cut whose dropped operand reads the forced signal and over a case cut whose selector reads it. "
        "Ternary and if cuts keep priority, and deletions that merely contain a forced read still apply. "
        "Single cuts are unaffected. On by default; off (and not allowed) under --method cegis-comb.",
    )
    parser.add_argument(
        "--binops-in-conditions-only",
        action="store_true",
        help="Restrict the binop cut family to binops inside the condition of "
        "an 'if' statement or a ternary ('?:') -- e.g. the 'x | y' in "
        "'if (x | y)' or the 'x | z' in 'x | z ? b : c'. Binops elsewhere "
        "(branch bodies, assignment RHSs, etc.) are not cut. Other cut "
        "families are unaffected.",
    )
    parser.add_argument(
        "--iterative-bitshrink",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="After a bit-shrink cut is proven equivalent, keep removing bits "
        "from that same signal/dimension one at a time until a shrink fails, "
        "keeping the last passing width (greedy maximal shrink). On by default "
        "under --method fv; pass --no-iterative-bitshrink to disable. Only has "
        "an effect with -e. Costs up to (width-1) extra checks per shrinkable "
        "dimension; the consolidated design reflects each signal's maximal proven "
        "width. Not available under --method cegis-comb, whose muxes remove one bit.",
    )
    parser.add_argument(
        "--max-bitshrink-bits",
        type=int,
        default=0,
        metavar="N",
        help="With --iterative-bitshrink, cap how many bits may be removed from "
        "any one dimension (default 0 = unlimited, bounded only by the "
        "dimension's width-1).",
    )
    parser.add_argument(
        "--backend",
        default="jg",
        choices=sorted(discover_backends()),
        help="Equivalence-checking backend (default: jg)",
    )
    parser.add_argument(
        "--exclude-module",
        action="append",
        metavar="NAME",
        help="Module definition name (or fnmatch glob) to leave uncut: keep it "
        "in the golden source but skip enumerating/checking any cuts on it. "
        "Repeatable. Unions with the backend's recommended defaults.",
    )
    parser.add_argument(
        "--exclude-modules-file",
        default=None,
        help="File listing one module name/glob per line to exclude "
        "('#' comments and blank lines ignored).",
    )
    parser.add_argument(
        "--cut-only",
        action="append",
        metavar="NAME",
        help="Enumerate/check cuts ONLY on modules whose name matches one of "
        "these fnmatch globs; every other module is still elaborated and kept in "
        "the golden source (so it provides real context) but is never cut. "
        "Repeatable. The inverse of --exclude-module; use it to reduce one target "
        "while keeping surrounding logic as context.",
    )
    parser.add_argument(
        "-I",
        "--incdir",
        action="append",
        default=[],
        metavar="DIR",
        help="Add an include-search directory (like +incdir) so inputs that "
        "'`include' headers can be parsed. Repeatable.",
    )
    parser.add_argument(
        "-D",
        "--define",
        action="append",
        default=[],
        metavar="NAME[=VALUE]",
        help="Predefine a macro before preprocessing (like +define). Repeatable.",
    )
    parser.add_argument(
        "--no-default-excludes",
        action="store_true",
        help="Ignore the exclusions the selected backend recommends by default.",
    )
    parser.add_argument(
        "--in-situ",
        action="store_true",
        help="Cut the original source in place: skip elaboration entirely, so "
        "parameters are not concretized, generate loops are not unrolled, and a "
        "module instantiated N times stays ONE definition instead of becoming N "
        "specialized copies. Each cut therefore has to hold for every instance of "
        "the definition it edits (the equivalence check enforces this for free, "
        "since it elaborates at the design top), which yields fewer but "
        "source-actionable cuts. A read-only elaboration is still used to find the "
        "top and to learn signal widths for parameterized bit-shrinks; pass --top "
        "to skip even that.",
    )
    parser.add_argument(
        "--top",
        default=None,
        metavar="NAME",
        help="Name of the design top, for sources that leave more than one module "
        "uninstantiated (unused helpers): only its hierarchy is elaborated and cut. "
        "Under --in-situ it also makes the read-only elaboration optional: a design "
        "that cannot be elaborated is still cuttable (bit-shrinks on parameterized "
        "ranges are then skipped, since their real widths are unknown).",
    )
    parser.add_argument(
        "--fold-constants",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Resolve fully-constant subexpressions in the elaborated source "
        "(e.g. generate-loop junk like '0 * 10') to their folded value "
        "(default: on; use --no-fold-constants to emit the raw arithmetic).",
    )
    parser.add_argument(
        "--prune-dead",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Before enumerating cuts, remove dead code from the elaborated "
        "source -- signals that are never read or never driven, the logic that "
        "solely drives them, and declarations (localparams/typedefs) that become "
        "unused -- iterating to a fixpoint. Also re-prunes each consolidated "
        "module after cutting. Cuts on dead logic would just burn FV checks "
        "proving that deleting something no output reads changes nothing, so "
        "this cuts both enumeration and FV time; pruning only removes "
        "unobservable logic, and the elaboration-vs-original FV gate backstops "
        "it. On by default; --no-prune-dead disables. No effect under --in-situ "
        "(no elaboration/emit step).",
    )
    parser.add_argument(
        "--only-families",
        metavar="LIST",
        default=None,
        help="Comma-separated list of cut families to enumerate/check; all "
        "others are skipped entirely (not scheduled, not consolidated). Valid "
        f"families: {', '.join(CUT_FAMILIES)}. E.g. '--only-families bitshrink' "
        "does only (iterative) bit-shrinks; '--only-families bitshrink,binop' "
        "does both. Default: all families.",
    )
    parser.add_argument(
        "--method",
        choices=("fv", "cegis-comb"),
        default="fv",
        help="How the cuts that pass are chosen (both need -e). 'fv' (default): "
        "check every cut with the backend, consolidate each module's winners, and "
        "check each consolidated module. 'cegis-comb': mux every cut in (implies -m) "
        "and let a CEGIS loop find the largest set of cuts that, together, leave "
        "the logic between the registers unchanged (sound, but stricter than SEC: "
        "cuts valid only through reachability or cancellation are left out); "
        "consolidate that set and check the whole consolidated design with the "
        "backend once. The backend still runs both gates.",
    )
    parser.add_argument(
        "--cegis-solver",
        default="auto",
        metavar="STRATEGY",
        help="--method cegis-comb: SMT strategy for the loop's queries: auto "
        "(yices-smt2, else bitwuzla, else a z3 tactic pipeline), ext:BINARY, "
        "tactic:a,b,c, or qfbv.",
    )
    parser.add_argument(
        "--cegis-timeout",
        type=float,
        default=None,
        metavar="SECONDS",
        help="--method cegis-comb: limit per solver call. A call that runs out "
        "stops the run with an error; default: no limit.",
    )
    parser.add_argument(
        "--fv-time-limit",
        type=int,
        default=None,
        metavar="SECONDS",
        help="Time budget of each per-cut equivalence check; a check that runs out "
        "is inconclusive and the cut is not applied. Also the budget of the final "
        "check of all proven cuts and of each repair check: a final set with no "
        "verdict in it is proven by a chain instead (--chain-*). The gates are not "
        "limited. Default: none, so no chain is ever needed.",
    )
    parser.add_argument(
        "--chain-group-limit", type=int, default=300, metavar="SECONDS",
        help="Chain proof: budget of each group's check; a group not proven in it is "
        "split in half (default: 300).",
    )
    parser.add_argument(
        "--chain-single-limit", type=int, default=900, metavar="SECONDS",
        help="Chain proof: first budget of a single cut's check, or 3x the time of its "
        "own check if longer (default: 900).",
    )
    parser.add_argument(
        "--chain-retry-limit", type=int, default=3600, metavar="SECONDS",
        help="Chain proof: budget of the one retry of a single cut with no verdict, or "
        "twice its first budget if longer; with no verdict again the cut is dropped "
        "(default: 3600).",
    )
    parser.add_argument(
        "--chain-group-size", type=int, default=16, metavar="N",
        help="Chain proof: cuts per group (default: 16).",
    )
    parser.add_argument(
        "--chain-slow-cut", type=float, default=60, metavar="SECONDS",
        help="Chain proof: cuts whose own check took longer go first, one per group "
        "(default: 60).",
    )
    parser.add_argument(
        "--subset-closure", action="store_true",
        help="After the final check, drop kept cuts until every subset of the rest is "
        "equivalent to the original, for a design-space search over the cuts "
        "(papercuts/subset.py). Pinned cuts go on or off together. Writes "
        "outputs/subset_closure.json. Needs -e, --method fv, the jg backend, --clock, "
        "--reset as a signal or its negation, and yosys with the slang plugin. With "
        "--in-situ the golden side is outputs/orig. Uses --chain-group-limit, --chain-group-size and "
        "--chain-retry-limit (single selects, step 0 and the pin-0 check). Scans and "
        "groups run at --jasper-engines; single selects, step 0 and the pin-0 check run "
        "with no engine cap, two at a time.",
    )
    parser.add_argument(
        "--subset-closure-from", default=None, metavar="DIR",
        help="Run only the subset closure, on the kept cuts of an earlier run's outputs "
        "directory (its final_check.json), without checking any cut again. Pass the "
        "earlier run's own arguments: its elaborated design must come out identical "
        "(the gate is then not rerun). DIR must not be ./outputs, which a run replaces. "
        "Implies --subset-closure.",
    )
    parser.add_argument(
        "--cegis-ignore-initial",
        action="store_true",
        help="--method cegis-comb: build the CEGIS netlists with read_slang "
        "--ignore-initial, for designs whose initial blocks it rejects (e.g. "
        "`mem[i] <= $random`). Jasper ignores initial constructs too; ROM contents "
        "loaded in an initial block are then free in the CEGIS model as well.",
    )
    parser.add_argument(
        "--cegis-core-levels",
        default=None,
        metavar="LEVELS",
        help="--method cegis-comb: minimize each conflict core with CaDiCaL (needs python-sat), "
        "at these conflict budgets, e.g. 10,50,250,1000 or 10,50,inf. Off by default: the "
        "solver's raw core is learned as it comes.",
    )
    parser.add_argument(
        "--cegis-individual",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="--method cegis-comb: also check each cut on its own (one solver call "
        "per cut, fewer where a learned conflict core already answers), so the "
        "per-type statistics count valid cuts, not only the selected set. On by "
        "default.",
    )

    # Two-phase parse: resolve the backend, let it add its own args, then parse.
    # Phase 1 runs on a throwaway parser that knows only --backend and has no
    # -h/--help of its own: parsing with the real parser here would make --help
    # exit before the backend has registered its arguments, so they would never
    # appear in the help text.
    pre = argparse.ArgumentParser(add_help=False)
    pre.add_argument("--backend", default="jg")
    pre_args, _ = pre.parse_known_args()
    backend_cls = get_backend(pre_args.backend)
    backend_cls.add_cli_args(parser)
    args = parser.parse_args()

    set_verbose(args.verbose)
    if args.mux_cuts and not args.mux_rewrites:
        parser.error("--mux-cuts chooses which cuts -m muxes; it needs -m")

    # Resolve --only-families into a set (None = all families). Validate names up
    # front so a typo fails fast instead of silently selecting zero cuts.
    only_families: set[str] | None = None
    if args.only_families is not None:
        requested = [f.strip() for f in args.only_families.split(",") if f.strip()]
        unknown = [f for f in requested if f not in CUT_FAMILIES]
        if unknown:
            parser.error(
                f"--only-families: unknown family {unknown} "
                f"(valid: {', '.join(CUT_FAMILIES)})"
            )
        only_families = set(requested)

    if args.method == "cegis-comb":
        if not args.check_equivalence:
            parser.error("--method cegis-comb needs -e: the backend runs both gates and "
                         "checks the consolidated design")
        if args.iterative_bitshrink:
            parser.error("--iterative-bitshrink is not available under --method cegis-comb: "
                         "a bit-shrink mux removes exactly one bit")
        args.iterative_bitshrink = False
        args.mux_rewrites = True  # the loop works on the muxed design
        # The set is proven on the muxes, and a bit-shrink mux is a companion wire
        # whose MSB reads as 0 while the signal keeps its width and its writes.
        # Consolidation must apply that same form. Narrowing the declaration in
        # place is a different rewrite: a constant-index write to the dropped bit
        # stops compiling (vtr__multiclock_reader_writer), and a variable-index
        # read of it becomes an out-of-range X instead of 0.
        args.shrink_with_intermediate = True
        if args.const_priority:
            # The muxes model each cut on its own; const priority would consolidate a different
            # rewrite from the set the search proved.
            parser.error("--const-priority is not supported with --method cegis-comb")
        args.const_priority = False
    elif args.iterative_bitshrink is None:
        args.iterative_bitshrink = True
    if args.const_priority is None:
        args.const_priority = True

    if args.subset_closure_from:
        args.subset_closure = True
    if args.subset_closure:
        from papercuts import subset
        if not args.check_equivalence:
            parser.error("--subset-closure needs -e")
        if args.method != "fv":
            parser.error("--subset-closure needs --method fv")
        if args.backend != "jg":
            parser.error("--subset-closure runs Jasper itself: it needs --backend jg")
        try:
            subset.check_options(clocks=clock_list(args.clock), reset=args.reset)
            subset.check_yosys()
        except subset.SubsetClosureError as e:
            parser.error(str(e))


    backend = backend_cls.from_args(args) if args.check_equivalence else None

    # Modules to keep in the golden source but never cut. Union of the user's
    # --exclude-module / --exclude-modules-file with the backend's recommended
    # defaults (unless --no-default-excludes). Matching is fnmatch, so bare
    # names match exactly and globs (e.g. "lib_*") match families. These
    # patterns feed the elaborator's `ignore` (excluded modules are emitted
    # verbatim under their original names) and are matched again below, via
    # is_excluded, against those same names to skip cutting them. Under
    # --in-situ nothing is emitted or renamed, so they are only matched there.
    exclude_patterns: set[str] = set(args.exclude_module or [])
    if args.exclude_modules_file:
        with open(args.exclude_modules_file) as f:
            for raw in f:
                s = raw.split("#", 1)[0].strip()
                if s:
                    exclude_patterns.add(s)
    if backend is not None and not args.no_default_excludes:
        exclude_patterns |= backend.default_excluded_modules()

    # --cut-only: fnmatch globs; only matching modules are cut. Empty => cut all
    # (minus excludes). Include-dir / macro passthrough for parsing inputs that
    # are not self-contained.
    cut_only_patterns: set[str] = set(args.cut_only or [])
    incdirs = list(args.incdir or [])
    defines = list(args.define or [])

    # TODO: change this to based on the source file directory
    output_dir = "./outputs"

    # --subset-closure-from: read the earlier run before ./outputs is replaced.
    resume = None
    if args.subset_closure_from:
        src = args.subset_closure_from
        if os.path.realpath(src) == os.path.realpath(output_dir):
            parser.error(f"--subset-closure-from {src}: that is ./outputs, which this run replaces; move it aside "
                         "first")
        try:
            with open(os.path.join(src, "final_check.json")) as f:
                fc = json.load(f)
            # the design the cuts were made on: elaborated, or in situ the original split one module per file
            conc_dir = os.path.join(src, "orig" if args.in_situ else "concrete_sources")
            conc_texts = {}
            for fn in sorted(os.listdir(conc_dir)):
                if fn.endswith(".sv"):
                    with open(os.path.join(conc_dir, fn), newline="") as f:  # keep CRLF: compared to print_tree
                        conc_texts[fn[:-3]] = f.read()
        except OSError as e:
            parser.error(f"--subset-closure-from {src}: {e}")
        kept_triples = [(m, int(i), int(a)) for m, i, a in fc["kept"]]
        try:
            described = resume_cut_descriptions(src, fc, {(m, i) for m, i, _ in kept_triples})
        except ValueError as e:
            parser.error(f"--subset-closure-from {src}: {e}")
        resume = {"dir": src, "kept": kept_triples, "described": described, "concrete": conc_texts}

    if os.path.exists(output_dir):
        # A blocking shutil.rmtree here can cost minutes on NFS: a previous run
        # leaves one folder per module, 10k+ cut sources, and -- after an -e run
        # -- a jgproject tree per cut, each unlink a network round-trip. Rename
        # the stale tree aside (one metadata op) and delete it in a detached
        # background process so enumeration starts immediately. start_new_session
        # detaches the rm so it outlives this (possibly short) run.
        stale = f"{output_dir}.stale.{os.getpid()}"
        os.rename(output_dir, stale)
        subprocess.Popen(["rm", "-rf", stale], start_new_session=True)

    os.makedirs(output_dir, exist_ok=True)

    # Live status for an external viewer (`python -m papercuts.status --watch`).
    # Records each equivalence check's lifecycle to outputs/status.json so the
    # user can watch which FV checks are running, and for how long, from a second
    # terminal. Only meaningful when checks actually run (a backend is selected).
    tracker = StatusWriter(output_dir) if backend is not None else None

    # Append-only durable record of every finished check (see append_result). The
    # output dir was just recreated, so this always starts empty.
    results_path = f"{output_dir}/{RESULTS_FILENAME}"

    # The original design, split one module per file: the golden ("spec") side of
    # the elaboration-equivalence gate below, and -- under --in-situ -- the cut
    # spec library itself. Every consumer resolves modules by file stem, so one
    # definition per name is required.
    orig_dir = f"{output_dir}/orig"
    os.makedirs(orig_dir, exist_ok=True)
    orig_sm, orig_opts = make_parse_env(incdirs, defines)
    raw_trees = [SyntaxTree.fromFile(f, orig_sm, orig_opts) for f in args.input_files]
    orig_trees: list[tuple[SyntaxTree, str]] = []
    defined_in: dict[str, str] = {}
    for src, raw in zip(args.input_files, raw_trees):
        for name, tree in chipper.split_tree(raw):
            if name in defined_in:
                raise SystemExit(
                    f"FATAL: module '{name}' is defined in both {defined_in[name]} "
                    f"and {src}. Papercuts addresses modules by name; pass only one "
                    f"definition of each (or exclude the duplicate)."
                )
            defined_in[name] = src
            orig_trees.append((tree, name))
            with open(f"{orig_dir}/{name}.sv", "w") as f:
                f.write(print_tree(tree))

    # `symbolic_ranges[def][signal]` = the (left, right) each of that signal's packed
    # dimensions evaluates to (outermost first), so bit-shrink can narrow
    # parameterized ranges (`logic [WIDTH-1:0] x;`) -- every dimension, including
    # those of multi-packed-dim vectors. Empty => those stay uncut.
    symbolic_ranges: dict[str, dict[str, list[tuple[int, int]]]] = {}
    elab_blob_path = None
    gate_rename_list = ()  # what elaboration renamed, for the gate to pair
    # Dead-code prune summary for the elaborated blob (None => pruning not run,
    # e.g. --no-prune-dead or --in-situ). Recorded into papercuts.log.
    prune_stats = None

    if args.in_situ:
        # MARK: In-situ front end -- no elaboration, no rewriting.
        # The original parameterized definitions ARE the canonical source, so
        # orig_dir doubles as the cut spec lib. A definition is shared by all its
        # instances, so a cut must hold for every one of them -- which the checks
        # below enforce for free, since each elaborates at the design top.
        conc_trees, ctree_dir = orig_trees, orig_dir
        top_name = args.top
        try:
            comp = build_compilation_from(raw_trees)
            symbolic_ranges = chipper.definition_signal_ranges(comp)
            tops = [t.name for t in comp.getRoot().topInstances]
        except Exception as e:
            if top_name is None:
                raise SystemExit(
                    f"FATAL: could not elaborate to discover the top module ({e}). "
                    f"Pass --top NAME to cut without elaborating at all."
                )
            status(f"WARNING: read-only elaboration failed ({e}); bit-shrink cuts "
                   f"on parameterized ranges will be skipped.")
        else:
            if top_name is None:
                if len(tops) != 1:
                    raise SystemExit(
                        f"FATAL: expected exactly one top-level instance, got "
                        f"{tops or 'none'}. Pass --top NAME to choose one."
                    )
                top_name = tops[0]
        if top_name not in defined_in:
            raise SystemExit(f"FATAL: top module '{top_name}' is not among the inputs.")
        # No renaming happens in situ, so a module can be left uncut on its own
        # without dragging its subtree along (unlike the elaborated path below).
        verbatim = {
            n for _, n in conc_trees
            if any(fnmatch.fnmatch(n, p) for p in exclude_patterns)
        }
        status(f"In-situ top: {top_name} ({len(conc_trees)} module definitions, "
               f"not elaborated)")
        if args.prune_dead:
            status("note: --prune-dead has no effect under --in-situ "
                   "(no elaboration/emit step to prune); original source is cut as-is")
    else:
        # MARK: Elaboration -- the canonical front end.
        # Unroll generates, resolve parameters, and flatten hierarchy up front by
        # re-emitting the whole design from a live slang elaboration. Excluded
        # modules are emitted verbatim (opaque boundaries) so they reach the formal
        # tool as their original source and parents instantiate them by their
        # original name. Everything downstream (the FV gate and the cut pipeline)
        # treats the elaborated source as canonical -- chipper.eval_modules
        # concretization is no longer part of the flow.
        status("Elaborating design (unroll + flatten + concretize)...")
        try:
            elab = elaborate_design(args.input_files, flatten=True, ignore=exclude_patterns,
                                    fold_constants=args.fold_constants,
                                    incdirs=incdirs, defines=defines, top=args.top)
        except (ElaborationError, EmitError) as e:
            raise SystemExit(f"FATAL: elaboration failed: {e}")

        if len(elab.tops) != 1:
            raise SystemExit(
                f"FATAL: expected exactly one top-level instance, got {elab.tops or 'none'}. "
                f"Pass --top NAME to choose one."
            )
        top_name = elab.top
        status(f"Elaborated top: {top_name}")

        # Dead-code prune (on by default): drop signals nothing reads or drives,
        # the logic that solely drives them, and now-unused localparams/typedefs,
        # so no cut or FV check is ever spent on logic no output can observe. Only
        # unobservable logic is removed, and the Phase-0 gate below re-proves the
        # pruned blob == original, so an over-prune fails loudly rather than
        # silently. Verbatim/excluded modules are protected (left untouched).
        elab_source = elab.source
        if args.prune_dead:
            status("Pruning dead code (unread/undriven signals)...")
            elab_source, prune_stats = prune_dead_source(
                elab_source, top_name,
                protect_modules=elab.verbatim,
                fold_constants=args.fold_constants,
            )
            status(
                f"Dead-code prune: removed {prune_stats.signals} signal(s), "
                f"{prune_stats.bits} dead bit(s), and {prune_stats.decls} decl(s) "
                f"over {prune_stats.iters} iteration(s)"
            )

        # The elaborated whole-design source is a single self-contained blob (all
        # specialized submodules + verbatim boundaries in one file). Keep it in its
        # own dir so it never pollutes the original-source library used by the gate.
        elab_dir = f"{output_dir}/elab"
        os.makedirs(elab_dir, exist_ok=True)
        elab_blob_path = f"{elab_dir}/{top_name}_elaborated.sv"
        with open(elab_blob_path, "w") as f:
            f.write(elab_source)

        # Canonical per-module sources = the elaborated blob, split one module per
        # file. This replaces the old concretized-tree list and becomes the cut spec
        # lib. split_tree yields (name, tree); the pipeline consumes (tree, name).
        blob_tree = SyntaxTree.fromText(elab_source)
        conc_trees = [(tree, name) for name, tree in chipper.split_tree(blob_tree)]

        # A formal tool pairs uninitialized flops, blackboxes and X sources by name,
        # and flattening a generate scope renames them (ISSUES 96): the gate gets
        # the renames that survived the prune.
        gate_rename_list = gate_renames(elab.renames, build_compilation_from([blob_tree]))

        # The elaborator emits an excluded module AND its whole subtree verbatim
        # (an opaque boundary), so the uncut set is exactly what it emitted
        # verbatim -- not just the pattern-matched names.
        verbatim = elab.verbatim

        ctree_dir = f"{output_dir}/concrete_sources"
        os.makedirs(ctree_dir, exist_ok=True)
        for tree, name in conc_trees:
            with open(f"{ctree_dir}/{name}.sv", "w") as f:
                f.write(print_tree(tree))

        status("Elaboration complete.")

    # Which instance connections are WRITES: a signal connected to a child's output
    # port is driven there, and neither a cut nor a mux may treat it as a read.
    # The same map goes to the cutter and the muxer, like the symbolic ranges.
    #
    # The select indices whose value the compilation knows (`x[32'd58]`, `x[W-1]`
    # with one W in every instance), so a narrowed signal's selects can be
    # rewritten when they are not plain literals. Also one map for both.
    try:
        conc_comp = build_compilation_from([t for t, _ in conc_trees])
        port_directions = chipper.definition_port_directions(conc_comp)
    except Exception as e:
        conc_comp = None
        port_directions = {}
        status(f"WARNING: could not read port directions ({e}); no cut or mux will touch "
               f"a signal inside an instance's port connection.")
    const_indices: dict[str, dict[str, int]] = {}
    if conc_comp is not None:
        const_indices = chipper.definition_const_indices(conc_comp)

    def is_excluded(module_name: str) -> bool:
        return module_name in verbatim

    def is_cut_target(module_name: str) -> bool:
        # --cut-only: when set, enumerate cuts only on modules whose name matches
        # one of the fnmatch globs. Non-matching modules stay in the golden source
        # (real context) but are never cut. Empty => cut all.
        if not cut_only_patterns:
            return True
        return any(fnmatch.fnmatch(module_name, p) for p in cut_only_patterns)

    # Make a directory for the final output sources
    consolidated_dir = f"{output_dir}/consolidated_sources"
    os.makedirs(consolidated_dir, exist_ok=True)

    # Collects each individually-proven ("working") cut's source, populated after
    # equivalence checking (only ever filled on an -e run, where validity is known).
    working_dir = f"{output_dir}/working_cuts"
    os.makedirs(working_dir, exist_ok=True)

    # Let the backend write whatever tool scripts it needs (for jg, the SEC
    # TCL, with any --clock/--reset declarations baked in). Only runs when a
    # backend was selected, i.e. on an -e run.
    if backend is not None:
        backend.prepare()

    # The elaboration-vs-original FV verdict, recorded into papercuts.log below.
    fv_gate_result = None

    # MARK: Phase -1 -- FV environment self-check (LOAD-BEARING).
    # Prove the original design equivalent to itself before trusting the formal
    # tool for anything real. A design is trivially equivalent to itself, so the
    # ONLY way this fails is a broken FV setup (tool not on PATH, no license, or
    # a misconfigured backend). Fail here with a clear, environment-focused
    # message rather than letting the elaboration gate
    # or the per-cut checks below misreport a setup problem as a design or
    # elaboration failure. spec == impl == the original design top, so the verdict
    # depends only on the formal environment, not on the design or elaboration.
    if backend is not None:
        status("FV self-check: verifying original design == itself...")
        selfcheck_dir = f"{output_dir}/fv_selfcheck"
        os.makedirs(selfcheck_dir, exist_ok=True)
        selfcheck_run = Run(
            golden=Design(top_name, orig_dir),
            candidate=Design(top_name, orig_dir),  # same source both sides
            work_dir=selfcheck_dir,
            index=0,
        )
        tracker.set_phase("selfcheck")
        tracker.start(id(selfcheck_run), "selfcheck", "self-check")
        try:
            await backend.check(selfcheck_run)
        finally:
            tracker.finish(
                id(selfcheck_run),
                getattr(selfcheck_run, "verdict", None),
                selfcheck_run.valid,
            )
            append_result(results_path, {
                "ts": time.time(), "phase": "selfcheck", "module": top_name,
                "idx": None, "type": "self-check", "line": None,
                "valid": selfcheck_run.valid,
                "verdict": getattr(selfcheck_run, "verdict", None),
            })
        if not selfcheck_run.valid:
            raise SystemExit("Formal verification setup failed, check FV environment.")
        status("FV self-check passed: formal environment is working.")

    # MARK: Phase 0 -- elaboration-equivalence gate (LOAD-BEARING).
    # Prove the elaborated whole design is equivalent to the original before it is
    # trusted as canonical. Reuses the existing SEC infrastructure: a single
    # is_top check with spec = original design (orig_dir), impl = elaborated blob.
    # Both sides elaborate at the design top; the blob is self-contained so the
    # -y orig_dir search path is harmless. A non-proven verdict is fatal -- every
    # downstream cut is checked against the elaborated golden, so an unfaithful
    # elaboration would silently invalidate the entire run. Vacuous under
    # --in-situ, where the canonical source IS the original (the self-check above
    # already covers that comparison), so it is skipped there.
    #
    # --subset-closure-from: the earlier run's gate covers an identical elaborated
    # design; anything else is an error (its cut indices would not be these).
    if resume is not None:
        now = {name: print_tree(tree) for tree, name in conc_trees}
        diff = sorted(set(now) ^ set(resume["concrete"])
                      | {n for n in set(now) & set(resume["concrete"]) if now[n] != resume["concrete"][n]})
        what = "original design (in situ)" if args.in_situ else "elaborated design"
        where = "orig" if args.in_situ else "concrete_sources"
        if diff:
            raise SystemExit(f"--subset-closure-from {resume['dir']}: the {what} differs from that run's {where} "
                             f"({', '.join(diff[:10])}); rerun with that run's arguments and papercuts version")
        if args.in_situ:
            fv_gate_result = "N/A (in-situ)"
            status(f"Original design identical to {resume['dir']}'s.")
        else:
            fv_gate_result = f"CARRIED OVER from {resume['dir']} (identical elaborated design)"
            status(f"Elaborated design identical to {resume['dir']}: its gate applies.")
    elif backend is not None and elab_blob_path is not None:
        status("FV gate: verifying elaborated design == original...")
        gate_dir = f"{elab_dir}/fv"
        os.makedirs(gate_dir, exist_ok=True)
        gate_run = Run(
            golden=Design(top_name, orig_dir),
            # the blob defines the whole design; the library is never consulted
            candidate=Design(top_name, orig_dir).override(top_name, elab_blob_path),
            work_dir=gate_dir,
            index=0,
            renames=gate_rename_list,
        )
        tracker.set_phase("gate")
        tracker.start(id(gate_run), "gate", "elab-gate")
        try:
            await backend.check(gate_run)
        finally:
            tracker.finish(
                id(gate_run),
                getattr(gate_run, "verdict", None),
                gate_run.valid,
            )
            append_result(results_path, {
                "ts": time.time(), "phase": "gate", "module": top_name,
                "idx": None, "type": "elab-gate", "line": None,
                "valid": gate_run.valid,
                "verdict": getattr(gate_run, "verdict", None),
            })
        if not gate_run.valid:
            verdict = getattr(gate_run, "verdict", "not-proven")
            raise SystemExit(
                f"FATAL: elaborated design {_failed_as(verdict)} the original "
                f"(verdict={verdict}). The elaboration cannot be trusted as "
                f"canonical; aborting. See {gate_dir} for the run artifacts."
            )
        fv_gate_result = (getattr(gate_run, "verdict", None) or "proven").upper()
        status("FV gate passed: elaborated design == original.")
    elif args.in_situ:
        fv_gate_result = "N/A (in-situ)"
    else:
        status("FV gate skipped (no -e/backend); elaborated source is unverified.")

    if args.mux_rewrites:
        # Bit muxes on a parameterized range (--in-situ) are built symbolically when
        # it is a signal's only packed dimension; a chosen cut on a multi-dimensional
        # declaration with a parameterized dimension is an error.
        #
        # The per-family flags follow --only-families, so a select is inserted only
        # where a cut would actually be scheduled. Families left out still RESERVE
        # their select numbers inside insert_muxes -- --only-families does not change
        # what cut_info() enumerates, so cut indices are unchanged and pc_sel<N> has
        # to keep meaning cut N. Those reserved selects become ports that drive
        # nothing.
        fams = only_families if only_families is not None else set(CUT_FAMILIES)
        status("Performing mux rewrites"
               + (f" ({', '.join(sorted(fams))})" if only_families is not None else "")
               + "...")
        mux_dir = f"{output_dir}/muxed_sources"
        # --mux-cuts: per module, the cuts to mux and the bit-shrink amounts.
        chosen: dict[str, tuple[list[int], dict[int, int]]] | None = None
        if args.mux_cuts:
            spec = json.load(open(args.mux_cuts))
            targets = {n for t, n in conc_trees if not is_excluded(n) and is_cut_target(n)}
            unknown = sorted(set(spec) - targets)
            if unknown:
                raise SystemExit(f"--mux-cuts names modules that are not cut targets: {', '.join(unknown)}")
            chosen = {}
            for n, entry in spec.items():
                extra = set(entry) - {"cuts", "amounts"}
                if extra:
                    raise SystemExit(f"--mux-cuts {n}: unknown keys {sorted(extra)}")
                chosen[n] = ([int(i) for i in entry.get("cuts", [])],
                             {int(i): int(a) for i, a in entry.get("amounts", {}).items()})
        mux_targets = {n for _, n in conc_trees if not is_excluded(n) and is_cut_target(n)}
        mb = build_muxed(conc_trees, mux_targets, fams=fams, chosen=chosen, symbolic_ranges=symbolic_ranges,
                         const_indices=const_indices,
                         port_directions=port_directions,
                         binops_in_conditions_only=args.binops_in_conditions_only,
                         shrink_with_intermediate=args.shrink_with_intermediate,
                         const_priority=args.const_priority, suffix=args.mux_suffix, mux_dir=mux_dir)
        n_wired = sum(1 for n in mb.files if mb.forwarded[n])
        status(f"Mux rewrites complete ({len(mb.files)}/{len(conc_trees)} modules, "
               f"{n_wired} wired through hierarchy"
               + (f", renamed with suffix '{args.mux_suffix}'" if mb.renames else "") + ").")

    # MARK: Phase 1 -- enumerate every cut across every module.
    # Enumeration only reads the cut PLAN (pc.cut_info(): type + line per cut,
    # cheap) and records one Run per candidate cut. It does NOT generate cut
    # sources, write files, or create folders here. Generating a cut is the
    # expensive step (a full CST clone + serialize, O(module_size) each), so
    # doing it up front for every cut is what made this phase slow and I/O-heavy.
    # Instead each source is produced just-in-time: in the -e path by the check
    # task that consumes it (so generation overlaps jg latency and only checked
    # cuts ever hit disk); in the no-e path by the writer loop below (the cut
    # sources are that path's deliverable).
    #
    # A cut whose serialized form is byte-identical to the baseline changed
    # nothing -- a cut-generation bug -- and must never reach FV, where it would
    # trivially "prove". Detecting a no-op requires generating the cut, so no-ops
    # are discovered at generation time (in-task for -e, in the writer loop for
    # no-e), not here. Consequently the pre-run plan below is a superset that
    # includes any would-be no-ops; the authoritative no-op accounting lands in
    # papercuts.log (and results.jsonl) once generation has happened.
    status("Enumerating cuts...")
    modules: list[ModuleCuts] = []
    all_runs: list[Run] = []
    golden = Design(top_name, ctree_dir)  # every cut is checked against the whole golden design
    for tree, name in conc_trees:
        cur_dir = f"{output_dir}/{name}"  # created lazily, only when a cut is written
        is_top = name == top_name

        if is_excluded(name) or not is_cut_target(name):
            # Left uncut: it stays in the golden source (already written to
            # ctree_dir) so cuts on modules that instantiate it still see the
            # real logic, but we enumerate and check no cuts on it. Reached either
            # via --exclude-module (verbatim boundary) or --cut-only (non-target).
            modules.append(
                ModuleCuts(
                    name=name,
                    tree=tree,
                    pc=None,
                    is_top=is_top,
                    cut_infos=[],
                    cur_dir=cur_dir,
                    excluded=True,
                )
            )
            status(f"excluding {name} from cuts")
            continue

        ntree = SyntaxTree.fromText(print_tree(tree))
        pc = Papercutter(
            ntree,
            shrink_with_intermediate=args.shrink_with_intermediate,
            binops_in_conditions_only=args.binops_in_conditions_only,
            symbolic_ranges=symbolic_ranges.get(name, {}),
            port_directions=child_port_directions(ntree, port_directions),
            const_indices=const_indices.get(name, {}),
        )
        pc.const_priority = args.const_priority
        cut_infos = list(pc.cut_info())  # (type, line) aligned 1:1 with cut indices

        mod = ModuleCuts(
            name=name,
            tree=tree,
            pc=pc,
            is_top=is_top,
            cut_infos=cut_infos,
            cur_dir=cur_dir,
            shrink_widths=list(pc.cut_shrink_widths()),  # per-index dim width (0 if not bitshrink)
            baseline=print_tree(ntree),
        )
        for idx in range(len(cut_infos)):
            # --only-families: skip cuts outside the selected families. They are
            # never scheduled, logged, or consolidated (everything downstream is
            # driven by mod.runs).
            if only_families is not None and cut_family(cut_infos[idx][0]) not in only_families:
                continue
            cut_path = f"{cur_dir}/{name}_pc{idx}.sv"
            run = Run(
                golden=golden,
                candidate=golden.override(name, cut_path),
                work_dir=cur_dir,
                index=idx,
                rewrite_path=cut_path,
                # one refuted output settles a cut; the rest of the proof is waste
                stop_at_first_cex=True,
                time_limit_s=args.fv_time_limit,
                )
            mod.runs.append(run)
            all_runs.append(run)
        modules.append(mod)

    status(f"{len(all_runs)} candidate cuts across {len(modules)} modules")

    # MARK: Mux manifest -- the contract for whoever consumes the muxed design.
    # Written here, after enumeration, because it joins what the muxer inserted
    # (mb.inserted, captured above) with what the cutter enumerated (cut_infos and
    # cut_pairs, the same objects the log is written from). Anything derived by
    # convention instead -- select name to cut index, a module's `_muxed` name, two
    # cuts on one line being a pair -- has been wrong at least once.
    if args.mux_rewrites:
        golden_files = {mod.name: f"{ctree_dir}/{mod.name}.sv" for mod in modules}
        manifest = build_manifest(
            mode="in-situ" if args.in_situ else "elaborated",
            top=top_name,
            suffix=args.mux_suffix,
            modules=modules,
            muxed_names=mb.renames,
            muxed_files=mb.files,
            golden_files=golden_files,
            inserted=mb.inserted,
            identity=mb.identity,
            amounts=mb.amounts,
            forwarded=mb.forwarded,
            base_dir=output_dir,
            # the backend registers these; a backend without them leaves both unset
            clock=getattr(args, "clock", None),
            reset=getattr(args, "reset", None),
        )
        problems = check_manifest(manifest, muxed_text={
            name: open(path).read() for name, path in mb.files.items()})
        if problems:
            raise SystemExit("mux manifest is inconsistent:\n  " + "\n  ".join(problems))
        manifest_path = write_manifest(manifest, output_dir)
        n_inert = sum(1 for m in manifest["modules"].values() for c in m["cuts"] if not c["inserted"])
        status(f"Mux manifest written to {manifest_path}"
               + (f" ({n_inert} reserved select(s) drive nothing)" if n_inert else ""))

    log_path = f"{output_dir}/papercuts.log"
    plan_path = f"{output_dir}/papercuts.plan.log"

    if not args.check_equivalence:
        # Enumeration-only: the cut sources ARE the deliverable, so generate and
        # write them now (folders created lazily). No-ops are detected here, so
        # this path's plan is exact.
        status("Writing cut sources...")
        for mod in modules:
            if mod.excluded:
                continue
            made_dir = False
            kept: list[Run] = []
            for run in mod.runs:
                cut_src = mod.pc.cut_index_text([run.index])
                if cut_src == mod.baseline:
                    mod.noops.append(run.index)
                    ctype, line = mod.cut_infos[run.index]
                    status(
                        f"WARNING: {mod.name} idx={run.index} {ctype} L{line} is a "
                        f"NO-OP (identical to elaborated source); excluded from FV"
                    )
                    continue
                if not made_dir:
                    os.makedirs(mod.cur_dir, exist_ok=True)
                    made_dir = True
                with open(run.rewrite_path, "w") as f:
                    f.write(cut_src)
                kept.append(run)
            mod.runs = kept

        n_noop = sum(len(m.noops) for m in modules)
        if n_noop:
            status(
                f"WARNING: {n_noop} no-op cut(s) detected (identical to elaborated "
                f"source); excluded from FV. See {log_path}"
            )
        write_cut_plan(plan_path, modules)
        write_papercuts_log(log_path, modules, checked=False, fv_gate=fv_gate_result,
                            prune_stats=prune_stats)
        status(f"Enumeration-only (no -e). Cut summary written to {log_path}")
        return

    # -e path: the plan is written before any FV run, so it is a pre-run superset
    # (no-ops are only discovered as each cut is generated during checking).
    write_cut_plan(plan_path, modules)
    status(
        f"Cut plan ({len(all_runs)} planned tests; no-ops detected during "
        f"checking) written to {plan_path}"
    )

    if args.method == "cegis-comb":
        await cegis_phase(
            args, modules, manifest_path, backend=backend, tracker=tracker,
            ctree_dir=ctree_dir, consolidated_dir=consolidated_dir, top_name=top_name,
            output_dir=output_dir, results_path=results_path, log_path=log_path,
            fv_gate=fv_gate_result, prune_stats=prune_stats,
        )
        tracker.set_phase("done")
        return

    closure_args = dict(modules=modules, conc_trees=conc_trees, only_families=only_families,
                        symbolic_ranges=symbolic_ranges, port_directions=port_directions, ctree_dir=ctree_dir,
                        const_indices=const_indices,
                        output_dir=output_dir, top_name=top_name, backend=backend, results_path=results_path,
                        tracker=tracker)
    if resume is not None:
        # --subset-closure-from: no cut is checked again; the closure runs on that run's kept set. Identical design
        # text does not mean identical numbering (a papercuts change can add or drop cuts), so every kept index
        # must still name the cut (type, line) that run checked.
        bad = resume_numbering_errors(resume["described"], modules)
        if bad:
            raise SystemExit(f"--subset-closure-from {resume['dir']}: {len(bad)} kept cut(s) are numbered differently "
                             f"by this papercuts version ({'; '.join(bad[:10])}); rerun the cuts with this version, "
                             "or close with the version that made that run")
        await subset_closure_phase(args, kept={(m, i): a for m, i, a in resume["kept"]},
                                   semaphore=asyncio.Semaphore(args.max_jobs), source=resume["dir"],
                                   **closure_args)
        tracker.set_phase("done")
        return

    # Label lookup + owning module for progress lines and just-in-time cut
    # generation, keyed by run identity.
    labels = {}
    owner: dict[int, ModuleCuts] = {}
    for mod in modules:
        for run in mod.runs:
            ctype, line = mod.cut_infos[run.index]
            labels[id(run)] = (mod.name, ctype, line)
            owner[id(run)] = mod

    # Register every cut as pending so the status viewer shows the full backlog
    # before the checks start dispatching. Batch: register without flushing, then
    # publish the whole backlog in one write -- flushing per cut re-serializes the
    # growing task list each time (O(n^2)), which stalled startup for minutes on
    # an 11k-cut design.
    tracker.set_phase("cuts")
    for mod in modules:
        for run in mod.runs:
            ctype = mod.cut_infos[run.index][0]
            tracker.register(
                id(run), "cuts", f"{mod.name}_pc{run.index}", ctype, flush=False
            )
    tracker.flush()

    # MARK: Phase 2 -- check every cut in parallel under one global limit.
    # Each task generates its own cut source, writes its file (creating the
    # module folder on demand), then runs the check -- all inside the semaphore,
    # so generation overlaps other checks' jg latency and at most --max-jobs cut
    # sources are ever live at once (keeps the memory bound). A cut that
    # serializes to the baseline is a no-op: recorded and skipped, never sent to
    # FV.
    status(f"Checking equivalence ({len(all_runs)} cuts, max_jobs={args.max_jobs})...")
    # slang's view of each bit-shrink cut's text, against the same golden library.
    oor_check = (OorCheck(ctree_dir, top_name)
                 if any(labels[id(r)][1].startswith("bitshrink") for r in all_runs) else None)
    oor_proven: list[str] = []  # cuts proven despite out-of-range selects: fatal after the gather
    semaphore = asyncio.Semaphore(args.max_jobs)
    total = len(all_runs)
    done = 0
    cut_secs: dict[tuple[str, int], float] = {}

    async def run_with_limit(run: Run):
        nonlocal done
        async with semaphore:
            mod = owner[id(run)]
            mname, ctype, line = labels[id(run)]

            # Generate this cut just-in-time (CPU-bound C++, runs to completion
            # before the loop yields -- safe to call on the shared Papercutter).
            cut_src = mod.pc.cut_index_text([run.index])
            if cut_src == mod.baseline:
                run.noop = True
                mod.noops.append(run.index)
                tracker.finish(id(run), "noop", False)
                append_result(results_path, {
                    "ts": time.time(), "phase": "cuts", "module": mname,
                    "idx": run.index, "type": ctype, "line": line,
                    "valid": False, "verdict": "noop", "elapsed": 0.0,
                })
                done += 1
                status(f"EC {done}/{total}  {mname} idx={run.index} {ctype} L{line}  NO-OP")
                return run

            os.makedirs(mod.cur_dir, exist_ok=True)
            with open(run.rewrite_path, "w") as f:
                f.write(cut_src)

            # Out-of-range selects the cut's own text has (a bit-shrink select the
            # rewrite could not reach): the cut is still checked, but a failure is
            # papercuts' doing, reported as "oor", and a proof is an error.
            run.oor = oor_check.check(mname, cut_src) if oor_check and ctype.startswith("bitshrink") else []
            oor_stop = None

            tracker.start(id(run))
            t0 = time.time()
            try:
                await backend.check(run)
                if run.oor:
                    if run.valid:
                        oor_proven.append(_oor_proven(mname, run, ctype, line, 1, run.oor))
                    run.fv_verdict, run.verdict, run.valid = run.verdict, "oor", False
                # Iterative bit-shrink: once one bit is proven removable, greedily
                # remove more from the same dimension (2, 3, ...) until a check
                # fails, keeping the last passing width. Each probe re-verifies the
                # k-bit-narrower source against the golden original, so it is a
                # standalone proof (probes do not chain). Sequential within this
                # run (reuses its jgproject dir); other runs still parallel.
                if (
                    args.iterative_bitshrink
                    and run.valid
                    and ctype.startswith("bitshrink")
                ):
                    cap = mod.shrink_widths[run.index] - 1  # keep >= 1 bit
                    if args.max_bitshrink_bits > 0:
                        cap = min(cap, args.max_bitshrink_bits)
                    best = 1
                    k = 2
                    while k <= cap:
                        cand = mod.pc.cut_index_text([run.index], {run.index: k})
                        with open(run.rewrite_path, "w") as f:
                            f.write(cand)
                        probe_oor = oor_check.check(mname, cand) if oor_check else []
                        await backend.check(run)
                        if run.valid and probe_oor:
                            oor_proven.append(_oor_proven(mname, run, ctype, line, k, probe_oor))
                            oor_stop = {"amount": k, "fv_verdict": run.verdict, "oor": probe_oor}
                            break
                        if run.valid:
                            best = k
                            k += 1
                        else:
                            if probe_oor:  # why the shrink stopped where it did
                                oor_stop = {"amount": k, "fv_verdict": run.verdict, "oor": probe_oor}
                            break
                    # Restore the maximal proven shrink as this run's result.
                    run.shrink_amount = best
                    run.valid = True
                    run.verdict = "proven"
                    with open(run.rewrite_path, "w") as f:
                        f.write(mod.pc.cut_index_text([run.index], {run.index: best}))
            finally:
                tracker.finish(id(run), getattr(run, "verdict", None), run.valid)
                # The chain proof orders cuts by how long their own check took.
                cut_secs[(mname, run.index)] = round(time.time() - t0, 3)
                # Durable per-cut record, appended the moment the check finishes.
                append_result(results_path, {
                    "ts": time.time(), "phase": "cuts", "module": mname,
                    "idx": run.index, "type": ctype, "line": line,
                    "valid": run.valid, "verdict": getattr(run, "verdict", None),
                    "shrink_amount": run.shrink_amount,
                    "elapsed": cut_secs[(mname, run.index)],
                    **({"fv_verdict": run.fv_verdict, "oor": run.oor} if run.oor else {}),
                    **({"oor_stop": oor_stop} if oor_stop else {}),
                })
            done += 1
            verdict = "PROVEN" if run.valid else ("OOR (out-of-range select in the cut)" if run.oor else "failed")
            bits = f" -{run.shrink_amount}bit" if ctype.startswith("bitshrink") and run.valid else ""
            status(f"EC {done}/{total}  {mname} idx={run.index} {ctype} L{line}  {verdict}{bits}")
            return run

    await asyncio.gather(*(run_with_limit(run) for run in all_runs))
    if oor_proven:
        raise SystemExit(
            f"FATAL: {len(oor_proven)} cut(s) proven by the formal tool although slang finds out-of-range selects "
            "in their text; a cut whose text names bits its declarations no longer have means something different "
            "to each tool, so papercuts will not report it as proven:\n  " + "\n  ".join(oor_proven))

    # Relocate no-ops discovered during checking out of runs so the log and stats
    # treat them as no-ops (ERR rows), not as failed checks.
    for mod in modules:
        if any(getattr(r, "noop", False) for r in mod.runs):
            mod.runs = [r for r in mod.runs if not getattr(r, "noop", False)]

    n_noop = sum(len(m.noops) for m in modules)
    if n_noop:
        status(
            f"WARNING: {n_noop} no-op cut(s) detected (identical to elaborated "
            f"source); excluded from FV. See {log_path}"
        )
    n_valid = sum(1 for run in all_runs if run.valid)
    status(f"done: {n_valid}/{total - n_noop} cuts valid")

    # Persist the per-cut summary before consolidation.
    write_papercuts_log(log_path, modules, checked=True, fv_gate=fv_gate_result,
                        prune_stats=prune_stats)
    status(f"Cut summary written to {log_path}")

    # Collect every individually-proven cut's source into working_cuts/ for easy
    # access, alongside concrete_sources/ and consolidated_sources/. Each file is
    # the module's source with exactly one valid cut applied (<module>_pc<idx>.sv,
    # written by its check task); filenames are module-prefixed so a single flat
    # directory never collides across modules.
    n_working = 0
    for mod in modules:
        for run in mod.runs:
            if run.valid:
                shutil.copy2(run.rewrite_path, working_dir)
                n_working += 1
    status(f"{n_working} working cut source(s) copied to {working_dir}")

    # MARK: Phase 3 -- combine every proven cut and prove the whole design (8).
    # The final check compares the combined design with the elaborated one, which
    # the gate proved equal to the original. A counterexample means cuts conflict,
    # and the set is repaired (7); no verdict within --fv-time-limit means the set
    # is proven by a chain of small checks instead. See repair.py.
    status("Combining the proven cuts...")
    cuts_on = {(m.name, r.index): r.shrink_amount for m in modules for r in m.runs if r.valid}
    cutset = CutSet(modules, prune=args.prune_dead and not args.in_situ, fold_constants=args.fold_constants)
    pairs = {}
    for m in modules:
        if m.pc is None:
            continue
        for x, y in m.pc.cut_pairs():
            if (m.name, x) in cuts_on and (m.name, y) in cuts_on:
                pairs[(m.name, x)], pairs[(m.name, y)] = (m.name, y), (m.name, x)
    checker = Checker(cutset, cuts_on, backend=backend, semaphore=semaphore,
                      work_dir=f"{output_dir}/final", golden_dir=ctree_dir, top=top_name,
                      results_path=results_path, tracker=tracker)
    limits = ChainLimits(group_s=args.chain_group_limit, single_s=args.chain_single_limit,
                         retry_s=args.chain_retry_limit, group_size=args.chain_group_size,
                         slow_s=args.chain_slow_cut)
    tracker.set_phase("final")
    status(f"Verifying the whole design with {len(cuts_on)} cuts...")
    try:
        final = await finalize(checker, list(cuts_on), cut_secs, args.fv_time_limit, limits, pairs=pairs,
                               log=status)
    except FinalCheckError as e:
        await checker.drain()  # leave no formal tool running behind the exit
        write_papercuts_log(log_path, modules, checked=True, fv_gate=fv_gate_result, prune_stats=prune_stats)
        raise SystemExit(f"FATAL: final check: {e}. See {output_dir}/final.")

    # The final design: the elaborated RTL with every kept cut applied.
    kept = {k: cuts_on[k] for k in final.kept}
    texts = cutset.texts(kept)
    for mname, text in texts.items():
        with open(f"{consolidated_dir}/{mname}.sv", "w") as f:
            f.write(text)
    _joint_run(list(texts.values()), consolidated_dir, ctree_dir, top_name)

    info = {(m.name, i): m.cut_infos[i] for m in modules for i in range(len(m.cut_infos))}

    def desc(k):
        return {"module": k[0], "idx": k[1], "type": info[k][0], "line": info[k][1], "amount": cuts_on[k]}

    with open(f"{output_dir}/final_check.json", "w") as f:
        json.dump({
            "proven": len(cuts_on), "first_verdict": final.first_verdict, "kept_count": len(final.kept),
            "kept": [[m, i, cuts_on[(m, i)]] for m, i in final.kept],
            # what each kept index named, so --subset-closure-from can tell a renumbering from the same cut
            "kept_cuts": [desc(k) for k in final.kept],
            "dropped": [{**desc(k), "reason": why} for k, why in final.dropped],
            "conflicts": [[desc(k) for k in c] for c in final.conflicts],
            "added_back": final.added_back, "proof": final.proof, "checks": final.checks,
        }, f, indent=1)
    write_papercuts_log(log_path, modules, checked=True, fv_gate=fv_gate_result, prune_stats=prune_stats,
                        final=final)
    status(f"Final results written to {log_path} and {output_dir}/final_check.json")
    how = f"a chain of {len(final.proof['steps'])} checks" if final.proof["kind"] == "chain" else "one check"
    status(f"Final design PROVEN by {how}: {len(final.kept)} of {len(cuts_on)} proven cuts kept"
           + (f", dropped {', '.join(f'{m}#{i}' for (m, i), _ in final.dropped)}" if final.dropped else ""))

    # MARK: Phase 4 -- subset closure (--subset-closure), on the kept set.
    if args.subset_closure:
        states = await subset_closure_phase(args, kept=kept, semaphore=semaphore, source="this run",
                                            **closure_args)
        write_papercuts_log(log_path, modules, checked=True, fv_gate=fv_gate_result, prune_stats=prune_stats,
                            final=final, closure=states)

    tracker.set_phase("done")


# MARK: subset closure
def resume_cut_descriptions(src: str, final_check: dict, kept: set) -> dict:
    """(type, line) of each kept cut of an earlier run in `src`, as that run numbered them: from final_check.json's
    "kept_cuts" (written since 2026-12-16), else from its papercuts.results.jsonl rows of phase "cuts". A kept cut
    with no record, or records that disagree, is a ValueError."""
    if "kept_cuts" in final_check:
        out = {(c["module"], int(c["idx"])): (c["type"], int(c["line"])) for c in final_check["kept_cuts"]}
    else:
        out, path = {}, os.path.join(src, "papercuts.results.jsonl")
        try:
            with open(path) as f:
                rows = [json.loads(l) for l in f if l.strip()]
        except OSError as e:
            raise ValueError(f"no kept_cuts in final_check.json and no results to number its cuts by ({e})")
        for r in rows:
            k = (r.get("module"), r.get("idx"))
            if r.get("phase") != "cuts" or k not in kept:
                continue
            d = (r["type"], int(r["line"]))
            if out.setdefault(k, d) != d:
                raise ValueError(f"{path}: cut {k[0]}#{k[1]} recorded as both {out[k]} and {d}")
    missing = sorted(kept - set(out))
    if missing:
        raise ValueError(f"no type/line recorded for kept cut(s) {', '.join(f'{m}#{i}' for m, i in missing[:10])}")
    return {k: out[k] for k in kept}


def resume_numbering_errors(described: dict, modules) -> list[str]:
    """Kept cuts of an earlier run ({(module, idx): (type, line)}) whose index names another cut, or none, in this
    run's `modules` (their cut_infos)."""
    now = {(m.name, i): (m.cut_infos[i][0], int(m.cut_infos[i][1]))
           for m in modules if not m.excluded for i in range(len(m.cut_infos))}
    return [f"{m}#{i}: was {t} line {ln}, now " + (f"{now[(m, i)][0]} line {now[(m, i)][1]}" if (m, i) in now
                                                   else "no such cut")
            for (m, i), (t, ln) in sorted(described.items()) if now.get((m, i)) != (t, ln)]


async def subset_closure_phase(args, *, kept: dict, modules, conc_trees, only_families, symbolic_ranges, const_indices,
                               port_directions, ctree_dir, output_dir, top_name, backend, results_path, tracker,
                               semaphore, source: str) -> dict:
    """Mux the kept cuts, run papercuts.subset on them, and write outputs/subset_closure.json. Returns {cut: "free" |
    "pinned" | "dropped" | "unmuxable"} for papercuts.log. Any closure error ends the run (after writing what is known)."""
    from papercuts import subset
    fams = only_families if only_families is not None else set(CUT_FAMILIES)
    by_mod = {m.name: m for m in modules}
    for m, i in kept:
        mod = by_mod.get(m)
        if mod is None or mod.excluded or not 0 <= i < len(mod.cut_infos):
            raise SystemExit(f"FATAL: subset closure: kept cut {m}#{i} is not a cut of this run")
    order = sorted(kept, key=lambda k: ([m.name for m in modules].index(k[0]), k[1]))

    def ctype(k):
        return by_mod[k[0]].cut_infos[k[1]][0]

    chosen: dict[str, tuple[list[int], dict[int, int]]] = {}
    for m, i in order:
        cuts, amts = chosen.setdefault(m, ([], {}))
        cuts.append(i)
        if ctype((m, i)).startswith("bitshrink"):
            amts[i] = kept[(m, i)]
    sub_dir = f"{output_dir}/subset"
    status(f"Subset closure: muxing the {len(kept)} kept cuts...")
    suffix = "_muxed"
    mb = build_muxed(conc_trees, {m.name for m in modules if not m.excluded}, fams=fams, chosen=chosen,
                     symbolic_ranges=symbolic_ranges, port_directions=port_directions, const_indices=const_indices,
                     binops_in_conditions_only=args.binops_in_conditions_only,
                     shrink_with_intermediate=args.shrink_with_intermediate,
                     const_priority=args.const_priority, suffix=suffix, mux_dir=f"{sub_dir}/muxed_sources")
    golden_files = {mod.name: f"{ctree_dir}/{mod.name}.sv" for mod in modules}
    manifest = build_manifest(mode="in-situ" if args.in_situ else "elaborated", top=top_name, suffix=suffix,
                              modules=modules,
                              muxed_names=mb.renames, muxed_files=mb.files, golden_files=golden_files,
                              inserted=mb.inserted, identity=mb.identity, amounts=mb.amounts,
                              forwarded=mb.forwarded,
                              base_dir=output_dir, clock=args.clock, reset=args.reset)
    problems = check_manifest(manifest, muxed_text={n: open(p).read() for n, p in mb.files.items()})
    if problems:
        raise SystemExit("FATAL: subset closure: mux manifest is inconsistent:\n  " + "\n  ".join(problems))
    with open(f"{sub_dir}/mux_manifest.json", "w") as f:
        json.dump(manifest, f, indent=1)
    ports = subset.top_ports(manifest)
    port_of = {(m, i): p for p, (m, i, _) in ports.items()}
    cut_of = {p: k for k, p in port_of.items()}
    # A kept cut whose mux is the identity (mb.identity) needs no select: the muxed design is that cut whether it
    # is on or off, so every certified subset holds with it either way; it is kept free. Any other kept cut with
    # no select cannot be varied by the muxed design (a bit-shrink of an unpacked array read whole, say), so the
    # closure cannot certify it: it is dropped before the closure starts and reported as unmuxable.
    selects, identity, unmuxable = [], [], []
    for k in order:
        p = port_of.get(k)
        if p is not None and ports[p][2]:
            selects.append(p)
        elif k[1] in mb.identity.get(k[0], set()):
            identity.append(k)
        else:
            unmuxable.append(k)
    if identity:
        status(f"Subset closure: {len(identity)} kept cut(s) need no select (the mux is the identity): "
               + ", ".join(f"{m}#{i}" for m, i in identity))
    if unmuxable:
        status(f"Subset closure: dropping {len(unmuxable)} kept cut(s) the muxed design cannot vary: "
               + ", ".join(f"{m}#{i} ({ctype((m, i))})" for m, i in unmuxable))

    reset_name, reset_active = subset.check_options(clocks=clock_list(args.clock), reset=args.reset)
    sess = subset.Session(manifest=manifest, base_dir=output_dir, golden_files=sorted(golden_files.values()),
                          clocks=clock_list(args.clock), reset=args.reset, bbox_array=backend.bbox_array,
                          engines=backend.engines)
    limits = subset.Limits(group_s=args.chain_group_limit, single_s=args.chain_retry_limit,
                           group_size=args.chain_group_size)
    closure = subset.Closure(sess, selects, work_dir=sub_dir, semaphore=semaphore, jobs=args.max_jobs,
                             limits=limits, reset_name=reset_name, reset_active=reset_active,
                             results_path=results_path, tracker=tracker, log=status)

    def desc(p):
        return desc_cut(cut_of[p], p)

    def desc_cut(k, p):
        m, i = k
        t, line = by_mod[m].cut_infos[i]
        return {"module": m, "idx": i, "type": t, "line": line, "amount": kept[(m, i)], "select": p}

    out = {"version": 1, "source": source, "repaired_set": len(kept),
           "limits": {"group_s": limits.group_s, "single_s": limits.single_s, "group_size": limits.group_size,
                      "engines": backend.engines}}
    path = f"{output_dir}/subset_closure.json"
    tracker.set_phase("subset")
    status(f"Subset closure: {len(selects)} selects...")
    t0 = time.time()
    try:
        res = await closure.run()
    except subset.SubsetClosureError as e:
        await closure.drain()
        out.update(error=str(e), checks=closure.n_checks, elapsed_s=round(time.time() - t0, 1))
        with open(path, "w") as f:
            json.dump(out, f, indent=1)
        raise SystemExit(f"FATAL: subset closure: {e}. See {sub_dir} and {path}.")
    await closure.drain()
    multi = len(res.pinned) > 1
    out.update({
        "pinned": [desc(p) for p in res.pinned],
        "kept": [desc(p) for p in res.kept] + [{**desc_cut(k, None), "identity": True} for k in identity],
        "dropped": [{**desc(d["select"]), **{k: v for k, v in d.items() if k != "select"}} for d in res.dropped],
        "unmuxable": [desc_cut(k, None) for k in unmuxable],
        "versions": {
            "pin1": {"pinned_value": 1, "certifies": "every subset of kept, with every pinned cut",
                     "by": "chain from the original design (in situ)" if args.in_situ
                     else "chain from the elaborated design"},
            "pin0": {"pinned_value": 0, "certifies": "every subset of kept, with no pinned cut",
                     "by": "pin-1 version == pin-0 version, kept free" if res.pinned
                     else "identical to pin1 (nothing pinned)"}},
        "not_certified": "subsets with some but not all of the pinned cuts" if multi else None,
        "checks": closure.n_checks, "elapsed_s": round(time.time() - t0, 1),
        "details": res.info,
    })
    with open(path, "w") as f:
        json.dump(out, f, indent=1)
    status(f"Subset closure CERTIFIED: {len(res.kept) + len(identity)} free + {len(res.pinned)} pinned of {len(kept)} "
           "kept cuts"
           + (f" ({len(identity)} free without a select)" if identity else "")
           + (f", dropped {', '.join(d['select'] for d in res.dropped)}" if res.dropped else "")
           + (f", {len(unmuxable)} unmuxable dropped" if unmuxable else "")
           + f". Written to {path}")
    states = {cut_of[p]: "free" for p in res.kept}
    states.update({cut_of[p]: "pinned" for p in res.pinned})
    states.update({cut_of[d["select"]]: "dropped" for d in res.dropped})
    states.update({k: "free" for k in identity})
    states.update({k: "unmuxable" for k in unmuxable})
    return states


if __name__ == "__main__":
    asyncio.run(main())
