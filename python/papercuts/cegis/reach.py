"""
Cut checks from the states the original design reaches: the reachable-state
counterpart of comb.CombCegis's register-correspondence spec.

For a set S of cuts (every other select off), the question is

    for every state s the original reaches from reset, and every input x:
        outputs(s, x, S on) == outputs(s, x, all off)
        next(s, x, S on)    == next(s, x, all off)

If it holds, every register of the cut design equals its twin at every step
(induction on time: equal states are reachable states), so the cut design is
sequentially equivalent to the original. Unlike the register-correspondence
spec it never fails on a state the design cannot reach, so cuts valid only
through reachability (a bit that stays 0, a branch whose writes are already
the register's value there) pass. What it still misses: a cut whose register
values differ from the original's but never reach an output.

The model is ONE copy of the muxed design's registers and two copies of its
combinational logic: A with every select 0 (the original), B with the selects
in S at 1. Logic no select in S reaches is shared, so B is only the cone of S.
The registers follow A. The state space is the original design's, not a
product machine's, and a model checker (pono's IC3 engines) proves it
unbounded, or finds a trace from reset that tells A and B apart. Before that,
OneStep.falsify runs the original on random inputs and evaluates every
select's difference at each state it visits: most invalid cuts fall there,
including those only a long trace reaches, which BMC and IC3 are slow to find.

Reset is asserted in the first step and held off after, so checking starts
from the reset state. Without one, every power-up state counts as reachable.
X sources (yosys gives each its own input) are one value per step shared by A
and B, which is how Jasper's X auto-mapping pairs the copies of one source.

    m = OneStep.from_files(rtl, muxed_top, workdir, selects, reset="reset")
    m.falsify(selects)                                   # {select: (run, step)}
    m.check({"pc_sel9"}, f"{workdir}/pc_sel9.btor")      # Verdict("proven" | "cex" | "unknown", ...)
"""

from __future__ import annotations

import os
import random
import signal
import subprocess
import time
from dataclasses import dataclass

from pyosys import libyosys as ys

from papercuts.cegis.netlist import FRONT_END, _stdout_to, control_inputs, script_file
from papercuts.cegis.xpair import XReport, _rewrite_divs

# Node arguments of each op after the sort id; slice and the extends also carry
# integer immediates, which are copied verbatim.
_ARGS = {"slice": 1, "uext": 1, "sext": 1, "ite": 3,
         "not": 1, "inc": 1, "dec": 1, "neg": 1, "redand": 1, "redor": 1, "redxor": 1}
_IMMS = {"slice": 2, "uext": 1, "sext": 1}
_BINARY = {"and", "or", "xor", "nand", "nor", "xnor", "implies", "iff", "add", "sub", "mul", "udiv", "urem",
           "sdiv", "srem", "smod", "sll", "srl", "sra", "rol", "ror", "eq", "neq", "ult", "ulte", "ugt", "ugte",
           "slt", "slte", "sgt", "sgte", "concat", "uaddo", "saddo", "usubo", "ssubo", "umulo", "smulo", "sdivo"}
_LEAVES = {"input", "state", "const", "constd", "consth", "zero", "one", "ones"}


