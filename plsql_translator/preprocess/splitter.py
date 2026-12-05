"""Split a source file into parse chunks without disturbing positions.

A chunk is the text between SQL*Plus '/' terminator lines. The '/' is found with
the real PL/SQL lexer, so a '/' inside a string or comment is never mistaken for
a terminator. A chunk may hold several units (for example DDL followed by a
procedure, or two units with no '/' between them); the parser separates those.
"""

from __future__ import annotations

from dataclasses import dataclass

from antlr4 import CommonTokenStream, InputStream, Token

from ..parser._generated.PlSqlLexer import PlSqlLexer

_UNIT_START_WORDS = {"PROCEDURE", "FUNCTION", "PACKAGE", "TRIGGER", "TYPE"}


@dataclass(frozen=True, slots=True)
class Chunk:
    start: int        # character offset in the (pre-processed) file text
    stop: int         # exclusive
    line_start: int   # 1-based
    line_end: int

    def text(self, source: str) -> str:
        return source[self.start:self.stop]


def default_tokens(text: str) -> list:
    lexer = PlSqlLexer(InputStream(text))
    lexer.removeErrorListeners()
    stream = CommonTokenStream(lexer)
    stream.fill()
    return [t for t in stream.tokens if t.channel == Token.DEFAULT_CHANNEL and t.type != Token.EOF]


def _line_of(text: str, offset: int) -> int:
    return text.count("\n", 0, offset) + 1


def split_chunks(text: str) -> list[Chunk]:
    """Chunks between '/' tokens that stand alone on their line. Blank chunks are dropped."""
    tokens = default_tokens(text)
    chunks: list[Chunk] = []
    start = 0
    for k, tok in enumerate(tokens):
        if tok.text != "/":
            continue
        if (k > 0 and tokens[k - 1].line == tok.line) or (k + 1 < len(tokens) and tokens[k + 1].line == tok.line):
            continue
        _append(chunks, text, start, tok.stop + 1)
        start = tok.stop + 1
    _append(chunks, text, start, len(text))
    return chunks


def _append(chunks: list[Chunk], text: str, start: int, stop: int) -> None:
    body = text[start:stop]
    stripped = body.strip(" \t\n/")
    if not stripped:
        return
    # Trim leading blank lines so the chunk's reported first line is meaningful.
    lead = len(body) - len(body.lstrip(" \t\n"))
    start += lead
    chunks.append(Chunk(start, stop, _line_of(text, start), _line_of(text, stop - 1)))


def split_at_unit_starts(text: str, chunk: Chunk) -> list[Chunk]:
    """Finer split used only when a chunk fails to parse: break before each
    'CREATE [OR REPLACE] [EDITIONABLE|NONEDITIONABLE] PROCEDURE|FUNCTION|PACKAGE|TRIGGER|TYPE'
    that starts a line. This stops one broken unit from taking its neighbours down."""
    tokens = default_tokens(chunk.text(text))
    cuts: list[int] = []
    prev_line = 0
    for k, tok in enumerate(tokens):
        first_on_line = tok.line != prev_line
        prev_line = tok.line
        if not first_on_line or tok.text.upper() != "CREATE":
            continue
        j = k + 1
        words = [t.text.upper() for t in tokens[j:j + 4]]
        while words and words[0] in {"OR", "REPLACE", "EDITIONABLE", "NONEDITIONABLE"}:
            words.pop(0)
        if words and words[0] in _UNIT_START_WORDS:
            cuts.append(chunk.start + tok.start)
    if len(cuts) <= 1 and (not cuts or cuts[0] == chunk.start):
        return [chunk]
    bounds = sorted({chunk.start, *cuts}) + [chunk.stop]
    pieces: list[Chunk] = []
    for a, b in zip(bounds, bounds[1:]):
        _append(pieces, text, a, b)
    return pieces


def positioned_text(text: str, chunk: Chunk) -> str:
    """The chunk preceded by newlines and spaces so that ANTLR reports original
    file coordinates directly: no offset arithmetic anywhere downstream."""
    before = text[:chunk.start]
    pad_cols = len(before) - (before.rfind("\n") + 1)
    return "\n" * before.count("\n") + " " * pad_cols + chunk.text(text)


