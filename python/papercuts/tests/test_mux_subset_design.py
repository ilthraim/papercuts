"""The pipeline's muxed design with a subset T's selects tied == the design built from T, pruned.

test_mux_allow.py proves one module's mux against its narrow cut. A consumer of a
subset-closure result (a DSE choosing cuts) builds the WHOLE design for T the way
consolidation does -- each module cut with `cut_index`, then dead-code pruned --
while the proof covers the muxed design, whose child selects reach the top as
forwarded ports (`pc_sel_<module>_<i>`). Here, end to end through
`python -m papercuts -m --mux-cuts`:
  - a two-level design (one child, two instances, uniquified by elaboration into
    top_u0/top_u1), chosen cuts in all three modules, a multi-bit shrink;
  - for many subsets T: the muxed top with T's selects high (by the manifest's
    port names, forwarded ones included) equals the design scripts/repair_cuts
    builds for T -- papercuts' main() rebuilt, prune included -- by yosys
    (equiv_make/equiv_simple/equiv_induct, sequential);
  - pruning really runs: a cut that leaves a signal unread removes it from the text.
"""

import json
import os
import random
import shutil
import subprocess
import sys
import tempfile
import contextlib

SRC = """
module child (input logic clk, input logic rst, input logic [3:0] a, input logic [3:0] b, input logic c,
              output logic [3:0] y);
    logic [3:0] acc;
    logic [3:0] spare;
    logic [3:0] mix;
    assign mix = a & spare;
    always_ff @(posedge clk) begin
        if (rst) begin
            acc <= 4'd0;
            spare <= 4'd0;
        end else begin
            acc <= c ? a : acc + b;
            spare <= spare ^ a;
        end
    end
    assign y = c ? acc : (acc ^ mix);
endmodule

module top (input logic clk, input logic rst, input logic [3:0] a, input logic [3:0] b, input logic c,
            input logic d, output logic [3:0] y0, output logic [3:0] y1, output logic [3:0] z);
    child u0 (.clk(clk), .rst(rst), .a(a), .b(b), .c(c), .y(y0));
    child u1 (.clk(clk), .rst(rst), .a(b), .b(a), .c(d), .y(y1));
    assign z = d ? (y0 & y1) : (y0 | y1);
endmodule
"""
ARGS = ["top.sv", "--reset", "rst", "--clock", "clk"]
SCRIPTS = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))),
                       "scripts")


def _equal(wd, gold_files, gate_files, gate_top, tied):
    """yosys: top (gold) == gate_top with the given selects tied, sequentially from matched state. Both sides are
    wrapped the same way (instance `i`), so equiv_make matches registers by the same hierarchical names."""
    ports = "clk rst a b c d y0 y1 z".split()
    head = ("input logic clk, input logic rst, input logic [3:0] a, input logic [3:0] b, input logic c,"
            " input logic d, output logic [3:0] y0, output logic [3:0] y1, output logic [3:0] z")
    pc = ", ".join(f".{p}({p})" for p in ports)
    wraps = {}
    for name, inst, extra in (("w_gold", "top", ""), ("w_gate", gate_top,
                                                       "".join(f", .{s}(1'b{v})" for s, v in tied.items()))):
        wraps[name] = os.path.join(wd, f"{name}.sv")
        with open(wraps[name], "w") as f:
            f.write(f"module {name} ({head});\n    {inst} i ({pc}{extra});\nendmodule\n")
    prep = "proc; flatten; opt_clean"
    ys = (f"read_slang {' '.join(gold_files + [wraps['w_gold']])} --top w_gold\n"
          f"hierarchy -top w_gold; {prep}; rename w_gold gold; design -stash g\n"
          f"read_slang {' '.join(gate_files + [wraps['w_gate']])} --top w_gate\n"
          f"hierarchy -top w_gate; {prep}; rename w_gate gate; design -stash u\n"
          "design -copy-from g -as gold gold; design -copy-from u -as gate gate\n"
          "equiv_make gold gate eq; hierarchy -top eq; equiv_simple -seq 2; equiv_induct -seq 2; equiv_status -assert\n")
    with open(os.path.join(wd, "eq.ys"), "w") as f:
        f.write(ys)
    r = subprocess.run(["yosys", "-m", "slang", "-q", "-s", os.path.join(wd, "eq.ys")], capture_output=True, text=True)
    return r.returncode == 0, r.stdout[-1500:] + r.stderr[-1500:]


