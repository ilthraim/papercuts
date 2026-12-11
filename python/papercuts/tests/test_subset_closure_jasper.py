"""Subset closure against Jasper, on hand-written muxed toys (papercuts.subset.Closure, no pipeline).

Runs only with PAPERCUTS_JASPER_TESTS=1 (it starts Jasper sessions; the license is shared). Each toy is a golden
design and a muxed twin whose top has select ports (the form the muxer emits), described by a minimal manifest.

  reach   a select sets the reset value of two registers whose XOR is the output (0 either way). Free, Jasper's
          reset analysis makes both registers free and unrelated (a false cex); the closure must PIN it, then
          certify both versions with nothing dropped.
  fixes   the fixed-start hole (2026-12-06): golden `if (rst) q <= d` (q starts random), cut `q <= s ? 0 : d`.
          Free, the check PROVES (q looks random on both sides and is paired). The closure must pin the select and
          then stop at step 0 (the cut is wrong with the select on).
  drop    o = a registered; cut A inverts it and cut B inverts it back (right only together). Chain order [A, B]:
          A is dropped (cex), B is kept.
"""

import asyncio
import os
import shutil
import tempfile

from papercuts import subset as S

HEAD = "    input logic clk,\n    input logic rst,\n    input logic d,\n    output logic o"


def _design(tmp, name, golden_body, muxed_body, n_sel):
    """Write a toy and its manifest; -> (Session, the select ports)."""
    wd = os.path.join(tmp, name)
    os.makedirs(os.path.join(wd, "concrete_sources"))
    os.makedirs(os.path.join(wd, "muxed_sources"))
    with open(os.path.join(wd, "concrete_sources", "t.sv"), "w") as f:
        f.write(f"module t (\n{HEAD}\n);\n{golden_body}\nendmodule\n")
    sel = [f"pc_sel{i}" for i in range(n_sel)]
    ports = "".join(f",\n    input logic {p}" for p in sel)
    with open(os.path.join(wd, "muxed_sources", "t_muxed.sv"), "w") as f:
        f.write(f"module t_muxed (\n{HEAD}{ports}\n);\n{muxed_body}\nendmodule\n")
    man = {"top": "t", "modules": {"t": {
        "muxed_name": "t_muxed", "golden_file": "concrete_sources/t.sv", "muxed_file": "muxed_sources/t_muxed.sv",
        "cuts": [{"index": i, "type": "toy", "line": 0, "port": p, "inserted": True} for i, p in enumerate(sel)],
        "exclusive": [], "forwarded": []}}}
    sess = S.Session(manifest=man, base_dir=wd, golden_files=[os.path.join(wd, "concrete_sources", "t.sv")],
                     clocks=["clk"], reset="rst", engines=8)
    return sess, sel, wd


def _closure(sess, sel, wd):
    return S.Closure(sess, sel, work_dir=os.path.join(wd, "subset"), semaphore=asyncio.Semaphore(4), jobs=4,
                     limits=S.Limits(group_s=120, single_s=600, group_size=16), reset_name="rst",
                     reset_active="1'b1", log=print)


def _reach(tmp):
    golden = ("    reg a, b;\n"
              "    always @(posedge clk) if (rst) begin a <= 1'b0; b <= 1'b0; end\n"
              "        else begin a <= a ^ d; b <= b ^ d; end\n"
              "    assign o = a ^ b;")
    muxed = ("    reg a, b;\n    wire init = pc_sel0 ? 1'b1 : 1'b0;\n"
             "    always @(posedge clk) if (rst) begin a <= init; b <= init; end\n"
             "        else begin a <= a ^ d; b <= b ^ d; end\n"
             "    assign o = a ^ b;")
    c = _closure(*_design(tmp, "reach", golden, muxed, 1))
    r = asyncio.run(c.run())
    assert r.pinned == ["pc_sel0"] and r.kept == [] and r.dropped == [], (r.pinned, r.kept, r.dropped)
    assert r.info["pin0"]["check"]["verdict"] == "proven", r.info["pin0"]


def _fixes(tmp):
    golden = "    reg q;\n    always @(posedge clk) if (rst) q <= d;\n    assign o = q;"
    muxed = "    reg q;\n    always @(posedge clk) if (rst) q <= pc_sel0 ? 1'b0 : d;\n    assign o = q;"
    c = _closure(*_design(tmp, "fixes", golden, muxed, 1))

    async def phases():
        # the hole: free, the select's wrong setting hides behind the by-name pairing of q
        free = await c.check("free", {"pc_sel0": "free"}, None, 600, "hole")
        assert free["verdict"] == "proven", free["verdict"]
        P, rx, rounds = await c.pin_scan({"pc_sel0"})
        assert P == ["pc_sel0"] and "pc_sel0" in rounds[0]["fixes_start"], rounds
        try:
            await c.chain_drop(P, rx)
        except S.SubsetClosureError as e:
            assert "step 0" in str(e), e
        else:
            raise AssertionError("the fixed-start cut was certified")
        await c.drain()

    asyncio.run(phases())


def _drop(tmp):
    golden = "    reg q;\n    always @(posedge clk) if (rst) q <= 1'b0; else q <= d;\n    assign o = q;"
    muxed = ("    reg q;\n    wire x = pc_sel0 ? ~d : d;\n    wire y = pc_sel1 ? ~x : x;\n"
             "    always @(posedge clk) if (rst) q <= 1'b0; else q <= (pc_sel0 ? y : x);\n    assign o = q;")
    c = _closure(*_design(tmp, "drop", golden, muxed, 2))
    r = asyncio.run(c.run())
    assert r.pinned == [] and r.kept == ["pc_sel1"], (r.pinned, r.kept)
    assert [(d["select"], d["reason"]) for d in r.dropped] == [("pc_sel0", "cex")], r.dropped


def run():
    if os.environ.get("PAPERCUTS_JASPER_TESTS") != "1":
        print("  test_subset_closure_jasper: SKIP (set PAPERCUTS_JASPER_TESTS=1; starts Jasper)")
        return
    tmp = tempfile.mkdtemp()
    try:
        _reach(tmp)
        _fixes(tmp)
        _drop(tmp)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print("  test_subset_closure_jasper: OK (reach pinned, fixed-start stopped at step 0, drop)")


if __name__ == "__main__":
    run()
