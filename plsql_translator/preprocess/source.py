"""Reading source files and position-preserving text clean-up."""

from __future__ import annotations

import re
from dataclasses import dataclass, field

BINARY_SNIFF_BYTES = 8192


@dataclass(slots=True)
class SourceText:
    path: str          # display path (relative, forward slashes)
    text: str
    encoding: str
    warnings: list[str] = field(default_factory=list)


@dataclass(slots=True)
class SkippedFile:
    path: str
    reason: str


def decode_source(path: str, raw: bytes, encoding: str | None = None) -> SourceText | SkippedFile:
    """Decode file bytes. UTF-8 first, Windows-1252 fallback with a warning, unless overridden."""
    if not raw.strip():
        return SkippedFile(path, "empty file")
    if b"\x00" in raw[:BINARY_SNIFF_BYTES]:
        return SkippedFile(path, "binary file")
    if encoding:
        try:
            return SourceText(path, _normalise(raw.decode(encoding)), encoding)
        except (UnicodeDecodeError, LookupError) as exc:
            return SkippedFile(path, f"cannot decode with --encoding {encoding}: {exc}")
    if raw.startswith(b"\xef\xbb\xbf"):
        raw = raw[3:]
    try:
        return SourceText(path, _normalise(raw.decode("utf-8")), "utf-8")
    except UnicodeDecodeError:
        text = raw.decode("cp1252", errors="replace")
        return SourceText(path, _normalise(text), "cp1252",
                          ["not valid UTF-8; decoded as Windows-1252"])


def _normalise(text: str) -> str:
    # CRLF/CR -> LF. Line numbers are unchanged, so locations still match the file.
    return text.replace("\r\n", "\n").replace("\r", "\n")


# --- substitution variables ---------------------------------------

@dataclass(frozen=True, slots=True)
class Substitution:
    line: int
    column: int      # 1-based
    original: str    # e.g. "&&source_schema."
    placeholder: str  # e.g. "S_source_schema_" (same length)


_SUBST_RE = re.compile(r"(&{1,2})([A-Za-z_][A-Za-z0-9_$#]*)(\.?)")


def replace_substitution_variables(text: str) -> tuple[str, list[Substitution]]:
    """Replace &name, &&name and their '.'-terminated forms outside strings and
    comments with a same-length identifier, so every line:column is unchanged.

    &name  -> Sname     &name. -> Sname_     &&name -> S_name     &&name. -> S_name_
    """
    out: list[str] = []
    subs: list[Substitution] = []
    i, n = 0, len(text)
    line, line_start = 1, 0
    while i < n:
        ch = text[i]
        if text.startswith("--", i):
            j = text.find("\n", i)
            j = n if j < 0 else j
        elif text.startswith("/*", i):
            j = text.find("*/", i + 2)
            j = n if j < 0 else j + 2
        elif ch == "'":
            j = _string_end(text, i)
        elif ch == "&" and (m := _SUBST_RE.match(text, i)):
            amps, name, dot = m.groups()
            placeholder = ("S" if len(amps) == 1 else "S_") + name + ("_" if dot else "")
            subs.append(Substitution(line, i - line_start + 1, m.group(0), placeholder))
            out.append(placeholder)
            i = m.end()
            continue
        else:
            j = i + 1
        segment = text[i:j]
        newlines = segment.count("\n")
        if newlines:
            line += newlines
            line_start = i + segment.rfind("\n") + 1
        out.append(segment)
        i = j
    return "".join(out), subs


def _string_end(text: str, i: int) -> int:
    """End offset (exclusive) of the quoted literal starting at text[i] == "'"."""
    n = len(text)
    # q'X...X' alternative quoting
    if i > 0 and text[i - 1] in "qQ" and i + 1 < n:
        opening = text[i + 1]
        closing = {"[": "]", "{": "}", "<": ">", "(": ")"}.get(opening, opening)
        end = text.find(closing + "'", i + 2)
        return n if end < 0 else end + 2
    j = i + 1
    while j < n:
        if text[j] == "'":
            if j + 1 < n and text[j + 1] == "'":
                j += 2
                continue
            return j + 1
        j += 1
    return n


# --- wrapped source -----------------------------------------------

WRAPPED_RE = re.compile(
    r"\b(?:PROCEDURE|FUNCTION|PACKAGE(?:\s+BODY)?|TRIGGER|TYPE(?:\s+BODY)?|LIBRARY)\s+"
    r"(?:\"[^\"]+\"|[\w$#]+)(?:\s*\.\s*(?:\"[^\"]+\"|[\w$#]+))?\s+wrapped\s*\n\s*a000000",
    re.IGNORECASE,
)


def is_wrapped(text: str) -> bool:
    return WRAPPED_RE.search(text) is not None
