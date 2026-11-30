"""insert_muxes(allow=S, amounts=A) muxes exactly the cut set S, and every setting of its selects is the cut.

The subset-closure check proves a muxed design equal to the original with every
select free (constant in time): it holds only if every subset of a proven cut set
is itself equivalent. That needs a mux for each chosen cut and for nothing else --
no select a chosen set never uses, no rewrite (a case turned into an if-chain)
for a cut outside it -- and each bit-shrink mux has to drop the cut's own amount,
not one bit.

Here, on a design with every family, a chosen S that takes only one cut of some
pairs (keep-true of an if, keep-right of a binop, force-1 of a const) and shrinks by
several bits:
  - a select outside S appears only in the port list, and the report says S;
  - an if and a case with no chosen cut are left as written;
  - for many subsets T of S, the muxed design with T's selects high equals
    cut_index_text(T, A) from the narrow-mode cutter, by yosys;
  - an amount for an unchosen or non-bitshrink cut, or one that leaves no bit, is
    an error;
  - `python -m papercuts -m --mux-cuts FILE` muxes the same set, and its manifest
    (which the pipeline checks against the muxed source) marks exactly S inserted,
    with each bit-shrink cut's amount.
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

SRC = """
module m (input logic [7:0] a, input logic [7:0] b, input logic [1:0] op, input logic c, input logic d,
          output logic [7:0] y, output logic [7:0] z, output logic [7:0] v, output logic [3:0] w,
          output logic f, output logic [7:0] u);
    logic [7:0] x;
    logic [5:0] s;
    logic e;
    logic g;
    assign x = a ^ b;
    assign s = a[5:0] + b[5:0];
    assign e = c & d;
    assign g = c | d;
    always_comb begin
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
"""
PORTS = ["a", "b", "op", "c", "d", "y", "z", "v", "w", "f", "u"]


def _yosys_equal(cut: str, muxed: str, on: set, nsel: int) -> bool:
    tmp = tempfile.mkdtemp()
    try:
        cut = cut.replace("module m ", "module m_cut ")
        muxed = muxed.replace("module m ", "module m_mux ")
        conns = ", ".join([f".{p}({p})" for p in PORTS] +
                          [f".pc_sel{i}(1'b{int(i in on)})" for i in range(nsel)])
        wrap = (f"module m_tied (input logic [7:0] a, input logic [7:0] b, input logic [1:0] op, input logic c,"
                f" input logic d, output logic [7:0] y, output logic [7:0] z, output logic [7:0] v,"
                f" output logic [3:0] w, output logic f, output logic [7:0] u);\n"
                f"    m_mux i ({conns});\nendmodule\n")
        files = []
        for tag, text in (("cut", cut), ("mux", muxed + wrap)):
            files.append(os.path.join(tmp, f"{tag}.sv"))
            with open(files[-1], "w") as f:
                f.write(text)
        script = (f"plugin -i slang; read_slang {' '.join(files)} --top m_cut --top m_tied; "
                  "proc; opt_clean; miter -equiv -flatten -make_assert m_cut m_tied miter; "
                  "hierarchy -top miter; sat -verify -prove-asserts miter")
        r = subprocess.run(["yosys", "-q", "-p", script], capture_output=True, text=True)
        return r.returncode == 0
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def run():
    tree = SyntaxTree.fromText(SRC)
    pc = Papercutter(SyntaxTree.fromText(SRC))
    info = pc.cut_info()
    n = len(info)
    kinds = [k for k, _ in info]

    def idx(prefix, line_text):
        line = next(i + 1 for i, l in enumerate(SRC.splitlines()) if line_text in l)
        return [i for i, (k, l) in enumerate(info) if k.startswith(prefix) and l == line]

    if_c = idx("if", "if (c) y = x;")            # [keep-false, keep-true]
    if_d = idx("if", "if (d) v = a;")            # left unchosen: must stay an `if (d)`
    # a case cut carries its item's line
    lines = SRC.splitlines()
    case_op = [i for i, (k, l) in enumerate(info) if k.startswith("case") and " z = " in lines[l - 1]]
    case_a = [i for i, (k, l) in enumerate(info) if k.startswith("case") and " u = " in lines[l - 1]]
    tern = idx("ternary", "assign w = e ?")
    xor_f = idx("binop", "assign f = g ^ e;")    # [keep-left, keep-right]
    shrink = [i for i, k in enumerate(kinds) if k == "bitshrink"]
    force_e = [i for i, k in enumerate(kinds) if k.startswith("force-const")]
    assert len(if_c) == 2 and len(if_d) == 2 and len(case_op) == 3 and len(case_a) == 2, info
    assert len(tern) == 2 and len(xor_f) == 2 and len(shrink) == 2 and len(force_e) == 4, info

    # which bit-shrink cut is x (8 bits) and which is s (6 bits)
    sx = next(i for i in shrink if "logic [6:0] x;" in pc.cut_index_text([i], {}))
    ss = next(i for i in shrink if "logic [4:0] s;" in pc.cut_index_text([i], {}))
    # force-const cuts: (e force-0, e force-1, g force-0, g force-1) in declaration order
    fe0, fe1, fg0, fg1 = force_e

    S = sorted([if_c[1],                     # only keep-true of `if (c)`
                case_op[0], case_op[2],      # two of three items of `case (op)`
                tern[0], tern[1],            # both halves of the ternary
                xor_f[1],                    # only keep-right of `g ^ e`
                sx, ss,                      # both shrinks, by 3 and 2 bits
                fe1])                        # only force-1 of e; g untouched
    A = {sx: 3, ss: 2}

    muxed_tree, inserted = insert_muxes_report(tree, True, True, True, caseMux=True, binopMux=True,
                                               constForceMux=True, allow=S, amounts=A)
    muxed = print_tree(muxed_tree)
    assert sorted(inserted) == S, (inserted, S)

    # a select outside S is a port and nothing else; one in S is used in the body
    body = muxed[muxed.index(");") + 2:]
    for i in range(n):
        uses = len(re.findall(rf"\bpc_sel{i}\b", body))
        assert (uses > 0) == (i in S), (i, uses, info[i], muxed)
    assert f"pc_sel{n - 1}" in muxed[:muxed.index(");")]  # every select still reserved as a port
    # unchosen if and case stay as written
    assert "if (d)" in muxed and re.search(r"case \(a\[1:0\]\)", muxed), muxed
    assert not re.search(r"case \(op\)", muxed), muxed  # the chosen case became a guarded chain

    # every setting of S's selects is the cut of that subset (pairs never both on)
    rng = random.Random(7)
    subsets = [[], S] + [[i] for i in S]
    while len(subsets) < 40:
        t = [i for i in S if rng.random() < 0.5]
        if tern[0] in t and tern[1] in t:
            t.remove(rng.choice((tern[0], tern[1])))
        subsets.append(t)
    proved = 0
    for t in subsets:
        if tern[0] in t and tern[1] in t:
            continue
        cut = pc.cut_index_text(sorted(t), {i: A[i] for i in t if i in A})
        assert not pc.narrow_gaps(), pc.narrow_gaps()
        if shutil.which("yosys"):
            assert _yosys_equal(cut, muxed, set(t), n), f"subset {t}: muxed != cut\n{cut}\n{muxed}"
            proved += 1

    # errors, not guesses
    for bad, why in (({if_d[0]: 2}, "non-bitshrink"), ({sx: 8}, "no bit left"), ({sx: 0}, "zero")):
        try:
            insert_muxes_report(SyntaxTree.fromText(SRC), True, True, True, caseMux=True, binopMux=True,
                                constForceMux=True, allow=S + [if_d[0]] if why == "non-bitshrink" else S,
                                amounts=bad)
        except (ValueError, IndexError):
            pass
        else:
            raise AssertionError(f"amounts {bad} ({why}) accepted")
    try:
        insert_muxes_report(SyntaxTree.fromText(SRC), True, True, True, caseMux=True, binopMux=True,
                            constForceMux=True, allow=[i for i in S if i != sx], amounts={sx: 2})
    except ValueError:
        pass
    else:
        raise AssertionError("amount for an unchosen cut accepted")
    try:
        insert_muxes_report(SyntaxTree.fromText(SRC), True, True, True, allow=[n])
    except IndexError:
        pass
    else:
        raise AssertionError("allowed index past the cuts accepted")

    # a casez is rejected only when one of its cuts is chosen: an unchosen one is left as written
    wild = SRC.replace("case (a[1:0])", "casez (a[1:0])")
    t, _ = insert_muxes_report(SyntaxTree.fromText(wild), True, True, True, caseMux=True, binopMux=True,
                               constForceMux=True, allow=S, amounts=A)
    assert "casez (a[1:0])" in print_tree(t)
    try:
        insert_muxes_report(SyntaxTree.fromText(wild), True, True, True, caseMux=True, allow=[case_a[0]])
    except RuntimeError:
        pass
    else:
        raise AssertionError("a chosen casez cut was muxed")

    # allow=None is every cut, as before
    _, all_ins = insert_muxes_report(SyntaxTree.fromText(SRC), True, True, True, caseMux=True, binopMux=True,
                                     constForceMux=True)
    assert sorted(all_ins) == list(range(n)), all_ins

    # the pipeline: --mux-cuts, manifest
    tmp = tempfile.mkdtemp()
    try:
        with open(os.path.join(tmp, "m.sv"), "w") as f:
            f.write(SRC)
        with open(os.path.join(tmp, "cuts.json"), "w") as f:
            json.dump({"m": {"cuts": S, "amounts": {str(k): v for k, v in A.items()}}}, f)
        r = subprocess.run([sys.executable, "-m", "papercuts", "m.sv", "-m", "--mux-cuts", "cuts.json"],
                           cwd=tmp, capture_output=True, text=True)
        assert r.returncode == 0, r.stdout + r.stderr
        man = json.load(open(os.path.join(tmp, "outputs", "mux_manifest.json")))
        cuts = man["modules"]["m"]["cuts"]
        assert sorted(c["index"] for c in cuts if c["inserted"]) == S, cuts
        assert {c["index"]: c["amount"] for c in cuts if "amount" in c} == A, cuts
        r = subprocess.run([sys.executable, "-m", "papercuts", "m.sv", "--mux-cuts", "cuts.json"],
                           cwd=tmp, capture_output=True, text=True)
        assert r.returncode != 0 and "needs -m" in r.stderr, r.stderr
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    print(f"  test_mux_allow: OK (only the {len(S)} chosen selects muxed, unchosen if/case untouched; "
          f"{proved} subsets of the muxed set == their narrow cut by yosys, multi-bit shrinks included; --mux-cuts manifest)")


if __name__ == "__main__":
    run()
