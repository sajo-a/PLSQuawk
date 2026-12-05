"""AST normalisation passes (grammar-independent).

Explicit cursor loops:

    OPEN c[(args)];
    LOOP
      FETCH c INTO targets;
      EXIT WHEN c%NOTFOUND;
      ...body...
    END LOOP;
    CLOSE c;

becomes one CursorLoop(explicit=True) whose body is `...body...`. The four
mechanical statements are kept on the node with disposition
`deliberately_suppressed`, so nothing disappears from the AST. The
pattern must match exactly; anything else is left as written with a warning,
because the loop boundary is then not established by the source.
"""

from __future__ import annotations

from ..diagnostics.model import Disposition, IssueCollector, Severity, Stage
from . import nodes as n
from .walk import child_statement_lists


def normalise_unit(unit: n.ProgramUnit, issues: IssueCollector) -> None:
    if unit.body is not None:
        _recurse(unit.body, unit, issues)
    for nested in unit.nested_units:
        normalise_unit(nested, issues)


def _recurse(stmt: n.Statement, unit: n.ProgramUnit, issues: IssueCollector) -> None:
    for sub in child_statement_lists(stmt):
        if isinstance(stmt, n.CursorLoop) and sub is stmt.suppressed_mechanics:
            continue
        _normalise_list(sub, unit, issues)
        for s in sub:
            _recurse(s, unit, issues)


def _normalise_list(stmts: list[n.Statement], unit: n.ProgramUnit, issues: IssueCollector) -> None:
    i = 0
    while i < len(stmts):
        s = stmts[i]
        if isinstance(s, n.CursorOperation) and s.operation == "OPEN":
            folded = _try_fold(stmts, i)
            if folded is not None:
                stmts[i:i + 3] = [folded]
            else:
                issues.add(Severity.WARNING, Stage.AST_BUILDER, "explicit_cursor",
                           f"explicit cursor {s.cursor} does not follow the OPEN/LOOP FETCH/EXIT WHEN %NOTFOUND/"
                           "CLOSE pattern; its statements are kept as written", unit_id=unit.unit_id,
                           location=s.span)
        i += 1


def _try_fold(stmts: list[n.Statement], i: int) -> n.CursorLoop | None:
    if i + 2 >= len(stmts):
        return None
    open_, loop, close = stmts[i], stmts[i + 1], stmts[i + 2]
    cursor = open_.cursor
    if not (isinstance(loop, n.BoundedOrWhileLoop) and loop.loop_kind == "BASIC" and len(loop.body) >= 2):
        return None
    if not (isinstance(close, n.CursorOperation) and close.operation == "CLOSE" and close.cursor == cursor):
        return None
    fetch, exit_ = loop.body[0], loop.body[1]
    if not (isinstance(fetch, n.CursorOperation) and fetch.operation == "FETCH" and fetch.cursor == cursor):
        return None
    if not (isinstance(exit_, n.LoopControl) and exit_.control == "EXIT" and exit_.target_label in (None, loop.label)
            and isinstance(exit_.condition, n.CursorAttribute) and exit_.condition.cursor == cursor
            and exit_.condition.attribute == "NOTFOUND"):
        return None
    # Any other EXIT/FETCH of this cursor inside the body would change the meaning.
    if any(_mentions_cursor_mechanics(b, cursor) for b in loop.body[2:]):
        return None
    for m in (open_, fetch, exit_, close):
        m.disposition = Disposition.DELIBERATELY_SUPPRESSED
    span = _join(open_, close)
    record = ", ".join(getattr(getattr(t, "name", None), "canonical", "?") for t in fetch.into_targets)
    return n.CursorLoop(span=span, label=loop.label, record=record, cursor=cursor,
                        cursor_arguments=open_.arguments, body=loop.body[2:], explicit=True,
                        fetch_targets=fetch.into_targets, suppressed_mechanics=[open_, fetch, exit_, close],
                        absorbed_loop_span=loop.span)


def _join(first: n.Statement, last: n.Statement):
    from ..diagnostics.model import Span

    return Span(first.span.file, first.span.line_start, first.span.col_start, last.span.line_end, last.span.col_end)


def _mentions_cursor_mechanics(stmt: n.Statement, cursor: str) -> bool:
    if isinstance(stmt, n.CursorOperation) and stmt.cursor == cursor:
        return True
    if isinstance(stmt, n.BulkCollect) and stmt.cursor == cursor:
        return True
    return any(_mentions_cursor_mechanics(s, cursor) for sub in child_statement_lists(stmt) for s in sub)
