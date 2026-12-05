"""Human-readable AST outline, for reviewing what the builder produced.

    python -m plsql_translator.ast.outline FILE
"""

from __future__ import annotations

import sys
from pathlib import Path

from . import nodes as n


def expr(e) -> str:
    """Compact, fully bracketed rendering: shows exactly how the tree groups operands."""
    if e is None:
        return "-"
    if isinstance(e, n.Literal):
        return e.value
    if isinstance(e, n.NameReference):
        return e.name.canonical + ("(+)" if e.outer_join else "")
    if isinstance(e, n.BindVariable):
        return e.text
    if isinstance(e, n.FunctionExpression):
        args = ", ".join((f"{a.name} => " if a.name else "") + expr(a.value) for a in e.arguments)
        return f"{e.name.canonical}({args})"
    if isinstance(e, (n.BooleanExpression, n.BinaryExpression)):
        return f"[{expr(e.left)} {e.operator} {expr(e.right)}]"
    if isinstance(e, n.UnaryExpression):
        return f"{e.operator} {expr(e.operand)}"
    if isinstance(e, n.ComparisonExpression):
        if e.operator in ("IS NULL", "IS NOT NULL"):
            return f"{expr(e.left)} {e.operator}"
        if e.operator.endswith("BETWEEN"):
            return f"{expr(e.left)} {e.operator} {expr(e.right[0])} AND {expr(e.right[1])}"
        right = ", ".join(expr(r) for r in e.right)
        return f"{expr(e.left)} {e.operator} " + (f"({right})" if e.operator.endswith("IN") else right)
    if isinstance(e, n.CaseExpression):
        whens = " ".join(f"WHEN {expr(w)} THEN {expr(t)}" for w, t in e.whens)
        return f"CASE {expr(e.subject) + ' ' if e.subject else ''}{whens} ELSE {expr(e.else_value)} END"
    if isinstance(e, n.CursorAttribute):
        return f"{e.cursor}%{e.attribute}"
    if isinstance(e, n.SubqueryExpression):
        return f"(subquery depth {e.depth}: {', '.join(source(s) for s in e.query.sources)})"
    if isinstance(e, n.RawExpression):
        return f"raw({e.text})"
    return f"<{type(e).__name__}>"


def source(s) -> str:
    if isinstance(s, n.RelationReference):
        return s.name.canonical + (" (CTE)" if s.is_cte else "") + (f" {s.alias}" if s.alias else "")
    if isinstance(s, n.SubquerySource):
        return "(subquery)" + (f" {s.alias}" if s.alias else "")
    return f"raw({s.text[:40]})"


