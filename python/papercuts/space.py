"""A design space over one module's cuts in which (almost) every choice is a distinct design.

A design is the module's text after its cuts and the dead-code re-prune (`CutSet.module_text`). Many cut sets give
the same text: one half of a same-site pair beats the other, an outer cut deletes the branch holding an inner cut,
const priority gates a binop or case cut off, and the prune removes logic a cut made dead. This module models those
relations from two inputs and nothing else:

- `Papercutter.cut_structure()`: per cut its site, the cuts that delete it, the signals its logic writes (W), and
  for a force-const its reads and the cuts it overrides (syntax only).
- one apply + prune per cut: the text it gives alone and the signals the prune removes (D).

`canon(T)` maps any cut set to the cuts in it that change the text; `suggest(choose)` walks the sites in an order
where whatever can make a site inert is decided first and offers only cuts that would still change the text. What
the model cannot see (an if whose branches print identically, signals that die only partly or only under several
cuts) is left to a text-hash cache: it costs a duplicate, never a lost design.

Cut i makes cut j inert through the prune when W(j) is a subset of the signals the cuts on remove (each D(i)
measured alone; cuts only remove reads, so the dead set of a combination contains the union).
"""
from __future__ import annotations

import heapq
import json
from dataclasses import dataclass, field

FAMILIES = ("ternary", "if", "bitshrink", "case", "binop", "force-const")


def family(cut_type: str) -> str:
    return cut_type.split("(")[0]


@dataclass
class Read:
    deleted_by: tuple
    writes: frozenset | None


@dataclass
class Cut:
    index: int
    family: str
    site: int
    deleted_by: tuple          # kept cuts only, nearest first
    writes: frozenset | None   # None: never dies with signals (or no writes at all)
    dead: frozenset            # D: signals the prune removes with this cut alone
    reads: tuple = ()          # force-const
    overrides: frozenset = frozenset()  # force-const: kept binop/case cuts gated off while it is on


