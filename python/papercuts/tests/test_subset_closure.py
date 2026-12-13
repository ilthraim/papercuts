"""Subset closure (papercuts.subset), the parts that need no formal tool.

  * set_selects: the muxed top's select ports become internal constants or free `s <= s` registers, nothing else
    in the header changes, and anything left of a select port is an error;
  * parse_session: a multi-variant Jasper session's markers come back per variant;
  * check_options: --clock is required, --reset must be a signal or its negation;
  * reachable_registers: forward reach through cells and across registers;
  * structural_candidates, end to end on a toy muxed by `python -m papercuts -m` (yosys + slang): a cut deleting a
    reset branch can change a register during reset (a candidate); a cut on the next state outside reset, or on a
    combinational output, cannot (not candidates).
"""

import glob
import json
import os
import shutil
import subprocess
import sys
import tempfile

from papercuts import subset as S
from test_mux_subset_design import ARGS, SRC


def _set_selects():
    src = ("module top_muxed (\n    input logic clk,\n    output logic y,\n    input logic pc_sel0,\n"
           "    input logic pc_sel_child_3\n);\n    assign y = pc_sel0 ^ pc_sel_child_3;\nendmodule\n")
    out = S.set_selects(src, "top_muxed", {"pc_sel0": "free", "pc_sel_child_3": "1"}, "clk")
    head = out[:out.index(");")]
    assert "pc_sel" not in head and "output logic y" in head, head
    assert "always @(posedge clk) pc_sel0 <= pc_sel0;" in out, out
    assert "wire pc_sel_child_3 = 1'b1;" in out, out
    try:
        S.set_selects(src, "top_muxed", {"pc_sel0": "x"}, "clk")
    except ValueError:
        pass
    else:
        raise AssertionError("an unknown select value must be refused")
    for bad, cfg, why in (
            (src, {"pc_sel0": "1"}, "a select with no value"),
            (src, {"pc_sel0": "1", "pc_sel_child_3": "1", "pc_sel9": "0"}, "a value for no select"),
            (src.replace("output logic y,\n    input logic pc_sel0,", "input logic pc_sel0,\n    output logic y,"),
             {"pc_sel0": "1", "pc_sel_child_3": "1"}, "a select that is not among the last ports")):
        try:
            S.set_selects(bad, "top_muxed", cfg, "clk")
        except S.SubsetClosureError:
            pass
        else:
            raise AssertionError(f"{why} must be an error")

    # non-ANSI (in situ): names at the back of the port list, an `input wire` declaration first in the body; a
    # comment, a parameter and a second module around it
    nsrc = ("`default_nettype none\nmodule other; endmodule\nmodule top_muxed #(parameter W = 4) (clk, a, y,\n"
            "    pc_sel0, pc_sel_child_3 // selects\n);\n    input wire pc_sel0, pc_sel_child_3;\n"
            "    input wire clk;\n    input wire [W-1:0] a;\n    output wire [W-1:0] y;\n"
            "    assign y = pc_sel0 ? a : {W{pc_sel_child_3}};\nendmodule\n")
    out = S.set_selects(nsrc, "top_muxed", {"pc_sel0": "free", "pc_sel_child_3": "0"}, "clk")
    head = out[out.index("module top_muxed"):]
    head = head[:head.index(";")]
    assert "pc_sel" not in head and "(clk, a, y" in head, head
    assert "input wire pc_sel" not in out, out
    # the register after the clock's declaration, the constant before the first read
    assert out.index("input wire clk;") < out.index("always @(posedge clk) pc_sel0 <= pc_sel0;"), out
    assert out.index("wire pc_sel_child_3 = 1'b0;") < out.index("assign y"), out
    if shutil.which("yosys"):
        tmp = tempfile.mkdtemp()
        try:
            f = os.path.join(tmp, "t.sv")
            with open(f, "w") as fh:
                fh.write(out)
            r = subprocess.run(["yosys", "-m", "slang", "-q", "-p",
                                f"read_slang {f} --top top_muxed; proc; select -assert-count 1 t:$dff"],
                               capture_output=True, text=True)
            assert r.returncode == 0, r.stderr[-2000:] + out
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


