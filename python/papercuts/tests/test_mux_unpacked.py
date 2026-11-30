"""Bit-shrink muxing on an unpacked array muxes each element read; it builds no companion.

The bit-shrink cut narrows `reg [31:0] mem [0:63]` to `[30:0]`, which is fine as
a source cut. A companion would be needed per element; the packed-only
companion read `mem[31]` as a bit of one vector, which is an element select of
the array, and the muxed source failed to compile (opencores cr_div). So the
array gets no companion: each element read is rewritten to the element's
companion value instead (BitMuxer read sites; test_mux_readsite.py proves the
meaning), and the muxed source must compile.
"""

import re

from papercuts import Papercutter
from papercuts.elaborator import build_compilation_from, report_diagnostics
from papercuts.pypercuts import insert_muxes_report
from papercuts.utils import print_tree
from pyslang.syntax import SyntaxTree

SRC = """
module m(input logic clk, input logic [5:0] a, input logic [31:0] d, output logic [31:0] q, output logic [7:0] r);
    reg [31:0] mem [0:63];
    logic [7:0] v;
    always @(posedge clk) mem[a] <= d;
    assign q = mem[a];
    assign v = d[7:0];
    assign r = v;
endmodule
"""


def run():
    cuts = list(Papercutter(SyntaxTree.fromText(SRC)).cut_info())
    bitshrink = [i for i, (t, _) in enumerate(cuts) if t.startswith("bitshrink")]
    tree, inserted = insert_muxes_report(SyntaxTree.fromText(SRC), True, True, True, caseMux=True,
                                         binopMux=True, constForceMux=True)
    text = print_tree(tree)
    assert "mem_papercuts" not in text, text
    assert "v_papercuts" in text, text  # a plain vector still gets a companion
    assert set(bitshrink) <= set(inserted), (bitshrink, sorted(inserted))
    assert re.search(r"assign q = \{\(pc_sel\d+ \? 1'b0 : mem\[a\]\[31", text), text  # the element read
    assert "mem[a] <= d" in text, text  # the write is left alone
    comp = build_compilation_from([SyntaxTree.fromText(text)])
    assert not report_diagnostics(comp), text
    print("test_mux_unpacked: OK (array bit-shrink muxed at each element read, no companion; muxed source compiles)")


if __name__ == "__main__":
    run()