@dataclass
class ModuleSpace:
    module: str
    cuts: dict                 # index -> Cut (kept cuts that change the text alone)
    amounts: dict              # index -> bit-shrink amount
    order: list                # site ids, walk order
    site_cuts: dict            # site -> sorted kept cut indices
    noop: list = field(default_factory=list)          # kept cuts whose text alone is the uncut text
    cycle_breaks: int = 0

    # MARK: semantics
    def _winner(self, cs):
        """The cut a site applies when several of its cuts are on (Papercutter::selectCuts): ternary, if and binop
        keep the lower index (keep-false, keep-left); force-const the higher (forces 1)."""
        cs = sorted(cs)
        return cs[-1] if self.cuts[cs[0]].family == "force-const" else cs[0]

    def _applied(self, T):
        """Same-site winners, then const priority."""
        by = {}
        for i in T:
            by.setdefault(self.cuts[i].site, []).append(i)
        A = {self._winner(cs) for cs in by.values()}
        over = set()
        for i in A:
            over |= self.cuts[i].overrides
        return A - over

    def _live_reads(self, c, A):
        return [r for r in self.cuts[c].reads if not (set(r.deleted_by) & A)]

    def _writes(self, j, A):
        """W(j) under the applied set A; None or empty: the prune never makes j inert."""
        c = self.cuts[j]
        if c.family != "force-const":
            return c.writes
        out = set()
        for r in self._live_reads(j, A):
            if r.writes is None:
                return None
            out |= r.writes
        return frozenset(out)

    def _deleted(self, j, A):
        c = self.cuts[j]
        if set(c.deleted_by) & A:
            return True
        return c.family == "force-const" and not self._live_reads(j, A)

    def canon(self, T):
        """The cuts of T that change its text: losing same-site halves, overridden, deleted and prune-dead cuts
        out. Prune-dead cuts leave one at a time in walk order, each against the cuts still in."""
        T = {i for i in T if i in self.cuts}
        A = self._applied(T)
        cur = {j for j in A if not self._deleted(j, A)}
        pos = {s: k for k, s in enumerate(self.order)}
        for j in sorted(cur, key=lambda i: (pos[self.cuts[i].site], i)):
            W = self._writes(j, cur)
            if W and W <= self._dead(cur - {j}):
                cur.discard(j)
        return frozenset(cur)

    def _dead(self, A):
        out = set()
        for i in A:
            out |= self.cuts[i].dead
        return out

    # MARK: search
    def offered(self, c, on, forced=frozenset()):
        """Whether cut c, added to the cuts `on` already chosen (forced ones included), still changes the text."""
        if c in on:
            return False
        site = self.cuts[c].site
        here = [i for i in on if self.cuts[i].site == site]
        if any(i not in forced for i in here):
            return False  # one choice per site
        if here and self._winner(here + [c]) != c:
            return False
        A = self._applied(on)
        if c not in self._applied(on | {c}):
            return False  # gated off by const priority (or loses its site)
        if self._deleted(c, A):
            return False
        W = self._writes(c, A | {c})
        live = {j for j in A if not self._deleted(j, A)}
        return not (W and W <= self._dead(live))

    def suggest(self, choose, forced=frozenset()):
        """Walk the sites in order; at each, `choose(site, options)` returns None or one of `options` (cuts that
        would still change the text). Returns the chosen cuts plus `forced`."""
        on = set(i for i in forced if i in self.cuts)
        for s in self.order:
            opts = [c for c in self.site_cuts[s] if c not in forced and self.offered(c, on, forced)]
            if opts:
                pick = choose(s, opts)
                if pick is not None:
                    assert pick in opts, (s, pick, opts)
                    on.add(pick)
        return frozenset(on)

    def admissible(self, C, forced=frozenset()):
        """Whether `suggest` can return the cut set C (with `forced`)."""
        C = set(C)
        on = set(i for i in forced if i in self.cuts)
        for s in self.order:
            mine = [c for c in self.site_cuts[s] if c in C and c not in forced]
            if len(mine) > 1:
                return False
            if mine:
                if not self.offered(mine[0], on, forced):
                    return False
                on.add(mine[0])
        return on == {i for i in C | set(forced) if i in self.cuts}

    def count_tree(self):
        """Distinct cut sets over the AND/OR tree: a site hangs under its nearest deleting site, and
        count(site) = sum over its options (no cut, or one of its cuts) of the product of count(child) over the
        children that option keeps. Exact for same-site choice and nesting. Upper bound for the rest: a force-const
        is counted as a free root (its reads can all be deleted), and const priority and prune-dead cuts are not
        subtracted."""
        parent = {}
        for s, cs in self.site_cuts.items():
            c = self.cuts[cs[0]]
            if c.family != "force-const" and c.deleted_by:
                parent[s] = self.cuts[c.deleted_by[0]].site
        kids = {s: [] for s in self.site_cuts}
        for s, p in parent.items():
            kids[p].append(s)
        memo = {}

        def count(s):
            if s not in memo:
                total = 1
                for k in kids[s]:
                    total *= count(k)
                for i in self.site_cuts[s]:
                    prod = 1
                    for k in kids[s]:
                        if i not in self.cuts[self.site_cuts[k][0]].deleted_by:
                            prod *= count(k)
                    total += prod
                memo[s] = total
            return memo[s]

        out = 1
        for s in self.site_cuts:
            if s not in parent:
                out *= count(s)
        return out

    def log2_upper(self):
        """log2 of the product over sites of (1 + cuts): every site free, no constraint."""
        import math
        return sum(math.log2(1 + len(v)) for v in self.site_cuts.values())

    # MARK: (de)serialization
    def to_json(self):
        cj = lambda c: {"index": c.index, "family": c.family, "site": c.site, "deleted_by": list(c.deleted_by),
                        "writes": None if c.writes is None else sorted(c.writes), "dead": sorted(c.dead),
                        "reads": [{"deleted_by": list(r.deleted_by),
                                   "writes": None if r.writes is None else sorted(r.writes)} for r in c.reads],
                        "overrides": sorted(c.overrides)}
        return {"module": self.module, "cuts": [cj(c) for c in self.cuts.values()],
                "amounts": {str(k): v for k, v in self.amounts.items()}, "order": self.order,
                "noop": self.noop, "cycle_breaks": self.cycle_breaks}

    @classmethod
    def from_json(cls, j):
        fs = lambda x: None if x is None else frozenset(x)
        cuts = {}
        for c in j["cuts"]:
            cuts[c["index"]] = Cut(c["index"], c["family"], c["site"], tuple(c["deleted_by"]), fs(c["writes"]),
                                   frozenset(c["dead"]),
                                   tuple(Read(tuple(r["deleted_by"]), fs(r["writes"])) for r in c["reads"]),
                                   frozenset(c["overrides"]))
        site_cuts = {}
        for i in sorted(cuts):
            site_cuts.setdefault(cuts[i].site, []).append(i)
        return cls(j["module"], cuts, {int(k): v for k, v in j["amounts"].items()}, j["order"], site_cuts,
                   j["noop"], j["cycle_breaks"])


