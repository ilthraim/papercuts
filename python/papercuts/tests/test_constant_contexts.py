"""No cut is enumerated in an elaboration-time constant expression.

In situ the original's parameter values, dimensions, generate conditions and constant functions are still there
(elaboration folds them). A cut in one is fine as text, but no select can drive it: the muxed source did not compile
(7 of 102 freeze designs: a localparam ternary, an array dimension `(1<<5)-1`, a generate-if `x==0 || x==1`, a
function called from a localparam). So no family enumerates one (ConstantContexts, shared by every collector, so the
cutter and the muxer agree). Here every kind of constant context, beside runtime logic of each family that keeps its
cuts; the muxed module compiles and, with every select 0, is the original (yosys).
"""

import os
import shutil
import subprocess
import tempfile

from papercuts import Papercutter
from papercuts.pypercuts import insert_muxes_report
from papercuts.utils import print_tree
from pyslang.syntax import SyntaxTree

SRC = """
module m #(parameter A = 3, parameter B = (A > 2) ? A : 2) (input logic clk, input logic [7:0] d, input logic c,
    output logic [7:0] q, output logic [7:0] r, output logic [7:0] s);
    function automatic integer flog2(input integer n);
        integer i;
        reg [7:0] t;
        begin
            flog2 = 0;
            t = 8'd0;
            for (i = 0; i < 32; i = i + 1)
                if (n & (1 << i)) flog2 = i;
        end
    endfunction
    function automatic integer clog(input integer n);
        clog = flog2(n - 1) + 1;
    endfunction
    function automatic logic [7:0] runtime_f(input logic [7:0] x);
        runtime_f = c ? x : ~x;
    endfunction
    localparam W = (B > A) ? B : A;
    localparam L = clog(W | 1);
    logic [((1<<3))-1:0] mem [0:(1<<2)-1];
    logic [7:0] k;
    genvar g;
    generate
        for (g = 0; g < (A | 1); g = g + 1) begin : G
            if (g == 0 || g == 1) begin : H
                always_ff @(posedge clk) mem[g] <= d & {8{c}};
            end
        end
        case (A & 3)
            3: begin : C3
                always_comb begin
                    case (d[1:0])
                        2'd0: k = d;
                        default: k = ~d;
                    endcase
                end
            end
            default: begin : CD
                assign k = d;
            end
        endcase
    endgenerate
    assign q = {(A & 1){c ? d : ~d}};
    assign r = runtime_f(d) | mem[0];
    assign s = d[(A | 1) +: (A & 1) + 1] ^ k;
endmodule
"""

# (type, the text on its line) of every cut that must exist: runtime logic only
EXPECTED = {
    ("ternary(keep-false)", "runtime_f = c ? x : ~x;"), ("ternary(keep-true)", "runtime_f = c ? x : ~x;"),
    ("ternary(keep-false)", "assign q = {(A & 1){c ? d : ~d}};"),
    ("ternary(keep-true)", "assign q = {(A & 1){c ? d : ~d}};"),
    ("binop(and,keep-left)", "always_ff @(posedge clk) mem[g] <= d & {8{c}};"),
    ("binop(and,keep-right)", "always_ff @(posedge clk) mem[g] <= d & {8{c}};"),
    ("binop(or,keep-left)", "assign r = runtime_f(d) | mem[0];"),
    ("binop(or,keep-right)", "assign r = runtime_f(d) | mem[0];"),
    ("binop(xor,keep-left)", "assign s = d[(A | 1) +: (A & 1) + 1] ^ k;"),
    ("binop(xor,keep-right)", "assign s = d[(A | 1) +: (A & 1) + 1] ^ k;"),
    # an indexed part-select's base is a runtime index; only its width is constant
    ("binop(or,keep-left)", "assign s = d[(A | 1) +: (A & 1) + 1] ^ k;"),
    ("binop(or,keep-right)", "assign s = d[(A | 1) +: (A & 1) + 1] ^ k;"),
    ("case(prune-item)", "2'd0: k = d;"),
}


def run():
    lines = SRC.split("\n")
    pc = Papercutter(SyntaxTree.fromText(SRC))
    got = {(t, lines[l - 1].strip()) for t, l in pc.cut_info() if not t.startswith(("bitshrink", "force"))}
    assert got == EXPECTED, (sorted(got - EXPECTED), sorted(EXPECTED - got))
    shrunk = {lines[l - 1].strip() for t, l in pc.cut_info() if t.startswith("bitshrink")}
    assert "reg [7:0] t;" not in shrunk and "logic [7:0] k;" in shrunk, shrunk  # a constant function's local

    muxed_tree, inserted = insert_muxes_report(SyntaxTree.fromText(SRC), True, True, True, caseMux=True,
                                               binopMux=True, constForceMux=True)
    muxed = print_tree(muxed_tree)
    n = len(pc.cut_info())
    if not shutil.which("yosys"):
        raise AssertionError("test_constant_contexts needs yosys with the slang plugin")
    tmp = tempfile.mkdtemp()
    try:
        ports = "clk, d, c, q, r, s"
        wrap = ("module m_tied (input logic clk, input logic [7:0] d, input logic c, output logic [7:0] q, "
                "output logic [7:0] r, output logic [7:0] s);\n    m_mux i (" + ", ".join(f".{p}({p})" for p in
                ports.split(", ")) + "".join(f", .pc_sel{i}(1'b0)" for i in range(n)) + ");\nendmodule\n")
        files = []
        for tag, text in (("orig", SRC.replace("module m ", "module m_orig ")),
                          ("mux", muxed.replace("module m ", "module m_mux ")), ("wrap", wrap)):
            files.append(os.path.join(tmp, f"{tag}.sv"))
            with open(files[-1], "w") as f:
                f.write(text)
        prep = "proc; flatten; memory; opt_clean"
        script = (f"read_slang {files[0]} --top m_orig; hierarchy -top m_orig; {prep}; design -stash g; "
                  f"read_slang {files[1]} {files[2]} --top m_tied; hierarchy -top m_tied; {prep}; design -stash u; "
                  "design -copy-from g -as m_orig m_orig; design -copy-from u -as m_tied m_tied; "
                  "async2sync; equiv_make m_orig m_tied eq; hierarchy -top eq; equiv_simple -seq 2; "
                  "equiv_induct -seq 2; equiv_status -assert")
        r = subprocess.run(["yosys", "-m", "slang", "-q", "-p", script], capture_output=True, text=True)
        assert r.returncode == 0, r.stderr[-3000:] + "\n" + muxed
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print(f"  test_constant_contexts: OK ({n} cuts, none in a constant context; muxed source compiles and equals "
          f"the original with every select 0, by yosys)")


if __name__ == "__main__":
    run()
