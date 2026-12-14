"""A bit-shrink the companion wire cannot carry is muxed at each read instead, and means its narrow cut.

The bit-shrink mux is normally a companion `x_papercuts` beside the declaration
with every read redirected onto it. Three kinds of signal cannot have one: one
written by a blocking assignment in a procedure (a read later in the same block
sees the value just written; a continuous companion would not), one declared
inside a function, and an unpacked array. Their reads are rewritten in place to
the companion's value instead -- the read template for bare and element reads,
the dropped bits behind their select for a constant packed select -- and writes
are left alone (mux invariant 9; subset-closure runs hit all three).

Here every bit-shrink target of such a design is muxed on its own at two
amounts, and yosys proves the muxed design with its select high equal to the
narrow cut, and with it low equal to the original. A read that cannot be
written that way leaves the target inert instead of muxed wrongly. A loop variable
(read in a for header or a while/repeat/do-while condition) is not a bit-shrink
target at all, in the cutter or the muxer: unrolled at elaboration it is no
hardware, and muxed its iteration count would depend on a select, which Jasper
cannot unroll (VERI-2568, opencores ahb_arbiter).
A read inside another signal's index (`b[cnt[7:5]]`) is muxed like any other.
"""

import os
import re
import shutil
import subprocess
import tempfile

from papercuts import Papercutter
from papercuts.pypercuts import insert_muxes_report
from papercuts.utils import print_tree
from pyslang.syntax import SyntaxTree

HEAD = ("module r (input logic [7:0] a, input logic [7:0] b, input logic c, input logic [1:0] k, "
        "output logic [7:0] y, output logic [7:0] z, output logic [5:0] w, output logic [7:0] v, "
        "output logic [5:0] u, output logic o);")
PORTS = ["a", "b", "c", "k", "y", "z", "w", "v", "u", "o"]
BODY = """
    logic [7:0] cnt;
    logic [5:0] arr [0:3];
    function automatic logic [5:0] f(input logic [7:0] x);
        logic [7:0] t;
        begin
            t = x + 8'd3;
            f = {t[7:5], t[2:0]};
        end
    endfunction
    always_comb begin
        cnt = a;
        if (c) cnt = cnt + b;
        y = cnt;
        z = {cnt[7:4], cnt[3:0]};
        o = b[cnt[7:5]];
    end
    always_comb begin
        arr[0] = a[5:0];
        arr[1] = b[5:0];
        arr[2] = a[7:2];
        arr[3] = b[7:2] ^ a[5:0];
    end
    assign w = arr[k];
    assign v = {arr[2][5:3], arr[3][4:0]};
    assign u = f(a);
endmodule
"""
SRC = HEAD + BODY


def _equal(a: str, b: str, sel_on: dict) -> bool:
    """yosys: module r in `a` == module r in `b`, with b's selects tied as given (absent: 0)."""
    tmp = tempfile.mkdtemp()
    try:
        a = a.replace("module r ", "module r_a ")
        b = b.replace("module r ", "module r_b ")
        sels = sorted({int(x) for x in __import__("re").findall(r"\bpc_sel(\d+)\b", b)})
        conns = ", ".join([f".{p}({p})" for p in PORTS] + [f".pc_sel{i}(1'b{int(sel_on.get(i, 0))})" for i in sels])
        wrap = HEAD.replace("module r ", "module r_t ") + f"\n    r_b i ({conns});\nendmodule\n"
        top_b = "r_t" if sels else "r_b"
        files = []
        for tag, text in (("a", a), ("b", b + (wrap if sels else ""))):
            files.append(os.path.join(tmp, f"{tag}.sv"))
            with open(files[-1], "w") as f:
                f.write(text)
        script = (f"plugin -i slang; read_slang {' '.join(files)} --top r_a --top {top_b}; "
                  f"proc; opt_clean; miter -equiv -flatten -make_assert r_a {top_b} miter; "
                  "hierarchy -top miter; sat -verify -prove-asserts miter")
        r = subprocess.run(["yosys", "-q", "-p", script], capture_output=True, text=True)
        return r.returncode == 0
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _decl_of(pc, i):
    """The name of the signal bit-shrink cut i narrows."""
    for line in pc.cut_index_text([i], {}).splitlines():
        for name in ("cnt", "arr", "t"):
            if line.strip().startswith("logic") and f" {name}" in line and line.strip() not in BODY:
                return name
    raise AssertionError(f"cut {i} narrows nothing recognisable")


