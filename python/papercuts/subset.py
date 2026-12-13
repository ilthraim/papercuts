"""Subset closure (--subset-closure): drop cuts until every subset of the kept set is equivalent.

The final check proves the design with every kept cut equal to the elaborated one; it says nothing about the design
with only SOME of them, which is what a design-space search over the cuts builds. This phase proves that, for the
repaired set (the kept cuts of the final check), by checking the muxed design: one select per cut, each select a
free constant -- a no-reset register that holds its value (`s <= s`), so any value chosen at power-up, unchanged
through reset. A proof with a select free covers both settings of it.

A free select is an X in Jasper's reset analysis, which goes wrong two ways:
  reaches reset  a register's reset value depends on the select: the register comes out free and unrelated to it.
  fixes a start  with the select on, a register that starts random in the original gets a fixed start: free, the
                 muxed register looks random too and is paired by name with the original's, hiding the fixed start.
Such selects are PINNED: tied to a constant, which reset analysis handles exactly.

Phases (each a Jasper check or a setup-only scan; all under the pipeline's -j semaphore):
  1. structural  Yosys+slang on the muxed design with the reset held active: the selects whose forward cone reaches
                 any register input during reset. A sound over-approximation: no other select can change a register
                 during reset, so the scans test only these candidates.
  2. pin scan    to a fixed point, from nothing pinned. Per round, setup only: base (P at 1, the rest off); per
                 candidate p not in P: p free (reaches reset if it adds imp reset_x over base) and p at 1 (fixes a
                 start if it adds unmapped spec signals over base). The finds join P.
  3. chain drop  the pin-1 version V1 = P at 1, the kept free. Step 0 compares the elaborated design with V1 with
                 every kept select off; step k compares V1 with the selects L[:lo] free against L[:hi] free. Steps
                 are memoized. A group not proven is halved; a single select not proven (cex or no verdict within
                 --chain-retry-limit) is a drop candidate. Per round the EARLIEST candidate is dropped (later ones
                 may fail only because of it) and the chain reruns, until a round proves every step: by induction
                 every subset of the kept selects, with P at 1, equals the elaborated design.
  4. pin0        the pin-0 version V0 = P at 0, the kept free. A setup scan of the 0 context must find nothing new
                 to pin, then one check V1 == V0 with the kept selects free on both sides; with step 3, V0 equals
                 the elaborated design by transitivity.
The pinned cuts go on or off together: subsets with some but not all of them are NOT certified.

Engines: scans and chain groups run at --jasper-engines. Step 0, a single select's step and the pin-0 check run
UNCAPPED (set_proofgrid_max_local_jobs 0), at most UNCAPPED_JOBS of them at once. Each of them stops the run or drops
a cut, and under a cap Jasper's proof strategy drops part of its engine list (WPF015): on nussinov step 0 (37 flops)
proved in 3 s uncapped, while at 8 engines it proved in seconds in 2 of 11 runs and gave no verdict in the other 9
(one of them an hour long) (2026-12-11).

Errors, never a silent fallback: step 0 not proven, a check with verdict "error"/"unmapped", a proof that leans on a
pairing it should not have (a shared select left unmapped, or an imp reset_x no base run explains), the pin-0 scan
finding a select to pin, and the pin-0 check not proven.

The checks compare against the elaborated design (concrete_sources), which the gate proved equal to the original; in
situ against the original itself (orig/).
Muxed design: outputs/subset/muxed_sources (a check artifact only: the muxed RTL is not a deliverable). Result:
outputs/subset_closure.json.
"""
from __future__ import annotations

import asyncio
import collections
import hashlib
import json
import os
import re
import shutil
import subprocess
import time
from dataclasses import dataclass, field
from typing import Callable

from papercuts.ec import _jg_command, _parse_verdict, _sec_verdict


class SubsetClosureError(Exception):
    """The closure cannot certify its result; the message says why."""


# MARK: options
RESET_FORM = re.compile(r"\s*([!~]?)\s*([A-Za-z_]\w*)\s*")


def check_options(*, clocks: list[str], reset: "str | None") -> tuple[str, str]:
    """The (reset signal, its active value) the closure needs, or an error: a free select is a register clocked by
    the first clock, and the structural filter holds the reset active by name."""
    if not clocks:
        raise SubsetClosureError("--subset-closure needs --clock (a free select is a clocked register)")
    m = RESET_FORM.fullmatch(reset or "")
    if not m:
        raise SubsetClosureError(f"--subset-closure needs --reset as a signal or its negation (rst, !rst_n), "
                                 f"got {reset!r}")
    return m.group(2), "1'b0" if m.group(1) else "1'b1"


def check_yosys() -> None:
    """The structural filter runs yosys with the slang plugin; fail before any check if it cannot."""
    if shutil.which("yosys") is None:
        raise SubsetClosureError("--subset-closure needs yosys on PATH (structural filter)")
    p = subprocess.run(["yosys", "-m", "slang", "-q", "-p", "help read_slang"], capture_output=True, text=True)
    if p.returncode:
        raise SubsetClosureError(f"--subset-closure: yosys cannot load the slang plugin: {p.stderr.strip()[-500:]}")


