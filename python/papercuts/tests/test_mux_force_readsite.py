"""A force-const cut the companion wire cannot carry is muxed at each read.

The companion `x_papercuts` needs a continuous assign at module scope, so a signal
written by a blocking assignment in a procedure (a later read in the block sees the
new value; the companion would not) or declared in a block cannot have one. Those
used to be left inert (HLS control registers: `ap_done_cache`, `ap_idle_pp0`), which
silently narrowed a subset-closure claim. Each read now becomes
`(s1 ? 1'b1 : (s0 ? 1'b0 : x))` -- the cutter's literal at that read behind its select.

Here:
  - every subset of the const-force cuts (companion and read-site forms, both
    polarities) together with a binop and a case cut that const priority gates:
    the muxed design with the subset's selects on equals cut_index_text(subset), by
    yosys;
  - every const-force select is inserted (none left inert);
  - choosing a cut on a signal a loop condition reads is an error, and leaving it
    unchosen is not.
"""

import itertools
import os
import re
import shutil
import subprocess
import tempfile

from papercuts import Papercutter
from papercuts.pypercuts import insert_muxes_report
from papercuts.utils import print_tree
from pyslang.syntax import SyntaxTree

SRC = """
module m (input logic clk, input logic [7:0] a, input logic c, input logic d,
          output logic [7:0] y, output logic f, output logic [7:0] t, output logic q);
    logic p;
    logic g;
    reg r;
    initial r = 1'b0;
    always @(posedge clk) r <= c;
    assign g = c | d;
    always_comb begin
        p = c & d;
        y = p ? a : ~a;
        case (p)
            1'b0: t = a;
            default: t = ~a;
        endcase
    end
    always_comb begin
        logic l;
        l = d ^ r;
        q = l;
    end
    assign f = g ^ p;
endmodule
"""
HEADER = SRC[SRC.index("module m"):SRC.index(");") + 2]
PORTS = re.findall(r"(\w+)\s*(?=,|\)\s*;)", HEADER)

LOOP = """
module m (input logic [7:0] a, input logic c, output logic [7:0] y);
    logic go;
    assign go = c;
    always_comb begin
        y = a;
        for (int i = 0; go && i < 4; i++) y = y + 1;
    end
endmodule
"""


def _equal(cut: str, muxed: str, on: set, n: int) -> bool:
    tmp = tempfile.mkdtemp()
    try:
        conns = ", ".join([f".{p}({p})" for p in PORTS] + [f".pc_sel{i}(1'b{int(i in on)})" for i in range(n)])
        with open(os.path.join(tmp, "c.sv"), "w") as f:
            f.write(cut.replace("module m ", "module m_cut "))
        with open(os.path.join(tmp, "m.sv"), "w") as f:
            f.write(muxed.replace("module m ", "module m_mux ") + "\n" +
                    HEADER.replace("module m ", "module m_tied ") + f"\n    m_mux i ({conns});\nendmodule\n")
        # sequential (r): equivalence from a common state, by induction on the matched register
        script = (f"plugin -i slang; read_slang {tmp}/c.sv {tmp}/m.sv --top m_cut --top m_tied; proc; opt_clean; "
                  "miter -equiv -flatten -make_assert m_cut m_tied miter; hierarchy -top miter; "
                  "sat -verify -prove-asserts -set-init-zero -seq 3 miter")
        return subprocess.run(["yosys", "-q", "-p", script], capture_output=True, text=True).returncode == 0
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def run():
    assert PORTS == ["clk", "a", "c", "d", "y", "f", "t", "q"], PORTS
    pc = Papercutter(SyntaxTree.fromText(SRC))
    info = pc.cut_info()
    n = len(info)
    force = [i for i, (k, _) in enumerate(info) if k.startswith("force-const")]
    lines = SRC.splitlines()
    names = {i: re.search(r"(\w+);", lines[info[i][1] - 1]).group(1) for i in force}
    assert set(names.values()) == {"p", "g", "r", "l"}, names
    binop_f = [i for i, (k, l) in enumerate(info) if k.startswith("binop") and "assign f" in lines[l - 1]]
    case_t = [i for i, (k, _) in enumerate(info) if k.startswith("case")]
    chosen = sorted(force + binop_f + case_t)

    muxed_tree, inserted = insert_muxes_report(SyntaxTree.fromText(SRC), caseMux=True, binopMux=True,
                                               constForceMux=True, allow=chosen)
    muxed = print_tree(muxed_tree)
    assert sorted(inserted) == chosen, ([info[i] for i in sorted(set(chosen) - set(inserted))], muxed)
    # p (blocking), r (initial), l (block-local) at their reads; g by a companion
    assert "g_papercuts" in muxed and not re.search(r"\b(p|r|l)_papercuts\b", muxed), muxed

    if not shutil.which("yosys"):
        print("  test_mux_force_readsite: SKIP proofs (no yosys)")
        return
    subsets = [list(t) for k in range(3) for t in itertools.combinations(chosen, k)]
    subsets += [list(t) for t in itertools.combinations(force, 3)] + [force, chosen]
    bad = [t for t in subsets if not _equal(pc.cut_index_text(t), muxed, set(t), n)]
    assert not bad, f"muxed != cut for {[[info[i] for i in t] for t in bad[:3]]}\n{muxed}"

    # a cut on a signal a loop condition reads: an error when chosen, untouched when not
    lp = Papercutter(SyntaxTree.fromText(LOOP))
    go = [i for i, (k, _) in enumerate(lp.cut_info()) if k.startswith("force-const")]
    assert len(go) == 2, lp.cut_info()
    try:
        insert_muxes_report(SyntaxTree.fromText(LOOP), constForceMux=True, allow=[go[1]])
    except ValueError as e:
        assert "loop" in str(e), e
    else:
        raise AssertionError("a chosen force-const cut read in a loop condition was accepted")
    out, ins = insert_muxes_report(SyntaxTree.fromText(LOOP), constForceMux=True, allow=[])
    assert ins == [] and "go_papercuts" not in print_tree(out)
    print(f"  test_mux_force_readsite: OK (read-site and companion force-const muxes, {len(subsets)} subsets "
          "== cut by yosys; a chosen cut read in a loop condition is an error)")


if __name__ == "__main__":
    run()
