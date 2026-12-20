"""A narrowed signal's constant selects are rewritten when the compilation knows their index.

A bit-shrink edits the declaration, so a constant select into the dropped bits
is rewritten (reads to 0, writes clamped or removed). Until 2026-12-19 only a
plain decimal index (`t[3]`) counted as constant: `t[32'd3]` (every HLS FSM
state select), `t[2*1+1]` and `t[W-1]` stayed as written and named bits the cut
dropped, which the formal tool rejects as out of range (156 in-situ freeze
bit-shrink cuts at 1 bit). chipper.definition_const_indices now gives the
cutter and the muxer the value slang computes, for index text that has one
value in every instance and generate iteration of its module.

Here:
  - the map has the sized, arithmetic and parameter indices of a module whose
    two instances agree, and not a genvar index nor a parameter that differs
    between instances; an index in a port connection (input or output) counts
    for the module that writes the connection, not the child; one read in a
    branch that is dead for the instance (slang folds nothing there) is
    evaluated from the parameters;
  - the narrow cut reads those selects as 0 and leaves the others as written;
  - a bit-shrink muxed at its reads (a blocking-written signal) with such
    selects is inserted, and yosys proves it equals the narrow cut with its
    select high and the original with it low. Without the map it is inert.
"""

import os
import shutil
import subprocess
import tempfile

from papercuts import Papercutter, chipper
from papercuts.elaborator import build_compilation_from
from papercuts.pypercuts import insert_muxes_report
from papercuts.utils import print_tree
from pyslang.syntax import SyntaxTree

CHILD = """
module child #(parameter W = 4) (input logic [3:0] a, output logic y0, output logic y1, output logic y2,
                                 output logic y3, output logic [1:0] z);
    localparam W2 = W - 1;
    logic [3:0] t;
    assign t = a;
    assign y0 = t[32'd3];
    assign y1 = t[W-1];
    assign y2 = t[2*1+1];
    always_comb begin
        if (W == 1) y3 = t[W2];
        else y3 = !t[W2];
    end
    for (genvar i = 0; i < 2; i++) begin : g
        assign z[i] = t[i+2];
    end
endmodule
"""
OTHER = """
module other #(parameter P = 4) (input logic [7:0] a, output logic y);
    logic [7:0] t;
    assign t = a;
    assign y = t[P-1];
endmodule
"""
TOP = """
module top #(parameter N = 4) (input logic [7:0] a, output logic [5:0] y, output logic [3:0] z);
    child #(.W(4)) c1 (.a(a[N-1:0]), .y0(y[0]), .y1(y[1]), .y2(y[2]), .y3(), .z(z[2*1-1:0]));
    child #(.W(4)) c2 (.a(a[7:4]), .y0(), .y1(), .y2(), .y3(), .z(z[3:2]));
    other #(.P(4)) o1 (.a(a), .y(y[4]));
    other #(.P(6)) o2 (.a(a), .y(y[5]));
endmodule
"""

R_HEAD = "module r (input logic [7:0] a, input logic c, output logic [7:0] y, output logic [1:0] z);"
R_PORTS = ["a", "c", "y", "z"]
R = R_HEAD + """
    logic [7:0] t;
    always_comb begin
        t = a;
        if (c) t = t + 8'd1;
        y = {t[32'd7], t[2*3:0]};
        z = t[8'd7:8'd6];
    end
endmodule
"""


