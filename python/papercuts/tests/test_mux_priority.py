"""The muxes resolve colliding cuts the way the cutter does, for every subset.

When two chosen cuts compete, cut_index keeps one by fixed rules, and the muxed
design with both selects on has to give the same text's behaviour:
  - both halves of a ternary or `if`: keep-false wins (selectCuts emplaces the lower
    index first). The mux once put keep-true outermost and kept the true branch.
  - const priority (on by default): a binop cut whose dropped operand reads a forced
    signal, and a case cut whose selector reads one, are dropped while that force is
    on. The mux once applied them anyway (`g ^ e`, keep-left, e forced 1: `g` vs
    `g ^ 1'b1`).
  - both halves of a binop (keep-left wins) and of a force-const (force-1 wins).

Here, for every subset of up to three cuts plus random larger ones, the muxed design
with that subset's selects on equals cut_index_text(subset), by yosys, with const
priority on and off (insert_muxes(constPriority=) must match pc.const_priority).
"""

import concurrent.futures as cf
import itertools
import os
import random
import re
import shutil
import subprocess
import tempfile

from papercuts import Papercutter
from papercuts.pypercuts import insert_muxes_report
from papercuts.utils import print_tree
from pyslang.syntax import SyntaxTree

SRC = """
module m (input logic [7:0] a, input logic [7:0] b, input logic c, input logic d,
          output logic [7:0] y, output logic [7:0] w, output logic f, output logic [7:0] t,
          output logic h);
    logic e;
    logic g;
    assign e = c & d;
    assign g = c | d;
    always_comb begin
        if (c) y = a;
        else y = b;
        case (e)
            1'b0: t = a;
            default: t = b;
        endcase
    end
    assign w = d ? a : b;
    assign f = g ^ e;
    assign h = e ? g : c;
endmodule
"""
HEADER = SRC[SRC.index("module m"):SRC.index(");") + 2]
PORTS = re.findall(r"(\w+)\s*(?=,|\)\s*;)", HEADER)


def _equal(cut: str, muxed: str, on: set, n: int) -> bool:
    tmp = tempfile.mkdtemp()
    try:
        conns = ", ".join([f".{p}({p})" for p in PORTS] + [f".pc_sel{i}(1'b{int(i in on)})" for i in range(n)])
        with open(os.path.join(tmp, "c.sv"), "w") as f:
            f.write(cut.replace("module m ", "module m_cut "))
        with open(os.path.join(tmp, "m.sv"), "w") as f:
            f.write(muxed.replace("module m ", "module m_mux ") + "\n" +
                    HEADER.replace("module m ", "module m_tied ") + f"\n    m_mux i ({conns});\nendmodule\n")
        script = (f"plugin -i slang; read_slang {tmp}/c.sv {tmp}/m.sv --top m_cut --top m_tied; proc; opt_clean; "
                  "miter -equiv -flatten -make_assert m_cut m_tied miter; hierarchy -top miter; "
                  "sat -verify -prove-asserts miter")
        return subprocess.run(["yosys", "-q", "-p", script], capture_output=True, text=True).returncode == 0
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def run():
    assert PORTS == ["a", "b", "c", "d", "y", "w", "f", "t", "h"], PORTS
    if not shutil.which("yosys"):
        print("  test_mux_priority: SKIP (no yosys)")
        return
    pc = Papercutter(SyntaxTree.fromText(SRC))
    info = pc.cut_info()
    n = len(info)
    kinds = {k.split("(")[0] for k, _ in info}
    assert kinds == {"ternary", "if", "case", "binop", "force-const"}, info

    rng = random.Random(3)
    subsets = [list(t) for k in range(4) for t in itertools.combinations(range(n), k)]
    subsets += [[i for i in range(n) if rng.random() < 0.5] for _ in range(40)] + [list(range(n))]

    for priority in (True, False):
        pc.const_priority = priority
        muxed = print_tree(insert_muxes_report(SyntaxTree.fromText(SRC), True, True, True, caseMux=True,
                                               binopMux=True, constForceMux=True, constPriority=priority)[0])
        cuts = [(t, pc.cut_index_text(t)) for t in subsets]
        with cf.ThreadPoolExecutor(16) as ex:
            bad = [t for (t, _), ok in zip(cuts, ex.map(lambda tc: _equal(tc[1], muxed, set(tc[0]), n), cuts))
                   if not ok]
        assert not bad, (f"const_priority={priority}: muxed != cut for "
                         f"{[[info[i] for i in t] for t in bad[:3]]} ({len(bad)} subsets)\n{muxed}")
    pc.const_priority = True
    print(f"  test_mux_priority: OK ({len(subsets)} subsets x const priority on/off: muxed == cut_index_text, by yosys)")


if __name__ == "__main__":
    run()
