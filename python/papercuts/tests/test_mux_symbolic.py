"""Bit-shrink muxes on parameterized ranges (`logic [W-1:0] x`), the in-situ case.

Elaborated designs have literal ranges only; in situ, 896 of the 7,042 bit-shrink
cuts of the freeze designs are on a parameterized range, and until now their
selects were reserved but inert, and the narrow cut read such a signal at its
narrowed width (a "read" narrow gap). A single descending dimension `[T:R]` with a
symbolic T is now built symbolically by the one builder both sides use: the
companion (mux) and the narrow cut's read template are
`{(s ? fill : x[(T):(T)-(k-1)]), x[(T)-k:R]}`, so a narrowed read keeps its declared
width in every instance, whatever W that instance has. The drop k is clamped by the
NARROWEST instance (symbolic_ranges), as the cutter's `[(T)-k:R]` declaration is.

Checked here, on a child module instantiated at W=4 and W=6:
  - every bit-shrink select of the child is inserted, and the narrow cut of a set
    of them reports no gap;
  - for many subsets T of the three internal signals (a net written by assign, a
    register written in always_ff, a signed net; read whole, inside a
    concatenation, and by a constant select inside the kept bits; x's drop leaves
    the narrowest instance one bit), the parent over the
    muxed child with T's selects high equals the parent over cut_index_text(T, A),
    by yosys -- in both instances;
  - not vacuous: some select set high differs from the uncut child;
  - a constant select into bits the narrowest instance drops is reported as a
    "symbolic select" gap (the cutter zero-fills it by the narrowest width);
  - `python -m papercuts -m --in-situ` marks every child bit-shrink cut inserted.
"""

import json
import os
import random
import re
import shutil
import subprocess
import sys
import tempfile

from papercuts import Papercutter, chipper
from papercuts.elaborator import build_compilation
from papercuts.pypercuts import insert_muxes_report
from papercuts.utils import print_tree
from pyslang.syntax import SyntaxTree

CHILD = """module child #(parameter W = 4) (input logic clk, input logic [W-1:0] a, input logic [W-1:0] b,
                                     output logic [W-1:0] y, output logic [2*W-1:0] z,
                                     output logic signed [W:0] q, output logic f);
    wire [W-1:0] x;
    logic [W-1:0] r;
    wire signed [W-1:0] s;
    assign x = a ^ b;
    assign s = a - b;
    always_ff @(posedge clk) r <= a & b;
    assign y = x | r;
    assign z = {x, r};
    assign q = s;
    assign f = x[0];
endmodule
"""
GAP_CHILD = CHILD.replace("assign f = x[0];", "assign f = x[3];")
ASC_CHILD = (CHILD.replace("wire [W-1:0] x;", "wire [0:W-1] x;").replace("logic [W-1:0] r;", "logic [0:W-1] r;")
             .replace("wire signed [W-1:0] s;", "wire signed [0:W-1] s;"))
MD_CHILD = CHILD.replace("    wire [W-1:0] x;", "    wire [W-1:0] x;\n    logic [W-1:0][1:0] m;").replace(
    "    assign y = x | r;", "    assign m = {x, x};\n    assign y = x | r | m[0];")

PARENT = """module top (input logic clk, input logic [5:0] a, input logic [5:0] b,
            output logic [3:0] y4, output logic [7:0] z4, output logic signed [4:0] q4, output logic f4,
            output logic [5:0] y6, output logic [11:0] z6, output logic signed [6:0] q6, output logic f6);
    child #(.W(4)) u4 (.clk(clk), .a(a[3:0]), .b(b[3:0]), .y(y4), .z(z4), .q(q4), .f(f4));
    child #(.W(6)) u6 (.clk(clk), .a(a), .b(b), .y(y6), .z(z6), .q(q6), .f(f6));
endmodule
"""


