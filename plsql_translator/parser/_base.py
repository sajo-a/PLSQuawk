"""Base classes required by the grammars-v4 PL/SQL grammar's semantic predicates.

Written for this project (the upstream Python helpers carry no licence). Each
method implements the contract implied by where the grammar calls it:

Lexer
  IsNewlineAtPos(pos)   'REM' / 'PROMPT' only count as SQL*Plus commands at the
                        start of a line: the character `pos` places back must be
                        a newline or the start of input.
  IsQQuoteDelimiter()   q'X...X' literal: the closing delimiter must pair with
                        the opening one ([ ] { } < > ( ), otherwise the same char).

Parser
  setLastUnitPlsql/Sql, isLastUnitSql   whether a bare '/' may end the last unit
  isSolidusSeparator    '/' is a terminator only when alone on its line
  isLineStart           EXEC/EXECUTE SQL*Plus command must start a line
  isVersion10/11/12     grammar version switches (11g and 12c+ syntax enabled)
  IsNotNumericFunction  SUM(, COUNT(, ... go to the dedicated function rule
  isNotStartOfJoin      a join keyword is not a table alias
  isNotBulkCollect      BULK COLLECT is not a column alias
"""

from __future__ import annotations

from antlr4 import Lexer, Parser, Token

_NEWLINE = ord("\n")
_PAIRS = {"[": "]", "{": "}", "<": ">", "(": ")"}


class PlSqlLexerBase(Lexer):
    def IsNewlineAtPos(self, pos: int) -> bool:  # noqa: N802 (name fixed by grammar)
        char = self._input.LA(pos)
        return char == Token.EOF or char == _NEWLINE

    def IsQQuoteDelimiter(self) -> bool:  # noqa: N802
        start = self._tokenStartCharIndex
        opening = self._input.getText(start + 2, start + 2)
        closing = chr(self._input.LA(-2)) if self._input.LA(-2) > 0 else ""
        return closing == _PAIRS.get(opening, opening)


class PlSqlParserBase(Parser):
    _version10 = False
    _version11 = True
    _version12 = True

    def __init__(self, input, output=None):  # noqa: A002 (signature fixed by runtime)
        super().__init__(input, output)
        self._last_unit_plsql = False

    def reset(self):
        self._last_unit_plsql = False
        super().reset()

    # unit terminator bookkeeping -------------------------------------------
    def setLastUnitPlsql(self) -> None:  # noqa: N802
        self._last_unit_plsql = True

    def setLastUnitSql(self) -> None:  # noqa: N802
        self._last_unit_plsql = False

    def isLastUnitSql(self) -> bool:  # noqa: N802
        return not self._last_unit_plsql

    def isLastUnitPlsql(self) -> bool:  # noqa: N802
        return self._last_unit_plsql

    # token-position predicates ---------------------------------------------
    def _lt(self, k: int):
        return self._input.LT(k)

    def isSolidusSeparator(self) -> bool:  # noqa: N802
        tok = self._lt(1)
        if tok is None or tok.text != "/":
            return False
        for neighbour in (self._lt(-1), self._lt(2)):
            if neighbour is not None and neighbour.type != Token.EOF and neighbour.line == tok.line:
                return False
        return True

    def isLineStart(self) -> bool:  # noqa: N802
        tok, prev = self._lt(1), self._lt(-1)
        if tok is None:
            return False
        return prev is None or prev.type == Token.EOF or prev.line < tok.line

    # version switches -------------------------------------------------------
    def isVersion10(self) -> bool:  # noqa: N802
        return self._version10

    def isVersion11(self) -> bool:  # noqa: N802
        return self._version11

    def isVersion12(self) -> bool:  # noqa: N802
        return self._version12

    # lookahead disambiguation ----------------------------------------------
    def IsNotNumericFunction(self) -> bool:  # noqa: N802
        first, second = self._lt(1), self._lt(2)
        numeric_functions = {"SUM", "COUNT", "AVG", "MIN", "MAX", "ROUND", "LEAST", "GREATEST"}
        is_call = second is not None and second.text == "("
        return not (first is not None and first.text.upper() in numeric_functions and is_call)

    def isNotStartOfJoin(self) -> bool:  # noqa: N802
        tok = self._lt(1)
        join_words = {"JOIN", "INNER", "CROSS", "NATURAL", "PARTITION", "FULL", "LEFT", "RIGHT", "OUTER"}
        return tok is None or tok.text.upper() not in join_words

    def isNotBulkCollect(self) -> bool:  # noqa: N802
        first, second = self._lt(1), self._lt(2)
        return not (first is not None and second is not None
                    and first.text.upper() == "BULK" and second.text.upper() == "COLLECT")