def _parse_session():
    out = ("noise\n__VARIANT__:base\n__IMP_RX__:top_muxed_imp.q\n__SPEC_UNMAPPED__:r\n__VERDICT__:setup\n"
           "__VARIANT__:f_pc_sel0\n__IMP_RX__:top_muxed_imp.q\n__IMP_RX__:top_muxed_imp.pc_sel0\n"
           "__VERDICT__:error\n__ERR__:boom\n")
    r = S.parse_session(out)
    assert r["base"] == {"raw": "setup", "imp_rx": ["top_muxed_imp.q"], "imp_unmapped": [], "spec_unmapped": ["r"],
                         "err": []}, r["base"]
    assert r["f_pc_sel0"]["raw"] == "error" and r["f_pc_sel0"]["err"] == ["boom"], r
    assert S.is_select("top_muxed_imp.pc_sel0", {"pc_sel0"}) and S.is_select("x.pc_sel0[0]", {"pc_sel0"})
    assert not S.is_select("x.q", {"pc_sel0"})


def _check_options():
    assert S.check_options(clocks=["clk"], reset="rst") == ("rst", "1'b1")
    assert S.check_options(clocks=["clk"], reset="!rst_n") == ("rst_n", "1'b0")
    for clocks, reset in (([], "rst"), (["clk"], None), (["clk"], "rst == 1'b1")):
        try:
            S.check_options(clocks=clocks, reset=reset)
        except S.SubsetClosureError:
            continue
        raise AssertionError(f"accepted clocks={clocks} reset={reset!r}")


def _reachable():
    # s -> and -> dff q -> xor -> dff r ; t -> or -> output only
    cell = lambda typ, ins, outs: {"type": typ, "port_directions": {**{k: "input" for k in ins},
                                                                   **{k: "output" for k in outs}},
                                   "connections": {**ins, **outs}}
    mod = {"ports": {"s": {"bits": [2]}, "t": {"bits": [3]}},
           "cells": {"and": cell("$and", {"A": [2], "B": [4]}, {"Y": [5]}),
                     "q": cell("$dff", {"D": [5], "CLK": [6]}, {"Q": [7]}),
                     "x": cell("$xor", {"A": [7], "B": ["0"]}, {"Y": [8]}),
                     "r": cell("$dff", {"D": [8], "CLK": [6]}, {"Q": [9]}),
                     "or": cell("$or", {"A": [3], "B": [4]}, {"Y": [10]})}}
    r = S.reachable_registers(mod, ["s", "t", "gone"])
    assert r["candidates"] == ["s"] and r["regs_of"]["s"] == ["q", "r"] and r["absent"] == ["gone"], r


def _structural():
    if not shutil.which("yosys"):
        print("  test_subset_closure: structural SKIP (no yosys)")
        return
    S.check_yosys()
    tmp = tempfile.mkdtemp()
    try:
        with open(os.path.join(tmp, "top.sv"), "w") as f:
            f.write(SRC)
        r = subprocess.run([sys.executable, "-m", "papercuts", *ARGS, "-m"], cwd=tmp, capture_output=True, text=True)
        assert r.returncode == 0, r.stdout[-2000:] + r.stderr[-2000:]
        out = os.path.join(tmp, "outputs")
        man = json.load(open(os.path.join(out, "mux_manifest.json")))
        csrc = {m: open(os.path.join(out, man["modules"][m]["golden_file"])).read().splitlines()
                for m in man["modules"]}
        by_cut = {c: p for p, c in ((p, (m, i)) for p, (m, i, _) in S.top_ports(man).items())}

        def port(m, typ, text):
            line = next(i + 1 for i, l in enumerate(csrc[m]) if text in l)
            i = next(c["index"] for c in man["modules"][m]["cuts"] if (c["type"], c["line"]) == (typ, line))
            return by_cut[(m, i)]

        rst_if = port("top_u1", "if(keep-false)", "if (rst)")             # reset branch gone: acc <= next state
        acc_mux = port("top_u0", "ternary(keep-false)", "acc <= (c ?")    # next state outside reset only
        y_tern = port("top_u0", "ternary(keep-true)", "assign y = ")      # combinational output only
        sess = S.Session(manifest=man, base_dir=out,
                         golden_files=sorted(glob.glob(os.path.join(out, "concrete_sources", "*.sv"))),
                         clocks=["clk"], reset="rst")
        st = S.structural_candidates(sess, [rst_if, acc_mux, y_tern], os.path.join(tmp, "st"), "rst", "1'b1")
        assert st["candidates"] == [rst_if], st
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    _structural_in_situ()


