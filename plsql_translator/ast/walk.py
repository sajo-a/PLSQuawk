"""Traversal helpers over the internal AST."""

from __future__ import annotations

from collections.abc import Iterator

from . import nodes as n


def child_statement_lists(s: n.Statement) -> Iterator[list[n.Statement]]:
    """Every list of statements directly owned by a statement."""
    if isinstance(s, n.Block):
        yield s.statements
        if s.exception_block is not None:
            for h in s.exception_block.handlers:
                yield h.body
    elif isinstance(s, n.IfStatement):
        for _, body in s.branches:
            yield body
        if s.else_body is not None:
            yield s.else_body
    elif isinstance(s, n.CaseStatement):
        for _, body in s.whens:
            yield body
        if s.else_body is not None:
            yield s.else_body
    elif isinstance(s, n.CursorLoop):
        yield s.suppressed_mechanics
        yield s.body
    elif isinstance(s, n.BoundedOrWhileLoop):
        yield s.body
    elif isinstance(s, n.Forall) and s.dml is not None:
        yield [s.dml]


def iter_statements(statements: list[n.Statement]) -> Iterator[n.Statement]:
    """Depth-first, source order. Includes suppressed cursor mechanics."""
    for s in statements:
        yield s
        for sub in child_statement_lists(s):
            yield from iter_statements(sub)


def unit_statements(unit: n.ProgramUnit, include_nested: bool = True) -> Iterator[n.Statement]:
    if unit.body is not None:
        yield from iter_statements([unit.body])
    if include_nested:
        for nested in unit.nested_units:
            yield from unit_statements(nested)


def executable_statements(unit: n.ProgramUnit, include_nested: bool = True) -> Iterator[n.Statement]:
    """Statements that count as executable constructs: excludes the
    unit's own top-level body Block, which is structure, not a statement."""
    for s in unit_statements(unit, include_nested):
        if s is unit.body:
            continue
        yield s