def local_names(paths, module):
    """Hierarchical prune paths ('m.x') -> names local to module m ('x')."""
    out = set()
    for p in paths:
        head, _, rest = p.partition(".")
        if head != module or not rest:
            raise ValueError(f"prune path {p!r} is not inside module {module!r}")
        out.add(rest)
    return frozenset(out)


def build(module, cut_info, structure, kept, apply):
    """The space over `kept` ({index: amount}, amount ignored but for bit-shrinks) of one module.

    cut_info: Papercutter.cut_info(); structure: json.loads(Papercutter.cut_structure());
    apply(amounts) -> (text, removed prune paths) for {index: amount} applied with the re-prune."""
    base, removed = apply({})
    if removed:
        raise ValueError(f"{module}: the re-prune of the uncut module removes {sorted(removed)}")
    cuts, noop = {}, []
    for i in sorted(kept):
        text, dead = apply({i: kept[i]})
        if text == base:
            noop.append(i)
            continue
        s = structure[i]
        cuts[i] = (s, local_names(dead, module))
    K = set(cuts)
    out = {}
    for i, (s, dead) in cuts.items():
        fam = family(cut_info[i][0])
        w = s["writes"]
        reads = tuple(Read(tuple(d for d in r["deleted_by"] if d in K), None if r["writes"] is None
                           else frozenset(r["writes"]) or None) for r in s.get("reads", []))
        out[i] = Cut(i, fam, s["site"], tuple(d for d in s["deleted_by"] if d in K),
                     None if w is None else frozenset(w) or None, dead, reads,
                     frozenset(o for o in s.get("overrides", []) if o in K))
    site_cuts = {}
    for i in sorted(out):
        site_cuts.setdefault(out[i].site, []).append(i)
    order, breaks = _walk_order(out, site_cuts)
    return ModuleSpace(module, out, {i: kept[i] for i in out}, order, site_cuts, noop, breaks)


def _walk_order(cuts, site_cuts):
    """Sites ordered so that whatever can make a site inert comes first: a cut that deletes it, a const that
    overrides it, a cut whose dead set meets its writes; and for a const, the cuts that delete its reads. Ties and
    cycles go to the lowest site id (a broken cycle only costs duplicates)."""
    succ = {s: set() for s in site_cuts}

    def edge(a, b):
        if a != b:
            succ[a].add(b)

    for j, c in cuts.items():
        for d in c.deleted_by:
            edge(cuts[d].site, c.site)
        if c.family == "force-const":
            for r in c.reads:
                for d in r.deleted_by:
                    if d not in c.overrides:
                        edge(cuts[d].site, c.site)
            for o in c.overrides:
                edge(c.site, cuts[o].site)
            ws = [r.writes for r in c.reads]
            W = None if any(w is None for w in ws) else frozenset().union(*ws) if ws else None
        else:
            W = c.writes
        if W:
            for i, ci in cuts.items():
                if ci.dead & W:
                    edge(ci.site, c.site)
    indeg = {s: 0 for s in succ}
    for a in succ:
        for b in succ[a]:
            indeg[b] += 1
    ready = [s for s in succ if indeg[s] == 0]
    heapq.heapify(ready)
    order, done, breaks = [], set(), 0
    while len(order) < len(succ):
        if not ready:
            s = min(x for x in succ if x not in done)  # a cycle: break it at the lowest site
            breaks += 1
            indeg[s] = 0
            heapq.heappush(ready, s)
        s = heapq.heappop(ready)
        if s in done:
            continue
        done.add(s)
        order.append(s)
        for b in succ[s]:
            if b not in done:
                indeg[b] -= 1
                if indeg[b] == 0:
                    heapq.heappush(ready, b)
    return order, breaks