# MARK: the muxed design with its selects set
def top_ports(manifest: dict) -> dict[str, tuple[str, int, bool]]:
    """{select port on the muxed top: (module, cut index, inserted)}"""
    mods = manifest["modules"]
    top = manifest["top"]
    inserted = {(m, c["index"]): c["inserted"] for m, v in mods.items() for c in v["cuts"]}
    ports = {c["port"]: (top, c["index"], c["inserted"]) for c in mods[top]["cuts"]}
    for f in mods[top]["forwarded"]:
        ports[f["port"]] = (f["module"], f["index"], inserted[(f["module"], f["index"])])
    return ports


def _port_name(p) -> str:
    """The name of one element of a module's port list (ANSI or non-ANSI)."""
    d = getattr(p, "declarator", None)
    if d is not None:
        return d.name.valueText
    n = getattr(p, "name", None)
    if n is not None and hasattr(n, "valueText"):
        return n.valueText
    return str(p).strip()


def _modules_named(tree, name: str) -> list:
    from pyslang.syntax import SyntaxKind
    root = tree.root
    # a tree of one module has that module as its root, not a compilation unit
    members = [root] if root.kind == SyntaxKind.ModuleDeclaration else list(root.members)
    return [m for m in members if m.kind == SyntaxKind.ModuleDeclaration and m.header.name.valueText == name]


def set_selects(src: str, top: str, cfg: dict[str, str], clock: str) -> str:
    """The muxed top's source with its select ports made internal: cfg {port: "0" | "1" | "free"}, one value for
    every select. A free select is a no-reset register that holds its value. The selects are the last ports (the
    muxer appends them, ANSI or non-ANSI; a non-ANSI module also declares them first in its body), so the instance
    hierarchy, and with it Jasper's name pairing, is unchanged. Edited by the parse tree's source offsets, so the
    header's form and layout do not matter."""
    from pyslang.parsing import Token
    from pyslang.syntax import SyntaxKind, SyntaxTree
    for p, val in cfg.items():
        if val not in ("free", "0", "1"):
            raise ValueError(f"select {p}: {val!r}")
    tree = SyntaxTree.fromText(src)
    mods = _modules_named(tree, top)
    if len(mods) != 1:
        raise SubsetClosureError(f"set_selects: {len(mods)} declarations of {top}")
    mod = mods[0]
    h = mod.header
    if h.ports is None or h.ports.kind not in (SyntaxKind.AnsiPortList, SyntaxKind.NonAnsiPortList):
        raise SubsetClosureError(f"set_selects: {top} has no port list")
    elems = [e for e in h.ports.ports if not isinstance(e, Token)]
    names = [_port_name(e) for e in elems]
    is_sel = [n.startswith("pc_sel") for n in names]
    first = is_sel.index(True) if any(is_sel) else len(elems)
    if not all(is_sel[first:]):
        raise SubsetClosureError(f"set_selects: select ports of {top} are not the last ports: {names}")
    sels = names[first:]
    if set(sels) != set(cfg):
        raise SubsetClosureError(f"set_selects: {top}: selects {sorted(set(sels) - set(cfg))} have no value, "
                                 f"{sorted(set(cfg) - set(sels))} are not ports")

    def span(node) -> tuple[int, int]:
        r = node.sourceRange
        return r.start.offset, r.end.offset

    edits = []  # (start, end, replacement)
    if sels:
        cut_from = span(elems[first - 1])[1] if first else h.ports.openParen.location.offset + 1
        cut_to = span(elems[-1])[1]
        edits.append((cut_from, cut_to, ""))
    # non-ANSI: the body declarations of the selects
    for mem in mod.members:
        if mem.kind != SyntaxKind.PortDeclaration:
            continue
        decl = [d.name.valueText for d in mem.declarators if not isinstance(d, Token)]
        if not any(n.startswith("pc_sel") for n in decl):
            continue
        if not all(n in cfg for n in decl):
            raise SubsetClosureError(f"set_selects: {top}: a port declaration mixes selects and other ports: "
                                     f"{decl}")
        edits.append((*span(mem), ""))
    # slang's offsets count bytes (a non-ASCII comment above the header shifts characters against them)
    raw = src.encode()
    semi = h.semi.location.offset
    if raw[semi:semi + 1] != b";":
        raise SubsetClosureError(f"set_selects: {top}: the header's source offsets do not match the text")
    # declared first (a mux may read a select anywhere in the body); the registers' always blocks last, after every
    # port declaration of a non-ANSI module (the clock's included)
    decl, hold = ["", "    // subset closure: the selects"], []
    for p, val in cfg.items():
        if val == "free":
            decl.append(f"    logic {p};")
            hold.append(f"    always @(posedge {clock}) {p} <= {p};")
        else:
            decl.append(f"    wire {p} = 1'b{val};")
    edits.append((semi + 1, semi + 1, "\n".join(decl)))
    if hold:
        end = mod.endmodule.location.offset
        if raw[end:end + 9] != b"endmodule":
            raise SubsetClosureError(f"set_selects: {top}: the endmodule's source offset does not match the text")
        edits.append((end, end, "    // subset closure: the free selects hold their value\n" + "\n".join(hold) + "\n"))
    for a, b, text in sorted(edits, reverse=True):
        raw = raw[:a] + text.encode() + raw[b:]
    src = raw.decode()
    out_tree = SyntaxTree.fromText(src)
    out = _modules_named(out_tree, top)[0]
    left = [_port_name(e) for e in out.header.ports.ports if not isinstance(e, Token)]
    if left != names[:first] or any(d.isError() for d in out_tree.diagnostics):
        raise SubsetClosureError(f"set_selects: {top}: rewriting the select ports went wrong")
    return src


