"""Per-file front end: pre-process -> split -> parse -> AST (pipeline stages 1-3).

`analyse_source` never raises for bad input: every failure becomes a unit- or
file-level status plus TranslationIssues, so one bad file or unit cannot stop a
batch.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .ast import nodes as n
from .ast.builder import AstBuilder, ScriptItem
from .diagnostics.model import IssueCollector, Severity, Span, Stage
from .parser.adapter import parse_chunk
from .preprocess.source import (SkippedFile, SourceText, Substitution, decode_source, is_wrapped,
                                replace_substitution_variables)
from .preprocess.splitter import (Chunk, make_chunk, positioned_text, split_at_unit_starts, split_chunks,
                                  looks_like_plsql, unit_end_cuts, unit_start_offset)


@dataclass(slots=True)
class FailedChunk:
    """A region that could not be parsed. Its full source is preserved."""

    span: Span
    reason: str
    source: str
    wrapped: bool = False


@dataclass(slots=True)
class FileAnalysis:
    path: str
    status: str                                  # parsed | partial | failed | skipped
    reason: str = ""
    encoding: str | None = None
    units: list[n.ProgramUnit] = field(default_factory=list)
    packages: list[n.Package] = field(default_factory=list)
    script_items: list[ScriptItem] = field(default_factory=list)
    failed_chunks: list[FailedChunk] = field(default_factory=list)
    substitutions: list[Substitution] = field(default_factory=list)
    issues: IssueCollector = field(default_factory=IssueCollector)
    id_counters: dict[str, int] = field(default_factory=dict, repr=False)
    source_text: str = field(default="", repr=False)   # decoded original, for verbatim snippets


def analyse_bytes(path: str, raw: bytes, encoding: str | None = None) -> FileAnalysis:
    decoded = decode_source(path, raw, encoding)
    if isinstance(decoded, SkippedFile):
        return FileAnalysis(path, "skipped", decoded.reason)
    return analyse_source(decoded)


def analyse_source(source: SourceText) -> FileAnalysis:
    result = FileAnalysis(source.path, "parsed", encoding=source.encoding, source_text=source.text)
    for w in source.warnings:
        result.issues.add(Severity.WARNING, Stage.PREPROCESS, "encoding", w,
                          location=Span(source.path, 1, 1, 1, 1))
    text, subs = replace_substitution_variables(source.text)
    result.substitutions = subs
    for s in subs:
        result.issues.add(Severity.INFO, Stage.PREPROCESS, "substitution_variable",
                          f"{s.original} kept as placeholder {s.placeholder}",
                          location=Span(source.path, s.line, s.column, s.line, s.column + len(s.original) - 1),
                          raw_snippet=s.original)
    for chunk in split_chunks(text):
        _analyse_chunk(result, source.path, source.text, text, chunk, allow_resplit=True)
    plsql_found = result.units or result.packages or result.failed_chunks
    if not plsql_found:
        result.status = "skipped"
        result.reason = "no PL/SQL found"
    elif result.failed_chunks and not (result.units or result.packages):
        result.status = "failed"
        result.reason = result.failed_chunks[0].reason
    elif result.failed_chunks:
        result.status = "partial"
        result.reason = f"{len(result.failed_chunks)} region(s) could not be parsed"
    return result


def _analyse_chunk(result: FileAnalysis, path: str, original: str, text: str, chunk: Chunk,
                   allow_resplit: bool) -> None:
    span = Span(path, chunk.line_start, 1, chunk.line_end, 1)
    original_text = original[chunk.start:chunk.stop]  # substitution keeps offsets identical
    if is_wrapped(chunk.text(text)):
        result.failed_chunks.append(FailedChunk(span, "wrapped source", original_text, wrapped=True))
        result.issues.add(Severity.ERROR, Stage.PREPROCESS, "wrapped_source",
                          "wrapped PL/SQL cannot be translated", location=span,
                          raw_snippet=original_text)
        return
    outcome = parse_chunk(positioned_text(text, chunk))
    if not outcome.ok:
        if allow_resplit:
            pieces = split_at_unit_starts(text, chunk)
            if len(pieces) > 1:
                for piece in pieces:
                    _analyse_chunk(result, path, original, text, piece, allow_resplit=False)
                return
        if _split_after_complete_unit(result, path, original, text, chunk, outcome):
            return
        err = outcome.error
        reason = f"syntax error at line {err.line}, column {err.column} near {err.token!r}: {outcome.failure_reason}" \
            if err else outcome.failure_reason
        if not _looks_like_plsql(chunk.text(text)):
            result.script_items.append(ScriptItem("unparsed_non_plsql", span, original_text))
            result.issues.add(Severity.WARNING, Stage.PARSER, "unparsed_script_text",
                              f"text without PL/SQL could not be parsed and was skipped: {reason}",
                              location=span, raw_snippet=original_text)
            return
        result.failed_chunks.append(FailedChunk(span, reason, original_text))
        result.issues.add(Severity.ERROR, Stage.PARSER, "unit_parse_failure", reason, location=span,
                          raw_snippet=original_text)
        return
    _build(result, path, text, chunk, outcome)


def _build(result: FileAnalysis, path: str, text: str, chunk: Chunk, outcome) -> None:
    builder = AstBuilder(path, positioned_text(text, chunk), outcome.tokens, outcome.repairs, result.issues)
    builder._id_counters = result.id_counters   # `~n` numbering is per file, across chunks
    built = builder.build(outcome.tree)
    result.units.extend(built.units)
    result.packages.extend(built.packages)
    result.script_items.extend(built.script_items)


_MAX_UNIT_END_TRIES = 8


def _split_after_complete_unit(result: FileAnalysis, path: str, original: str, text: str, chunk: Chunk,
                               outcome) -> bool:
    """A unit with no closing '/' followed by prose, query output or another
    block. Cut after the latest `END [name];` before the error whose prefix parses
    completely on its own; translate that prefix and analyse the rest separately.
    Nothing is blanked or reinterpreted: the grammar must accept the prefix as it is."""
    err_line = outcome.error.line if outcome.error is not None else chunk.line_end
    for cut in unit_end_cuts(text, chunk, err_line)[:_MAX_UNIT_END_TRIES]:
        prefix = Chunk(chunk.start, cut, chunk.line_start, text.count("\n", 0, cut - 1) + 1)
        parsed = parse_chunk(positioned_text(text, prefix))
        if not parsed.ok:
            continue
        _build(result, path, text, prefix, parsed)
        rest = make_chunk(text, cut, chunk.stop)
        if rest is not None:
            _analyse_rest(result, path, original, text, rest)
        return True
    return False


def _analyse_rest(result: FileAnalysis, path: str, original: str, text: str, rest: Chunk) -> None:
    """Text after a complete unit: leading text before the next unit start is a
    separate piece; the next unit is analysed normally (and may recover again)."""
    start = unit_start_offset(text, rest)
    lead = make_chunk(text, rest.start, start if start is not None else rest.stop)
    if lead is not None and (start is None or start > rest.start):
        _analyse_piece(result, path, original, text, lead)
    if start is not None:
        unit = make_chunk(text, start, rest.stop)
        if unit is not None:
            _analyse_chunk(result, path, original, text, unit, allow_resplit=True)


def _analyse_piece(result: FileAnalysis, path: str, original: str, text: str, piece: Chunk) -> None:
    """Text with no PL/SQL unit start: SQL or SQL*Plus statements are kept if they
    parse; anything else (prose, query output) is listed as skipped text."""
    parsed = parse_chunk(positioned_text(text, piece))
    if parsed.ok:
        _build(result, path, text, piece, parsed)
        return
    span = Span(path, piece.line_start, 1, piece.line_end, 1)
    original_text = original[piece.start:piece.stop]
    result.script_items.append(ScriptItem("unparsed_non_plsql", span, original_text))
    result.issues.add(Severity.WARNING, Stage.PARSER, "unparsed_script_text",
                      "text between or after PL/SQL units (no unit start found) was skipped", location=span,
                      raw_snippet=original_text)


def _looks_like_plsql(text: str) -> bool:
    """A failed region is reported as `failed` (not skipped) when it appears to
    contain PL/SQL; see splitter.looks_like_plsql."""
    return looks_like_plsql(text)
