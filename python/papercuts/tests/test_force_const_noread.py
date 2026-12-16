"""A force-const cut on a signal nothing reads is no cut, so it is not enumerated.

The cutter substitutes the literal at reads only, so forcing a signal with no read
leaves the text as it was. Such cuts were still enumerated (FV counted each as a
no-op and never checked it) while the muxer left their selects inert or wired them
to a companion nothing reads, so -m and FV disagreed on which cuts exist. In the
freeze designs: 77 signals elaborated, 1,351 in situ (non-ANSI `output x; reg x;`
that only the parent reads, wires only driven by a child's output, dead registers).

Here, in a non-ANSI module:
  - only signals with a read get force-const cuts: a register read by an assign
    and one read through a child's input connection; not a port register never read
    inside, a dead register, or a wire only driven by a child's output connection;
  - with every cut chosen, every force-const select is inserted (none inert).
"""

from papercuts import Papercutter
from papercuts.pypercuts import insert_muxes_report
from pyslang.syntax import SyntaxTree

SRC = """
module top(clk, a, done, y);
    input clk;
    input a;
    output done;
    output y;
    reg done;
    reg dead;
    reg q;
    reg feed;
    wire driven;
    child u (.i(feed), .o(driven));
    always @(posedge clk) begin
        done <= a;
        dead <= a;
        q <= a;
        feed <= a;
    end
    assign y = q;
endmodule
"""

DIRS = {"child": [("i", "in"), ("o", "out")]}


def _line(needle):
    return next(i for i, ln in enumerate(SRC.splitlines(), start=1) if needle in ln)


def run():
    pc = Papercutter(SyntaxTree.fromText(SRC), port_directions=DIRS)
    info = pc.cut_info()
    forced = sorted({ln for t, ln in info if t.startswith("force-const")})
    want = sorted([_line("reg q;"), _line("reg feed;")])
    assert forced == want, (forced, want, info)

    every = list(range(len(info)))
    _, inserted = insert_muxes_report(SyntaxTree.fromText(SRC), True, True, True, caseMux=True, binopMux=True,
                                      constForceMux=True, portDirections=DIRS, allow=every)
    force = [i for i, (t, _) in enumerate(info) if t.startswith("force-const")]
    assert set(force) <= set(inserted), [info[i] for i in set(force) - set(inserted)]
    print(f"test_force_const_noread: OK ({len(force)} force-const cuts, all inserted)")


if __name__ == "__main__":
    run()
