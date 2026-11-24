"""A narrow-mode bit-shrink cut means exactly what its intermediate-wire cut (and so its mux) means.

Narrow mode shrinks the declaration; --shrink-with-intermediate keeps it and
reads a companion wire whose dropped bits are filled (0, or the new top bit for a
signed outermost cut). The mux is the companion with a select on the fill. A
narrowed declaration alone differs from the companion wherever a read's width
or signedness matters: a concatenation lays it out narrower, `&x` and `$bits(x)`
see fewer bits, a signed read sign-extends from the new top bit. So narrow mode
rewrites every read to the companion's value (NarrowedSignal::readTemplate), and
the two strategies agree. Without that the subset-closure check, which proves
the mux, would prove a different design from the narrowed source.

Here yosys proves, for every packed bit-shrink cut of a design exercising those
contexts, at two amounts, that the narrow cut equals the intermediate cut. What
narrow mode still cannot express is reported by narrow_gaps(): a variable select
into a narrowed dimension reads X past the new bound, where the companion reads
the fill; and a write of a whole vector whose inner dimension is narrowed is
truncated as one flattened vector, so every element takes other bits.
"""

import os
import shutil
import subprocess
import tempfile

from papercuts import Papercutter
from pyslang.syntax import SyntaxTree
from pyslang import ast

SRC = """
module child (input logic [7:0] a, output logic [7:0] y);
    assign y = ~a;
endmodule

module m (input logic [7:0] a, input logic signed [7:0] sa, input logic [2:0] i,
          output logic [9:0] y_cat, output logic y_and, output logic signed [9:0] y_sum,
          output logic [31:0] y_bits, output logic [12:0] y_pk, output logic [8:0] y_add,
          output logic [4:0] y_sel, output logic [7:0] y_port, output logic [15:0] y_rep,
          output logic y_var, output logic [12:0] y_q);
    logic [7:0] x;
    logic signed [7:0] sx;
    logic [2:0][3:0] pk;
    logic [7:0] v;
    logic [2:0][3:0] q;
    assign x = a;
    assign sx = sa;
    assign pk = {a, a[3:0]};
    assign v = a ^ 8'h5a;
    assign q[2] = a[7:4];
    assign q[1] = a[3:0];
    assign q[0] = a[5:2];
    assign y_q = {q, 1'b0};
    assign y_cat = {x, 2'b01};
    assign y_and = &x;
    assign y_sum = sx + 10'sd1;
    assign y_bits = $bits(x);
    assign y_pk = {pk, 1'b1};
    assign y_add = x + x;
    assign y_sel = {x[7:4], 1'b1};
    assign y_rep = {2{x}};
    assign y_var = v[i];
    child u (.a(x), .y(y_port));
endmodule
"""


def _errors(text):
    comp = ast.Compilation()
    comp.addSyntaxTree(SyntaxTree.fromText(text))
    return [str(d.code) for d in comp.getAllDiagnostics() if d.isError()]


def _equivalent(a: str, b: str) -> bool:
    tmp = tempfile.mkdtemp()
    try:
        files = []
        for tag, text in (("n", a), ("w", b)):
            text = text.replace("module m ", f"module m_{tag} ").replace("module child ", f"module child_{tag} ")
            text = text.replace("    child u ", f"    child_{tag} u ")
            files.append(os.path.join(tmp, f"{tag}.sv"))
            with open(files[-1], "w") as f:
                f.write(text)
        script = (f"plugin -i slang; read_slang {' '.join(files)} --top m_n --top m_w; "
                  "proc; opt_clean; miter -equiv -flatten -make_assert m_n m_w miter; "
                  "hierarchy -top miter; sat -verify -prove-asserts miter")
        r = subprocess.run(["yosys", "-q", "-p", script], capture_output=True, text=True)
        return r.returncode == 0
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def run():
    from papercuts.chipper import definition_port_directions
    from papercuts.elaborator import build_compilation_from
    dirs = definition_port_directions(build_compilation_from([SyntaxTree.fromText(SRC)]))
    narrow = Papercutter(SyntaxTree.fromText(SRC), port_directions=dirs)
    wire = Papercutter(SyntaxTree.fromText(SRC), shrink_with_intermediate=True, port_directions=dirs)
    info = narrow.cut_info()
    assert info == wire.cut_info()
    shrinks = [i for i, (kind, _) in enumerate(info) if kind == "bitshrink"]
    assert len(shrinks) == 7, info  # x, sx, v, and both dimensions of pk and q

    proved, gaps = 0, {}
    for i in shrinks:
        for amount in (1, 3):
            nt = narrow.cut_index_text([i], {i: amount})
            g = narrow.narrow_gaps()
            wt = wire.cut_index_text([i], {i: amount})
            assert not _errors(nt), (_errors(nt), nt)
            if g:
                gaps[(i, amount)] = g
                continue
            if shutil.which("yosys"):
                assert _equivalent(nt, wt), f"cut {i} amount {amount}: narrow != intermediate\n{nt}\n{wt}"
                proved += 1
    # the two forms narrow mode cannot express: v is read through a variable
    # select, and pk, written as a whole, has its inner dimension narrowed (q,
    # written element by element, proves)
    kinds = sorted({x for g in gaps.values() for x in g})
    assert kinds == ["inner-dimension write: pk", "variable select: v"], gaps
    assert len(gaps) == 4, gaps
    print(f"  test_narrow_reads: OK ({proved} narrow cuts == their intermediate-wire cuts by yosys; "
          f"variable select and reshaping inner-dimension write reported as gaps)")


if __name__ == "__main__":
    run()