def statement(s, depth: int, out: list[str]) -> None:
    pad = "  " * depth
    loc = f"{s.span.line_start}:{s.span.col_start}"
    tag = f"{pad}{type(s).__name__} @{loc} [{s.disposition.value}]" + (f" <<{s.label}>>" if s.label else "")
    if isinstance(s, n.Assignment):
        out.append(f"{tag}  {expr(s.target)} := {expr(s.value)}")
    elif isinstance(s, n.DmlStatement):
        out.append(f"{tag}  {s.operation}")
        if s.target is not None:
            out.append(f"{pad}  target: {source(s.target)}")
        q = s.query
        if q is not None:
            if q.select_list:
                out.append(f"{pad}  select: {', '.join(expr(i.expression) if i.expression else '*' for i in q.select_list)}")
            if q.into_targets:
                out.append(f"{pad}  into: {', '.join(expr(t) for t in q.into_targets)}")
            out.append(f"{pad}  from: {', '.join(source(x) for x in q.sources)}")
            for j in q.joins:
                out.append(f"{pad}  {j.join_type} JOIN {source(j.source)} ON {expr(j.condition)}")
            if q.where is not None:
                out.append(f"{pad}  where: {expr(q.where)}")
            if q.group_by:
                out.append(f"{pad}  group by: {', '.join(expr(g) for g in q.group_by)}")
            if q.preserved_features:
                out.append(f"{pad}  preserved: {', '.join(q.preserved_features)}")
        for col, val in s.assignments:
            out.append(f"{pad}  set {col} = {expr(val)}")
        if s.where is not None:
            out.append(f"{pad}  where: {expr(s.where)}")
    elif isinstance(s, n.IfStatement):
        out.append(tag)
        for i, (cond, body) in enumerate(s.branches):
            out.append(f"{pad}  {'IF' if i == 0 else 'ELSIF'} {expr(cond)}")
            for b in body:
                statement(b, depth + 2, out)
        if s.else_body is not None:
            out.append(f"{pad}  ELSE")
            for b in s.else_body:
                statement(b, depth + 2, out)
    elif isinstance(s, n.CallStatement):
        args = ", ".join((f"{a.name} => " if a.name else "") + expr(a.value) for a in s.arguments)
        out.append(f"{tag}  {s.callee.canonical}({args})")
    elif isinstance(s, n.Raise):
        what = f"RAISE_APPLICATION_ERROR({expr(s.error_code)}, {expr(s.message)})" if s.application_error \
            else (s.exception.canonical if s.exception else "(re-raise)")
        out.append(f"{tag}  {what}")
    elif isinstance(s, n.FallbackNode):
        out.append(f"{tag}  {s.construct}: raw({' '.join(s.raw_snippet.split())[:60]})")
    elif isinstance(s, (n.CursorLoop, n.BoundedOrWhileLoop)):
        detail = (f"FOR {s.record} IN {s.cursor or '(query)'}" if isinstance(s, n.CursorLoop)
                  else f"{s.loop_kind} {s.index or ''} {expr(s.lower) if s.lower else ''}"
                       f"{'..' + expr(s.upper) if s.upper else ''}{' WHILE ' + expr(s.condition) if s.condition else ''}")
        out.append(f"{tag}  {detail}")
        for b in s.body:
            statement(b, depth + 1, out)
    elif isinstance(s, n.LoopControl):
        out.append(f"{tag}  {s.control} {s.target_label or ''} WHEN {expr(s.condition)}")
    elif isinstance(s, n.TransactionControl):
        out.append(f"{tag}  {s.operation}" + (f" {s.savepoint}" if s.savepoint else ""))
    elif isinstance(s, n.Block):
        out.append(tag)
        block(s, depth + 1, out)
    else:
        out.append(tag)


def block(b: n.Block, depth: int, out: list[str]) -> None:
    for s in b.statements:
        statement(s, depth, out)
    if b.exception_block is not None:
        out.append("  " * depth + "EXCEPTION")
        for h in b.exception_block.handlers:
            out.append("  " * depth + f"  WHEN {' OR '.join(x.canonical for x in h.exceptions)}")
            for s in h.body:
                statement(s, depth + 2, out)


def unit_outline(u: n.ProgramUnit) -> str:
    out = [f"{u.kind} {u.unit_id}  lines {u.span.line_start}-{u.span.line_end}"]
    for p in u.parameters:
        out.append(f"  param {p.name} {p.mode} {p.datatype}" + (f" DEFAULT {expr(p.default)}" if p.default else ""))
    for d in u.declarations:
        out.append(f"  decl {d.kind} {d.name or d.pragma} {d.datatype or ''}" + (f" := {expr(d.default)}" if d.default else ""))
    if u.body is not None:
        block(u.body, 1, out)
    return "\n".join(out)


def main() -> None:
    from ..pipeline import analyse_bytes

    for arg in sys.argv[1:]:
        fa = analyse_bytes(Path(arg).name, Path(arg).read_bytes())
        print(f"# {fa.path}: {fa.status} {fa.reason}")
        for u in fa.units:
            print(unit_outline(u))


if __name__ == "__main__":
    main()