def build_design_btor(rtl: list[str], top: str, out_base: str, slang_args: tuple[str, ...] = ()) -> list[str]:
    """`top` alone -> `<out_base>.btor`, through the same front end as
    netlist.build_btor (power-up free, async resets made synchronous). A division
    by zero becomes an X, as in the miter. Returns the inputs reaching a clock or
    asynchronous control (netlist.control_inputs): a select among them changes
    what the model cannot see."""
    script = FRONT_END.format(files=" ".join(rtl), top=top, slang_args=" ".join(slang_args),
                              pre=f"{out_base}.pre.il", out=f"{out_base}.il")
    r = subprocess.run(["yosys", "-q", "-s", script_file(script, f"{out_base}.front.ys")],
                       capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError(f"yosys front end failed on {top}:\n{r.stdout[-2000:]}{r.stderr[-2000:]}")
    d = ys.Design()
    with _stdout_to(f"{out_base}.pyosys.log"):
        ys.run_pass(f"read_rtlil {out_base}.pre.il", d)
        control = control_inputs(d)
    d = ys.Design()
    with _stdout_to(f"{out_base}.pyosys.log"):
        ys.run_pass(f"read_rtlil {out_base}.il", d)
        _rewrite_divs(d.top_module(), XReport())
        ys.run_pass(f"write_btor -s -x {out_base}.btor", d)
    return control


@dataclass
class _Node:
    nid: int
    op: str
    sort: int  # sort id, or 0 for lines without one
    args: list[int]  # node ids
    imms: list[str]  # integer immediates / constant digits, verbatim
    sym: str | None


@dataclass
class Verdict:
    verdict: str  # "proven" | "cex" | "unknown"
    seconds: float
    engine: str
    detail: str = ""


class OneStep:
    def __init__(self, btor_text: str, selects: list[str], reset: str | None = None):
        self.nodes: dict[int, _Node] = {}
        self.order: list[int] = []
        self.sorts: dict[int, tuple[str, ...]] = {}
        self.outputs: list[int] = []
        self.next: list[tuple[int, int, int]] = []  # (sort, state, value)
        self.init: list[tuple[int, int, int]] = []
        self.constraints: list[int] = []
        self.inputs: dict[str, int] = {}
        for raw in btor_text.splitlines():
            line = raw.split(";", 1)[0].strip()
            if line:
                self._parse(line.split())
        missing = [s for s in selects if s not in self.inputs]
        if missing:
            raise ValueError(f"selects that are not inputs of the BTOR2: {missing[:10]}")
        self.selects = set(selects)
        self.reset, self.reset_low = None, False
        if reset:
            name = reset.strip()
            self.reset_low = name[:1] in "!~"
            self.reset = name.lstrip("!~ ")
            if self.reset not in self.inputs:
                raise ValueError(f"reset {self.reset!r} is not an input of the BTOR2")
        # selects each node depends on, for sharing what S does not reach
        self.deps: dict[int, frozenset] = {}
        for nid in self.order:
            nd = self.nodes[nid]
            if nd.op == "input":
                self.deps[nid] = frozenset([nd.sym]) if nd.sym in self.selects else frozenset()
            elif nd.op in _LEAVES:
                self.deps[nid] = frozenset()
            else:
                self.deps[nid] = frozenset().union(*(self.deps[a] for a in nd.args))

    # ------------------------------------------------------------ simulate
    def falsify(self, selects: list[str], runs: int = 16, steps: int = 1000, seed: int = 0) -> dict[str, tuple]:
        """Random runs of the original from reset; at every state they visit, each
        select's one-step difference is evaluated concretely. -> {select: (run,
        step)} for the selects some visited state refutes. Each is a genuine
        counterexample to this module's spec (the state is reachable and the cut
        changes an output or a register there), not necessarily to sequential
        equivalence: the difference may never reach an output. A model checker
        finds shallow ones as fast, but not those behind a long loop (xtea's 32
        rounds, about 260 steps)."""
        rng = random.Random(seed)
        width = {nid: int(self.sorts[nd.sort][1]) for nid, nd in self.nodes.items()}
        ops = [(nid, nd.op, width[nid], nd.args, [width[a] for a in nd.args], nd.imms) for nid, nd in
               ((n, self.nodes[n]) for n in self.order)]
        nexts = {st: val for _, st, val in self.next}
        initv = {}
        for _, st, val in self.init:
            nd = self.nodes[val]
            if nd.op not in ("const", "constd", "consth", "zero", "one", "ones"):
                # a guess would put the run in a state the design may not reach
                raise NotImplementedError(f"state {self.nodes[st].sym}: non-constant init")
            initv[st] = _eval(nd.op, width[val], [], [], nd.imms)
        cone = {s: [o for o in ops if s in self.deps[o[0]]] for s in selects}
        watched = {s: [n for n in self.outputs + list(nexts.values()) if s in self.deps[n]] for s in selects}
        pending = [s for s in selects if watched[s]]
        rst_id = self.inputs.get(self.reset) if self.reset else None
        found: dict[str, tuple] = {}
        for run in range(runs):
            state = {}
            for nid in self.order:
                if self.nodes[nid].op == "state" and nid not in initv:
                    state[nid] = rng.getrandbits(width[nid])
            for step in range(steps):
                if not pending:
                    return found
                v: dict[int, int] = {}
                for nid, op, w, args, aw, imms in ops:
                    if op == "input":
                        if self.nodes[nid].sym in self.selects:
                            v[nid] = 0
                        elif nid == rst_id:
                            v[nid] = int((step == 0) != self.reset_low)
                        else:
                            v[nid] = rng.getrandbits(w)
                    elif op == "state":
                        if nid in state:
                            v[nid] = state[nid]
                        elif nid in initv and step == 0:
                            v[nid] = initv[nid]
                        else:
                            v[nid] = rng.getrandbits(w)  # no next: free in every step
                    else:
                        v[nid] = _eval(op, w, [v[a] for a in args], aw, imms)
                if not all(v[c] for c in self.constraints):
                    break  # the inputs broke an assumption of the design: the run ends here
                if step > 0 or rst_id is None:
                    still = []
                    for s in pending:
                        b = {self.inputs[s]: 1}
                        for nid, op, w, args, aw, imms in cone[s]:
                            if nid not in b:
                                b[nid] = _eval(op, w, [b.get(a, v[a]) for a in args], aw, imms)
                        if any(b[n] != v[n] for n in watched[s]):
                            found[s] = (run, step)
                        else:
                            still.append(s)
                    pending = still
                state = {st: v[val] for st, val in nexts.items()}
        return found

    @classmethod
    def from_files(cls, rtl: list[str], top: str, workdir: str, selects: list[str], reset: str | None = None,
                   slang_args: tuple[str, ...] = ()) -> "OneStep":
        os.makedirs(workdir, exist_ok=True)
        base = os.path.join(workdir, top)
        control = build_design_btor(rtl, top, base, slang_args)
        with open(base + ".btor") as f:
            m = cls(f.read(), selects, reset)
        m.control_inputs = control
        return m

    def _parse(self, t: list[str]):
        nid, op = int(t[0]), t[1]
        if op == "sort":
            if t[2] != "bitvec":
                raise NotImplementedError(f"line {nid}: sort {t[2]} unsupported (run memory_map)")
            self.sorts[nid] = tuple(t[2:])
            return
        if op == "output":
            self.outputs.append(int(t[2]))
            return
        if op in ("next", "init"):
            (self.next if op == "next" else self.init).append((int(t[2]), int(t[3]), int(t[4])))
            return
        if op == "constraint":
            self.constraints.append(int(t[2]))
            return
        if op in ("bad", "fair", "justice"):
            raise ValueError(f"line {nid}: the design carries a property of its own ({op})")
        sort = int(t[2])
        if op in ("input", "state"):
            sym = t[3] if len(t) > 3 else f"_anon{nid}"
            nd = _Node(nid, op, sort, [], [], sym)
            if op == "input":
                self.inputs[sym] = nid
        elif op in ("const", "constd", "consth"):
            nd = _Node(nid, op, sort, [], [t[3]], None)
        elif op in ("zero", "one", "ones"):
            nd = _Node(nid, op, sort, [], [], None)
        else:
            n = _ARGS.get(op, 2 if op in _BINARY else None)
            if n is None:
                raise NotImplementedError(f"line {nid}: op {op} unsupported")
            k = _IMMS.get(op, 0)
            nd = _Node(nid, op, sort, [int(x) for x in t[3:3 + n]], t[3 + n:3 + n + k],
                       t[3 + n + k] if len(t) > 3 + n + k else None)
        self.nodes[nid] = nd
        self.order.append(nid)

    # ------------------------------------------------------------ model
    def model(self, on: set[str], free: set[str] = frozenset()) -> tuple[str, int]:
        """BTOR2 whose single `bad` is "A and B differ" for the selects in `on`
        (module docstring). Returns (text, number of compared signals); 0 means
        no output or register reads the selects, and the text has no `bad`.

        `free`: selects that are parameters instead, each a state with no init
        and itself as next: any value, fixed for the whole run. A proof then
        holds for every subset of `free` (with `on` added) at once."""
        unknown = (set(on) | set(free)) - self.selects
        if unknown:
            raise ValueError(f"not selects: {sorted(unknown)}")
        if set(on) & set(free):
            raise ValueError(f"both on and free: {sorted(set(on) & set(free))}")
        live = set(on) | set(free)
        out: list[str] = []
        ids = iter(range(1, 1 << 62))
        sort_id = {}
        for sid, spec in self.sorts.items():
            sort_id[sid] = n = next(ids)
            out.append(f"{n} sort {' '.join(spec)}")
        bit = next((sort_id[s] for s, spec in self.sorts.items() if spec == ("bitvec", "1")), None)
        if bit is None:
            bit = next(ids)
            out.append(f"{bit} sort bitvec 1")
        zero, one = next(ids), next(ids)
        out += [f"{zero} zero {bit}", f"{one} one {bit}"]

        def emit(nd: _Node, args: list[int]) -> int:
            n = next(ids)
            parts = [str(n), nd.op, str(sort_id[nd.sort])] + [str(a) for a in args] + nd.imms
            if nd.sym and nd.op in ("input", "state"):
                parts.append(nd.sym)
            out.append(" ".join(parts))
            return n

        # `first` is 1 in step 0 only, and drives reset: asserted exactly then. A
        # driven input rather than a constraint keeps the proof's invariant over
        # registers alone (pono encodes a constraint with a monitor state of its own).
        first = rst = None
        if self.reset is not None:
            first = next(ids)
            out += [f"{first} state {bit} _first", f"{next(ids)} init {bit} {first} {one}",
                    f"{next(ids)} next {bit} {first} {zero}"]
            rst = first
            if self.reset_low:
                rst = next(ids)
                out.append(f"{rst} not {bit} {first}")
        a: dict[int, int] = {}
        for nid in self.order:  # copy A: the original, every select 0
            nd = self.nodes[nid]
            if nd.op == "input" and nd.sym in self.selects:
                a[nid] = zero
            elif nd.op == "input" and rst is not None and nd.sym == self.reset:
                a[nid] = rst
            else:
                a[nid] = emit(nd, [a[x] for x in nd.args])
        b: dict[int, int] = {}
        params = []
        for nid in self.order:  # copy B: only the cone of `on` and `free`
            nd = self.nodes[nid]
            if not (self.deps[nid] & live):
                b[nid] = a[nid]
            elif nd.op == "input" and nd.sym in free:
                b[nid] = n = next(ids)
                out.append(f"{n} state {bit} {nd.sym}")
                params.append(n)
            elif nd.op == "input":
                b[nid] = one
            else:
                b[nid] = emit(nd, [b[x] for x in nd.args])
        for sid, st, val in self.init:
            out.append(f"{next(ids)} init {sort_id[sid]} {a[st]} {a[val]}")
        for sid, st, val in self.next:
            out.append(f"{next(ids)} next {sort_id[sid]} {a[st]} {a[val]}")
        for p in params:
            out.append(f"{next(ids)} next {bit} {p} {p}")
        for c in self.constraints:
            out.append(f"{next(ids)} constraint {a[c]}")

        diffs = []
        for nid in self.outputs + [val for _, _, val in self.next]:
            if a[nid] != b[nid]:
                n = next(ids)
                out.append(f"{n} neq {bit} {a[nid]} {b[nid]}")
                diffs.append(n)
        if not diffs:
            return "\n".join(out) + "\n", 0
        acc = diffs[0]
        for d in diffs[1:]:
            n = next(ids)
            out.append(f"{n} or {bit} {acc} {d}")
            acc = n
        if first is not None:
            nf, gated = next(ids), next(ids)
            out += [f"{nf} not {bit} {first}", f"{gated} and {bit} {nf} {acc}"]
            acc = gated
        out.append(f"{next(ids)} bad {acc}")
        return "\n".join(out) + "\n", len(diffs)

    # ------------------------------------------------------------ check
    def check(self, on: set[str], path: str, engine: str = "mbic3", timeout: float = 60.0,
              bmc_timeout: float = 10.0, free: set[str] = frozenset()) -> Verdict:
        """Write the model for `on` to `path` and run pono on it: BMC first, for
        a short while (IC3 is slow to find the shallow traces most invalid cuts
        have), then `engine` for the rest of `timeout`. mbic3 needs no
        interpolating solver (pono's ic3ia wants MathSAT, which oss-cad-suite's
        build lacks)."""
        text, compared = self.model(on, free)
        with open(path, "w") as f:
            f.write(text)
        if not compared:
            return Verdict("proven", 0.0, "none", "no output or register reads these selects")
        t0 = time.time()
        if bmc_timeout > 0:
            r, out = _pono(["-e", "bmc", "-k", "1000000", path], min(bmc_timeout, timeout))
            if r == "sat":
                return Verdict("cex", time.time() - t0, "bmc")
        left = timeout - (time.time() - t0)
        r, out = _pono(["-e", engine, "-k", "1000000", path], left) if left > 0 else ("timeout", "")
        dt = time.time() - t0
        if r == "unsat":
            return Verdict("proven", dt, engine)
        if r == "sat":
            return Verdict("cex", dt, engine)
        return Verdict("unknown", dt, engine, "timeout" if r == "timeout" else out[-500:])


def _pono(args: list[str], timeout: float) -> tuple[str, str]:
    """("sat" | "unsat" | "unknown" | "timeout", output). pono runs in its own
    process group, killed whole on timeout."""
    p = subprocess.Popen(["pono", *args], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                         start_new_session=True)
    try:
        out, _ = p.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        os.killpg(p.pid, signal.SIGKILL)
        p.communicate()
        return "timeout", ""
    first = out.strip().splitlines()[0] if out.strip() else ""
    return (first if first in ("sat", "unsat") else "unknown"), out


def _signed(x: int, w: int) -> int:
    return x - (1 << w) if x >> (w - 1) & 1 else x


def _eval(op: str, w: int, a: list[int], aw: list[int], imms: list[str]) -> int:
    """One BTOR2 node on concrete values (SMT-LIB semantics, as pono reads it)."""
    m = (1 << w) - 1
    if op == "const":
        return int(imms[0], 2)
    if op == "constd":
        return int(imms[0], 10) & m
    if op == "consth":
        return int(imms[0], 16)
    if op in ("zero", "one", "ones"):
        return {"zero": 0, "one": 1, "ones": m}[op]
    if op == "ite":
        return a[1] if a[0] else a[2]
    if op == "slice":
        u, lo = int(imms[0]), int(imms[1])
        return (a[0] >> lo) & ((1 << (u - lo + 1)) - 1)
    if op == "uext":
        return a[0]
    if op == "sext":
        return _signed(a[0], aw[0]) & m
    if len(a) == 1:
        x, wa = a[0], aw[0]
        if op == "not":
            return ~x & m
        if op == "inc":
            return (x + 1) & m
        if op == "dec":
            return (x - 1) & m
        if op == "neg":
            return -x & m
        if op == "redand":
            return int(x == (1 << wa) - 1)
        if op == "redor":
            return int(x != 0)
        if op == "redxor":
            return bin(x).count("1") & 1
        raise NotImplementedError(op)
    x, y, wa = a[0], a[1], aw[0]
    ma = (1 << wa) - 1
    if op == "and":
        return x & y
    if op == "or":
        return x | y
    if op == "xor":
        return x ^ y
    if op == "nand":
        return ~(x & y) & m
    if op == "nor":
        return ~(x | y) & m
    if op == "xnor":
        return ~(x ^ y) & m
    if op == "implies":
        return (~x | y) & m
    if op == "iff":
        return int(x == y)
    if op == "add":
        return (x + y) & m
    if op == "sub":
        return (x - y) & m
    if op == "mul":
        return (x * y) & m
    if op == "udiv":
        return x // y if y else m
    if op == "urem":
        return x % y if y else x
    if op in ("sdiv", "srem", "smod"):
        sx, sy = _signed(x, wa), _signed(y, wa)
        if op == "sdiv":
            if sy == 0:
                return m if sx >= 0 else 1
            q = abs(sx) // abs(sy)
            return (q if (sx < 0) == (sy < 0) else -q) & m
        if sy == 0:
            return x
        r = abs(sx) % abs(sy)
        r = -r if sx < 0 else r
        if op == "smod" and r and (sx < 0) != (sy < 0):
            r += sy
        return r & m
    if op == "sll":
        return (x << y) & m if y < wa else 0
    if op == "srl":
        return x >> y if y < wa else 0
    if op == "sra":
        return (_signed(x, wa) >> min(y, wa)) & m
    if op in ("rol", "ror"):
        k = y % wa
        if op == "ror":
            k = (wa - k) % wa
        return ((x << k) | (x >> (wa - k))) & ma if k else x
    if op == "eq":
        return int(x == y)
    if op == "neq":
        return int(x != y)
    if op == "ult":
        return int(x < y)
    if op == "ulte":
        return int(x <= y)
    if op == "ugt":
        return int(x > y)
    if op == "ugte":
        return int(x >= y)
    if op in ("slt", "slte", "sgt", "sgte"):
        sx, sy = _signed(x, wa), _signed(y, wa)
        return int({"slt": sx < sy, "slte": sx <= sy, "sgt": sx > sy, "sgte": sx >= sy}[op])
    if op == "concat":
        return (x << aw[1]) | y
    raise NotImplementedError(op)