def _ranges(tmp, child_src):
    files = []
    for name, text in (("top.sv", PARENT), ("child.sv", child_src)):
        files.append(os.path.join(tmp, name))
        with open(files[-1], "w") as f:
            f.write(text)
    return chipper.definition_signal_ranges(build_compilation(files))["child"]


def _equal(tmp, cut_child: str, muxed_child: str, on: set, nsel: int) -> bool:
    """top over cut_child == top over muxed_child with `on` selects high (flops paired by name, sequential)."""
    d = tempfile.mkdtemp(dir=tmp)
    sels = "".join(f", .pc_sel{i}(1'b{int(i in on)})" for i in range(nsel))
    mux_top = PARENT.replace("module top", "module top_mux").replace("child #", "child_mux #")
    mux_top = re.sub(r"(\.f\(f[46]\))\)", lambda m: m.group(1) + sels + ")", mux_top)
    files = []
    for name, text in (("a.sv", PARENT + "\n" + cut_child),
                       ("b.sv", mux_top + "\n" + muxed_child.replace("module child", "module child_mux"))):
        files.append(os.path.join(d, name))
        with open(files[-1], "w") as f:
            f.write(text)
    # registers start equal (both zero) and see the same inputs: a 4-step equivalence by induction-free BMC
    # is enough here, since r is the only state and is written from inputs alone
    script = (f"plugin -i slang; read_slang {' '.join(files)} --top top --top top_mux; proc; opt_clean; "
              "miter -equiv -flatten -make_assert top top_mux miter; hierarchy -top miter; "
              "sat -verify -prove-asserts -set-init-zero -seq 4 miter")
    r = subprocess.run(["yosys", "-q", "-p", script], capture_output=True, text=True)
    return r.returncode == 0


def _subsets(tmp, child: str, decl: str) -> int:
    """Every bit-shrink select of `child` (x, r, s) inserted; 16 subsets mux == narrow cut in both instances.
    `decl` is the narrowed declaration's range text for a 1-bit cut, e.g. `[(W-1)-1:0]`."""
    rng = _ranges(tmp, child)
    pc = Papercutter(SyntaxTree.fromText(child), symbolic_ranges=rng)
    info = pc.cut_info()
    n = len(info)
    bs = [i for i, (k, _) in enumerate(info) if k == "bitshrink"]
    assert len(bs) == 3, info  # x, r, s (ports are not bit-shrink targets)
    _, inserted = insert_muxes_report(SyntaxTree.fromText(child), True, True, True, caseMux=True,
                                      binopMux=True, constForceMux=True, symbolicRanges=rng)
    assert set(bs) <= set(inserted), (sorted(set(bs) - set(inserted)), info)

    # name the cuts by the declaration they narrow
    def target(i):
        t = pc.cut_index_text([i], {})
        for sig in ("x", "r", "s"):
            if re.search(re.escape(decl) + rf"\s+{sig}\b", t):
                return sig
        return None
    names = {i: target(i) for i in bs}
    by = {v: k for k, v in names.items() if v}
    assert set(by) == {"x", "r", "s"}, (names, [pc.cut_index_text([i], {}) for i in bs][0])
    S = sorted(by.values())
    A = {by["x"]: 3, by["r"]: 2, by["s"]: 1}  # x: the W=4 instance keeps one bit, W=6 three

    muxed_tree, ins = insert_muxes_report(SyntaxTree.fromText(child), True, True, True, caseMux=True,
                                          binopMux=True, constForceMux=True, symbolicRanges=rng,
                                          allow=S, amounts=A)
    assert sorted(ins) == S, (ins, S)
    muxed = print_tree(muxed_tree)
    assert not re.search(r"(wire|logic)( signed)? \[(\(W-1\)-\d+:0|[1-9]\d*:W-1)\]", muxed), muxed  # none narrowed

    rnd = random.Random(5)
    subsets = [[], S] + [[i] for i in S]
    while len(subsets) < 16:
        subsets.append([i for i in S if rnd.random() < 0.5])
    for t in subsets:
        cut = pc.cut_index_text(sorted(t), {i: A[i] for i in t})
        assert not pc.narrow_gaps(), (t, pc.narrow_gaps())
        assert _equal(tmp, cut, muxed, set(t), n), f"subset {t}: muxed != cut\n{cut}\n{muxed}"
    assert any(not _equal(tmp, child, muxed, {i}, n) for i in S), "miter proves anything"
    return len(subsets)


