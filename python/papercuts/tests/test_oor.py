"""A bit-shrink cut whose text keeps an out-of-range select is reported "oor", and proving one is an error.

The rewrite cannot reach every select into a narrowed signal's dropped bits (a
genvar index, a parameter that differs between instances, a write inside a
concatenation). Such a select stays in the cut's text, and the formal tool fails
the cut for a reason that is papercuts', not the design's. papercuts.oor finds
them with slang, tool-neutrally: the cut is still checked, a failure is recorded
as verdict "oor" (the tool's own verdict kept as "fv_verdict", slang's messages
as "oor"), and a cut the tool PROVES despite them ends the run.

The formal tool is faked here (JasperBackend._check), so Jasper never starts:
  - OorCheck reports the cut's new out-of-range select, not one the unchanged
    design already has;
  - a 1-bit shrink with one, failed by the tool: verdict "oor";
  - the same cut proven: a fatal error;
  - an iterative shrink whose next probe has one: kept at the last proven amount,
    and the stop is recorded with slang's reason ("oor_stop");
  - that probe proven: a fatal error.
"""

import contextlib
import io
import json
import os
import sys
import tempfile

from papercuts.backends import jasper
from papercuts.oor import OorCheck

CHILD = """
module child (input logic [3:0] a, output logic [1:0] z, output logic y);
    logic [3:0] t;
    logic [3:0] u;
    assign t = a;
    assign u = a;
    for (genvar i = 0; i < 2; i++) begin : g
        assign z[i] = t[i+OFF];
    end
    assign y = u[0] ^ u[4];
endmodule
"""
TOP = """
module top (input logic [3:0] a, output logic [1:0] z, output logic y);
    child c (.a(a), .z(z), .y(y));
endmodule
"""


def _write(d, off):
    os.makedirs(d, exist_ok=True)
    paths = []
    for name, text in (("child", CHILD.replace("OFF", str(off))), ("top", TOP)):
        paths.append(os.path.join(d, f"{name}.sv"))
        with open(paths[-1], "w") as f:
            f.write(text)
    return paths


def _run(work, off, verdict_for):
    """papercuts in situ, bit-shrink only, with the formal tool answering verdict_for(cut text).
    Returns (SystemExit message or None, results.jsonl rows of phase cuts)."""
    async def fake_check(self, run):
        path = run.candidate.overrides[-1][1] if run.candidate.overrides else None
        if path and "_pc" in os.path.basename(path):
            return verdict_for(open(path).read())
        return "proven"  # the in-situ self-check
    saved = (jasper.JasperBackend._check, jasper.JasperBackend.prepare)
    jasper.JasperBackend._check, jasper.JasperBackend.prepare = fake_check, lambda self: None
    files = _write(os.path.join(work, "src"), off)
    cwd, argv = os.getcwd(), sys.argv
    err = None
    try:
        os.chdir(work)
        sys.argv = ["papercuts", *files, "--in-situ", "--top", "top", "-e", "--only-families", "bitshrink",
                    "--clock", "clk", "--reset", "rst"]
        import asyncio
        from papercuts.__main__ import main
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            try:
                asyncio.run(main())
            except SystemExit as e:
                err = str(e.code) if e.code not in (None, 0) else None
        rows = []
        rp = os.path.join(work, "outputs", "papercuts.results.jsonl")
        if os.path.exists(rp):
            rows = [r for r in map(json.loads, open(rp)) if r.get("phase") == "cuts"]
        return err, rows
    finally:
        os.chdir(cwd)
        sys.argv = argv
        jasper.JasperBackend._check, jasper.JasperBackend.prepare = saved


def _t_row(rows):
    """The cut narrowing t (line 3 of child.sv)."""
    hits = [r for r in rows if r["module"] == "child" and r["line"] == 3]
    assert len(hits) == 1, rows
    return hits[0]


def run():
    with tempfile.TemporaryDirectory() as tmp:
        lib = os.path.join(tmp, "lib")
        _write(lib, 2)
        oc = OorCheck(lib, "top")
        cut = CHILD.replace("OFF", "2").replace("logic [3:0] t;", "logic [2:0] t;")
        found = oc.check("child", cut)
        assert len(found) == 1 and "t[i+2]" in found[0], found     # u[4] is out of range in the original too
        assert oc.check("child", CHILD.replace("OFF", "2")) == []

        # 1-bit shrink of t: t[i+2] reaches t[3]
        err, rows = _run(os.path.join(tmp, "a"), 2, lambda text: "cex")
        assert err is None, err
        r = _t_row(rows)
        assert r["verdict"] == "oor" and r["fv_verdict"] == "cex" and not r["valid"], r
        assert any("t[i+2]" in m for m in r["oor"]), r
        err, rows = _run(os.path.join(tmp, "b"), 2, lambda text: "proven")
        assert err and "was PROVEN by the formal tool" in err and "t[i+2]" in err, err

        # t[i+1]: 1 bit fine, 2 bits reach t[2]
        two = lambda text: "cex" if "logic [1:0] t;" in text else "proven"
        err, rows = _run(os.path.join(tmp, "c"), 1, two)
        assert err is None, err
        r = _t_row(rows)
        assert r["valid"] and r["verdict"] == "proven" and r["shrink_amount"] == 1, r
        assert "oor" not in r and r["oor_stop"]["amount"] == 2 and r["oor_stop"]["fv_verdict"] == "cex", r
        assert any("t[i+1]" in m for m in r["oor_stop"]["oor"]), r
        err, rows = _run(os.path.join(tmp, "d"), 1, lambda text: "proven")
        assert err and "was PROVEN by the formal tool" in err and "2 bit(s)" in err, err
    print("  test_oor: OK")


if __name__ == "__main__":
    run()
