"""Mux insertion on non-ANSI modules (`module m(a, b); input a; ...`).

The elaborator prints every module ANSI, so until --in-situ met `-m` the muxer only
ever saw ANSI headers; 83 of the 108 freeze designs are non-ANSI. A non-ANSI module
gets its selects as names at the BACK of its port list (a positional instantiation
keeps binding its own ports) and an `input wire` declaration FIRST in its body (a
select is declared before any mux reads it; `wire`, so `default_nettype none`
accepts it). The same holds for the forwarded selects wire_mux_hierarchy adds.

Checked here:
  - one module, every family, under `default_nettype none`: the selects are the
    last ports and declared first; for many subsets T of a chosen set S, the muxed
    module with T's selects high equals cut_index_text(T, A), by yosys;
  - an escaped identifier as the last port keeps its terminating space;
  - a module with no port list and something to mux is an error, not a module
    whose body reads undeclared selects;
  - `python -m papercuts -m --in-situ` on a non-ANSI parent with a parameterized
    non-ANSI child instantiated both positionally and by name: the run passes the
    manifest check, the muxed top with every select 0 equals the original, and
    with one forwarded child select 1 equals the original parent over that cut of
    the child, by yosys.
"""

import json
import os
import random
import re
import shutil
import subprocess
import sys
import tempfile

from papercuts import Papercutter
from papercuts.pypercuts import insert_muxes_report
from papercuts.utils import print_tree
from pyslang.syntax import SyntaxTree

SRC = """`default_nettype none
module m (a, b, op, c, d, y, z, v, w, f, u);
    input wire [7:0] a;
    input wire [7:0] b;
    input wire [1:0] op;
    input wire c, d;
    output reg [7:0] y;
    output reg [7:0] z;
    output reg [7:0] v;
    output wire [3:0] w;
    output wire f;
    output reg [7:0] u;
    wire [7:0] x;
    wire [5:0] s;
    wire e;
    wire g;
    assign x = a ^ b;
    assign s = a[5:0] + b[5:0];
    assign e = c & d;
    assign g = c | d;
    always @* begin
        if (c) y = x;
        else y = b;
        if (d) v = a;
        else v = x;
        case (op)
            2'd0: z = a;
            2'd1: z = b;
            2'd2: z = x;
            default: z = 8'h00;
        endcase
        case (a[1:0])
            2'd0: u = b;
            2'd1: u = a;
            default: u = 8'h0f;
        endcase
    end
    assign w = e ? s[3:0] : x[3:0];
    assign f = g ^ e;
endmodule
`default_nettype wire
"""
PORTS = "input logic [7:0] a, input logic [7:0] b, input logic [1:0] op, input logic c, input logic d, " \
        "output logic [7:0] y, output logic [7:0] z, output logic [7:0] v, output logic [3:0] w, " \
        "output logic f, output logic [7:0] u"
NAMES = ["a", "b", "op", "c", "d", "y", "z", "v", "w", "f", "u"]

PARENT = """module top (a, b, y);
    input [3:0] a, b;
    output [3:0] y;
    wire [3:0] m0, m1;
    child #(.W(4)) u0 (a, b, m0);
    child #(.W(4)) u1 (.p(m0), .r(b), .o(m1));
    assign y = (a[0] ? m1 : b) | m0;
endmodule
"""
CHILD = """module child (p, r, o);
    parameter W = 1;
    input [W-1:0] p, r;
    output [W-1:0] o;
    wire t;
    assign t = p[0] & r[0];
    assign o = t ? (p ^ r) : (p | r);
endmodule
"""


def _yosys(files: list[str], top_a: str, top_b: str) -> bool:
    """top_a == top_b combinationally (same ports), by a yosys miter."""
    script = (f"plugin -i slang; read_slang {' '.join(files)} --top {top_a} --top {top_b}; "
              f"proc; opt_clean; miter -equiv -flatten -make_assert {top_a} {top_b} miter; "
              "hierarchy -top miter; sat -verify -prove-asserts miter")
    r = subprocess.run(["yosys", "-q", "-p", script], capture_output=True, text=True)
    return r.returncode == 0


def _module_equal(cut: str, muxed: str, on: set, nsel: int) -> bool:
    tmp = tempfile.mkdtemp()
    try:
        conns = ", ".join([f".{p}({p})" for p in NAMES] + [f".pc_sel{i}(1'b{int(i in on)})" for i in range(nsel)])
        wrap = f"module m_tied ({PORTS});\n    m_mux i ({conns});\nendmodule\n"
        files = []
        for tag, text in (("cut", cut.replace("module m ", "module m_cut ")),
                          ("mux", muxed.replace("module m ", "module m_mux ")), ("wrap", wrap)):
            files.append(os.path.join(tmp, f"{tag}.sv"))
            with open(files[-1], "w") as f:
                f.write(text)
        return _yosys(files, "m_cut", "m_tied")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _header_and_first_member(text: str, module: str) -> tuple[list[str], str]:
    """The port names of `module`'s non-ANSI list, and its first body line."""
    m = re.search(rf"\bmodule\s+{module}\s*\(([^)]*)\)\s*;\s*\n\s*([^\n]*)", text)
    assert m, text
    return [p.strip() for p in m.group(1).split(",")], m.group(2).strip()


