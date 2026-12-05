"""Presentation labels for identifiers.

The renderer never prints an identifier directly: it asks a `Labels` object.
Phase 2 step 1 uses `SourceLabels` (identity: the source spelling). The
glossary engine (later in Phase 2) supplies a subclass that applies glossary
labels with first-occurrence tracking, without touching the renderer.
"""

from __future__ import annotations

from ..diagnostics.model import Span


class SourceLabels:
    """No glossary: every identifier renders as written in the source."""

    def begin_unit(self, unit_id: str) -> None:
        """First-occurrence tracking scope; no-op without a glossary."""

    def relation(self, relation_id: str, source_text: str, span: Span | None) -> str:
        return source_text

    def column(self, relation_id: str | None, column: str, source_text: str, span: Span | None) -> str:
        return source_text

    def status_value(self, relation_id: str | None, column: str | None, literal: str, span: Span | None) -> str:
        return literal

    def exception(self, name: str, source_text: str, span: Span | None) -> str:
        return source_text

    def program_unit(self, name: str, source_text: str, span: Span | None) -> str:
        return source_text

    def reference_form(self, category: str, key: str, source_text: str) -> str:
        """Form used in summary reference lists (Reads/Writes/Calls)."""
        return source_text
