"""Papercutter.cut_structure() (sites, deleting cuts, writes, force-const reads and overrides) and papercuts.space
on a hand-written module, against real cut + prune texts."""
import itertools
import json

from pyslang.syntax import SyntaxTree

from papercuts import space as SP
from papercuts.deadcode import prune_dead_source
from papercuts.pypercuts import Papercutter
from papercuts.utils import print_tree

SRC = """module m(input logic clk, input logic a, input logic [3:0] b, c, output logic [3:0] y, z);
  logic f;
  logic [3:0] g;
  assign f = a & b[0];
  assign g = b ^ c;
  assign y = f ? (b & c) : (b | g);
  always_ff @(posedge clk) begin
    if (f) z <= b + c;
    else z <= c;
  end
endmodule
"""


def _cutter():
    pc = Papercutter(SyntaxTree.fromText(SRC))
    return pc, list(pc.cut_info()), json.loads(pc.cut_structure())


def _idx(info, t, line):
    (i,) = [k for k, x in enumerate(info) if x == (t, line)]
    return i


def _test_structure():
    pc, info, st = _cutter()
    assert len(st) == len(info)
    tf, tt = _idx(info, "ternary(keep-false)", 6), _idx(info, "ternary(keep-true)", 6)
    i_f, i_t = _idx(info, "if(keep-false)", 8), _idx(info, "if(keep-true)", 8)
    and_l, and_r = _idx(info, "binop(and,keep-left)", 6), _idx(info, "binop(and,keep-right)", 6)
    or_l, or_r = _idx(info, "binop(or,keep-left)", 6), _idx(info, "binop(or,keep-right)", 6)
    c0, c1 = _idx(info, "force-const(0)", 2), _idx(info, "force-const(1)", 2)
    # pairs share a site
    assert st[tf]["site"] == st[tt]["site"] == tf
    assert st[and_l]["site"] == st[and_r]["site"] == and_l
    assert st[c0]["site"] == st[c1]["site"]
    # the true branch dies with keep-false, the false branch with keep-true
    assert st[and_l]["deleted_by"] == [tf] and st[or_l]["deleted_by"] == [tt]
    assert st[tf]["writes"] == ["y"] and st[i_f]["writes"] == ["z"]
    # f is read in the ternary's condition (both halves delete it), in the if's condition, and nowhere else
    reads = st[c0]["reads"]
    assert sorted(sorted(r["deleted_by"]) for r in reads) == [sorted([tf, tt]), sorted([i_f, i_t])], reads
    assert st[c0]["overrides"] == [] and st[c0]["signal"] == "f"


def _test_overrides():
    src = SRC.replace("(b | g)", "(b | {3'b0, f})")
    pc = Papercutter(SyntaxTree.fromText(src))
    info, st = list(pc.cut_info()), json.loads(pc.cut_structure())
    or_l = _idx(info, "binop(or,keep-left)", 6)
    c0 = _idx(info, "force-const(0)", 2)
    assert st[c0]["overrides"] == [or_l]
    # the read inside the dropped operand is listed with the binop that drops it, nearest first
    assert any(r["deleted_by"][0] == or_l for r in st[c0]["reads"])


def _test_space_exhaustive():
    """canon is sound on every subset, and every canonical set is one suggest can return."""
    pc, info, st = _cutter()
    cache = {}

    def apply(amounts):
        key = tuple(sorted(amounts))
        if key not in cache:
            t = print_tree(pc.cut_index(sorted(amounts), dict(amounts))) if amounts else SRC
            t, stats = prune_dead_source(t, "m")
            cache[key] = (t, stats.removed)
        return cache[key]

    base = prune_dead_source(SRC, "m")[0]
    assert base == SRC or apply({})[0] == base
    K = {i: 1 for i in range(len(info))}
    S = SP.build("m", info, st, K, apply)
    # g dies with or keep-left: the xor's cuts write only g
    or_l = _idx(info, "binop(or,keep-left)", 6)
    assert "g" in S.cuts[or_l].dead
    cuts = sorted(S.cuts)
    texts = set()
    for r in range(len(cuts) + 1):
        for T in itertools.combinations(cuts, r):
            C = S.canon(T)
            assert apply({i: 1 for i in T})[0] == apply({i: 1 for i in C})[0], (T, C)
            assert S.admissible(C), (T, C)
            texts.add(apply({i: 1 for i in C})[0])
    canon_sets = {S.canon(T) for r in range(len(cuts) + 1) for T in itertools.combinations(cuts, r)}
    # Not all distinct: f dies only when the ternary and the if cut are both on (no single cut's dead set shows
    # it), and {ternary keep-false, or keep-left} and {ternary keep-true, and keep-left} both print y = b.
    assert (len(canon_sets), len(texts)) == (761, 690), (len(canon_sets), len(texts))
    # round trip
    assert SP.ModuleSpace.from_json(S.to_json()).canon(cuts) == S.canon(cuts)


def run():
    _test_structure()
    _test_overrides()
    _test_space_exhaustive()


if __name__ == "__main__":
    run()
    print("ok")