# --------------------------------------------------------------------------- trailing-text recovery

_NOT_UNIT_END = {"IF", "LOOP", "CASE"}


def make_chunk(text: str, start: int, stop: int) -> Chunk | None:
    """A chunk for text[start:stop] with leading blank space trimmed; None if blank."""
    pieces: list[Chunk] = []
    _append(pieces, text, start, stop)
    return pieces[0] if pieces else None


def unit_end_cuts(text: str, chunk: Chunk, before_line: int) -> list[int]:
    """Offsets just after each `END;` / `END name;` (not END IF/LOOP/CASE) that ends
    on or before file line `before_line`, latest first. A failed chunk is cut at
    one of these only if the text up to it parses completely on its own."""
    tokens = default_tokens(chunk.text(text))
    base = chunk.line_start - 1
    cuts: list[int] = []
    for k, tok in enumerate(tokens):
        if tok.text != ";":
            continue
        if base + tok.line > before_line:
            break
        prev = tokens[k - 1].text.upper() if k >= 1 else ""
        prev2 = tokens[k - 2].text.upper() if k >= 2 else ""
        if prev == "END" or (prev2 == "END" and prev not in _NOT_UNIT_END):
            cut = chunk.start + tok.stop + 1
            if cut < chunk.stop:
                cuts.append(cut)
    return cuts[::-1]


def unit_start_offset(text: str, chunk: Chunk) -> int | None:
    """Offset of the first line that starts a PL/SQL unit: DECLARE, BEGIN or
    CREATE [OR REPLACE] PROCEDURE|FUNCTION|PACKAGE|TRIGGER|TYPE."""
    tokens = default_tokens(chunk.text(text))
    prev_line = 0
    for k, tok in enumerate(tokens):
        first_on_line = tok.line != prev_line
        prev_line = tok.line
        if not first_on_line:
            continue
        word = tok.text.upper()
        if word in ("DECLARE", "BEGIN"):
            return chunk.start + tok.start
        if word == "CREATE":
            words = [t.text.upper() for t in tokens[k + 1:k + 5]]
            while words and words[0] in {"OR", "REPLACE", "EDITIONABLE", "NONEDITIONABLE"}:
                words.pop(0)
            if words and words[0] in _UNIT_START_WORDS:
                return chunk.start + tok.start
    return None


def looks_like_plsql(text: str) -> bool:
    """Does text that failed to parse look like PL/SQL (-> `failed`) or
    not (-> skipped text)? Judged on lexer tokens, so words in comments, strings
    and prose do not count: a line starting a unit (DECLARE, BEGIN, CREATE ...
    unit), a line starting PROCEDURE/FUNCTION/PACKAGE/TRIGGER (a fragment), a
    line starting an `END ...;`, or an assignment `:=`."""
    tokens = default_tokens(text)
    prev_line = 0
    for k, tok in enumerate(tokens):
        if tok.text == ":=":
            return True
        first_on_line = tok.line != prev_line
        prev_line = tok.line
        if not first_on_line:
            continue
        word = tok.text.upper()
        if word in ("DECLARE", "BEGIN", "PROCEDURE", "FUNCTION", "PACKAGE", "TRIGGER"):
            return True
        if word == "END":
            nxt = [t.text for t in tokens[k + 1:k + 3]]
            if nxt[:1] == [";"] or nxt[1:2] == [";"]:
                return True
        if word == "CREATE":
            words = [t.text.upper() for t in tokens[k + 1:k + 5]]
            while words and words[0] in {"OR", "REPLACE", "EDITIONABLE", "NONEDITIONABLE"}:
                words.pop(0)
            # a TYPE specification (OBJECT/VARRAY/TABLE OF) declares, it has no code: only TYPE BODY counts
            if words and words[0] in _UNIT_START_WORDS and (words[0] != "TYPE" or words[1:2] == ["BODY"]):
                return True
    return False
