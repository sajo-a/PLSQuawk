"""Parse tree -> internal AST. The only module that knows grammar rule names.

Design notes
  * Generic child scanning by rule name (`_child`, `_children`) is used instead
    of the generated accessor methods, whose single/list return type depends on
    grammar details. This keeps the adapter readable and tolerant of grammar updates.
  * Anything not modelled becomes a RawExpression (inside expressions) or a
    FallbackNode (statements). Nothing is dropped silently.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from antlr4 import Token
from antlr4.tree.Tree import TerminalNode

from ..diagnostics.model import Disposition, IssueCollector, Severity, Span, Stage
from ..parser._generated.PlSqlLexer import PlSqlLexer
from ..parser._generated.PlSqlParser import PlSqlParser
from ..parser.adapter import Repair
from . import nodes as n
from .normalize import normalise_unit
from .walk import unit_statements

RULES = PlSqlParser.ruleNames
_COMMENT_TYPES = {PlSqlLexer.SINGLE_LINE_COMMENT, PlSqlLexer.MULTI_LINE_COMMENT, PlSqlLexer.REMARK_COMMENT}

# Grammar rules whose presence makes a SQL statement a preserved shape.
PRESERVED_SQL_RULES = {
    "subquery_factoring_clause": "cte",
    "over_clause": "analytic",
    "subquery_operation_part": "set_operator",
    "hierarchical_query_clause": "connect_by",
    "pivot_clause": "pivot",
    "unpivot_clause": "unpivot",
    "model_clause": "model",
    "multi_table_insert": "multi_table_insert",
}
EXPRESSION_RULES = {
    "expression", "logical_expression", "unary_logical_expression", "multiset_expression",
    "relational_expression", "compound_expression", "concatenation", "model_expression",
    "unary_expression", "unary_expression_core", "atom", "condition",
}


def rule_name(ctx) -> str:
    return RULES[ctx.getRuleIndex()]


def _kids(ctx) -> list:
    return list(ctx.children or [])


def _child(ctx, name: str):
    for c in ctx.children or []:
        if not isinstance(c, TerminalNode) and rule_name(c) == name:
            return c
    return None


def _children(ctx, name: str) -> list:
    return [c for c in ctx.children or [] if not isinstance(c, TerminalNode) and rule_name(c) == name]


def _tokens(ctx) -> list[str]:
    """Upper-cased text of the direct terminal children."""
    return [c.getText().upper() for c in ctx.children or [] if isinstance(c, TerminalNode)]


def _descendants(ctx, name: str, stop_at: set[str] | None = None) -> list:
    out, stack = [], list(reversed(_kids(ctx)))
    while stack:
        c = stack.pop()
        if isinstance(c, TerminalNode):
            continue
        r = rule_name(c)
        if r == name:
            out.append(c)
            continue
        if stop_at and r in stop_at:
            continue
        stack.extend(reversed(_kids(c)))
    return out


def _all_rules(ctx, name: str, skip: set[str]) -> list:
    """Every descendant with rule `name`, at any depth, not below a rule in `skip`."""
    out, stack = [], [ctx]
    while stack:
        c = stack.pop()
        if isinstance(c, TerminalNode):
            continue
        r = rule_name(c)
        if r in skip:
            continue
        if r == name:
            out.append(c)
        stack.extend(reversed(_kids(c)))
    return out


def _inside(pos: tuple[int, int], span: Span) -> bool:
    return (span.line_start, span.col_start) <= pos <= (span.line_end, span.col_end)


def canon_id(text: str) -> str:
    """Oracle identifier rules: quoted -> exact (quotes removed), unquoted -> upper case."""
    if len(text) >= 2 and text[0] == '"' and text[-1] == '"':
        return text[1:-1]
    return text.upper()


@dataclass(slots=True)
class ScriptItem:
    """A non-PL/SQL item found at script level (DDL, DML, GRANT, SQL*Plus command)."""

    kind: str
    span: Span
    text: str


@dataclass(slots=True)
class BuildResult:
    units: list[n.ProgramUnit] = field(default_factory=list)       # top-level executable artifacts
    packages: list[n.Package] = field(default_factory=list)
    script_items: list[ScriptItem] = field(default_factory=list)
    issues: IssueCollector = field(default_factory=IssueCollector)


class AstBuilder:
    def __init__(self, file_path: str, positioned_text: str, tokens: list, repairs: list[Repair],
                 issues: IssueCollector | None = None) -> None:
        self.file = file_path
        self.text = positioned_text
        self.tokens = tokens
        self.repairs = {(r.line_start, r.col_start): r for r in repairs}
        self.issues = issues or IssueCollector()
        self._unit_id: str | None = None
        self._query_depth = 0
        self._features: list[set[str]] = []
        self._cte_scopes: list[set[str]] = []
        self._id_counters: dict[str, int] = {}

    # ------------------------------------------------------------------ helpers
    def span(self, ctx) -> Span:
        if isinstance(ctx, TerminalNode):
            t = ctx.getSymbol()
            return Span(self.file, t.line, t.column + 1, t.line, t.column + len(t.text))
        start, stop = ctx.start, ctx.stop or ctx.start
        end_col = stop.column + len(stop.text or "")
        if "\n" in (stop.text or ""):
            last = stop.text.rsplit("\n", 1)[1]
            return Span(self.file, start.line, start.column + 1, stop.line + stop.text.count("\n"), len(last))
        return Span(self.file, start.line, start.column + 1, stop.line, end_col)

    def src(self, ctx) -> str:
        if isinstance(ctx, TerminalNode):
            return ctx.getText()
        stop = ctx.stop or ctx.start
        return self.text[ctx.start.start:stop.stop + 1]

    def note(self, severity: Severity, construct: str, reason: str, ctx=None, snippet: str = "") -> None:
        self.issues.add(severity, Stage.AST_BUILDER, construct, reason, unit_id=self._unit_id,
                        location=self.span(ctx) if ctx is not None else None,
                        raw_snippet=snippet or (self.src(ctx) if ctx is not None else ""))

    def name_of(self, ctx) -> n.Name:
        """Dotted name from any name-like rule: identifier, procedure_name, tableview_name, routine_name ..."""
        parts = [canon_id(t.getText()) for t in _id_tokens(ctx)]
        link = None
        link_ctx = _child(ctx, "link_name")
        if link_ctx is not None:
            link = canon_id(self.src(link_ctx))
            link_ids = {id(t) for t in _id_tokens(link_ctx)}
            parts = [canon_id(t.getText()) for t in _id_tokens(ctx) if id(t) not in link_ids]
        return n.Name(span=self.span(ctx), text=self.src(ctx), parts=tuple(parts), db_link=link)

    def header_comment(self, start_token_index: int) -> str | None:
        """Comments immediately before the unit, separated only by whitespace."""
        out = []
        k = start_token_index - 1
        while k >= 0:
            t = self.tokens[k]
            if t.channel == Token.DEFAULT_CHANNEL:
                break
            if t.type in _COMMENT_TYPES:
                out.append(t.text.strip())
            k -= 1
        return "\n".join(reversed(out)) or None

    # ------------------------------------------------------------------ script level
    def build(self, tree) -> BuildResult:
        result = BuildResult(issues=self.issues)
        for item in _children(tree, "sql_plus_command"):
            self._script_item(result, "sqlplus_command", item)
        for su in _children(tree, "script_unit"):
            inner = su.getChild(0)
            kind = rule_name(inner)
            if kind == "plsql_unit":
                self._plsql_unit(result, inner.getChild(0))
            elif kind == "sql_plus_command":
                self._script_item(result, "sqlplus_command", inner)
            else:
                body = inner.getChild(0)
                self._script_item(result, rule_name(body) if not isinstance(body, TerminalNode) else kind, inner)
        all_units = result.units + [m for p in result.packages if p.kind == "PACKAGE_SPEC" for m in p.members]
        for unit in result.units:
            normalise_unit(unit, self.issues)
        self.verify_coverage(tree, all_units)
        return result

    def verify_coverage(self, tree, units: list[n.ProgramUnit]) -> int:
        """Safety net: every grammar `statement` must start an AST statement or lie
        inside a node that preserves it verbatim. Returns the number of misses, each
        reported as an error so a builder defect can never hide logic."""
        starts: set[tuple[int, int]] = set()
        containers: list[n.Span] = []
        for unit in units:
            for st in unit_statements(unit):
                starts.add((st.span.line_start, st.span.col_start))
                if isinstance(st, n.CursorLoop) and st.absorbed_loop_span is not None:
                    starts.add((st.absorbed_loop_span.line_start, st.absorbed_loop_span.col_start))
                if isinstance(st, (n.FallbackNode, n.DmlStatement)):
                    containers.append(st.span)
        misses = 0
        for ctx in _all_rules(tree, "statement", skip={"sql_plus_command", "sql_unit"}):
            key = (ctx.start.line, ctx.start.column + 1)
            if key in starts or any(_inside(key, c) for c in containers):
                continue
            misses += 1
            self.issues.add(Severity.ERROR, Stage.AST_BUILDER, "unrepresented_statement",
                            "statement not represented in the AST (builder defect); source preserved here",
                            unit_id=self._unit_id, location=self.span(ctx), raw_snippet=self.src(ctx))
        return misses

    def _script_item(self, result: BuildResult, kind: str, ctx) -> None:
        text = self.src(ctx)
        if text.lstrip().startswith("@") or _child(ctx, "start_command") is not None:
            kind = "sqlplus_include"
            self.issues.add(Severity.INFO, Stage.PREPROCESS, "sqlplus_include",
                            "SQL*Plus include not followed in the MVP",
                            location=self.span(ctx), raw_snippet=text)
        result.script_items.append(ScriptItem(kind, self.span(ctx), text))

    def _plsql_unit(self, result: BuildResult, ctx) -> None:
        kind = rule_name(ctx)
        if kind == "create_procedure_body":
            result.units.append(self.standalone_subprogram(ctx, "PROCEDURE"))
        elif kind == "create_function_body":
            result.units.append(self.standalone_subprogram(ctx, "FUNCTION"))
        elif kind == "create_trigger":
            result.units.append(self.trigger(ctx))
        elif kind == "anonymous_block":
            result.units.append(self.anonymous_block(ctx))
        elif kind == "create_package":
            result.packages.append(self.package_spec(ctx))
        elif kind == "create_package_body":
            pkg = self.package_body(ctx)
            result.packages.append(pkg)
            result.units.extend(pkg.members)
        elif kind == "create_type_body":
            result.units.append(self.type_body(ctx))
        else:
            self.note(Severity.WARNING, kind, "unrecognised PL/SQL unit kind", ctx)

    # ------------------------------------------------------------------ units
    def unit_id(self, name: str, package: str | None = None, parent: n.ProgramUnit | None = None,
                spec: bool = False) -> str:
        """`path::package.unit~n`, n numbering same-named units (overloads) in
        order of appearance within the file. Extensions:
        nested units `<parent id>#NAME~n`; package-spec declarations end in `(spec)`."""
        local = f"{package}.{name}" if package else name
        prefix = f"{parent.unit_id}#" if parent is not None and parent.unit_id else f"{self.file}::"
        key = prefix + local + ("(spec)" if spec else "")
        self._id_counters[key] = self._id_counters.get(key, 0) + 1
        return f"{prefix}{local}~{self._id_counters[key]}" + ("(spec)" if spec else "")

    def _new_unit(self, ctx, kind: str, name: n.Name, package: str | None = None,
                  parent: n.ProgramUnit | None = None, spec: bool = False) -> n.ProgramUnit:
        schema = name.parts[0] if len(name.parts) > 1 else None
        unit = n.ProgramUnit(span=self.span(ctx), unit_id=self.unit_id(name.parts[-1], package, parent, spec),
                             kind=kind, name=name.parts[-1], source_name=name.text.split(".")[-1].strip(),
                             schema=schema, package=package, declaration_only=spec,
                             parent_unit=parent.unit_id if parent is not None and parent.unit_id else None)
        self._unit_id = unit.unit_id
        return unit

    def standalone_subprogram(self, ctx, kind: str) -> n.ProgramUnit:
        name_ctx = _child(ctx, "procedure_name" if kind == "PROCEDURE" else "function_name")
        unit = self._new_unit(ctx, kind, self.name_of(name_ctx))
        unit.header_comment = self.header_comment(ctx.start.tokenIndex)
        self._fill_subprogram(unit, ctx)
        return unit

    def _fill_subprogram(self, unit: n.ProgramUnit, ctx) -> None:
        unit.parameters = [self.parameter(p) for p in _children(ctx, "parameter")]
        ret = _child(ctx, "type_spec")
        if ret is not None and unit.kind == "FUNCTION":
            unit.returns = self.src(ret)
        decl = _child(ctx, "seq_of_declare_specs")
        if decl is not None:
            self._declarations(unit, _children(decl, "declare_spec"))
        body = _child(ctx, "body")
        if body is not None:
            unit.body = self.body(body)
        elif _child(ctx, "call_spec") is not None or "EXTERNAL" in _tokens(ctx):
            unit.body = n.Block(span=self.span(ctx), statements=[self.fallback(
                ctx, "call_spec", "external/call-spec implementation is not PL/SQL logic",
                Disposition.PRESERVED)])

    def parameter(self, ctx) -> n.Parameter:
        toks = _tokens(ctx)
        mode = "IN OUT" if ("IN" in toks and "OUT" in toks) or "INOUT" in toks else (
            "OUT" if "OUT" in toks else "IN")
        type_ctx = _child(ctx, "type_spec")
        default_ctx = _child(ctx, "default_value_part")
        return n.Parameter(span=self.span(ctx), name=canon_id(self.src(_child(ctx, "parameter_name"))),
                           mode=mode, nocopy="NOCOPY" in toks,
                           datatype=self.src(type_ctx) if type_ctx is not None else None,
                           default=self.expr(_child(default_ctx, "expression")) if default_ctx is not None else None)

    def _declarations(self, unit: n.ProgramUnit, specs: list) -> None:
        for spec in specs:
            inner = spec.getChild(0) if rule_name(spec) in ("declare_spec", "package_obj_body", "package_obj_spec") else spec
            kind = rule_name(inner)
            if kind in ("procedure_body", "function_body"):
                saved = self._unit_id
                nested = self.member_subprogram(inner, package=None, parent=unit)
                self._unit_id = saved
                unit.nested_units.append(nested)
                continue
            decl = self.declaration(inner)
            if decl is None:
                continue
            if decl.kind == "PRAGMA" and decl.pragma == "AUTONOMOUS_TRANSACTION":
                unit.autonomous_transaction = True
            unit.declarations.append(decl)

    def declaration(self, ctx) -> n.Declaration | None:
        kind = rule_name(ctx)
        span, raw = self.span(ctx), self.src(ctx)
        if kind == "variable_declaration":
            toks = _tokens(ctx)
            default_ctx = _child(ctx, "default_value_part")
            return n.Declaration(
                span=span, kind="CONSTANT" if "CONSTANT" in toks else "VARIABLE",
                name=canon_id(self.src(_child(ctx, "identifier"))),
                datatype=self.src(_child(ctx, "type_spec")), not_null="NOT" in toks,
                default=self.expr(_child(default_ctx, "expression")) if default_ctx is not None else None,
                raw_text=raw)
        if kind == "cursor_declaration":
            select = _child(ctx, "select_statement")
            return n.Declaration(
                span=span, kind="CURSOR", name=canon_id(self.src(_child(ctx, "identifier"))),
                cursor_parameters=[self.cursor_parameter(p) for p in _children(ctx, "parameter_spec")],
                cursor_query=self.query_statement(select) if select is not None else None, raw_text=raw)
        if kind == "exception_declaration":
            return n.Declaration(span=span, kind="EXCEPTION", name=canon_id(self.src(_child(ctx, "identifier"))),
                                 raw_text=raw)
        if kind in ("type_declaration", "subtype_declaration"):
            return n.Declaration(span=span, kind="TYPE" if kind == "type_declaration" else "SUBTYPE",
                                 name=canon_id(self.src(_child(ctx, "identifier"))), raw_text=raw)
        if kind == "pragma_declaration":
            toks = _tokens(ctx)
            pragma = toks[1] if len(toks) > 1 else "?"
            args = [self.src(c) for c in _kids(ctx)[3:-2] if not isinstance(c, TerminalNode)]
            return n.Declaration(span=span, kind="PRAGMA", name=None, pragma=pragma, pragma_arguments=args,
                                 raw_text=raw)
        if kind in ("procedure_spec", "function_spec"):
            return n.Declaration(span=span, kind="FORWARD_DECLARATION",
                                 name=canon_id(self.src(_child(ctx, "identifier"))), raw_text=raw)
        if kind == "selection_directive":
            self.note(Severity.WARNING, "conditional_compilation",
                      "conditional compilation in declarations preserved; branches not selected", ctx)
            return n.Declaration(span=span, kind="CONDITIONAL", name=None, raw_text=raw)
        self.note(Severity.WARNING, kind, "declaration kind not modelled; preserved as raw text", ctx)
        return n.Declaration(span=span, kind="OTHER", name=None, raw_text=raw)

    def cursor_parameter(self, ctx) -> n.Parameter:
        type_ctx = _child(ctx, "type_spec")
        default_ctx = _child(ctx, "default_value_part")
        return n.Parameter(span=self.span(ctx), name=canon_id(self.src(_child(ctx, "parameter_name"))),
                           datatype=self.src(type_ctx) if type_ctx is not None else None,
                           default=self.expr(_child(default_ctx, "expression")) if default_ctx is not None else None)

    def member_subprogram(self, ctx, package: str | None, parent: n.ProgramUnit | None = None,
                          spec: bool = False) -> n.ProgramUnit:
        kind = "PROCEDURE" if rule_name(ctx) in ("procedure_body", "procedure_spec") else "FUNCTION"
        unit = self._new_unit(ctx, kind, self.name_of(_child(ctx, "identifier")), package=package,
                              parent=parent, spec=spec)
        unit.header_comment = self.header_comment(ctx.start.tokenIndex)
        self._fill_subprogram(unit, ctx)
        return unit

    def package_spec(self, ctx) -> n.Package:
        name = self.name_of(_child(ctx, "package_name"))
        schema_ctx = _child(ctx, "schema_object_name")
        pkg = n.Package(span=self.span(ctx), kind="PACKAGE_SPEC", name=name.parts[-1], source_name=name.text,
                        schema=canon_id(self.src(schema_ctx)) if schema_ctx is not None else None,
                        header_comment=self.header_comment(ctx.start.tokenIndex))
        for spec in _children(ctx, "package_obj_spec"):
            inner = spec.getChild(0)
            if rule_name(inner) in ("procedure_spec", "function_spec"):
                pkg.members.append(self.member_subprogram(inner, package=pkg.name, spec=True))
            else:
                decl = self.declaration(inner)
                if decl is not None:
                    pkg.declarations.append(decl)
        return pkg

    def package_body(self, ctx) -> n.Package:
        name = self.name_of(_children(ctx, "package_name")[0])
        schema_ctx = _child(ctx, "schema_object_name")
        pkg = n.Package(span=self.span(ctx), kind="PACKAGE_BODY", name=name.parts[-1], source_name=name.text,
                        schema=canon_id(self.src(schema_ctx)) if schema_ctx is not None else None,
                        header_comment=self.header_comment(ctx.start.tokenIndex))
        for spec in _children(ctx, "package_obj_body"):
            inner = spec.getChild(0)
            if rule_name(inner) in ("procedure_body", "function_body"):
                pkg.members.append(self.member_subprogram(inner, package=pkg.name))
            else:
                decl = self.declaration(inner)
                if decl is not None:
                    pkg.declarations.append(decl)
        seq = _child(ctx, "seq_of_statements")
        if seq is not None:
            begin = next(c for c in _kids(ctx) if isinstance(c, TerminalNode) and c.getText().upper() == "BEGIN")
            init = n.ProgramUnit(span=Span(self.file, begin.getSymbol().line, begin.getSymbol().column + 1,
                                           ctx.stop.line, ctx.stop.column + len(ctx.stop.text)),
                                 unit_id=self.unit_id("__INIT__", pkg.name), kind="PACKAGE_INITIALIZATION",
                                 name="__INIT__", source_name="(package initialization)", package=pkg.name)
            self._unit_id = init.unit_id
            init.body = n.Block(span=init.span, statements=self.statements(seq),
                                exception_block=self.exception_block(_children(ctx, "exception_handler"), ctx))
            pkg.members.append(init)
        return pkg

    def trigger(self, ctx) -> n.ProgramUnit:
        unit = self._new_unit(ctx, "TRIGGER", self.name_of(_child(ctx, "trigger_name")))
        unit.header_comment = self.header_comment(ctx.start.tokenIndex)
        simple = _child(ctx, "simple_dml_trigger")
        when = _child(ctx, "trigger_when_clause")
        if simple is not None:
            toks = _tokens(simple)
            timing = "INSTEAD OF" if "INSTEAD" in toks else (toks[0] if toks else "?")
            event_clause = _child(simple, "dml_event_clause")
            events = [" ".join(self.src(e).split()).upper() for e in _children(event_clause, "dml_event_element")]
            unit.trigger = n.TriggerInfo(
                span=self.span(simple), timing=timing, events=events,
                table=self.name_of(_child(event_clause, "tableview_name")),
                for_each_row=_child(simple, "for_each_row") is not None,
                when_condition=self.expr(_child(when, "condition")) if when is not None else None)
        else:
            other = _child(ctx, "compound_dml_trigger") or _child(ctx, "non_dml_trigger")
            unit.trigger = n.TriggerInfo(span=self.span(other), timing=rule_name(other).upper(), events=[],
                                         table=None)
        tbody = _child(ctx, "trigger_body")
        block = _child(tbody, "trigger_block")
        if block is not None:
            self._declarations(unit, _children(block, "declare_spec"))
            unit.body = self.body(_child(block, "body"))
        else:
            unit.body = n.Block(span=self.span(tbody), statements=[self.fallback(
                tbody, "compound_or_call_trigger", "compound triggers and CALL trigger bodies are not "
                "translated in the MVP", Disposition.PRESERVED)])
        return unit

    def anonymous_block(self, ctx) -> n.ProgramUnit:
        unit = n.ProgramUnit(span=self.span(ctx), unit_id=self.unit_id("ANONYMOUS_BLOCK"), kind="ANONYMOUS_BLOCK",
                             name="ANONYMOUS_BLOCK", source_name="(anonymous block)",
                             header_comment=self.header_comment(ctx.start.tokenIndex))
        self._unit_id = unit.unit_id
        decl = _child(ctx, "seq_of_declare_specs")
        if decl is not None:
            self._declarations(unit, _children(decl, "declare_spec"))
        unit.body = n.Block(span=self.span(ctx), statements=self.statements(_child(ctx, "seq_of_statements")),
                            exception_block=self.exception_block(_children(ctx, "exception_handler"), ctx))
        return unit

    def type_body(self, ctx) -> n.ProgramUnit:
        tb = _child(ctx, "type_body")
        unit = self._new_unit(ctx, "TYPE_BODY", self.name_of(_child(tb, "type_name")))
        unit.body = n.Block(span=self.span(ctx), statements=[self.fallback(
            tb, "object_type_body", "object type bodies are not translated in this version; shown as written", Disposition.PRESERVED)])
        return unit

    # ------------------------------------------------------------------ blocks & statements
    def body(self, ctx) -> n.Block:
        return n.Block(span=self.span(ctx), statements=self.statements(_child(ctx, "seq_of_statements")),
                       exception_block=self.exception_block(_children(ctx, "exception_handler"), ctx))

    def exception_block(self, handlers: list, owner) -> n.ExceptionBlock | None:
        if not handlers:
            return None
        first, last = handlers[0], handlers[-1]
        span = Span(self.file, first.start.line, first.start.column + 1, last.stop.line,
                    last.stop.column + len(last.stop.text))
        return n.ExceptionBlock(span=span, handlers=[
            n.ExceptionHandler(span=self.span(h), exceptions=[self.name_of(e) for e in _children(h, "exception_name")],
                               body=self.statements(_child(h, "seq_of_statements")))
            for h in handlers])

    def statements(self, seq) -> list[n.Statement]:
        out: list[n.Statement] = []
        if seq is None:
            return out
        label = None
        for c in _kids(seq):
            if isinstance(c, TerminalNode):
                continue
            r = rule_name(c)
            if r == "label_declaration":
                if label is not None:  # two labels in a row: keep the first as its own no-op marker
                    out.append(n.NullStatement(span=self.span(c), label=label,
                                               disposition=Disposition.DELIBERATELY_SUPPRESSED))
                label = canon_id(self.src(_child(c, "label_name")))
                continue
            if r == "pragma_declaration":
                self.note(Severity.INFO, "pragma", "statement-level pragma ignored", c)
                continue
            if r == "selection_directive":
                stmt = self.fallback(c, "conditional_compilation",
                                     "conditional compilation preserved; all branches kept, none selected",
                                     Disposition.PRESERVED)
            else:
                stmt = self.statement(c)
            if label is not None:
                stmt.label = label
                label = None
            out.append(stmt)
        if label is not None:  # trailing label (GOTO target at end of block)
            out.append(n.NullStatement(span=self.span(seq), label=label,
                                       disposition=Disposition.DELIBERATELY_SUPPRESSED))
        return out

    def statement(self, ctx) -> n.Statement:
        inner = ctx.getChild(0)
        r = rule_name(inner)
        try:
            handler = getattr(self, "st_" + r, None)
            if handler is None:
                return self.fallback(inner, r, f"statement kind '{r}' is not translated in the MVP",
                                     Disposition.PRESERVED)
            return handler(inner)
        except Exception as exc:  # builder defect: never lose the statement
            self.note(Severity.ERROR, r, f"AST builder error: {type(exc).__name__}: {exc}", inner)
            return n.FallbackNode(span=self.span(inner), construct=r, reason=f"AST builder error: {exc}",
                                  raw_snippet=self.src(inner), disposition=Disposition.FAILED_FALLBACK)

    def fallback(self, ctx, construct: str, reason: str, disposition: Disposition) -> n.FallbackNode:
        self.note(Severity.WARNING, construct, reason, ctx)
        return n.FallbackNode(span=self.span(ctx), construct=construct, reason=reason,
                              raw_snippet=self.src(ctx), disposition=disposition)

    def st_body(self, ctx) -> n.Block:
        return self.body(ctx)

    def st_block(self, ctx) -> n.Block:
        unit_like = n.ProgramUnit(span=self.span(ctx), unit_id="", kind="BLOCK", name="", source_name="")
        self._declarations(unit_like, _children(ctx, "declare_spec"))
        block = self.body(_child(ctx, "body"))
        block.span = self.span(ctx)
        block.declarations = unit_like.declarations
        if unit_like.nested_units:
            self.note(Severity.WARNING, "nested_unit_in_block",
                      "subprogram declared inside an inner DECLARE block is not extracted", ctx)
        return block

    def st_assignment_statement(self, ctx) -> n.Statement:
        target_ctx = _child(ctx, "general_element") or _child(ctx, "bind_variable")
        return n.Assignment(span=self.span(ctx), target=self.expr(target_ctx),
                            value=self.expr(_child(ctx, "expression")))

    def st_null_statement(self, ctx) -> n.Statement:
        sp = self.span(ctx)
        repair = self.repairs.get((sp.line_start, sp.col_start))
        if repair is not None:
            reason = f"syntax error ({repair.error.message}); statement preserved verbatim"
            self.issues.add(Severity.ERROR, Stage.PARSER, "syntax_error", reason, unit_id=self._unit_id,
                            location=Span(self.file, repair.line_start, repair.col_start, repair.line_end,
                                          repair.col_end), raw_snippet=repair.raw_text)
            return n.FallbackNode(span=Span(self.file, repair.line_start, repair.col_start, repair.line_end,
                                            repair.col_end),
                                  construct="syntax_error", reason=reason, raw_snippet=repair.raw_text,
                                  disposition=Disposition.FAILED_FALLBACK)
        return n.NullStatement(span=sp)

    def st_if_statement(self, ctx) -> n.Statement:
        branches = [(self.expr(_child(ctx, "condition")), self.statements(_child(ctx, "seq_of_statements")))]
        for part in _children(ctx, "elsif_part"):
            branches.append((self.expr(_child(part, "condition")), self.statements(_child(part, "seq_of_statements"))))
        else_ctx = _child(ctx, "else_part")
        return n.IfStatement(span=self.span(ctx), branches=branches,
                             else_body=self.statements(_child(else_ctx, "seq_of_statements")) if else_ctx else None)

    def st_case_statement(self, ctx) -> n.Statement:
        inner = ctx.getChild(0)
        subject_ctx = _child(inner, "expression")
        whens = []
        for part in _kids(inner):
            if isinstance(part, TerminalNode) or not rule_name(part).endswith("_when_part_statement"):
                continue
            cond = _child(part, "expression") or _child(part, "condition")
            whens.append((self.expr(cond), self.statements(_child(part, "seq_of_statements"))))
        else_ctx = _child(inner, "case_else_part_statement")
        stmt = n.CaseStatement(span=self.span(ctx), subject=self.expr(subject_ctx) if subject_ctx else None,
                               whens=whens,
                               else_body=self.statements(_child(else_ctx, "seq_of_statements")) if else_ctx else None)
        label = _child(inner, "label_declaration")
        if label is not None:
            stmt.label = canon_id(self.src(_child(label, "label_name")))
        return stmt

    def st_loop_statement(self, ctx) -> n.Statement:
        body = self.statements(_child(ctx, "seq_of_statements"))
        label_ctx = _child(ctx, "label_declaration")
        label = canon_id(self.src(_child(label_ctx, "label_name"))) if label_ctx is not None else None
        toks = _tokens(ctx)
        param = _child(ctx, "cursor_loop_param")
        if param is not None:
            if _child(param, "index_name") is not None:
                return n.BoundedOrWhileLoop(
                    span=self.span(ctx), label=label, loop_kind="FOR_RANGE",
                    index=canon_id(self.src(_child(param, "index_name"))),
                    lower=self.expr(_child(param, "lower_bound").getChild(0)),
                    upper=self.expr(_child(param, "upper_bound").getChild(0)),
                    reverse="REVERSE" in _tokens(param), body=body)
            select = _child(param, "select_statement")
            cursor_ctx = _child(param, "cursor_name")
            cursor, args = self.cursor_ref(cursor_ctx, _child(param, "expressions_")) if cursor_ctx is not None                 else (None, [])
            return n.CursorLoop(
                span=self.span(ctx), label=label, record=canon_id(self.src(_child(param, "record_name"))),
                cursor=cursor, cursor_arguments=args,
                query=self.query_statement(select) if select is not None else None, body=body)
        if "WHILE" in toks:
            return n.BoundedOrWhileLoop(span=self.span(ctx), label=label, loop_kind="WHILE",
                                        condition=self.expr(_child(ctx, "condition")), body=body)
        return n.BoundedOrWhileLoop(span=self.span(ctx), label=label, loop_kind="BASIC", body=body)

    def cursor_ref(self, cursor_ctx, args_ctx=None) -> tuple[str, list[n.Expr]]:
        """Cursor name and actual parameters. `c(x)` may arrive either as cursor_name +
        expressions_, or folded into the cursor_name's general_element as call arguments."""
        args = [self.expr(e) for e in _children(args_ctx, "expression")] if args_ctx is not None else []
        inner = cursor_ctx.getChild(0)
        if not isinstance(inner, TerminalNode) and rule_name(inner) == "general_element":
            ref = self.general_element(inner)
            if isinstance(ref, n.FunctionExpression):
                return ref.name.canonical, [a.value for a in ref.arguments] + args
            if isinstance(ref, n.NameReference):
                return ref.name.canonical, args
        return self.name_of(cursor_ctx).canonical, args

    def _loop_control(self, ctx, control: str) -> n.Statement:
        label_ctx = _child(ctx, "label_name")
        cond = _child(ctx, "condition")
        return n.LoopControl(span=self.span(ctx), control=control,
                             target_label=canon_id(self.src(label_ctx)) if label_ctx is not None else None,
                             condition=self.expr(cond) if cond is not None else None)

    def st_exit_statement(self, ctx) -> n.Statement:
        return self._loop_control(ctx, "EXIT")

    def st_continue_statement(self, ctx) -> n.Statement:
        return self._loop_control(ctx, "CONTINUE")

    def st_goto_statement(self, ctx) -> n.Statement:
        return self.fallback(ctx, "goto", "GOTO is not translated in this version; shown as written", Disposition.PRESERVED)

    def st_pipe_row_statement(self, ctx) -> n.Statement:
        return self.fallback(ctx, "pipe_row", "PIPE ROW is not translated in this version; shown as written", Disposition.PRESERVED)

    def st_raise_statement(self, ctx) -> n.Statement:
        name_ctx = _child(ctx, "exception_name")
        return n.Raise(span=self.span(ctx), exception=self.name_of(name_ctx) if name_ctx is not None else None)

    def st_return_statement(self, ctx) -> n.Statement:
        e = _child(ctx, "expression")
        return n.Return(span=self.span(ctx), value=self.expr(e) if e is not None else None)

    def st_call_statement(self, ctx) -> n.Statement:
        names = _children(ctx, "routine_name")
        arg_lists = _children(ctx, "function_argument")
        if len(names) > 1 or len(arg_lists) > 1 or "INTO" in _tokens(ctx):
            # chained calls such as obj.method(x).other(y): kept verbatim
            return self.fallback(ctx, "chained_call", "chained or CALL ... INTO call kept verbatim",
                                 Disposition.PRESERVED)
        callee = self.name_of(names[0])
        args = self.arguments(arg_lists[0]) if arg_lists else []
        if callee.canonical in ("RAISE_APPLICATION_ERROR", "DBMS_STANDARD.RAISE_APPLICATION_ERROR"):
            positional = [a.value for a in args]
            return n.Raise(span=self.span(ctx), application_error=True,
                           error_code=positional[0] if positional else None,
                           message=positional[1] if len(positional) > 1 else None)
        call = n.CallStatement(span=self.span(ctx), callee=callee, arguments=args)
        if callee.parts and callee.parts[0] == "DBMS_SQL":
            sql = args[1].value if callee.canonical == "DBMS_SQL.PARSE" and len(args) > 1 else None
            return n.DynamicSql(span=call.span, kind="DBMS_SQL", sql_expression=sql, dbms_sql_call=call)
        return call

    def st_forall_statement(self, ctx) -> n.Statement:
        bounds = _child(ctx, "bounds_clause")
        btoks = _tokens(bounds)
        stmt = n.Forall(span=self.span(ctx), index=canon_id(self.src(_child(ctx, "index_name"))),
                        bounds="RANGE", save_exceptions="SAVE" in _tokens(ctx))
        if "INDICES" in btoks:
            stmt.bounds = "INDICES OF"
            stmt.collection = self.expr(_child(bounds, "general_element"))
        elif "VALUES" in btoks:
            stmt.bounds = "VALUES OF"
            stmt.collection = n.NameReference(span=self.span(_child(bounds, "index_name")),
                                              name=self.name_of(_child(bounds, "index_name")))
        else:
            stmt.lower = self.expr(_child(bounds, "lower_bound").getChild(0))
            stmt.upper = self.expr(_child(bounds, "upper_bound").getChild(0))
        dml = _child(ctx, "data_manipulation_language_statements")
        stmt.dml = self.dml(dml.getChild(0)) if dml is not None else self.st_execute_immediate(
            _child(ctx, "execute_immediate"))
        return stmt

    def st_sql_statement(self, ctx) -> n.Statement:
        inner = ctx.getChild(0)
        r = rule_name(inner)
        if r == "execute_immediate":
            return self.st_execute_immediate(inner)
        if r == "data_manipulation_language_statements":
            return self.dml(inner.getChild(0))
        if r == "cursor_manipulation_statements":
            return self.cursor_manipulation(inner.getChild(0))
        if r == "transaction_control_statements":
            return self.transaction(inner.getChild(0))
        if r == "collection_method_call":
            target = self.expr(_child(inner, "expression"))
            method = [t for t in _tokens(inner) if t not in (".", "(", ")", ",")][0]
            indexes = _children(inner, "expression")[1:]
            name = n.Name(span=self.span(inner), text=self.src(inner),
                          parts=(*getattr(getattr(target, "name", None), "parts", ("?",)), method))
            return n.CallStatement(span=self.span(inner), callee=name, resolution="collection_method",
                                   arguments=[n.Argument(span=self.span(e), name=None, value=self.expr(e))
                                              for e in indexes])
        return self.fallback(inner, r, f"SQL statement kind '{r}' is not translated", Disposition.PRESERVED)

    def st_execute_immediate(self, ctx) -> n.Statement:
        stmt = n.DynamicSql(span=self.span(ctx), kind="EXECUTE_IMMEDIATE",
                            sql_expression=self.expr(_child(ctx, "expression")))
        into = _child(ctx, "into_clause") or _child(_child(ctx, "dynamic_returning_clause") or ctx, "into_clause")
        if into is not None:
            stmt.into_targets = self.into_targets(into)
        using = _child(ctx, "using_clause")
        if using is not None:
            stmt.bind_arguments = self.using_elements(using)
        return stmt

    def using_elements(self, using) -> list[tuple[str, n.Expr]]:
        out = []
        for el in _children(using, "using_element"):
            toks = _tokens(el)
            mode = "IN OUT" if "IN" in toks and "OUT" in toks else ("OUT" if "OUT" in toks else "IN")
            target = _child(el, "expression") or _child(el, "assignable_element")
            out.append((mode, self.expr(target)))
        return out

    def cursor_manipulation(self, ctx) -> n.Statement:
        r = rule_name(ctx)
        span = self.span(ctx)
        if r == "close_statement":
            return n.CursorOperation(span=span, operation="CLOSE", cursor=self.name_of(_child(ctx, "cursor_name")).canonical)
        if r == "open_statement":
            cursor, args = self.cursor_ref(_child(ctx, "cursor_name"), _child(ctx, "expressions_"))
            return n.CursorOperation(span=span, operation="OPEN", cursor=cursor, arguments=args)
        if r == "fetch_statement":
            cursor = self.name_of(_child(ctx, "cursor_name")).canonical
            targets = [self.expr(v.getChild(0)) for v in _children(ctx, "variable_or_collection")]
            if "BULK" in _tokens(ctx):
                limit = None
                if "LIMIT" in _tokens(ctx):
                    kids = _kids(ctx)
                    pos = next(i for i, c in enumerate(kids) if isinstance(c, TerminalNode) and c.getText().upper() == "LIMIT")
                    limit_ctx = kids[pos + 1]
                    targets = targets[:-1] if rule_name(limit_ctx) == "variable_or_collection" else targets
                    limit = self.expr(limit_ctx.getChild(0)) if rule_name(limit_ctx) == "variable_or_collection" \
                        else n.Literal(span=self.span(limit_ctx), literal_type="number", value=self.src(limit_ctx))
                return n.BulkCollect(span=span, cursor=cursor, collections=targets, limit=limit)
            return n.CursorOperation(span=span, operation="FETCH", cursor=cursor, into_targets=targets)
        if r == "open_for_statement":
            cursor = self.src(_child(ctx, "variable_name"))
            select = _child(ctx, "select_statement")
            using = _child(ctx, "using_clause")
            if select is not None:
                stmt = n.CursorOperation(span=span, operation="OPEN", cursor=canon_id(cursor))
                stmt_query = self.query_statement(select)
                return n.DmlStatement(span=span, operation="OPEN_FOR_QUERY", query=stmt_query, cursor=canon_id(cursor),
                                      disposition=self._dml_disposition(stmt_query.preserved_features)) \
                    if stmt_query else stmt
            return n.DynamicSql(span=span, kind="OPEN_FOR", cursor=canon_id(cursor),
                                sql_expression=self.expr(_child(ctx, "expression")),
                                bind_arguments=self.using_elements(using) if using is not None else [])
        return self.fallback(ctx, r, "cursor statement not modelled", Disposition.PRESERVED)

    def transaction(self, ctx) -> n.Statement:
        r = rule_name(ctx)
        span = self.span(ctx)
        if r == "commit_statement":
            return n.TransactionControl(span=span, operation="COMMIT")
        if r == "rollback_statement":
            sp = _child(ctx, "savepoint_name")
            return n.TransactionControl(span=span, operation="ROLLBACK",
                                        savepoint=canon_id(self.src(sp)) if sp is not None else None)
        if r == "savepoint_statement":
            return n.TransactionControl(span=span, operation="SAVEPOINT",
                                        savepoint=canon_id(self.src(_child(ctx, "savepoint_name"))))
        return self.fallback(ctx, r, "transaction statement not modelled (e.g. SET TRANSACTION)",
                             Disposition.PRESERVED)

    # ------------------------------------------------------------------ DML
    @staticmethod
    def _dml_disposition(features) -> Disposition:
        return Disposition.PRESERVED if features else Disposition.TRANSLATED

    def dml(self, ctx) -> n.Statement:
        r = rule_name(ctx)
        self._features.append(set())
        try:
            for rule, feature in PRESERVED_SQL_RULES.items():
                if _descendants(ctx, rule):
                    self._features[-1].add(feature)
            if r == "select_statement":
                query = self.query_statement(ctx)
                stmt = n.DmlStatement(span=self.span(ctx), operation="SELECT_INTO", query=query)
            elif r == "update_statement":
                stmt = self.update(ctx)
            elif r == "delete_statement":
                stmt = n.DmlStatement(span=self.span(ctx), operation="DELETE",
                                      target=self.table_ref(_child(ctx, "general_table_ref")),
                                      where=self.where(_child(ctx, "where_clause")))
                self._returning(stmt, _child(ctx, "static_returning_clause"))
            elif r == "insert_statement":
                stmt = self.insert(ctx)
            elif r == "merge_statement":
                stmt = self.merge(ctx)
            else:
                return self.fallback(ctx, r, f"'{r}' is not translated in the MVP", Disposition.PRESERVED)
            if isinstance(stmt, n.FallbackNode):
                return stmt
            features = sorted(self._features[-1])
        finally:
            self._features.pop()
        if stmt.query is not None:
            stmt.query.preserved_features = sorted(set(stmt.query.preserved_features) | set(features))
        if features:
            stmt.disposition = Disposition.PRESERVED
            self.note(Severity.WARNING, "preserved_sql",
                      f"SQL shape preserved verbatim: {', '.join(features)}", ctx)
        return stmt

    def update(self, ctx) -> n.DmlStatement:
        stmt = n.DmlStatement(span=self.span(ctx), operation="UPDATE",
                              target=self.table_ref(_child(ctx, "general_table_ref")),
                              where=self.where(_child(ctx, "where_clause")))
        set_clause = _child(ctx, "update_set_clause")
        for item in _children(set_clause, "column_based_update_set_clause"):
            col = _child(item, "column_name")
            if col is not None:
                stmt.assignments.append((self.name_of(col).canonical, self.expr(_child(item, "expression"))))
            else:
                cols = self.src(_child(item, "paren_column_list"))
                stmt.assignments.append((cols, self.subquery_expr(_child(item, "subquery"))))
        if "VALUE" in _tokens(set_clause):
            stmt.assignments.append(("VALUE(...)", self.raw(set_clause, "update_set_value")))
        self._returning(stmt, _child(ctx, "static_returning_clause"))
        return stmt

    def insert(self, ctx) -> n.Statement:
        single = _child(ctx, "single_table_insert")
        if single is None:
            return self.fallback(ctx, "multi_table_insert", "INSERT ALL/FIRST is preserved in the MVP",
                                 Disposition.PRESERVED)
        into = _child(single, "insert_into_clause")
        stmt = n.DmlStatement(span=self.span(ctx), operation="INSERT",
                              target=self.table_ref(_child(into, "general_table_ref")))
        cols = _child(into, "paren_column_list")
        if cols is not None:
            stmt.columns = [canon_id(self.src(c)) for c in _descendants(cols, "column_name")]
        values = _child(single, "values_clause")
        if values is not None:
            exprs = _child(values, "expressions_")
            if exprs is not None and len(_children(values, "expressions_")) == 1:
                stmt.values = [self.expr(e) for e in _children(exprs, "expression")]
            else:
                stmt.values = [self.raw(values, "values_clause")]
            self._returning(stmt, _child(single, "static_returning_clause"))
        else:
            stmt.query = self.query_statement(_child(single, "select_statement"))
        return stmt

    def merge(self, ctx) -> n.DmlStatement:
        views = _children(ctx, "selected_tableview")
        stmt = n.DmlStatement(span=self.span(ctx), operation="MERGE", target=self.selected_tableview(views[0]),
                              merge_source=self.selected_tableview(views[1]),
                              merge_condition=self.expr(_child(ctx, "condition")))
        if isinstance(stmt.merge_source, n.SubquerySource):
            stmt.query = stmt.merge_source.query
        upd = _child(ctx, "merge_update_clause")
        if upd is not None:
            for el in _children(upd, "merge_element"):
                stmt.assignments.append((self.name_of(_child(el, "column_name")).canonical,
                                         self.expr(_child(el, "expression"))))
            stmt.where = self.where(_child(upd, "where_clause"))
            if _child(upd, "merge_update_delete_part") is not None:
                self.note(Severity.INFO, "merge_delete", "MERGE ... DELETE WHERE clause kept verbatim",
                          _child(upd, "merge_update_delete_part"))
        ins = _child(ctx, "merge_insert_clause")
        if ins is not None:
            cols = _child(ins, "paren_column_list")
            if cols is not None:
                stmt.merge_insert_columns = [canon_id(self.src(c)) for c in _descendants(cols, "column_name")]
            values = _child(ins, "values_clause")
            exprs = _child(values, "expressions_") if values is not None else None
            stmt.merge_insert_values = [self.expr(e) for e in _children(exprs, "expression")] if exprs else []
        return stmt

    def _returning(self, stmt: n.DmlStatement, ctx) -> None:
        if ctx is None:
            return
        exprs = _child(ctx, "expressions_")
        stmt.returning = [self.expr(e) for e in _children(exprs, "expression")] if exprs else []
        stmt.returning_into = self.into_targets(_child(ctx, "into_clause"))

    def into_targets(self, ctx) -> list[n.Expr]:
        if ctx is None:
            return []
        return [self.expr(c) for c in _kids(ctx)
                if not isinstance(c, TerminalNode) and rule_name(c) in ("general_element", "bind_variable")]

    def where(self, ctx) -> n.Expr | None:
        if ctx is None:
            return None
        cond = _child(ctx, "condition")
        if cond is None:  # WHERE CURRENT OF cursor
            return self.raw(ctx, "where_current_of")
        return self.expr(cond)

    # ------------------------------------------------------------------ queries
    def query_statement(self, select_ctx) -> n.QueryExpression:
        """select_statement -> QueryExpression (subquery + trailing ORDER BY / FOR UPDATE)."""
        sub = _child(_child(select_ctx, "select_only_statement"), "subquery")
        query = self.subquery(sub)
        order = _child(select_ctx, "order_by_clause")
        if order is not None:
            query.order_by.extend(self.order_by(order))
        if _child(select_ctx, "for_update_clause") is not None:
            query.for_update = True
        query.span = self.span(select_ctx)
        query.raw_text = self.src(select_ctx)
        return query

    def subquery(self, ctx) -> n.QueryExpression:
        with_ctx = _child(ctx, "with_clause")
        ctes: list[n.CommonTableExpression] = []
        self._cte_scopes.append(set())
        try:
            if with_ctx is not None:
                for f in _descendants(with_ctx, "subquery_factoring_clause"):
                    cte_name = canon_id(self.src(_child(f, "query_name")))
                    self._cte_scopes[-1].add(cte_name)
                    inner = _child(f, "subquery_no_with") or _child(f, "subquery")
                    ctes.append(n.CommonTableExpression(span=self.span(f), name=cte_name,
                                                        query=self.subquery(inner)))
                if _child(with_ctx, "function_body") or _child(with_ctx, "procedure_body"):
                    self.note(Severity.WARNING, "with_function", "WITH FUNCTION/PROCEDURE kept verbatim", with_ctx)
            basics = _child(ctx, "subquery_basic_elements")
            query = self.basic_elements(basics)
            query.ctes = ctes + query.ctes
            for part in _children(ctx, "subquery_operation_part"):
                op = " ".join(t for t in _tokens(part))
                query.set_operations.append((op, self.basic_elements(_child(part, "subquery_basic_elements"))))
        finally:
            self._cte_scopes.pop()
        query.span = self.span(ctx)
        query.raw_text = self.src(ctx)
        return query

    def basic_elements(self, ctx) -> n.QueryExpression:
        block = _child(ctx, "query_block")
        if block is not None:
            return self.query_block(block)
        inner = _child(ctx, "subquery_no_with") or _child(ctx, "subquery")
        q = self.subquery(inner) if inner is not None else n.QueryExpression(span=self.span(ctx))
        q.raw_text = self.src(ctx)
        return q

    def query_block(self, ctx) -> n.QueryExpression:
        toks = _tokens(ctx)
        q = n.QueryExpression(span=self.span(ctx), distinct="DISTINCT" in toks or "UNIQUE" in toks,
                              raw_text=self.src(ctx))
        selected = _child(ctx, "selected_list")
        if selected is not None:
            if "*" in _tokens(selected):
                q.select_list.append(n.SelectItem(span=self.span(selected), expression=None, star_qualifier=""))
            for el in _children(selected, "select_list_elements"):
                q.select_list.append(self.select_item(el))
        into = _child(ctx, "into_clause")
        if into is not None:
            q.into_targets = self.into_targets(into)
            q.bulk_collect = "BULK" in _tokens(into)
        from_ctx = _child(ctx, "from_clause")
        if from_ctx is not None:
            for ref in _children(_child(from_ctx, "table_ref_list"), "table_ref"):
                self.table_ref_into(q, ref)
        q.where = self.where(_child(ctx, "where_clause"))
        for g in _children(ctx, "group_by_clause"):
            for el in _children(g, "group_by_elements"):
                e = _child(el, "expression")
                q.group_by.append(self.expr(e) if e is not None else self.raw(el, "grouping_sets"))
            having = _child(g, "having_clause")
            if having is not None:
                q.having = self.expr(_child(having, "condition"))
        order = _child(ctx, "order_by_clause")
        if order is not None:
            q.order_by = self.order_by(order)
        return q

    def select_item(self, ctx) -> n.SelectItem:
        tv = _child(ctx, "tableview_name")
        if tv is not None:
            return n.SelectItem(span=self.span(ctx), expression=None, star_qualifier=self.name_of(tv).canonical)
        alias = _child(ctx, "column_alias")
        alias_text = None
        if alias is not None:
            id_ctx = _child(alias, "identifier") or _child(alias, "quoted_string")
            alias_text = canon_id(self.src(id_ctx)) if id_ctx is not None else None
        return n.SelectItem(span=self.span(ctx), expression=self.expr(_child(ctx, "expression")), alias=alias_text)

    def order_by(self, ctx) -> list[n.OrderItem]:
        items = []
        for el in _children(ctx, "order_by_elements"):
            toks = _tokens(el)
            direction = "DESC" if "DESC" in toks else ("ASC" if "ASC" in toks else None)
            nulls = ("FIRST" if "FIRST" in toks else "LAST") if "NULLS" in toks else None
            items.append(n.OrderItem(span=self.span(el), expression=self.expr(_child(el, "expression")),
                                     direction=direction, nulls=nulls))
        return items

    def table_ref_into(self, q: n.QueryExpression, ref) -> None:
        aux = _child(ref, "table_ref_aux")
        q.sources.append(self.table_ref_aux(aux))
        for j in _children(ref, "join_clause"):
            q.joins.append(self.join(j))

    def table_ref_aux(self, aux) -> n.SourceT:
        internal = aux.getChild(0)
        alias_ctx = _child(aux, "table_alias")
        alias = canon_id(self.src(alias_ctx)) if alias_ctx is not None else None
        dml_expr = _child(internal, "dml_table_expression_clause")
        if dml_expr is not None:
            src = self.dml_table_expression(dml_expr)
        else:
            inner_ref = _child(internal, "table_ref")
            if inner_ref is not None:
                # '(' table_ref ... ')': a parenthesised join. Modelled as a source-only
                # query so its relations and join conditions stay in the AST.
                q = n.QueryExpression(span=self.span(internal), raw_text=self.src(internal))
                self.table_ref_into(q, inner_ref)
                if _children(internal, "subquery_operation_part") and self._features:
                    self._features[-1].add("set_operator")
                src = n.SubquerySource(span=self.span(internal), query=q)
            else:
                src = n.RawSource(span=self.span(internal), text=self.src(internal))
        src.alias = alias
        return src

    def dml_table_expression(self, ctx) -> n.SourceT:
        tv = _child(ctx, "tableview_name")
        if tv is not None and not _child(ctx, "select_statement"):
            name = self.name_of(tv)
            is_cte = len(name.parts) == 1 and any(name.parts[0] in s for s in self._cte_scopes)
            return n.RelationReference(span=self.span(tv), name=name, is_cte=is_cte)
        select = _child(ctx, "select_statement")
        if select is not None:
            return n.SubquerySource(span=self.span(ctx), query=self.nested_query(select))
        return n.RawSource(span=self.span(ctx), text=self.src(ctx))

    def table_ref(self, general_table_ref) -> n.SourceT:
        """DML target: general_table_ref -> source with alias."""
        dml_expr = _descendants(general_table_ref, "dml_table_expression_clause")
        src = self.dml_table_expression(dml_expr[0]) if dml_expr else n.RawSource(
            span=self.span(general_table_ref), text=self.src(general_table_ref))
        alias_ctx = _child(general_table_ref, "table_alias")
        src.alias = canon_id(self.src(alias_ctx)) if alias_ctx is not None else None
        return src

    def selected_tableview(self, ctx) -> n.SourceT:
        alias_ctx = _child(ctx, "table_alias")
        alias = canon_id(self.src(alias_ctx)) if alias_ctx is not None else None
        tv = _child(ctx, "tableview_name")
        select = _child(ctx, "select_statement")
        if tv is not None:
            src: n.SourceT = n.RelationReference(span=self.span(tv), name=self.name_of(tv))
        elif select is not None:
            src = n.SubquerySource(span=self.span(ctx), query=self.nested_query(select))
        else:
            src = n.RawSource(span=self.span(ctx), text=self.src(ctx))
        src.alias = alias
        return src

    def join(self, ctx) -> n.Join:
        toks = _tokens(ctx)
        outer = _child(ctx, "outer_join_type")
        if "APPLY" in toks:
            jtype = f"{toks[0]} APPLY"
        elif outer is not None:
            words = _tokens(outer)
            jtype = f"{words[0]} OUTER"
        elif "CROSS" in toks:
            jtype = "CROSS"
        elif "NATURAL" in toks:
            jtype = "NATURAL"
        else:
            jtype = "INNER"
        on = _child(ctx, "join_on_part")
        using = _child(ctx, "join_using_part")
        return n.Join(span=self.span(ctx), join_type=jtype, source=self.table_ref_aux(_child(ctx, "table_ref_aux")),
                      condition=self.expr(_child(on, "condition")) if on is not None else None,
                      using_columns=[canon_id(self.src(c)) for c in _descendants(using, "column_name")] if using else [])

    def nested_query(self, select_or_subquery) -> n.QueryExpression:
        self._query_depth += 1
        try:
            if self._query_depth >= 2 and self._features:
                self._features[-1].add("deep_subquery")
            if rule_name(select_or_subquery) == "select_statement":
                return self.query_statement(select_or_subquery)
            return self.subquery(select_or_subquery)
        finally:
            self._query_depth -= 1

    def subquery_expr(self, sub_ctx) -> n.SubqueryExpression:
        q = self.nested_query(sub_ctx)
        return n.SubqueryExpression(span=self.span(sub_ctx), query=q, depth=self._query_depth + 1)

    # ------------------------------------------------------------------ expressions
    def raw(self, ctx, construct: str) -> n.RawExpression:
        return n.RawExpression(span=self.span(ctx), text=self.src(ctx), construct=construct)

    def arguments(self, fa_ctx) -> list[n.Argument]:
        out = []
        for a in _children(fa_ctx, "argument"):
            name_ctx = _child(a, "identifier")
            out.append(n.Argument(span=self.span(a), name=canon_id(self.src(name_ctx)) if name_ctx is not None else None,
                                  value=self.expr(_child(a, "expression"))))
        return out

    def expr(self, ctx) -> n.Expr:
        if ctx is None:
            raise ValueError("missing expression")
        if isinstance(ctx, TerminalNode):
            return self.raw_terminal(ctx)
        r = rule_name(ctx)
        handler = getattr(self, "ex_" + r, None)
        if handler is not None:
            return handler(ctx)
        rule_kids = [c for c in _kids(ctx) if not isinstance(c, TerminalNode)]
        if len(rule_kids) == 1 and len(_kids(ctx)) == 1:
            return self.expr(rule_kids[0])
        self.note(Severity.INFO, r, "expression form not modelled; shown verbatim", ctx)
        return self.raw(ctx, r)

    def raw_terminal(self, node) -> n.Expr:
        return n.RawExpression(span=self.span(node), text=node.getText(), construct="token")

    def ex_expression(self, ctx):
        inner = ctx.getChild(0)
        if rule_name(inner) == "cursor_expression":
            return self.raw(inner, "cursor_expression")
        return self.expr(inner)

    def ex_condition(self, ctx):
        e = _child(ctx, "expression")
        return self.expr(e) if e is not None else self.raw(ctx, "json_equal")

    def ex_logical_expression(self, ctx):
        kids = _kids(ctx)
        if len(kids) == 1:
            return self.expr(kids[0])
        return n.BooleanExpression(span=self.span(ctx), operator=kids[1].getText().upper(),
                                   left=self.expr(kids[0]), right=self.expr(kids[2]))

    def ex_unary_logical_expression(self, ctx):
        inner = self.expr(_child(ctx, "multiset_expression"))
        op = _child(ctx, "unary_logical_operation")
        if op is not None:
            negated = "NOT" in _tokens(op)
            logical = _child(op, "logical_operation")
            ltoks = _tokens(logical)
            if ltoks == ["NULL"]:
                inner = n.ComparisonExpression(span=self.span(ctx), operator="IS NOT NULL" if negated else "IS NULL",
                                               left=inner)
            else:
                inner = n.RawExpression(span=self.span(ctx), text=self.src(ctx), construct="is_" + "_".join(ltoks).lower())
        if _tokens(ctx)[:1] == ["NOT"]:
            return n.UnaryExpression(span=self.span(ctx), operator="NOT", operand=inner)
        return inner

    def ex_multiset_expression(self, ctx):
        if len(_kids(ctx)) == 1:
            return self.expr(ctx.getChild(0))
        return self.raw(ctx, "multiset_expression")

    def ex_relational_expression(self, ctx):
        kids = _kids(ctx)
        if len(kids) == 1:
            return self.expr(kids[0])
        rel_op = _child(ctx, "relational_operator")
        if rel_op is not None:
            op = "".join(t.getText() for t in _kids(rel_op))
            op = {"!=": "<>", "^=": "<>"}.get(op, op)
            rels = _children(ctx, "relational_expression")
            return n.ComparisonExpression(span=self.span(ctx), operator=op, left=self.expr(rels[0]),
                                          right=[self.expr(rels[1])])
        negated = "NOT" in _tokens(ctx)
        return n.ComparisonExpression(span=self.span(ctx), operator="NOT IN" if negated else "IN",
                                      left=self.expr(_child(ctx, "relational_expression")),
                                      right=self.in_elements(_child(ctx, "in_elements")))

    def in_elements(self, ctx) -> list[n.Expr]:
        sub = _child(ctx, "subquery")
        if sub is not None:
            return [self.subquery_expr(sub)]
        concats = _children(ctx, "concatenation")
        if concats:
            return [self.expr(c) for c in concats]
        return [self.expr(c) for c in _kids(ctx) if not isinstance(c, TerminalNode)]

    def ex_compound_expression(self, ctx):
        concats = _children(ctx, "concatenation")
        left = self.expr(concats[0])
        toks = _tokens(ctx)
        if len(_kids(ctx)) == 1:
            return left
        negated = "NOT" in toks
        if "IN" in toks:
            return n.ComparisonExpression(span=self.span(ctx), operator="NOT IN" if negated else "IN", left=left,
                                          right=self.in_elements(_child(ctx, "in_elements")))
        if "BETWEEN" in toks:
            between = _children(_child(ctx, "between_elements"), "concatenation")
            return n.ComparisonExpression(span=self.span(ctx), operator="NOT BETWEEN" if negated else "BETWEEN",
                                          left=left, right=[self.expr(b) for b in between])
        like = next(t for t in toks if t.startswith("LIKE"))
        right = [self.expr(concats[1])]
        if "ESCAPE" in toks:
            right.append(self.expr(concats[2]))
        return n.ComparisonExpression(span=self.span(ctx), operator=("NOT " if negated else "") + like,
                                      left=left, right=right)

    def ex_concatenation(self, ctx):
        kids = _kids(ctx)
        if len(kids) == 1:
            return self.expr(kids[0])
        concats = _children(ctx, "concatenation")
        if len(concats) == 2:
            op_tokens = [k.getText().upper() for k in kids if isinstance(k, TerminalNode)]
            op = "".join(op_tokens)
            if op in ("**", "*", "/", "MOD", "+", "-", "||"):
                return n.BinaryExpression(span=self.span(ctx), operator=op, left=self.expr(concats[0]),
                                          right=self.expr(concats[1]))
        return self.raw(ctx, "concatenation_" + "_".join(k.getText().lower() for k in kids
                                                         if isinstance(k, TerminalNode))[:30])

    def ex_model_expression(self, ctx):
        kids = _kids(ctx)
        unary = _child(ctx, "unary_expression")
        if _child(ctx, "model_expression_element") is not None:
            return self.raw(ctx, "model_expression")
        inner = self.expr(unary)
        if isinstance(kids[0], TerminalNode) and kids[0].getText() in "+-":
            sign = kids[0].getText()
            if isinstance(inner, n.Literal) and inner.literal_type == "number" and sign == "-":
                return n.Literal(span=self.span(ctx), literal_type="number", value="-" + inner.value)
            return n.UnaryExpression(span=self.span(ctx), operator=sign, operand=inner)
        return inner

    def ex_unary_expression(self, ctx):
        kids = _kids(ctx)
        core = _child(ctx, "unary_expression_core")
        first = kids[0].getText().upper() if isinstance(kids[0], TerminalNode) else None
        if first == "PRIOR":
            return n.UnaryExpression(span=self.span(ctx), operator="PRIOR", operand=self.expr(core))
        if first in ("CONNECT_BY_ROOT", "NEW", "OLD"):
            return self.raw(ctx, first.lower())
        if len(kids) == 1:
            return self.expr(core)
        # collection method: x.COUNT / x.FIRST / x.LAST / x.LIMIT / x.EXISTS(i) / x.NEXT(i) / x.PRIOR(i)
        base = self.expr(core)
        method = kids[2].getText().upper()
        base_parts = base.name.parts if isinstance(base, n.NameReference) else ("?",)
        name = n.Name(span=self.span(ctx), text=self.src(ctx), parts=(*base_parts, method))
        index = _child(ctx, "expression")
        if index is None:
            return n.NameReference(span=self.span(ctx), name=name, classification="collection_method")
        return n.FunctionExpression(span=self.span(ctx), name=name, resolution="collection_method",
                                    arguments=[n.Argument(span=self.span(index), name=None, value=self.expr(index))])

    def ex_unary_expression_core(self, ctx):
        inner = ctx.getChild(0)
        r = rule_name(inner)
        if r == "selection_directive_expression":
            self.note(Severity.WARNING, "conditional_compilation",
                      "conditional compilation inside an expression shown verbatim", inner)
            return self.raw(inner, "conditional_compilation_expression")
        return self.expr(inner)

    def ex_quantified_expression(self, ctx):
        toks = _tokens(ctx)
        select = _child(ctx, "select_only_statement")
        if toks[0] == "EXISTS" and select is not None:
            sub = _child(select, "subquery")
            return n.UnaryExpression(span=self.span(ctx), operator="EXISTS", operand=self.subquery_expr(sub))
        return self.raw(ctx, "quantified_" + toks[0].lower())

    def ex_case_expression(self, ctx):
        inner = ctx.getChild(0)
        subject = _child(inner, "expression")
        whens = []
        for part in _kids(inner):
            if isinstance(part, TerminalNode) or not rule_name(part).endswith("_when_part_expression"):
                continue
            exprs = [c for c in _kids(part) if not isinstance(c, TerminalNode)]
            whens.append((self.expr(exprs[0]), self.expr(exprs[1])))
        else_ctx = _child(inner, "case_else_part_expression")
        else_value = None
        if else_ctx is not None:
            e = [c for c in _kids(else_ctx) if not isinstance(c, TerminalNode)]
            else_value = self.expr(e[0]) if e else None
        return n.CaseExpression(span=self.span(ctx), subject=self.expr(subject) if subject is not None else None,
                                whens=whens, else_value=else_value)

    def ex_atom(self, ctx):
        kids = _kids(ctx)
        first = kids[0]
        if isinstance(first, TerminalNode) and first.getText() == "(":
            sub = _child(ctx, "subquery")
            if sub is not None:
                if _children(ctx, "subquery_operation_part"):
                    if self._features:
                        self._features[-1].add("set_operator")
                return self.subquery_expr(sub)
            e = _child(ctx, "expression")
            if e is not None and len(kids) == 3:
                inner = self.expr(e)
                inner.parenthesized = True
                return inner
            return self.raw(ctx, "expression_list")
        r = rule_name(first)
        if r == "general_element":
            ge = self.general_element(first)
            if _child(ctx, "outer_join_sign") is not None and isinstance(ge, n.NameReference):
                ge.outer_join = True
                ge.span = self.span(ctx)
            return ge
        return self.expr(first)

    def ex_bind_variable(self, ctx):
        return n.BindVariable(span=self.span(ctx), text=self.src(ctx))

    def ex_constant(self, ctx):
        toks = _tokens(ctx)
        text = self.src(ctx)
        if _child(ctx, "numeric") is not None:
            kind = "number"
        elif _child(ctx, "quoted_string") is not None and not toks:
            kind = "string"
        elif toks[:1] == ["NULL"]:
            kind = "null"
        elif toks[:1] in (["TRUE"], ["FALSE"]):
            kind = "boolean"
        elif toks[:1] == ["DATE"]:
            kind = "date"
        elif toks[:1] == ["TIMESTAMP"]:
            kind = "timestamp"
        elif toks[:1] == ["INTERVAL"]:
            kind = "interval"
        else:
            kind = "keyword"
        return n.Literal(span=self.span(ctx), literal_type=kind, value=text)

    def ex_inquiry_directive(self, ctx):
        return self.raw(ctx, "inquiry_directive")

    def ex_general_element(self, ctx):
        return self.general_element(ctx)

    def general_element(self, ctx) -> n.Expr:
        """Flatten a.b(c).d ... into parts; the last part may carry arguments."""
        parts: list = []
        stack = [ctx]
        paren = False
        while stack:
            node = stack.pop()
            if rule_name(node) == "general_element":
                rule_kids = [c for c in _kids(node) if not isinstance(c, TerminalNode)]
                if _tokens(node)[:1] == ["("]:
                    paren = True
                stack.extend(reversed(rule_kids))
            elif rule_name(node) == "general_element_part":
                parts.append(node)
        with_args = [i for i, p in enumerate(parts) if _child(p, "function_argument") is not None]
        names = []
        for p in parts:
            names.append(canon_id(self.src(_child(p, "id_expression"))))
        name = n.Name(span=self.span(ctx), text=self.src(ctx), parts=tuple(names))
        if not with_args:
            return n.NameReference(span=self.span(ctx), name=name, parenthesized=paren)
        if with_args != [len(parts) - 1] or len(_children(parts[-1], "function_argument")) > 1:
            # e.g. v_tab(i).field or f(x)(y): keep verbatim, but keep inner calls visible
            raw = self.raw(ctx, "indexed_or_chained_element")
            return raw
        return n.FunctionExpression(span=self.span(ctx), name=name, parenthesized=paren,
                                    arguments=self.arguments(_child(parts[-1], "function_argument")))

    def ex_standard_function(self, ctx):
        inner = ctx.getChild(0)
        r = rule_name(inner)
        if r == "numeric_function_wrapper":
            if len(_kids(inner)) > 1:
                return self.raw(inner, "numeric_function_for_loop")
            inner = inner.getChild(0)
        elif r == "json_function":
            return self.raw(inner, "json_function")
        return self.builtin_function(inner)

    def builtin_function(self, ctx) -> n.Expr:
        kids = _kids(ctx)
        toks = _tokens(ctx)
        # cursor%FOUND / %NOTFOUND / %ROWCOUNT / %ISOPEN
        cur = _child(ctx, "cursor_name")
        if cur is not None and toks and toks[-1].startswith("%"):
            return n.CursorAttribute(span=self.span(ctx), cursor=self.name_of(cur).canonical, attribute=toks[-1][1:])
        if _child(ctx, "over_clause") is not None or _child(ctx, "keep_clause") is not None \
                or _child(ctx, "within_or_over_part") is not None:
            if self._features:
                self._features[-1].add("analytic")
            return self.raw(ctx, "analytic_function")
        name_node = kids[0]
        if isinstance(name_node, TerminalNode):
            fname = name_node.getText().upper()
        else:
            fname = canon_id(self.src(name_node)) if rule_name(name_node) == "regular_id" else None
        allowed = {"(", ")", ","}
        # A bare whole number in the call (ROUND(x, 2): the grammar's UNSIGNED_INTEGER) is an ordinary
        # number argument; before, it made the whole call raw text.
        extra = [t for t in toks[1:] if t not in allowed and not t.isdigit()]
        # COUNT(DISTINCT x) and the other aggregates with DISTINCT/ALL; before, the call was raw text.
        quantifier = fname in ("COUNT", "SUM", "AVG", "MIN", "MAX") and extra in (["DISTINCT"], ["UNIQUE"], ["ALL"])
        distinct = quantifier and extra != ["ALL"]
        if quantifier:
            extra = []
        if fname is None or extra and extra != ["*"]:
            return self.raw(ctx, (fname or rule_name(ctx)).lower())
        arg_ctxs = []
        for c in kids[1:]:
            if isinstance(c, TerminalNode):
                if c.getText() == "*" or c.getText().isdigit():
                    arg_ctxs.append(c)
                continue
            r = rule_name(c)
            if r == "expressions_":
                arg_ctxs.extend(_children(c, "expression"))
            elif r in ("function_argument", "function_argument_modeling", "function_argument_analytic"):
                return n.FunctionExpression(span=self.span(ctx), name=self._builtin_name(name_node, fname),
                                            arguments=self.arguments(c))
            else:
                arg_ctxs.append(c)
        args = []
        for a in arg_ctxs:
            if isinstance(a, TerminalNode) and a.getText().isdigit():
                args.append(n.Argument(span=self.span(a), name=None,
                                       value=n.Literal(span=self.span(a), literal_type="number", value=a.getText())))
            elif isinstance(a, TerminalNode):
                args.append(n.Argument(span=self.span(a), name=None,
                                       value=n.RawExpression(span=self.span(a), text="*", construct="star")))
            else:
                value = self.expr(a)
                args.append(n.Argument(span=self.span(a), name=None, value=value))
        return n.FunctionExpression(span=self.span(ctx), name=self._builtin_name(name_node, fname), arguments=args,
                                    distinct=distinct)

    def _builtin_name(self, node, fname: str) -> n.Name:
        return n.Name(span=self.span(node), text=self.src(node) if not isinstance(node, TerminalNode) else node.getText(),
                      parts=(fname,))

    def ex_numeric(self, ctx):
        return n.Literal(span=self.span(ctx), literal_type="number", value=self.src(ctx))

    def ex_quoted_string(self, ctx):
        return n.Literal(span=self.span(ctx), literal_type="string", value=self.src(ctx))

    def ex_table_element(self, ctx):
        return n.NameReference(span=self.span(ctx), name=self.name_of(ctx))

    def ex_variable_name(self, ctx):
        bv = _child(ctx, "bind_variable")
        if bv is not None:
            return self.ex_bind_variable(bv)
        return n.NameReference(span=self.span(ctx), name=self.name_of(ctx))

    def ex_assignable_element(self, ctx):
        return self.expr(ctx.getChild(0))


def _id_tokens(ctx) -> list:
    """The identifier tokens (regular_id / DELIMITED_ID) under a name-like rule, in order."""
    out = []
    stack = [ctx]
    while stack:
        node = stack.pop()
        if isinstance(node, TerminalNode):
            continue
        r = rule_name(node)
        if r in ("id_expression", "regular_id"):
            out.append(node)
            continue
        if r in ("char_set_name", "function_argument", "link_name"):
            continue  # arguments and db links are not part of the name
        stack.extend(reversed(_kids(node)))
    return out
