"""Cut checks from reachable states (papercuts.cegis.reach) on the ctr fixture.

ctr pc_sel0 drops q[7] at its read: valid, but only because q never reaches
128 from reset, which is exactly what the combinational spec cannot see
(test_cegis_comb.test_reachability_and_cancellation_cuts_are_off). From every
power-up state instead, q[7] can be set and the cut fails. pc_sel1 forces
`done` to 1, wrong in the first cycle after reset.

Needs yosys with the slang plugin and pono on PATH (oss-cad-suite has both).
"""

import os
import tempfile

from papercuts.cegis.reach import OneStep

FIX = os.path.join(os.path.dirname(os.path.abspath(__file__)), "cegis_fixtures")
CTR = [os.path.join(FIX, "ctr_wrapper.sv")]
SELECTS = ["pc_sel0", "pc_sel1"]


def verdicts(reset, tmp):
    m = OneStep.from_files(CTR, "ctr_muxed", os.path.join(tmp, "work"), SELECTS, reset=reset)
    return {s: m.check({s}, os.path.join(tmp, f"{s}.btor"), timeout=60).verdict for s in SELECTS}


def test_reachability_cut_passes_from_reset():
    with tempfile.TemporaryDirectory() as tmp:
        assert verdicts("rst", tmp) == {"pc_sel0": "proven", "pc_sel1": "cex"}


def test_without_reset_every_power_up_state_counts():
    with tempfile.TemporaryDirectory() as tmp:
        assert verdicts(None, tmp) == {"pc_sel0": "cex", "pc_sel1": "cex"}


def test_active_low_reset_is_inverted():
    # read as active-low, rst is 0 in step 0, so ctr (active-high) does not
    # reset there and step 1 can still hold a power-up q with q[7] set
    with tempfile.TemporaryDirectory() as tmp:
        assert verdicts("!rst", tmp)["pc_sel0"] == "cex"


def test_simulation_refutes_only_the_invalid_cut():
    with tempfile.TemporaryDirectory() as tmp:
        m = OneStep.from_files(CTR, "ctr_muxed", os.path.join(tmp, "work"), SELECTS, reset="rst")
        assert set(m.falsify(SELECTS, runs=4, steps=400)) == {"pc_sel1"}
        # from power-up states q[7] starts set in half the runs, and shows when
        # rst is low and en high before rst clears it (rst is a free input here)
        m = OneStep.from_files(CTR, "ctr_muxed", os.path.join(tmp, "work2"), SELECTS)
        assert set(m.falsify(SELECTS, runs=64, steps=5)) == {"pc_sel0", "pc_sel1"}


def test_free_selects_cover_every_subset():
    # one proof for {}, {pc_sel0}; adding pc_sel1 as a parameter admits a bad set
    with tempfile.TemporaryDirectory() as tmp:
        m = OneStep.from_files(CTR, "ctr_muxed", os.path.join(tmp, "work"), SELECTS, reset="rst")
        p = os.path.join(tmp, "fam.btor")
        assert m.check(set(), p, timeout=60, free={"pc_sel0"}).verdict == "proven"
        assert m.check(set(), p, timeout=60, free=set(SELECTS)).verdict == "cex"


def test_set_and_inert_selects():
    with tempfile.TemporaryDirectory() as tmp:
        m = OneStep.from_files(CTR, "ctr_muxed", os.path.join(tmp, "work"), SELECTS, reset="rst")
        assert m.check(set(SELECTS), os.path.join(tmp, "both.btor"), timeout=60).verdict == "cex"
        assert m.check(set(), os.path.join(tmp, "none.btor")).verdict == "proven"


def run():
    tests = [v for k, v in globals().items() if k.startswith("test_")]
    for t in tests:
        t()
    print(f"test_cegis_reach: OK ({len(tests)} tests)")


if __name__ == "__main__":
    run()