def _single_module(n_sel: int) -> int:
    pc = Papercutter(SyntaxTree.fromText(SRC))
    info = pc.cut_info()
    n = len(info)
    kinds = [k for k, _ in info]
    fams = {k.split("(")[0] for k in kinds}
    assert {"if", "case", "ternary", "binop", "bitshrink", "force-const"} <= fams, fams

    muxed_tree, inserted = insert_muxes_report(SyntaxTree.fromText(SRC), True, True, True, caseMux=True,
                                               binopMux=True, constForceMux=True)
    muxed = print_tree(muxed_tree)
    assert inserted, muxed
    ports, first = _header_and_first_member(muxed, "m")
    assert ports[:len(NAMES)] == NAMES and ports[len(NAMES):] == [f"pc_sel{i}" for i in range(n)], ports
    assert first == "input wire " + ", ".join(f"pc_sel{i}" for i in range(n)) + ";", first

    # a chosen set with multi-bit shrinks; many subsets of it == their narrow cut
    shrink = [i for i in inserted if kinds[i] == "bitshrink"]
    rng = random.Random(11)
    S = sorted(set(rng.sample(sorted(inserted), min(10, len(inserted)))) | set(shrink[:2]))
    A = {i: 2 for i in shrink[:2]}
    muxed_tree, ins_s = insert_muxes_report(SyntaxTree.fromText(SRC), True, True, True, caseMux=True,
                                            binopMux=True, constForceMux=True, allow=S, amounts=A)
    assert sorted(ins_s) == S, (ins_s, S)
    muxed = print_tree(muxed_tree)
    subsets = [[], S] + [[i] for i in S]
    while len(subsets) < n_sel:
        subsets.append([i for i in S if rng.random() < 0.5])
    proved = 0
    for t in subsets:
        cut = pc.cut_index_text(sorted(t), {i: A[i] for i in t if i in A})
        assert not pc.narrow_gaps(), pc.narrow_gaps()
        assert _module_equal(cut, muxed, set(t), n), f"subset {t}: muxed != cut\n{cut}\n{muxed}"
        proved += 1
    return proved


def _escaped_last_port():
    src = "module e (a, \\y[0] );\n    input wire a;\n    output wire \\y[0] ;\n    assign \\y[0] = a ? 1'b1 : 1'b0;\nendmodule\n"
    muxed, inserted = insert_muxes_report(SyntaxTree.fromText(src), True, True, True)
    text = print_tree(muxed)
    assert inserted, text
    assert re.search(r"\\y\[0\] ,\s*pc_sel0\b", text), text  # the space still ends the escaped name
    t = SyntaxTree.fromText(text)
    assert not [d for d in t.diagnostics], text


def _no_port_list():
    src = "module n;\n    wire a, b;\n    assign b = a ? 1'b1 : 1'b0;\nendmodule\n"
    try:
        insert_muxes_report(SyntaxTree.fromText(src), True, True, True)
    except RuntimeError as e:
        assert "no port list" in str(e), e
    else:
        raise AssertionError("a module with no port list was muxed")