def is_select(name: str, ports) -> bool:
    """A signal of the muxed design (a Jasper path, maybe with a bit range) that is one of the select registers."""
    return name.rsplit(".", 1)[-1].split("[")[0] in ports


def strip_range(x: str) -> str:
    return re.sub(r"\[[^]]*\]$", "", x)


# MARK: Jasper
_TCL_HEAD = """set_proofgrid_per_engine_max_local_jobs 1
set_proofgrid_max_local_jobs {engines}
"""
# One check: compile both sides, reset analysis, reset_x pairing, then prove or stop at setup. A scan repeats it per
# variant in one session. The reset_x pairing pairs an imp bit only with a spec bit that is itself unmapped reset_x
# of the same width (the guarded rule; an unguarded one hid a deleted reset).
_TCL_BODY = r"""
puts "__VARIANT__:{name}"
if {{[catch {{
    clear -all
    check_sec -compile_context spec
    analyze -sv17 {spec_files}
    elaborate -top {spec_top} -bbox_mul 64 -bbox_div 64 -bbox_mod 64{bbox}
    check_sec -compile_context imp
    analyze -sv17 {imp_files}
    elaborate -top {imp_top} -bbox_mul 64 -bbox_div 64 -bbox_mod 64{bbox}
    reset {reset}
    clock {clocks}
    check_sec -setup
    check_sec -auto_map_reset_x_values on
    check_sec -interface
    set imp_top "[check_sec -get_imp_top_instance]."
    set spec_top "[check_sec -get_spec_top_instance]."
    set spec_rx {{}}
    foreach s [check_sec -interface -unmapped -spec -signal_type reset_x] {{
        lappend spec_rx [string range $s [string length $spec_top] end]
    }}
    set init_maps 0
    foreach i [check_sec -interface -unmapped -imp -signal_type reset_x] {{
        set s [string range $i [string length $imp_top] end]
        if {{[lsearch -exact $spec_rx $s] < 0}} {{ continue }}
        if {{[catch {{get_signal_info -width $s}} spec_width]}} {{ continue }}
        if {{$spec_width != [get_signal_info -width $i]}} {{ continue }}
        check_sec -map -init -spec $s -imp $i
        incr init_maps
    }}
    if {{$init_maps}} {{ check_sec -interface }}
    foreach i [check_sec -interface -unmapped -imp -signal_type reset_x] {{ puts "__IMP_RX__:$i" }}
    foreach i [check_sec -interface -unmapped -imp] {{ puts "__IMP_UNMAPPED__:$i" }}
    foreach i [check_sec -interface -unmapped -spec] {{ puts "__SPEC_UNMAPPED__:$i" }}
    if {{"{prove}" eq "yes"}} {{
        set res [check_sec -prove -strategy proof -time_limit {limit}s -cex_limit 1]
        puts "__VERDICT__:$res"
    }} else {{
        puts "__VERDICT__:setup"
    }}
}} err]}} {{ puts "__VERDICT__:error"; puts "__ERR__:$err" }}
"""


@dataclass
class Variant:
    """One design pair for Jasper: the imp is the muxed design with `cfg`; the spec is the elaborated design
    (spec_cfg None) or the muxed design with `spec_cfg`."""
    name: str
    cfg: dict
    spec_cfg: "dict | None" = None


def parse_session(out: str) -> dict[str, dict]:
    """{variant: {"raw", "imp_rx", "imp_unmapped", "spec_unmapped", "err"}} from a session's stdout."""
    res, cur = {}, None
    for line in out.splitlines():
        if line.startswith("__VARIANT__:"):
            cur = res[line.split(":", 1)[1]] = {"raw": None, "imp_rx": [], "imp_unmapped": [], "spec_unmapped": [],
                                                "err": []}
            continue
        if cur is None or not line.startswith("__"):
            continue
        k, _, v = line[2:].partition("__:")
        if k == "VERDICT":
            cur["raw"] = v
        elif k == "IMP_RX":
            cur["imp_rx"].append(v)
        elif k == "IMP_UNMAPPED":
            cur["imp_unmapped"].append(v)
        elif k == "SPEC_UNMAPPED":
            cur["spec_unmapped"].append(v)
        elif k == "ERR":
            cur["err"].append(v)
    return res