# The same design in situ: non-ANSI headers, a parameterized width, one child definition for both instances. The
# wrapper's port declarations come from yosys (the header text cannot be copied), and the selects are set in a
# non-ANSI muxed top.
NONANSI = """
module child #(parameter W = 4) (clk, rst, a, b, c, y);
    input clk;
    input rst;
    input [W-1:0] a, b;
    input c;
    output reg [W-1:0] y;
    reg [W-1:0] acc;
    always @(posedge clk) begin
        if (rst) acc <= 0;
        else acc <= c ? a : acc + b;
    end
    always @(*) y = acc;
endmodule

module top #(parameter W = 4) (clk, rst, a, b, c, d, y0, y1, z);
    input clk, rst;
    input [W-1:0] a, b;  // operands
    input c, d;
    output [W-1:0] y0, y1, z;
    child #(.W(W)) u0 (.clk(clk), .rst(rst), .a(a), .b(b), .c(c), .y(y0));
    child #(.W(W)) u1 (clk, rst, b, a, d, y1);
    assign z = d ? (y0 & y1) : (y0 | y1);
endmodule
"""


def _structural_in_situ():
    tmp = tempfile.mkdtemp()
    try:
        with open(os.path.join(tmp, "top.sv"), "w") as f:
            f.write(NONANSI)
        r = subprocess.run([sys.executable, "-m", "papercuts", "top.sv", "--reset", "rst", "--clock", "clk", "-m",
                            "--in-situ"], cwd=tmp, capture_output=True, text=True)
        assert r.returncode == 0, r.stdout[-2000:] + r.stderr[-2000:]
        out = os.path.join(tmp, "outputs")
        man = json.load(open(os.path.join(out, "mux_manifest.json")))
        assert man["mode"] == "in-situ", man["mode"]
        src = {m: open(os.path.join(out, man["modules"][m]["golden_file"])).read().splitlines()
               for m in man["modules"]}
        by_cut = {c: p for p, c in ((p, (m, i)) for p, (m, i, _) in S.top_ports(man).items())}

        def port(m, typ, text):
            line = next(i + 1 for i, l in enumerate(src[m]) if text in l)
            i = next(c["index"] for c in man["modules"][m]["cuts"] if (c["type"], c["line"]) == (typ, line))
            return by_cut[(m, i)]

        rst_if = port("child", "if(keep-false)", "if (rst)")
        acc_mux = port("child", "ternary(keep-false)", "acc <= c ?")
        z_tern = port("top", "ternary(keep-true)", "assign z = ")
        sess = S.Session(manifest=man, base_dir=out,
                         golden_files=sorted(glob.glob(os.path.join(out, "orig", "*.sv"))),
                         clocks=["clk"], reset="rst")
        st = S.structural_candidates(sess, [rst_if, acc_mux, z_tern], os.path.join(tmp, "st"), "rst", "1'b1")
        # one child definition: with its reset branch cut, the ternary in the else branch feeds acc during reset too
        # (elaborated, the two cuts were in different instances); the top's combinational ternary reaches nothing
        assert sorted(st["candidates"]) == sorted([rst_if, acc_mux]), st

        # every select free: the muxed top elaborates beside the original, one hold register per select (+ the two accs)
        files = sess.write_design({p: "free" for p in sess.ports}, os.path.join(tmp, "imp"))
        r = subprocess.run(["yosys", "-m", "slang", "-q", "-p",
                            f"read_slang {' '.join(sess.golden_files + files)} --top {sess.muxed_top}; proc; "
                            f"flatten; select -assert-count {len(sess.ports) + 2} t:$dff t:$sdff %u"],
                           capture_output=True, text=True)
        assert r.returncode == 0, r.stderr[-2000:]
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


