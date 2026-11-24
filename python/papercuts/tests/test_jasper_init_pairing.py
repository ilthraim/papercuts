"""The Jasper script pairs power-up values that auto-mapping skipped -- and only those.

A cut that gives an uninitialized flop (or one bit of it) a constant input makes
Jasper treat it as a constant from power-up and leave it out of the reset_x
auto-mapping. The golden (imp) copy then starts free, and the check fails on a
power-up value that CEGIS (and Jasper, for every other flop) takes as equal on both
sides (hls correlation: `delta_reg` after a force-to-1, bit 16 of the bit-shrunk
sqrt registers; runs/cegis_comb_dataset/ISSUES.md 102). The script gives that cut
flop back its free power-up value (abstract -init_value) and pairs it with the
golden bit, bit by bit, after the elaborator's rename map and before the proof.

Any other cut bit (one with a reset, or with logic on its input) is never paired. The old rule paired any unmapped
golden bit with the cut signal of the same name and width; on toys (2026-11-24,
spec = cut, imp = golden as in the pipeline) it proved two non-equivalent cuts:
golden `if (rst) q <= sel ? a : 0` cut to `q <= 0`, and golden `if (en) d <= 1`
cut to `d <= 1`. The new rule gives cex on both and still proves the ISSUES 102
shape (golden next state always 1, cut to constant 1; whole flop and one bit of a
vector). This test pins the script text; the Jasper behaviour was measured by hand.
"""

from papercuts.ec import generate_jasper_tcl_script


def run():
    tcl = generate_jasper_tcl_script(clock=["clk"])
    spec = tcl.index("check_sec -interface -unmapped -spec -signal_type reset_x")
    rule = tcl.index("check_sec -interface -unmapped -imp -signal_type reset_x")
    assert tcl.index("source [lindex $argv 9]") < spec < rule, tcl
    assert tcl.index("check_sec -auto_map_reset_x_values on") < spec, tcl
    assert rule < tcl.index("set res [check_sec -prove"), tcl
    # bit by bit
    assert "get_signal_info -bit_blast $s" in tcl and "get_signal_info -bit_blast $i" in tcl, tcl
    # a cut bit that is not uninitialized is paired only if its flop's input is a constant,
    # after its power-up value is made free again
    flop = tcl.index("get_flop_info -data $s")
    assert flop < tcl.index("if {[lindex $data 0 1] ne {}} { continue }") \
        < tcl.index("abstract -init_value $s") < tcl.index("check_sec -map -init -spec $s -imp $b"), tcl
    # the old name-and-width rule is gone
    assert "get_signal_info -width" not in tcl, tcl
    # The same rule runs in the power-up variant (no reset).
    assert "abstract -init_value $s" in generate_jasper_tcl_script(), tcl
    return "golden reset_x bits paired only with uninitialized or constant-input cut bits"