def run():
    pc = Papercutter(SyntaxTree.fromText(SRC))
    shrinks = [i for i, (k, _) in enumerate(pc.cut_info()) if k == "bitshrink"]
    names = {i: _decl_of(pc, i) for i in shrinks}
    assert sorted(names.values()) == ["arr", "cnt", "t"], names

    proved = 0
    for i in shrinks:
        for amount in (1, 3):
            muxed_tree, inserted = insert_muxes_report(SyntaxTree.fromText(SRC), True, False, False,
                                                       allow=[i], amounts={i: amount})
            muxed = print_tree(muxed_tree)
            assert inserted == [i], (names[i], amount, inserted, muxed)
            if names[i] == "cnt":
                assert re.search(r"o = b\[\{?\(pc_sel\d+ \? ", muxed), muxed  # the read inside b's index
            assert f"{names[i]}_papercuts" not in muxed, muxed  # read-site, not a companion
            cut = pc.cut_index_text([i], {i: amount})
            assert not pc.narrow_gaps(), (names[i], pc.narrow_gaps())
            if shutil.which("yosys"):
                assert _equal(cut, muxed, {i: 1}), f"{names[i]} by {amount}: muxed (on) != cut\n{cut}\n{muxed}"
                assert _equal(SRC, muxed, {}), f"{names[i]} by {amount}: muxed (off) != original\n{muxed}"
                proved += 2

    # reads that cannot be written in place leave the target inert, not wrongly muxed
    cnt = next(i for i in shrinks if names[i] == "cnt")
    arr = next(i for i in shrinks if names[i] == "arr")
    for src, i, why in ((SRC.replace("y = cnt;", "y = cnt[k];"), cnt, "variable packed select"),
                        (SRC.replace("if (c) cnt = cnt + b;", "if (c) cnt += b;"), cnt, "compound assignment"),
                        (SRC.replace("assign w = arr[k];", "assign w = arr[k][a[2:0]];"), arr, "variable packed select of an element")):
        t, inserted = insert_muxes_report(SyntaxTree.fromText(src), True, False, False, allow=[i], amounts={i: 1})
        assert inserted == [], (why, inserted, print_tree(t))
        assert f"pc_sel{i}" not in print_tree(t).split(");", 1)[1], (why, print_tree(t))

    # every read inside the kept bits: nothing to rewrite, so the mux is the identity (opencores qnr's function-local
    # `reg [24:0] tmp` read only as tmp[23:20]). The select is reported as identity, not inserted, drives nothing,
    # and the muxed design equals the cut with it either way. Dropping bit 5 too makes it an ordinary read-site mux.
    from papercuts.manifest import check_manifest
    isrc = SRC.replace("f = {t[7:5], t[2:0]};", "f = t[5:0];")
    ipc = Papercutter(SyntaxTree.fromText(isrc))
    tcut = next(i for i, (k, _) in enumerate(ipc.cut_info()) if k == "bitshrink" and _decl_of(ipc, i) == "t")
    for amount, ident in ((1, True), (2, True), (3, False)):
        t, ins, idn = insert_muxes_report(SyntaxTree.fromText(isrc), True, False, False, allow=[tcut],
                                          amounts={tcut: amount}, identity=True)
        muxed = print_tree(t)
        assert (ins, idn) == (([], [tcut]) if ident else ([tcut], [])), (amount, ins, idn)
        n = len(ipc.cut_info())
        man = {"modules": {"r": {"cuts": [{"index": i, "type": k, "line": ln, "port": f"pc_sel{i}",
                                            "inserted": i in ins, **({"identity": True} if i in idn else {})}
                                           for i, (k, ln) in enumerate(ipc.cut_info())],
                                  "exclusive": [], "forwarded": []}}}
        assert check_manifest(man, muxed_text={"r": muxed}) == [], (amount, check_manifest(man, {"r": muxed}))
        if shutil.which("yosys"):
            cut = ipc.cut_index_text([tcut], {tcut: amount})
            for on in (0, 1):  # identity: the cut either way; otherwise the cut on, the original off
                want = cut if ident or on else isrc
                assert _equal(want, muxed, {tcut: on}), f"t by {amount}, select {on}: muxed wrong\n{want}\n{muxed}"
                proved += 1
    bad = dict(man["modules"]["r"])  # an identity mark on an inserted cut is inconsistent
    bad["cuts"] = [dict(c, identity=True) if c["index"] == tcut else c for c in bad["cuts"]]
    assert any("marked identity" in p for p in check_manifest({"modules": {"r": bad}})), bad["cuts"][tcut]
    # a variable select is a read the muxer cannot write: inert, not identity
    t, ins, idn = insert_muxes_report(SyntaxTree.fromText(isrc.replace("f = t[5:0];", "f = t[k +: 6];")), True,
                                      False, False, allow=[tcut], amounts={tcut: 1}, identity=True)
    assert (ins, idn) == ([], []), (ins, idn)

    # a loop variable is not a bit-shrink target at all, in the cutter or the muxer:
    # unrolled at elaboration it is no hardware, and narrowed or muxed it changes
    # (or makes select-dependent) the iteration count
    for loop in ("for (cnt = 0; cnt < 8'd4; cnt = cnt + 1) y = y + a;",
                 "cnt = 0; while (cnt < 8'd4) begin y = y + a; cnt = cnt + 1; end",
                 "cnt = 0; repeat (cnt + 2) y = y + a;"):
        lsrc = SRC.replace("y = cnt;", "y = 8'd0; " + loop)
        lpc = Papercutter(SyntaxTree.fromText(lsrc))
        lshr = [i for i, (k, _) in enumerate(lpc.cut_info()) if k == "bitshrink"]
        assert len(lshr) == len(shrinks) - 1, (loop, lpc.cut_info())
        assert all("logic [7:0] cnt;" in lpc.cut_index_text([i], {}) for i in lshr), loop
        t, ins = insert_muxes_report(SyntaxTree.fromText(lsrc), True, False, False)  # every target muxed
        assert sorted(ins) == lshr, (loop, ins, lshr)
        body = print_tree(t).split(");", 1)[1]
        assert "cnt_papercuts" not in body and not re.search(r"\? \S+ : cnt\[", body), body  # no cnt read muxed

    print(f"  test_mux_readsite: OK (blocking-written, function-local and unpacked shrinks muxed at each read; "
          f"{proved} yosys proofs of muxed == narrow cut (on) / original (off); a read only inside the kept bits is an identity mux; unexpressible reads leave it inert; loop variables are not targets)")


if __name__ == "__main__":
    run()
