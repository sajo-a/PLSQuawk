"""Glossary labels with first-occurrence tracking.

Labels are applied to AST identifiers, never by text replacement.

First occurrence is decided by source position, not by the order the renderer
happens to ask. Rendering therefore runs twice:

  1. a recording pass notes, for every glossary key, the smallest source
     position at which the renderer shows it (per unit, or per run with
     `--first-occurrence run`);
  2. the final pass expands `label (TOKEN)` only at that position, once.

Summary reference lists (Reads/Writes/Calls) use `reference_form`, which is
always expanded and never consumes the first occurrence. Entries with
`first_occurrence_only: false` are expanded everywhere.
Machine-readable fields never see these labels.
"""

from __future__ import annotations

from ..diagnostics.model import Span
from ..glossary.loader import Glossary, GlossaryEntry, status_value
from .labels import SourceLabels

_LAST = (10 ** 9, 0)


class GlossaryLabels(SourceLabels):
    def __init__(self, glossary: Glossary, scope: str = "unit", first: dict | None = None):
        self.glossary = glossary
        self.scope = scope                       # unit | run
        self.recording = first is None
        self.first: dict = {} if first is None else first
        self.expanded: set = set()
        self.unit_id = ""
        self.used: dict[tuple, int] = {}         # glossary key -> times shown (for reports)

    def begin_unit(self, unit_id: str) -> None:
        self.unit_id = unit_id

    # ------------------------------------------------------------------ core

    def _form(self, entry: GlossaryEntry | None, source_text: str, span: Span | None, shown_token: str) -> str:
        if entry is None or not entry.english_label:
            return source_text
        self.used[entry.key] = self.used.get(entry.key, 0) + 1
        if not entry.first_occurrence_only:
            return f"{entry.english_label} ({shown_token})"
        occ_key = (self.unit_id if self.scope == "unit" else "", entry.key)
        pos = (span.file, span.line_start, span.col_start) if span is not None else ("", *_LAST)
        if self.recording:
            if occ_key not in self.first or pos < self.first[occ_key]:
                self.first[occ_key] = pos
            return entry.english_label
        if occ_key not in self.expanded and self.first.get(occ_key) == pos:
            self.expanded.add(occ_key)
            return f"{entry.english_label} ({shown_token})"
        return entry.english_label

    # ------------------------------------------------------------------ SourceLabels API

    def relation(self, relation_id, source_text, span):
        e = self.glossary.relation(relation_id)
        return self._form(e, source_text, span, e.source_token if e else source_text)

    def column(self, relation_id, column, source_text, span):
        e = self.glossary.column(relation_id, column)
        return self._form(e, source_text, span, source_text)

    def status_value(self, relation_id, column, literal, span):
        e = self.glossary.status_code(relation_id, column, status_value(literal))
        return self._form(e, literal, span, literal)

    def exception(self, name, source_text, span):
        e = self.glossary.named("exception", name)
        return self._form(e, source_text, span, e.source_token if e else source_text)

    def program_unit(self, name, source_text, span):
        e = self.glossary.named("program_unit", name)
        return self._form(e, source_text, span, e.source_token if e else source_text)

    def reference_form(self, category, key, source_text):
        e = self.glossary.relation(key) if category == "relation" else self.glossary.named(category, key)
        if e is None or not e.english_label:
            return source_text
        return f"{e.english_label} ({e.source_token})"
