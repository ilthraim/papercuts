"""--subset-closure-from refuses an earlier run whose cut numbering differs from this version's.

The earlier run's design text being identical is not enough: a papercuts change can add or drop cuts (302e982
dropped force-const cuts on unread signals), so a kept index can name another cut. The closure then would mux and
certify cuts that run never checked. Here:
  - the (type, line) of each kept cut comes from final_check.json's "kept_cuts", else from papercuts.results.jsonl
    (phase "cuts"); a kept cut with neither, or with disagreeing rows, is an error;
  - resume_numbering_errors flags a kept index that now names another cut, or no cut, and passes a matching one.
"""

import json
import os
import tempfile
from types import SimpleNamespace

from papercuts.__main__ import resume_cut_descriptions, resume_numbering_errors


def _raises(f, needle):
    try:
        f()
    except ValueError as e:
        assert needle in str(e), e
    else:
        raise AssertionError(f"no ValueError ({needle})")


def run():
    kept = {("m", 0), ("m", 3)}
    fc_new = {"kept": [["m", 0, 1], ["m", 3, 1]],
              "kept_cuts": [{"module": "m", "idx": 0, "type": "if(keep-false)", "line": 5, "amount": 1},
                            {"module": "m", "idx": 3, "type": "force-const(1)", "line": 9, "amount": 1}]}
    with tempfile.TemporaryDirectory() as d:
        got = resume_cut_descriptions(d, fc_new, kept)
        assert got == {("m", 0): ("if(keep-false)", 5), ("m", 3): ("force-const(1)", 9)}, got

        fc_old = {"kept": fc_new["kept"]}
        _raises(lambda: resume_cut_descriptions(d, fc_old, kept), "no kept_cuts")
        rows = [{"phase": "selfcheck", "module": "m", "idx": None, "type": "self-check", "line": None},
                {"phase": "cuts", "module": "m", "idx": 0, "type": "if(keep-false)", "line": 5},
                {"phase": "cuts", "module": "m", "idx": 3, "type": "force-const(1)", "line": 9},
                {"phase": "cuts", "module": "m", "idx": 3, "type": "force-const(1)", "line": 9}]
        path = os.path.join(d, "papercuts.results.jsonl")
        with open(path, "w") as f:
            f.write("\n".join(json.dumps(r) for r in rows) + "\n")
        assert resume_cut_descriptions(d, fc_old, kept) == got
        _raises(lambda: resume_cut_descriptions(d, fc_old, kept | {("m", 7)}), "m#7")
        with open(path, "a") as f:
            f.write(json.dumps({"phase": "cuts", "module": "m", "idx": 3, "type": "binop(or,keep-left)",
                                "line": 9}) + "\n")
        _raises(lambda: resume_cut_descriptions(d, fc_old, kept), "recorded as both")

    same = [SimpleNamespace(name="m", excluded=False,
                            cut_infos=[("if(keep-false)", 5), ("if(keep-true)", 5), ("force-const(0)", 9),
                                       ("force-const(1)", 9)])]
    assert resume_numbering_errors(got, same) == []
    shifted = [SimpleNamespace(name="m", excluded=False,
                               cut_infos=[("if(keep-false)", 5), ("if(keep-true)", 5), ("force-const(0)", 11),
                                          ("force-const(1)", 11)])]
    err = resume_numbering_errors(got, shifted)
    assert len(err) == 1 and "m#3" in err[0] and "line 11" in err[0], err
    short = [SimpleNamespace(name="m", excluded=False, cut_infos=[("if(keep-false)", 5)])]
    assert "no such cut" in resume_numbering_errors(got, short)[0]
    print("test_resume_numbering: OK")


if __name__ == "__main__":
    run()