@dataclass
class Session:
    """What a Jasper session runs on: the manifest of the muxed design (paths relative to base_dir), the elaborated
    files, the clocking, and the tool settings."""
    manifest: dict
    base_dir: str
    golden_files: list[str]
    clocks: list[str]
    reset: str
    bbox_array: "int | None" = None
    engines: int = 0

    def __post_init__(self):
        # Jasper runs in each session's own directory: every path it reads is absolute
        self.base_dir = os.path.abspath(self.base_dir)
        self.golden_files = [os.path.abspath(f) for f in self.golden_files]
        m = self.manifest
        self.top = m["top"]
        self.muxed_top = m["modules"][self.top]["muxed_name"]
        self.ports = top_ports(m)

    def write_design(self, cfg: dict, dst: str) -> list[str]:
        """The muxed files with the selects set by cfg, under dst; returns them."""
        os.makedirs(dst, exist_ok=True)
        files = []
        for name, v in self.manifest["modules"].items():
            with open(os.path.join(self.base_dir, v["muxed_file"])) as f:
                src = f.read()
            if name == self.top:
                src = set_selects(src, v["muxed_name"], cfg, self.clocks[0])
            path = os.path.join(dst, os.path.basename(v["muxed_file"]))
            with open(path, "w") as f:
                f.write(src)
            files.append(path)
        return sorted(files)

    def tcl(self, wd: str, variants: list[Variant], prove: bool, limit: "int | None",
            engines: "int | None" = None) -> str:
        body = []
        for i, v in enumerate(variants):
            vd = os.path.join(wd, "designs", str(i))
            imp = self.write_design(v.cfg, os.path.join(vd, "imp"))
            if v.spec_cfg is None:
                spec, spec_top = self.golden_files, self.top
            else:
                spec, spec_top = self.golden_files + self.write_design(v.spec_cfg, os.path.join(vd, "spec")), \
                    self.muxed_top
            body.append(_TCL_BODY.format(
                name=v.name, spec_files=" ".join(spec), spec_top=spec_top,
                imp_files=" ".join(self.golden_files + imp), imp_top=self.muxed_top,
                bbox=f" -bbox_a {self.bbox_array}" if self.bbox_array else "",
                reset="{" + self.reset + "}", clocks=" ".join(self.clocks),
                prove="yes" if prove else "no", limit=limit or 0))
        return _TCL_HEAD.format(engines=self.engines if engines is None else engines) + "".join(body) + "exit\n"