class _Fake(S.Closure):
    """The closure's phases over a fake checker: no Jasper.

    check: a step fails if a select it adds (free in imp, not in spec) is in `bad`, or is `needs[x]`'s partner
    present free in imp with x; a step adding a `slow` select (and no failing one) has no verdict.
    scan: f_<p> adds a reset_x if p in `reach`; t1_<p> adds an unmapped spec signal if p in `fix`, or if p is in
    `fix_if` and its partner is pinned (at 1 in every variant of the round)."""

    def __init__(self, selects, bad=(), needs=None, reach=(), fix=(), fix_if=None, slow=()):
        sess = type("Sess", (), {"ports": {p: None for p in selects}, "top": "top"})()
        import asyncio
        super().__init__(sess, selects, work_dir="/nonexistent", semaphore=asyncio.Semaphore(4), jobs=4,
                         limits=S.Limits(group_s=10, single_s=100, group_size=4), reset_name="rst",
                         reset_active="1'b1")
        self.bad, self.needs = set(bad), needs or {}
        self.reach, self.fix, self.fix_if, self.slow = set(reach), set(fix), fix_if or {}, set(slow)
        self.calls = []

    async def check(self, name, cfg, spec_cfg, limit, why, uncapped=False):
        self.calls.append((name, limit, uncapped))
        imp = {p for p, v in cfg.items() if v == "free"}
        spec = set() if spec_cfg is None else {p for p, v in spec_cfg.items() if v == "free"}
        new = imp - spec
        fail = any(p in self.bad or (self.needs.get(p) in imp) for p in new)
        if not fail and new & self.slow:
            v = "inconclusive"
        else:
            v = "cex" if fail else "proven"
        return {"verdict": v, "imp_rx": [], "imp_unmapped": [], "spec_unmapped": [], "elapsed": 0.0,
                "limit": limit}

    async def scan(self, name, cfgs):
        out = {}
        for k, cfg in cfgs.items():
            one = {p for p, v in cfg.items() if v == "1"}
            r = {"imp_rx": [], "spec_unmapped": []}
            if k.startswith("f_") and k[2:] in self.reach:
                r["imp_rx"] = [f"top_muxed_imp.r_{k[2:]}"]
            if k.startswith("t1_"):
                p = k[3:]
                if p in self.fix or (p in self.fix_if and self.fix_if[p] in one):
                    r["spec_unmapped"] = [f"q_{p}"]
            out[k] = r
        return out


def _chain_drop():
    import asyncio
    sel = [f"s{i}" for i in range(10)]
    # s3 and s7 are wrong; s8 is wrong only with s3 present; s5 has no verdict alone
    f = _Fake(sel, bad={"s3", "s7"}, needs={"s8": "s3"}, slow={"s5"})
    K, dropped, steps, rounds = asyncio.run(f.chain_drop([], []))
    assert [d["select"] for d in dropped] == ["s3", "s5", "s7"], dropped
    assert [d["reason"] for d in dropped] == ["cex", "timeout", "cex"], dropped
    assert "s8" in K and K == [p for p in sel if p not in ("s3", "s5", "s7")], K
    assert rounds == 4, rounds
    # the proving round covers 0..len(K) with step 0 first
    assert steps[0]["hi"] == 0 and max(s["hi"] for s in steps) == len(K), steps
    # memo: no check repeated with the same settings
    assert len({n for n, _, _ in f.calls}) == len(f.calls), f.calls
    # step 0 and single selects run uncapped, groups at --jasper-engines
    assert all(u == (lim == f.lim.single_s) for _, lim, u in f.calls), f.calls
    assert {u for _, _, u in f.calls} == {True, False}, f.calls
    # step 0 failing is an error
    f = _Fake(sel)
    f.check = _step0_fails(f.check)
    try:
        asyncio.run(f.chain_drop([], []))
    except S.SubsetClosureError as e:
        assert "step 0" in str(e), e
    else:
        raise AssertionError("step 0 not proven must be an error")


def _step0_fails(check):
    async def c(name, cfg, spec_cfg, limit, why, uncapped=False):
        r = await check(name, cfg, spec_cfg, limit, why, uncapped)
        return {**r, "verdict": "cex"} if spec_cfg is None else r
    return c


def _pin_scan():
    import asyncio
    sel = [f"s{i}" for i in range(6)]
    # s1 reaches reset; s4 fixes a start only once s1 is pinned: two rounds, then a clean third
    f = _Fake(sel, reach={"s1"}, fix_if={"s4": "s1"})
    P, base_rx, rounds = asyncio.run(f.pin_scan(set(sel)))
    assert P == ["s1", "s4"] and len(rounds) == 3, (P, rounds)
    # only structural candidates are tested
    f = _Fake(sel, reach={"s1", "s2"})
    P, _, _ = asyncio.run(f.pin_scan({"s2"}))
    assert P == ["s2"], P
    # pin0: a find in the 0 context is an error
    f = _Fake(sel, reach={"s2"})
    try:
        asyncio.run(f.pin0(["s1"], ["s0", "s2"], {"s2"}))
    except S.SubsetClosureError as e:
        assert "pin-0 scan" in str(e), e
    else:
        raise AssertionError("a select to pin in the 0 context must be an error")


def run():
    _set_selects()
    _parse_session()
    _check_options()
    _reachable()
    _chain_drop()
    _pin_scan()
    _structural()
    print("  test_subset_closure: OK (select rewrite, session parse, options, reach, chain drop and pin scan on a "
          "fake checker, structural filter on a toy)")


if __name__ == "__main__":
    run()