def _equal(a: str, b: str, sel_on: dict) -> bool:
    """yosys: module r in `a` == module r in `b`, with b's selects tied as given (absent: 0)."""
    import re
    tmp = tempfile.mkdtemp()
    try:
        a = a.replace("module r ", "module r_a ")
        b = b.replace("module r ", "module r_b ")
        sels = sorted({int(x) for x in re.findall(r"\bpc_sel(\d+)\b", b)})
        conns = ", ".join([f".{p}({p})" for p in R_PORTS] + [f".pc_sel{i}(1'b{int(sel_on.get(i, 0))})" for i in sels])
        wrap = R_HEAD.replace("module r ", "module r_t ") + f"\n    r_b i ({conns});\nendmodule\n"
        top_b = "r_t" if sels else "r_b"
        files = []
        for tag, text in (("a", a), ("b", b + (wrap if sels else ""))):
            files.append(os.path.join(tmp, f"{tag}.sv"))
            with open(files[-1], "w") as f:
                f.write(text)
        script = (f"plugin -i slang; read_slang {' '.join(files)} --top r_a --top {top_b}; "
                  f"proc; opt_clean; miter -equiv -flatten -make_assert r_a {top_b} miter; "
                  "hierarchy -top miter; sat -verify -prove-asserts miter")
        return subprocess.run(["yosys", "-q", "-p", script], capture_output=True, text=True).returncode == 0
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _flat(text):
    return " ".join(text.split())


def _shrink_of(pc, decl):
    """The bit-shrink cut of `pc` whose text declares `decl`."""
    for i, (k, _) in enumerate(pc.cut_info()):
        if k == "bitshrink" and decl in _flat(pc.cut_index_text([i])):
            return i
    raise AssertionError(f"no bit-shrink declares {decl}")


def run():
    trees = [SyntaxTree.fromText(t) for t in (CHILD, OTHER, TOP)]
    ci = chipper.definition_const_indices(build_compilation_from(trees, top="top"))
    child = ci.get("child", {})
    assert child.get("32'd3") == 3 and child.get("W-1") == 3 and child.get("2*1+1") == 3, child
    assert child.get("W2") == 3, child                  # also read in a branch dead for W = 4
    assert "i+2" not in child, child                    # a genvar: 2 and 3
    assert "P-1" not in ci.get("other", {}), ci         # P is 4 in one instance, 6 in the other
    top = ci.get("top", {})                             # port connections belong to the parent, either direction
    assert top.get("N-1") == 3 and top.get("2*1-1") == 1, top

    pc = Papercutter(SyntaxTree.fromText(CHILD), const_indices=child)
    t = _flat(pc.cut_index_text([_shrink_of(pc, "logic [2:0] t;")]))
    for y in ("y0", "y1", "y2"):
        assert f"assign {y} = 1'b0;" in t, (y, t)
    assert "t[W2]" not in t, t
    assert "assign z[i] = t[i+2];" in t, t
    assert pc.narrow_gaps() == ["variable select: t"], pc.narrow_gaps()

    bare = Papercutter(SyntaxTree.fromText(CHILD))      # without the map: as before
    b = _flat(bare.cut_index_text([_shrink_of(bare, "logic [2:0] t;")]))
    assert "assign y0 = t[32'd3];" in b and "assign y1 = t[W-1];" in b, b

    rmap = chipper.definition_const_indices(build_compilation_from([SyntaxTree.fromText(R)], top="r"))["r"]
    rpc = Papercutter(SyntaxTree.fromText(R), const_indices=rmap)
    i = _shrink_of(rpc, "logic [6:0] t;")
    _, inert = insert_muxes_report(SyntaxTree.fromText(R), True, False, False, allow=[i], amounts={i: 1})
    assert inert == [], inert                           # without the map a read-site target stays inert
    proved = 0
    for amount in (1, 3):
        tree, inserted = insert_muxes_report(SyntaxTree.fromText(R), True, False, False, allow=[i],
                                             amounts={i: amount}, constIndices=rmap)
        muxed = print_tree(tree)
        assert inserted == [i], (amount, inserted, muxed)
        assert "t_papercuts" not in muxed, muxed        # muxed at its reads
        cut = rpc.cut_index_text([i], {i: amount})
        assert "t[32'd7]" not in cut and "t[8'd7:8'd6]" not in cut, cut
        if shutil.which("yosys"):
            assert _equal(cut, muxed, {i: 1}), f"by {amount}: muxed (on) != cut\n{cut}\n{muxed}"
            assert _equal(R, muxed, {}), f"by {amount}: muxed (off) != original\n{muxed}"
            proved += 2
    print(f"  test_const_indices: OK ({proved} yosys proofs)")


if __name__ == "__main__":
    run()