def _pipeline():
    tmp = tempfile.mkdtemp()
    try:
        for name, text in (("top.v", PARENT), ("child.v", CHILD)):
            with open(os.path.join(tmp, name), "w") as f:
                f.write(text)
        r = subprocess.run([sys.executable, "-m", "papercuts", "top.v", "child.v", "-m", "--in-situ"],
                           cwd=tmp, capture_output=True, text=True)
        assert r.returncode == 0, r.stdout + r.stderr
        out = os.path.join(tmp, "outputs")
        man = json.load(open(os.path.join(out, "mux_manifest.json")))
        assert man["mode"] == "in-situ", man["mode"]
        top_m, child_m = man["modules"]["top"], man["modules"]["child"]
        top_text = open(os.path.join(out, top_m["muxed_file"])).read()
        child_text = open(os.path.join(out, child_m["muxed_file"])).read()
        n_top, n_child = len(top_m["cuts"]), len(child_m["cuts"])
        fwd = [f"pc_sel_child_{i}" for i in range(n_child)]
        ports, first = _header_and_first_member(top_text, "top_muxed")
        assert ports == ["a", "b", "y"] + [f"pc_sel{i}" for i in range(n_top)] + fwd, ports
        # both declarations ahead of everything else (the forwarded one is inserted last, so it comes first)
        own = "input wire " + ", ".join(f"pc_sel{i}" for i in range(n_top)) + ";"
        body = top_text[top_text.index(");", top_text.index("module top_muxed")) + 2:].split("\n")
        body = [ln.strip() for ln in body if ln.strip()]
        assert body[:2] == ["input wire " + ", ".join(fwd) + ";", own], body[:3]
        # positional instance: the forwarded selects are appended in order; named: by name
        assert re.search(r"child_muxed\s*#\(\.W\(4\)\)\s*u0\s*\(a, b, m0,\s*" + r",\s*".join(fwd) + r"\)",
                         top_text), top_text
        assert all(f".pc_sel{i}(pc_sel_child_{i})" in top_text for i in range(n_child)), top_text
        cpc = Papercutter(SyntaxTree.fromText(CHILD))
        child_inserted = [c["index"] for c in child_m["cuts"] if c["inserted"]]
        assert child_inserted, child_m

        def tied(on: dict) -> str:
            sels = [f"pc_sel{i}" for i in range(n_top)] + fwd
            conns = ", ".join([".a(a)", ".b(b)", ".y(y)"] +
                              [f".{p}(1'b{int(on.get(p, 0))})" for p in sels])
            return (f"module tied (input [3:0] a, input [3:0] b, output [3:0] y);\n"
                    f"    top_muxed i ({conns});\nendmodule\n")

        def check(child_src: str, on: dict) -> bool:
            d = tempfile.mkdtemp(dir=tmp)
            files = []
            for name, text in (("orig.v", PARENT + "\n" + child_src),
                               ("mux.v", top_text + "\n" + child_text + "\n" + tied(on))):
                files.append(os.path.join(d, name))
                with open(files[-1], "w") as f:
                    f.write(text)
            return _yosys(files, "top", "tied")

        assert check(CHILD, {}), "muxed top with every select 0 != the original"
        # not vacuous: some child select, set, differs from the uncut original
        assert any(not check(CHILD, {f"pc_sel_child_{i}": 1}) for i in child_inserted), "miter proves anything"
        proved = 1
        for i in child_inserted:
            cut = cpc.cut_index_text([i], {})
            assert check(cut, {f"pc_sel_child_{i}": 1}), f"child cut {i}: muxed != cut\n{cut}"
            proved += 1
        return proved
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _bare_default():
    """`default:q <= 0;` (no space after the colon, as written in situ): the case-to-if chain's final `else` must not
    run into the statement (`elseq`, sha1 and wb_conbus in situ). The muxed text parses, and with every select 0 it
    is the original."""
    from papercuts.pypercuts import insert_muxes_report
    from papercuts.utils import print_tree
    from pyslang.syntax import SyntaxTree
    src = ("module m (s, a, q);\n    input [1:0] s; input [3:0] a; output reg [3:0] q;\n"
           "    always @(*) case (s) 2'd0:q = a; 2'd1:q = ~a; default:q = 4'd0; endcase\nendmodule\n")
    t, ins = insert_muxes_report(SyntaxTree.fromText(src), True, True, True, caseMux=True, binopMux=True,
                                 constForceMux=True)
    muxed = print_tree(t)
    assert re.search(r"\belse q = 4'd0;", muxed), muxed
    tmp = tempfile.mkdtemp()
    try:
        n = len(re.findall(r"\bpc_sel\d+\b", muxed[:muxed.index(";")]))
        wrap = ("module m_tied (input [1:0] s, input [3:0] a, output [3:0] q);\n    m_mux i (.s(s), .a(a), .q(q)"
                + "".join(f", .pc_sel{i}(1'b0)" for i in range(n)) + ");\nendmodule\n")
        files = []
        for tag, text in (("orig", src.replace("module m ", "module m_orig ")),
                          ("mux", muxed.replace("module m ", "module m_mux ")), ("wrap", wrap)):
            files.append(os.path.join(tmp, f"{tag}.sv"))
            with open(files[-1], "w") as f:
                f.write(text)
        assert _yosys(files, "m_orig", "m_tied"), muxed
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def run():
    if not shutil.which("yosys"):
        raise AssertionError("test_mux_nonansi needs yosys with the slang plugin")
    proved = _single_module(30)
    _escaped_last_port()
    _no_port_list()
    hier = _pipeline()
    _bare_default()
    print(f"  test_mux_nonansi: OK ({proved} subsets of a non-ANSI module == their cut by yosys; escaped last "
          f"port; no port list rejected; bare default statement; -m --in-situ hierarchy: {hier} settings == original/cut)")


if __name__ == "__main__":
    run()