async def run_session(sess: Session, wd: str, variants: list[Variant], prove: bool,
                      limit: "int | None", engines: "int | None" = None) -> tuple[dict, str, str]:
    """Run one Jasper session (engines: local proof jobs, None for the session's, 0 for no cap); -> (parse_session
    result, stdout, the jg.log path)."""
    wd = os.path.abspath(wd)
    if os.path.exists(wd):
        shutil.rmtree(wd)
    os.makedirs(wd)
    with open(os.path.join(wd, "run.tcl"), "w") as f:
        f.write(sess.tcl(wd, variants, prove, limit, engines))
    with open(os.path.join(wd, "variants.json"), "w") as f:
        json.dump([{"name": v.name, "cfg": v.cfg, "spec_cfg": v.spec_cfg} for v in variants], f, indent=0)
    proc = await asyncio.create_subprocess_shell(
        f"csh -c '{_jg_command()} -no_gui -proj jgproject run.tcl'", cwd=wd,
        stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
    out, _ = await proc.communicate()
    out = out.decode(errors="replace")
    with open(os.path.join(wd, "out.log"), "w") as f:
        f.write(out)
    return parse_session(out), out, os.path.join(wd, "jgproject", "jg.log")


# MARK: the structural filter
def top_ports_yosys(sess: "Session", wd: str) -> list[tuple[str, int, str]]:
    """[(direction, width, name)] of the golden top's ports, as Yosys (slang front end) elaborates it at its default
    parameters: the wrapper's declarations, whatever the header's form (non-ANSI, parameterized widths). Yosys's JSON
    has no port signedness, so the wrapper connects every port by name (`.*` refuses a signed/unsigned mismatch)."""
    js = os.path.join(wd, "ports.json")
    ys = os.path.join(wd, "ports.ys")
    with open(ys, "w") as f:
        f.write(f"read_slang --ignore-unknown-modules {' '.join(sess.golden_files)} --top {sess.top}\n"
                f"write_json {js}\n")
    p = subprocess.run(["yosys", "-m", "slang", "-q", "-l", os.path.join(wd, "ports.log"), "-s", ys],
                       capture_output=True, text=True)
    if p.returncode:
        raise SubsetClosureError(f"structural filter: yosys failed reading the ports of {sess.top}: "
                                 f"{p.stderr[-2000:]}")
    with open(js) as f:
        mods = json.load(f)["modules"]
    if sess.top not in mods:
        raise SubsetClosureError(f"structural filter: yosys has no module {sess.top}")
    return [(v["direction"], len(v["bits"]), n) for n, v in mods[sess.top]["ports"].items()]


def structural_candidates(sess: Session, selects: list[str], wd: str, reset_name: str,
                          reset_active: str) -> dict:
    """The selects whose forward cone, with the reset held active, reaches any register or memory input.

    Yosys (slang front end) on a wrapper that ties the reset active and the selects of cuts outside `selects` to 0;
    init values dropped, expressions folded, no register optimization: opt_dff would replace a register whose
    reset-time input is constant by that constant from cycle 0, dropping the first reset cycle, where a select can
    still write a register that then holds. Only identities Yosys proves are folded, so a select that is not a
    candidate cannot change any register during reset."""
    os.makedirs(wd, exist_ok=True)
    m = sess.manifest
    ports = top_ports_yosys(sess, wd)
    if reset_name not in [n for *_, n in ports]:
        raise SubsetClosureError(f"structural filter: reset {reset_name} is not a port of {sess.top}")
    decl = [f"    {d} logic [{w - 1}:0] {n}" for d, w, n in ports if n != reset_name]
    decl += [f"    input logic {p}" for p in selects]
    off = sorted(set(sess.ports) - set(selects))
    conns = ([f".{reset_name}({reset_active})"] + [f".{n}({n})" for *_, n in ports if n != reset_name]
             + [f".{p}({p})" for p in selects] + [f".{p}(1'b0)" for p in off])
    wrap = os.path.join(wd, "pcw_rst.sv")
    with open(wrap, "w") as f:
        f.write("module pcw_rst (\n" + ",\n".join(decl) + "\n);\n"
                f"    {sess.muxed_top} dut({', '.join(conns)});\nendmodule\n")
    muxed = [os.path.join(sess.base_dir, v["muxed_file"]) for v in m["modules"].values()]
    js = os.path.join(wd, "net.json")
    ys = os.path.join(wd, "run.ys")
    with open(ys, "w") as f:
        f.write(f"read_slang --ignore-unknown-modules {' '.join(sess.golden_files + muxed)} {wrap} --top pcw_rst\n"
                "hierarchy -top pcw_rst\nproc\nflatten\n"
                # keep every register and memory: with the reset tied the outputs are constant, so without this the
                # whole datapath is unobservable and opt_clean deletes it
                "setattr -set keep 1 t:$*dff* t:$*latch* t:$mem* t:$sr t:$ff\n"
                # no init values (Jasper ignores them), expressions only (no opt_dff, no opt -full)
                f"setattr -unset init w:*\nopt_expr\nopt_merge\nopt_clean\nopt_expr\nopt_clean\nwrite_json {js}\n")
    p = subprocess.run(["yosys", "-m", "slang", "-q", "-l", os.path.join(wd, "yosys.log"), "-s", ys],
                       capture_output=True, text=True)
    if p.returncode:
        raise SubsetClosureError(f"structural filter: yosys failed: {p.stderr[-2000:]}")
    with open(js) as f:
        mod = json.load(f)["modules"]["pcw_rst"]
    return reachable_registers(mod, selects)


def _is_reg(t: str) -> bool:
    return "dff" in t or "latch" in t or t in ("$ff", "$sr") or t.startswith("$mem")


def reachable_registers(mod: dict, selects: list[str]) -> dict:
    """{"candidates": [...], "absent": [...], "regs_of": {select: [register cells]}} over a Yosys JSON module: forward
    reach from each select port through every cell, registers included (reset analysis runs several cycles)."""
    sinks = collections.defaultdict(list)
    outs = {}
    for name, c in mod["cells"].items():
        dirs = c["port_directions"]
        outs[name] = []
        for port, bits in c["connections"].items():
            for b in bits:
                if not isinstance(b, int):
                    continue
                if dirs.get(port) == "input":
                    sinks[b].append(name)
                elif dirs.get(port) == "output":
                    outs[name].append(b)
    cand, absent, regs_of = [], [], {}
    for s in selects:
        if s not in mod["ports"]:
            absent.append(s)  # folded away: no influence at all
            continue
        seen_bits, seen_cells, regs = set(), set(), set()
        stack = [b for b in mod["ports"][s]["bits"] if isinstance(b, int)]
        while stack:
            b = stack.pop()
            if b in seen_bits:
                continue
            seen_bits.add(b)
            for c in sinks.get(b, ()):
                if c in seen_cells:
                    continue
                seen_cells.add(c)
                if _is_reg(mod["cells"][c]["type"]):
                    regs.add(c)
                stack.extend(outs[c])
        if regs:
            cand.append(s)
            regs_of[s] = sorted(regs)[:20]
    return {"candidates": cand, "absent": absent, "regs_of": regs_of}


# MARK: the closure
UNCAPPED_JOBS = 2   # uncapped checks at once (each takes ~28 engines); they also hold a -j slot


@dataclass
class Limits:
    group_s: int = 300      # a chain group not proven in it is halved
    single_s: int = 3600    # step 0, a single select's step, and the pin-0 check (these run uncapped)
    group_size: int = 16


@dataclass
class Result:
    pinned: list = field(default_factory=list)
    kept: list = field(default_factory=list)
    dropped: list = field(default_factory=list)
    info: dict = field(default_factory=dict)


class Closure:
    """The four phases over one muxed design. `selects` are the kept cuts' select ports, in chain order."""

    def __init__(self, sess: Session, selects: list[str], *, work_dir: str, semaphore, jobs: int, limits: Limits,
                 reset_name: str, reset_active: str, results_path: "str | None" = None, tracker=None,
                 log: Callable[[str], None] = lambda s: None):
        self.s, self.selects = sess, list(selects)
        self.work, self.sem, self.jobs, self.lim = os.path.abspath(work_dir), semaphore, max(1, jobs), limits
        self.reset_name, self.reset_active = reset_name, reset_active
        self.results_path, self.tracker, self.log = results_path, tracker, log
        self.zero = {p: "0" for p in sess.ports}
        self.n_checks = 0
        self._memo: dict[str, asyncio.Task] = {}
        self._live: list[asyncio.Task] = []  # every chain step task, for drain()
        self._usem = asyncio.Semaphore(UNCAPPED_JOBS)

    def _sel(self, x: str) -> bool:
        return is_select(x, self.s.ports)

    async def drain(self) -> None:
        """Wait for every chain check still running (stale ones after an error included): nothing is cancelled,
        which would orphan Jasper."""
        pending = [t for t in list(self._memo.values()) + self._live if not t.done()]
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)

    def _record(self, kind: str, why: str, verdict: str, elapsed: float, limit, extra: dict) -> None:
        if self.results_path:
            with open(self.results_path, "a") as f:
                f.write(json.dumps({"ts": time.time(), "phase": "subset", "module": self.s.top, "idx": -1,
                                    "type": f"{kind}: {why}", "line": None, "valid": verdict == "proven",
                                    "verdict": verdict, "elapsed": elapsed, "limit": limit, **extra}) + "\n")

    # one check, one scan
    async def check(self, name: str, cfg: dict, spec_cfg: "dict | None", limit: int, why: str,
                    uncapped: bool = False) -> dict:
        """Prove imp (cfg) == spec (spec_cfg, or the elaborated design); -> the session record with "verdict" one of
        proven / cex / inconclusive. Anything else is an error. uncapped: no engine cap (module docstring)."""
        if uncapped:
            async with self._usem:
                return await self._check(name, cfg, spec_cfg, limit, why, 0)
        return await self._check(name, cfg, spec_cfg, limit, why, None)

    async def _check(self, name, cfg, spec_cfg, limit, why, engines) -> dict:
        async with self.sem:
            self.n_checks += 1
            tid = ("subset", name)
            if self.tracker is not None:
                self.tracker.start(tid, "subset", why)
            t0 = time.time()
            verdict = None
            try:
                res, out, jg_log = await run_session(self.s, os.path.join(self.work, name),
                                                     [Variant(name, cfg, spec_cfg)], True, limit, engines)
                r = res.get(name)
                if r is None or r["raw"] is None:
                    verdict = "error"
                else:
                    verdict = _parse_verdict(f"__PC_VERDICT__:{r['raw']}", 0)
                    if verdict == "proven":
                        verdict = _sec_verdict(f"__PC_VERDICT__:{r['raw']}", 0, jg_log)
            finally:
                if self.tracker is not None:
                    self.tracker.finish(tid, verdict, verdict == "proven")
            elapsed = round(time.time() - t0, 1)
            eng = self.s.engines if engines is None else engines
            self._record("check", why, verdict, elapsed, limit, {"key": name, "engines": eng})
            if verdict not in ("proven", "cex", "inconclusive"):
                err = (r or {}).get("err") if r else None
                raise SubsetClosureError(f"{why}: check {name} gave {verdict!r} {err or ''} "
                                         f"(see {os.path.join(self.work, name)})")
            return {**r, "verdict": verdict, "elapsed": elapsed, "limit": limit, "engines": eng}

    async def scan(self, name: str, cfgs: dict[str, dict]) -> dict[str, dict]:
        """Setup only, per variant {name: cfg} against the elaborated design; sessions of many variants (Jasper's
        startup paid once per session), split over the -j jobs."""
        items = list(cfgs.items())
        n = min(self.jobs, max(1, len(items) // 8))
        chunks = [items[i::n] for i in range(n)]

        async def one(i, chunk):
            async with self.sem:
                self.n_checks += 1
                tid = ("subset", f"{name}/{i}")
                if self.tracker is not None:
                    self.tracker.start(tid, "subset", f"{name}: setup scan of {len(chunk)}")
                t0 = time.time()
                ok = False
                try:
                    res, _, _ = await run_session(self.s, os.path.join(self.work, name, str(i)),
                                                  [Variant(k, c) for k, c in chunk], False, None)
                    ok = all(res.get(k, {}).get("raw") == "setup" for k, _ in chunk)
                finally:
                    if self.tracker is not None:
                        self.tracker.finish(tid, "setup" if ok else "error", ok)
                self._record("scan", name, "setup" if ok else "error", round(time.time() - t0, 1), None,
                             {"variants": len(chunk)})
                bad = [k for k, _ in chunk if res.get(k, {}).get("raw") != "setup"]
                if bad:
                    raise SubsetClosureError(f"{name}: no setup result for {bad[:5]} "
                                             f"({[res.get(k, {}).get('err') for k in bad[:2]]}); "
                                             f"see {os.path.join(self.work, name, str(i))}")
                return res

        out = {}
        for r in await asyncio.gather(*(one(i, c) for i, c in enumerate(chunks))):
            out.update(r)
        return out

    def _finds(self, sc: dict, base: str, names: list[str]) -> tuple[dict, dict, set]:
        """Selects that reach reset (f_<p> adds imp reset_x over base) or fix a start (t1_<p> adds unmapped spec
        signals over base); -> (reach, fix, base's non-select imp reset_x)."""
        b_rx = {x for x in sc[base]["imp_rx"] if not self._sel(x)}
        b_su = set(sc[base]["spec_unmapped"])
        reach, fix = {}, {}
        for p in names:
            new = sorted({x for x in sc[f"f_{p}"]["imp_rx"] if not self._sel(x)} - b_rx)
            if new:
                reach[p] = new
            new = sorted(set(sc[f"t1_{p}"]["spec_unmapped"]) - b_su)
            if new:
                fix[p] = new
        return reach, fix, b_rx

    # phase 2
    async def pin_scan(self, candidates: set[str]) -> tuple[list[str], list[str], list[dict]]:
        """-> (pinned, the final base's non-select imp reset_x, rounds)."""
        P: list[str] = []
        rounds = []
        while True:
            pin = {**self.zero, **{p: "1" for p in P}}
            rest = [p for p in self.selects if p not in P and p in candidates]
            cfgs = {"base": pin}
            cfgs.update({f"f_{p}": {**pin, p: "free"} for p in rest})
            cfgs.update({f"t1_{p}": {**pin, p: "1"} for p in rest})
            sc = await self.scan(f"pin_scan/r{len(rounds)}", cfgs)
            reach, fix, b_rx = self._finds(sc, "base", rest)
            rounds.append({"pinned": list(P), "tested": len(rest), "reaches_reset": reach, "fixes_start": fix})
            self.log(f"subset closure: pin scan round {len(rounds) - 1}: {len(rest)} tested, "
                     f"{len(set(reach) | set(fix))} new to pin")
            if not reach and not fix:
                return P, sorted(b_rx), rounds
            P = [p for p in self.selects if p in set(P) | set(reach) | set(fix)]

    # phase 3
    async def chain_drop(self, P: list[str], base_rx: list[str]) -> tuple[list[str], list[dict], list[dict], int]:
        """-> (kept, dropped, steps of the proving round, rounds)."""
        Pset = set(P)
        U0 = set(base_rx)
        Ubase = {strip_range(x) for x in U0}
        lim = self.lim

        def cfg_of(L, n):
            return {**self.zero, **{p: "1" for p in P}, **{p: "free" for p in L[:n]}}

        async def step(L, lo, hi) -> dict:
            cfg = cfg_of(L, hi)
            spec = None if hi == 0 else cfg_of(L, lo)
            single = hi == 0 or hi - lo == 1
            limit = lim.single_s if single else lim.group_s
            key = hashlib.sha1(json.dumps([cfg, spec, limit], sort_keys=True).encode()).hexdigest()[:12]
            if key not in self._memo:
                why = "chain step 0" if hi == 0 else f"chain step {lo}-{hi}"
                self._memo[key] = asyncio.ensure_future(self.check(f"chain/{key}", cfg, spec, limit, why,
                                                                   uncapped=single))
            r = await self._memo[key]
            shared = set(L[:lo])
            unmapped = [x for x in r["imp_unmapped"] + r["spec_unmapped"]
                        if x.rsplit(".", 1)[-1].split("[")[0] in shared]
            left = sorted(x for x in r["imp_rx"]
                          if not self._sel(x) and x not in U0 and strip_range(x) not in Ubase)
            if r["verdict"] == "proven" and (unmapped or left):
                raise SubsetClosureError(
                    f"chain step {lo}-{hi} ({key}) proven, but it leans on a pairing it should not: "
                    f"shared selects unmapped {unmapped[:5]}, unexplained imp reset_x {left[:5]}")
            return {"lo": lo, "hi": hi, "key": key, "verdict": r["verdict"], "elapsed": r["elapsed"],
                    "limit": r["limit"], "engines": r.get("engines"), "selects": L[lo:hi]}

        L = [p for p in self.selects if p not in Pset]
        dropped: list[dict] = []
        rnd = 0
        while True:
            todo = [(0, 0)] + [(i, min(i + lim.group_size, len(L))) for i in range(0, len(L), lim.group_size)]
            def launch(lo, hi):
                t = asyncio.ensure_future(step(L, lo, hi))
                self._live.append(t)
                return t

            pending = {launch(lo, hi) for lo, hi in todo}
            cand, done_steps = [], []
            while pending:
                fin, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
                for t in fin:
                    s = t.result()
                    if s["verdict"] == "proven":
                        done_steps.append(s)
                        continue
                    lo, hi = s["lo"], s["hi"]
                    if hi == 0:
                        raise SubsetClosureError(
                            f"chain step 0 {s['verdict']}: the pinned cuts at 1 with every other cut off are not "
                            f"equal to the elaborated design")
                    if hi - lo > 1:
                        mid = (lo + hi) // 2
                        pending |= {launch(a, b) for a, b in ((lo, mid), (mid, hi))}
                    else:
                        cand.append((lo, s["verdict"]))
            self.log(f"subset closure: chain round {rnd}: {len(L)} selects, "
                     f"{len(cand)} single(s) not proven")
            if not cand:
                steps = sorted(done_steps, key=lambda s: (s["hi"] > 0, s["lo"], s["hi"]))
                return L, dropped, steps, rnd + 1
            i, v = min(cand)
            sel = L.pop(i)
            dropped.append({"select": sel, "reason": "timeout" if v == "inconclusive" else "cex", "round": rnd,
                            "position": i, "later_candidates": [L[j - 1] for j, _ in sorted(cand)[1:]]})
            self.log(f"subset closure: drop {sel} ({dropped[-1]['reason']}, round {rnd})")
            rnd += 1

    # phase 4
    async def pin0(self, P: list[str], K: list[str], candidates: set[str]) -> dict:
        test = [p for p in K if p in candidates]
        cfgs = {"base0": dict(self.zero), "base1": {**self.zero, **{p: "1" for p in P}}}
        cfgs.update({f"f_{p}": {**self.zero, p: "free"} for p in test})
        cfgs.update({f"t1_{p}": {**self.zero, p: "1"} for p in test})
        sc = await self.scan("pin0_scan", cfgs)
        reach, fix, b_rx = self._finds(sc, "base0", test)
        # registers the pinned cuts give a fixed start: random in the original, fixed in V1; in the V1 == V0 check
        # they are random on the imp (V0) side only, so unmapped there and free (stricter)
        fixed1 = {x for x in sc["base1"]["spec_unmapped"] if not self._sel(x)}
        info = {"tested": len(test), "base_imp_rx": sorted(b_rx), "fixed_by_pinned": sorted(fixed1),
                "reaches_reset": reach, "fixes_start": fix}
        if reach or fix:
            raise SubsetClosureError(f"pin-0 scan: the 0 context needs more pinned selects (reaches reset "
                                     f"{sorted(reach)}, fixes a start {sorted(fix)}); the pin set would differ "
                                     f"between the versions")
        v1 = {**self.zero, **{p: "1" for p in P}, **{p: "free" for p in K}}
        v0 = {**self.zero, **{p: "free" for p in K}}
        r = await self.check("pin0_check", v0, v1, self.lim.single_s, "pin-1 version == pin-0 version",
                             uncapped=True)
        Kset = set(K)
        unmapped = [x for x in r["imp_unmapped"] + r["spec_unmapped"] if x.rsplit(".", 1)[-1].split("[")[0] in Kset]
        # imp names carry the top instance prefix, spec names do not
        left = sorted(x for x in r["imp_rx"]
                      if not self._sel(x) and x not in b_rx and x.split(".", 1)[-1] not in fixed1)
        info["check"] = {"verdict": r["verdict"], "elapsed": r["elapsed"], "limit": r["limit"], "engines": r.get("engines"),
                         "unmapped_selects": unmapped, "unexplained_reset_x": left}
        if r["verdict"] != "proven" or unmapped or left:
            raise SubsetClosureError(f"pin-0 version not certified: {r['verdict']}"
                                     + (f", kept selects unmapped {unmapped[:5]}" if unmapped else "")
                                     + (f", unexplained imp reset_x {left[:5]}" if left else ""))
        return info

    async def run(self) -> Result:
        res = Result()
        if not self.selects:
            res.info = {"note": "no kept cuts"}
            return res
        st = structural_candidates(self.s, self.selects, os.path.join(self.work, "structural"),
                                   self.reset_name, self.reset_active)
        cands = set(st["candidates"])
        self.log(f"subset closure: structural filter: {len(cands)} of {len(self.selects)} selects can affect reset")
        P, base_rx, rounds = await self.pin_scan(cands)
        self.log(f"subset closure: pinned {len(P)} after {len(rounds)} scan round(s)")
        K, dropped, steps, n_rounds = await self.chain_drop(P, base_rx)
        self.log(f"subset closure: pin-1 version proven: {len(K)} kept, {len(dropped)} dropped")
        p0 = await self.pin0(P, K, cands) if P else None
        if P:
            self.log(f"subset closure: pin-0 version proven ({p0['check']['elapsed']:.0f} s)")
        res.pinned, res.kept, res.dropped = P, K, dropped
        res.info = {"structural": {"selects": len(self.selects), **st},
                    "pin_scan": {"rounds": rounds, "base_imp_rx": base_rx},
                    "chain": {"rounds": n_rounds, "steps": steps},
                    "pin0": p0 if P else "identical to the pin-1 version (nothing pinned)"}
        return res
