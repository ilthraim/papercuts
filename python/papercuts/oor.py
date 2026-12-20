"""Out-of-range selects a bit-shrink cut leaves in its own text, found by slang.

A bit-shrink narrows a declaration and rewrites the selects into the dropped bits
(papercuts.cpp rewriteNarrowedSelect). A select it cannot rewrite -- a genvar index,
a parameter that differs between instances, a write inside a concatenation; see
CLAUDE.md "Narrow mode" -- still names bits the declaration no longer has. slang
only warns about that (IndexOOB / RangeOOB); a formal tool rejects the source or
reads the select as X, so the cut fails for a reason that is papercuts' own, not
a property of the design.

`OorCheck` compiles the golden design with one definition replaced by a cut's
text and reports each out-of-range select the unchanged design does not have.
The pipeline still sends the cut to the formal tool, and reports a failed one as
"oor" with these reasons instead of the tool's verdict; a cut the tool PROVES
despite them is a hard error (the two front ends disagree about what the cut
means). Tool-neutral: nothing here reads formal-tool output.
"""
from __future__ import annotations

import collections
import os

import pyslang
from pyslang.syntax import SyntaxTree

from papercuts.elaborator import build_compilation_from

OOR_CODES = ("IndexOOB", "RangeOOB")


class OorCheck:
    """The golden design in `lib_dir` (one `<definition>.sv` each, as Design.lib_dir)."""

    def __init__(self, lib_dir: str, top: str):
        self.top = top
        self.files = {f[:-3]: os.path.join(lib_dir, f) for f in sorted(os.listdir(lib_dir)) if f.endswith(".sv")}
        self.trees = {n: SyntaxTree.fromFile(p) for n, p in self.files.items()}
        self.base = collections.Counter(msg for msg, _ in self._oor(None, None))

    def _oor(self, definition: str | None, text: str | None) -> list[tuple[str, str]]:
        """(message, `line N: <source line>`) per out-of-range select diagnostic."""
        trees = []
        for n, t in self.trees.items():
            if n == definition:
                trees.append(SyntaxTree.fromText(text, name=os.path.basename(self.files[n])))
            else:
                trees.append(t)
        comp = build_compilation_from(trees, top=self.top)
        sm = comp.sourceManager
        eng = pyslang.DiagnosticEngine(sm)
        out = []
        for d in comp.getAllDiagnostics():
            code = str(d.code).removeprefix("DiagCode(").removesuffix(")")
            if code not in OOR_CODES:
                continue
            ln = sm.getLineNumber(d.location)
            fname = os.path.basename(str(sm.getFileName(d.location)))
            src = ""
            if definition is not None and fname == os.path.basename(self.files[definition]):
                lines = text.splitlines()
                src = lines[ln - 1].strip() if 0 < ln <= len(lines) else ""
            out.append((f"{fname}: {eng.formatMessage(d)}", f"line {ln}: {src}"))
        return out

    def check(self, definition: str, text: str) -> list[str]:
        """The out-of-range selects in `definition` replaced by `text` that the
        unchanged design does not have, as `<file>: <message> (line N: <source>)`.
        Empty: none."""
        if definition not in self.files:
            raise KeyError(f"OorCheck: no definition {definition!r} in the golden library")
        left = collections.Counter(self.base)
        new = []
        for msg, where in self._oor(definition, text):
            if left[msg] > 0:
                left[msg] -= 1  # the unchanged design has this one too
            else:
                new.append(f"{msg} ({where})")
        return new