def run():
    if not shutil.which("yosys"):
        print("  test_mux_subset_design: SKIP (no yosys)")
        return
    tmp = tempfile.mkdtemp()
    try:
        with open(os.path.join(tmp, "top.sv"), "w") as f:
            f.write(SRC)
        # the cuts: by (module, type, line) from an enumeration run, so the test does not hard-code indices
        r = subprocess.run([sys.executable, "-m", "papercuts", *ARGS, "-m"], cwd=tmp, capture_output=True, text=True)
        assert r.returncode == 0, r.stdout[-2000:] + r.stderr[-2000:]
        man = json.load(open(os.path.join(tmp, "outputs", "mux_manifest.json")))
        assert set(man["modules"]) == {"top", "top_u0", "top_u1"}, man["modules"].keys()
        lines = {m: {(c["type"], c["line"]): c["index"] for c in v["cuts"]} for m, v in man["modules"].items()}
        csrc = {m: open(os.path.join(tmp, "outputs", man["modules"][m]["golden_file"])).read().splitlines()
                for m in man["modules"]}

        def cut(m, typ, text):
            line = next(i + 1 for i, l in enumerate(csrc[m]) if text in l)
            return m, lines[m][(typ, line)]

        y_keep_acc = cut("top_u0", "ternary(keep-true)", "assign y = ")      # y = acc: mix dead
        xor_keep_acc = cut("top_u0", "binop(xor,keep-left)", "assign y = ")  # acc ^ mix -> acc
        acc_mux = cut("top_u0", "ternary(keep-false)", "acc <= (c ?")            # acc <= acc + b
        rst_if = cut("top_u1", "if(keep-false)", "if (rst)")                 # reset branch gone
        shrink_acc = cut("top_u1", "bitshrink", "logic[3:0] acc;")
        z_or_left = cut("top", "binop(or,keep-left)", "assign z = ")
        z_tern = cut("top", "ternary(keep-true)", "assign z = ")
        S = [y_keep_acc, xor_keep_acc, acc_mux, rst_if, shrink_acc, z_or_left, z_tern]
        A = {shrink_acc: 2}
        chosen = {}
        for m, i in S:
            e = chosen.setdefault(m, {"cuts": [], "amounts": {}})
            e["cuts"].append(i)
            if (m, i) in A:
                e["amounts"][str(i)] = A[(m, i)]
        with open(os.path.join(tmp, "cuts.json"), "w") as f:
            json.dump(chosen, f)
        shutil.rmtree(os.path.join(tmp, "outputs"))
        r = subprocess.run([sys.executable, "-m", "papercuts", *ARGS, "-m", "--mux-cuts", "cuts.json"], cwd=tmp,
                           capture_output=True, text=True)
        assert r.returncode == 0, r.stdout[-2000:] + r.stderr[-2000:]
        man = json.load(open(os.path.join(tmp, "outputs", "mux_manifest.json")))
        out = os.path.join(tmp, "outputs")
        ins = {(m, c["index"]) for m, v in man["modules"].items() for c in v["cuts"] if c["inserted"]}
        assert ins == set(S), (ins, S)
        # each cut's select on the muxed TOP: its own port in the top module, a forwarded one otherwise
        top = man["top"]
        port = {(top, c["index"]): c["port"] for c in man["modules"][top]["cuts"]}
        port.update({(f["module"], f["index"]): f["port"] for f in man["modules"][top]["forwarded"]})
        gate_top = man["modules"][top]["muxed_name"]
        gate_files = [os.path.join(out, f) for f in man["files"]["golden"] + man["files"]["muxed"]
                      if not f.endswith(f"/{top}.sv")]

        # the design for a subset, as consolidation builds it (scripts/repair_cuts.Design = main() rebuilt)
        sys.path.insert(0, SCRIPTS)
        try:
            import repair_cuts as rc
        finally:
            sys.path.remove(SCRIPTS)
        cwd = os.getcwd()
        os.chdir(tmp)
        try:
            with contextlib.redirect_stdout(sys.stderr):
                D = rc.Design(rc.papercuts_options(ARGS), os.path.join(tmp, "orig_rc"))
        finally:
            os.chdir(cwd)
        assert D.a.prune_dead, "prune is on by default: this test is about it"

        def built(T):
            texts, _ = D.build({k: A.get(k, 1) for k in T})  # 1 for non-bitshrink cuts, as main() (Run.shrink_amount)
            return texts

        # pruning runs on a subset's text: y = acc leaves mix unread, and it is gone; without that cut it stays.
        # (spare, a register that only feeds itself, is NOT pruned: the pruner treats its own read as a read)
        assert "mix" not in built([y_keep_acc])["top_u0"], built([y_keep_acc])["top_u0"]
        assert "mix" in built([acc_mux])["top_u0"]

        rng = random.Random(11)
        subsets = [[], list(S)] + [[k] for k in S]
        while len(subsets) < 24:
            subsets.append([k for k in S if rng.random() < 0.5])
        for j, T in enumerate(subsets):
            wd = os.path.join(tmp, f"t{j}")
            os.makedirs(wd)
            gold_files = []
            for m, text in built(T).items():
                gold_files.append(os.path.join(wd, f"{m}.sv"))
                with open(gold_files[-1], "w") as f:
                    f.write(text)
            tied = {p: int(k in T) for k, p in port.items()}
            ok, log = _equal(wd, gold_files, gate_files, gate_top, tied)
            assert ok, f"subset {T}: muxed top with these selects != the pruned design built for it\n{log}"
        # the check can fail: the muxed top with y_keep_acc's select high vs the design built WITHOUT that cut
        wd = os.path.join(tmp, "negative")
        os.makedirs(wd)
        gold_files = []
        for m, text in built([]).items():
            gold_files.append(os.path.join(wd, f"{m}.sv"))
            with open(gold_files[-1], "w") as f:
                f.write(text)
        ok, _ = _equal(wd, gold_files, gate_files, gate_top, {p: int(k == y_keep_acc) for k, p in port.items()})
        assert not ok, "a tied select that changes the design proved equal to the design without its cut"
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print(f"  test_mux_subset_design: OK ({len(subsets)} subsets over 3 modules: muxed top, forwarded selects tied, "
          "== the cut + pruned design, by yosys; prune removes a signal a cut leaves unread; a wrong pairing fails)")


if __name__ == "__main__":
    run()
