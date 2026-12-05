"""Source locations and translation issues."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum

SNIPPET_MAX_LINES = 40  # `snippet_max_lines` in --config changes it for a run


@dataclass(frozen=True, slots=True)
class Span:
    """Inclusive source range. Lines and columns are 1-based, as an editor shows them."""

    file: str
    line_start: int
    col_start: int
    line_end: int
    col_end: int

    def __str__(self) -> str:
        if self.line_start == self.line_end:
            return f"{self.file}:{self.line_start}:{self.col_start}-{self.col_end}"
        return f"{self.file}:{self.line_start}:{self.col_start}-{self.line_end}:{self.col_end}"


class Severity(str, Enum):
    ERROR = "error"
    WARNING = "warning"
    INFO = "info"


class Stage(str, Enum):
    PREPROCESS = "preprocess"
    LEXER = "lexer"
    PARSER = "parser"
    AST_BUILDER = "ast_builder"
    LOOKUP = "lookup"
    RENDERER = "renderer"
    GROUPING = "grouping"
    EXPORT = "export"


class Disposition(str, Enum):
    """Exactly one per executable AST construct."""

    TRANSLATED = "translated"
    DELIBERATELY_SUPPRESSED = "deliberately_suppressed"
    PRESERVED = "preserved"
    FAILED_FALLBACK = "failed_fallback"


def set_snippet_max_lines(n: int) -> None:
    """Run-wide snippet length (--config). The CLI sets it at the start of every run."""
    global SNIPPET_MAX_LINES
    SNIPPET_MAX_LINES = n


def truncate_snippet(text: str, max_lines: int | None = None) -> str:
    max_lines = SNIPPET_MAX_LINES if max_lines is None else max_lines
    lines = text.splitlines()
    if len(lines) <= max_lines:
        return text
    hidden = len(lines) - max_lines
    return "\n".join(lines[:max_lines] + [f"... [{hidden} more lines; see location for full range]"])


@dataclass(slots=True)
class TranslationIssue:
    severity: Severity
    stage: Stage
    unit_id: str | None
    location: Span | None
    construct: str
    reason: str
    raw_snippet: str = ""

    def __post_init__(self) -> None:
        self.raw_snippet = truncate_snippet(self.raw_snippet)


@dataclass(slots=True)
class IssueCollector:
    issues: list[TranslationIssue] = field(default_factory=list)

    def add(self, severity: Severity, stage: Stage, construct: str, reason: str, *,
            unit_id: str | None = None, location: Span | None = None, raw_snippet: str = "") -> TranslationIssue:
        issue = TranslationIssue(severity, stage, unit_id, location, construct, reason, raw_snippet)
        self.issues.append(issue)
        return issue

    def extend(self, other: "IssueCollector") -> None:
        self.issues.extend(other.issues)