def run():
    if not shutil.which("yosys"):
        raise AssertionError("test_mux_symbolic needs yosys with the slang plugin")
    tmp = tempfile.mkdtemp()
    try:
        rng = _ranges(tmp, CHILD)
        assert rng["x"] == [(3, 0)] and rng["s"] == [(3, 0)], rng  # the narrowest instance
        n_desc = _subsets(tmp, CHILD, "[(W-1)-1:0]")
        # ascending: the MSB is the literal left end, so [0:W-1] narrows to [1:W-1]; x[0] is a
        # dropped bit in every instance (the cut reads it as 0, no gap)
        n_asc = _subsets(tmp, ASC_CHILD, "[1:W-1]")

        # a constant select into the bits only the narrowest instance drops (descending)
        grng = _ranges(tmp, GAP_CHILD)
        gpc = Papercutter(SyntaxTree.fromText(GAP_CHILD), symbolic_ranges=grng)
        gx = next(i for i in range(len(gpc.cut_info())) if gpc.cut_info()[i][0] == "bitshrink"
                  and re.search(r"\[\(W-1\)-1:0\]\s+x\b", gpc.cut_index_text([i], {})))
        gpc.cut_index_text([gx], {gx: 1})
        assert "symbolic select: x" in gpc.narrow_gaps(), gpc.narrow_gaps()

        # a multi-dimensional parameterized range: a chosen cut on it is an error, an unchosen one is left alone
        mrng = _ranges(tmp, MD_CHILD)
        mpc = Papercutter(SyntaxTree.fromText(MD_CHILD), symbolic_ranges=mrng)
        # the bit-shrinks of m: the ones whose cut rewrites its declaration
        md = [i for i, (k, _) in enumerate(mpc.cut_info()) if k == "bitshrink"
              and "logic [W-1:0][1:0] m;" not in mpc.cut_index_text([i], {})]
        assert md, mpc.cut_info()
        try:
            insert_muxes_report(SyntaxTree.fromText(MD_CHILD), True, True, True, symbolicRanges=mrng, allow=md[:1])
        except RuntimeError as e:
            assert "multi-dimensional parameterized range: m" in str(e), e
        else:
            raise AssertionError("a chosen bit-shrink of a multi-dimensional parameterized range was muxed")
        others = [i for i, (k, _) in enumerate(mpc.cut_info()) if i not in md]
        insert_muxes_report(SyntaxTree.fromText(MD_CHILD), True, True, True, symbolicRanges=mrng, allow=others)

        # the pipeline, in situ
        for name, text in (("top.sv", PARENT), ("child.sv", CHILD)):
            with open(os.path.join(tmp, name), "w") as f:
                f.write(text)
        r = subprocess.run([sys.executable, "-m", "papercuts", "top.sv", "child.sv", "-m", "--in-situ"],
                           cwd=tmp, capture_output=True, text=True)
        assert r.returncode == 0, r.stdout + r.stderr
        man = json.load(open(os.path.join(tmp, "outputs", "mux_manifest.json")))
        cb = [c for c in man["modules"]["child"]["cuts"] if c["type"] == "bitshrink"]
        assert cb and all(c["inserted"] for c in cb), cb
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print(f"  test_mux_symbolic: OK ({n_desc} subsets of [W-1:0] and {n_asc} of [0:W-1] shrinks == their narrow "
          f"cut in a W=4 and a W=6 instance, by yosys; symbolic select gap; multi-dimensional parameterized "
          f"cut rejected; in-situ -m inserts every child bit-shrink)")


if __name__ == "__main__":
    run()
