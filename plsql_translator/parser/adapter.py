"""The only module that drives ANTLR parsing.

Policy:
  * Parse with bail-on-first-error: SLL prediction first, full LL only if SLL
    fails. ANTLR's default error recovery is never used, because it silently
    repairs code (it turns `v := p * ;` into an assignment with an empty operand).
  * Guarded statement-level recovery: blank one bad statement to `NULL;` and
    re-parse only if
      (a) the statement span contains no block keyword,
      (b) the re-parse succeeds,
      (c) no reserved word is used as an identifier in the result,
      (d) no more than MAX_REPAIRS repairs are needed.
    Otherwise the chunk fails as a whole and its source is preserved.
  * Guard (c) also runs on every successful parse: the grammar accepts reserved
    words such as THEN as identifiers, so `IF v > THEN` can mis-parse silently.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from antlr4 import CommonTokenStream, InputStream, PredictionMode, Token
from antlr4.error.ErrorStrategy import BailErrorStrategy
from antlr4.error.Errors import ParseCancellationException
from antlr4.tree.Tree import TerminalNode

from ._generated.PlSqlLexer import PlSqlLexer
from ._generated.PlSqlParser import PlSqlParser

MAX_REPAIRS = 3

# Words that open, continue or close a block. A repair span containing one of
# these could change the block structure, so it is never blanked.
BLOCK_KEYWORDS = frozenset({
    "BEGIN", "END", "IF", "THEN", "ELSE", "ELSIF", "LOOP", "CASE", "EXCEPTION",
    "DECLARE", "PROCEDURE", "FUNCTION", "CREATE", "PACKAGE", "TRIGGER",
})
# Tokens after which a new statement starts.
STATEMENT_START_AFTER = frozenset({"BEGIN", "THEN", "ELSE", "LOOP", "DECLARE", "IS", "AS", "EXCEPTION"})

# Oracle PL/SQL reserved words (PL/SQL Language Reference, "PL/SQL Reserved Words"),
# minus words this grammar legitimately uses as identifiers in valid code. None of
# these can be a user identifier unless double-quoted (quoted names are exempt).
RESERVED_WORDS = frozenset({
    "ALL", "ALTER", "AND", "ANY", "AS", "ASC", "AT", "BEGIN", "BETWEEN", "BY", "CASE",
    "CHECK", "CLUSTERS", "COLAUTH", "COLUMNS", "COMPRESS", "CONNECT", "CRASH", "CREATE",
    "CURSOR", "DECLARE", "DEFAULT", "DESC", "DISTINCT", "DROP", "ELSE", "END", "EXCLUSIVE",
    "FETCH", "FOR", "FROM", "FUNCTION", "GOTO", "GRANT", "GROUP", "HAVING", "IDENTIFIED",
    "IF", "IN", "INDEX", "INDEXES", "INSERT", "INTERSECT", "INTO", "IS", "LIKE", "LOCK",
    "MINUS", "MODE", "NOCOMPRESS", "NOT", "NOWAIT", "NULL", "OF", "ON", "OPTION", "OR",
    "ORDER", "OVERLAPS", "PROCEDURE", "RESOURCE", "REVOKE", "SELECT", "SHARE", "SIZE",
    "START", "TABAUTH", "TABLE", "THEN", "TO", "UNION", "UNIQUE", "UPDATE", "VALUES",
    "VIEW", "VIEWS", "WHEN", "WHERE", "WITH",
})


@dataclass(frozen=True, slots=True)
class SyntaxErrorInfo:
    line: int
    column: int  # 1-based
    token: str
    message: str


@dataclass(frozen=True, slots=True)
class Repair:
    """One statement blanked to NULL; during guarded recovery."""

    line_start: int
    col_start: int   # 1-based
    line_end: int
    col_end: int     # 1-based, inclusive
    raw_text: str
    error: SyntaxErrorInfo


@dataclass(slots=True)
class ParseOutcome:
    tree: object | None                     # PlSqlParser.Sql_scriptContext when parsed
    tokens: list = field(default_factory=list)
    prediction: str = ""                    # "SLL" or "LL"
    repairs: list[Repair] = field(default_factory=list)
    error: SyntaxErrorInfo | None = None    # set when the chunk failed
    failure_reason: str = ""

    @property
    def ok(self) -> bool:
        return self.tree is not None


def _attempt(text: str) -> tuple[object | None, list, str, SyntaxErrorInfo | None]:
    lexer = PlSqlLexer(InputStream(text))
    lexer.removeErrorListeners()
    stream = CommonTokenStream(lexer)
    stream.fill()
    parser = PlSqlParser(stream)
    parser.removeErrorListeners()
    parser._errHandler = BailErrorStrategy()
    error = None
    for mode, label in ((PredictionMode.SLL, "SLL"), (PredictionMode.LL, "LL")):
        stream.seek(0)
        parser.reset()
        parser._interp.predictionMode = mode
        try:
            return parser.sql_script(), stream.tokens, label, None
        except ParseCancellationException as exc:
            cause = exc.args[0] if exc.args else None
            tok = getattr(cause, "offendingToken", None) or parser.getCurrentToken()
            kind = type(cause).__name__ if cause is not None else "ParseCancellation"
            error = SyntaxErrorInfo(tok.line, tok.column + 1, tok.text or "<EOF>",
                                    f"{kind} at {tok.text!r}")
    return None, stream.tokens, "LL", error


def reserved_identifiers(tree) -> list[tuple[str, int, int]]:
    """Unquoted identifiers that are reserved words: evidence of a mis-parse."""
    found = []
    stack = [tree]
    regular_id = PlSqlParser.RULE_regular_id
    while stack:
        node = stack.pop()
        if isinstance(node, TerminalNode):
            continue
        if node.getRuleIndex() == regular_id:
            tok = node.start
            if tok.text.upper() in RESERVED_WORDS:
                found.append((tok.text, tok.line, tok.column + 1))
            continue
        if node.children:
            stack.extend(node.children)
    return sorted(found, key=lambda f: (f[1], f[2]))


def parse_chunk(text: str) -> ParseOutcome:
    """Parse one positioned chunk under the guarded recovery policy."""
    current = text
    repairs: list[Repair] = []
    while True:
        tree, tokens, prediction, error = _attempt(current)
        if tree is not None:
            bad = reserved_identifiers(tree)
            if not bad:
                return ParseOutcome(tree, tokens, prediction, repairs)
            word, line, col = bad[0]
            error = SyntaxErrorInfo(line, col, word,
                                    f"reserved word {word.upper()!r} parsed as an identifier (likely mis-parse)")
            return ParseOutcome(None, tokens, prediction, repairs, error,
                                "parse accepted a reserved word as an identifier; unit not trusted")
        if len(repairs) >= MAX_REPAIRS:
            return ParseOutcome(None, tokens, prediction, repairs, error,
                                f"more than {MAX_REPAIRS} statements needed repair")
        repair, current_or_reason = _blank_statement(current, tokens, error)
        if repair is None:
            return ParseOutcome(None, tokens, prediction, repairs, error, current_or_reason)
        if any((r.line_start, r.col_start) == (repair.line_start, repair.col_start) for r in repairs):
            # The error is still reported at a statement we already blanked, so the
            # real defect is elsewhere (typically earlier). Repairing further would guess.
            return ParseOutcome(None, tokens, prediction, repairs, error,
                                f"the error persists at the statement repaired on line {repair.line_start}; "
                                "the defect is probably earlier, so no safe statement boundary")
        repairs.append(repair)
        current = current_or_reason


def _blank_statement(text: str, tokens: list, error: SyntaxErrorInfo) -> tuple[Repair | None, str]:
    default = [t for t in tokens if t.channel == Token.DEFAULT_CHANNEL and t.type != Token.EOF]
    if not default:
        return None, "no tokens"
    pos = next((k for k, t in enumerate(default)
                if (t.line, t.column + 1) >= (error.line, error.column)), len(default) - 1)
    start = pos
    while start > 0 and default[start - 1].text != ";" \
            and default[start - 1].text.upper() not in STATEMENT_START_AFTER:
        start -= 1
    end = pos
    while end < len(default) and default[end].text != ";":
        end += 1
    if end >= len(default):
        return None, f"no statement end found after the error at line {error.line}"
    span = default[start:end + 1]
    blocked = sorted({t.text.upper() for t in span} & BLOCK_KEYWORDS)
    if blocked:
        return None, (f"the statement around the error (lines {span[0].line}-{span[-1].line}) "
                      f"contains block keyword(s) {', '.join(blocked)}; no safe statement boundary")
    a, b = span[0].start, span[-1].stop + 1
    raw = text[a:b]
    blank = "".join(ch if ch == "\n" else " " for ch in raw)
    replacement = "NULL;" + blank[5:] if len(blank) >= 5 else "NULL;"
    last = span[-1]
    repair = Repair(span[0].line, span[0].column + 1, last.line, last.column + len(last.text),
                    raw, error)
    return repair, text[:a] + replacement + text[b:]
