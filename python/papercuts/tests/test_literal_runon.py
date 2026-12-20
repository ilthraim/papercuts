"""A literal substituted right before a `?` is parenthesized, or it lexes as one literal.

A narrowed bit-shrink reads a dropped bit as `1'b0`, and a force-const cut reads its
signal as `1'b0`/`1'b1`. Written `t[3]? a : b` or `f?a:b` (no space, common in the
original sources an in-situ run cuts), the substitution gave `1'b0? a : b`: `?` is a
binary digit, so `1'b0?` is one literal and the cut does not parse. The freeze
designs had 3 such in-situ bit-shrink cuts (cavlc_read_levels, Next186_CPU,
divider_dshift), each a failed FV check. A literal is parenthesized only when the
next token would run into it, so no other cut's text changes.
"""

from papercuts import Papercutter
from pyslang import ast
from pyslang.syntax import SyntaxTree

SRC = """
module m (input logic [3:0] a, input logic c, output logic [1:0] y, output logic [1:0] z,
          output logic [1:0] v, output logic [1:0] u);
    logic [3:0] t;
    logic f;
    assign t = a;
    assign f = c;
    assign y = t[3]? 2'd1 : 2'd2;
    assign z = t[3] ? 2'd1 : 2'd2;
    assign v = f?2'd1:2'd2;
    assign u = {f, f};
endmodule
"""


def _errors(text):
    comp = ast.Compilation()
    comp.addSyntaxTree(SyntaxTree.fromText(text))
    return [str(d.code) for d in comp.getAllDiagnostics() if d.isError()]


def _line(text, start):
    return next(" ".join(ln.split()) for ln in text.splitlines() if ln.strip().startswith(start))


def run():
    pc = Papercutter(SyntaxTree.fromText(SRC))
    info = pc.cut_info()
    texts = {i: pc.cut_index_text([i]) for i in range(len(info))}
    for i, text in texts.items():
        assert not _errors(text), (i, info[i], _errors(text), text)

    shrink = [i for i, (k, _) in enumerate(info) if k.startswith("bitshrink")
              and "logic [2:0] t;" in texts[i]]
    assert len(shrink) == 1, (shrink, info)
    t = texts[shrink[0]]
    assert _line(t, "assign y") == "assign y = (1'b0)? 2'd1 : 2'd2;", t   # abutting: wrapped
    assert _line(t, "assign z") == "assign z = 1'b0 ? 2'd1 : 2'd2;", t    # spaced: as before

    forced = sorted(_line(texts[i], "assign v") for i, (k, _) in enumerate(info) if k.startswith("force-const"))
    assert forced == ["assign v = (1'b0)?2'd1:2'd2;", "assign v = (1'b1)?2'd1:2'd2;"], forced
    bare = sorted(_line(texts[i], "assign u") for i, (k, _) in enumerate(info) if k.startswith("force-const"))
    assert bare == ["assign u = {1'b0, 1'b0};", "assign u = {1'b1, 1'b1};"], bare


if __name__ == "__main__":
    run()
    print("ok")
