"""Reference resolution and read/write extraction.

One pass per program unit, using the lexical scopes of the symbol index:

* every NameReference gets a classification:
    parameter | variable | constant | loop_index | loop_record | cursor | record_field | sequence_value |
    package_member | collection_method | column | column_candidate | ambiguous | builtin | unresolved
  Inside SQL, `alias.col` is a `column`; an unqualified name that is also a
  declaration in scope is `ambiguous` (it could be a column of the same name);
  otherwise it is a `column_candidate`, linked to a relation only when
  its query level has exactly one base relation.
* every call (`CallStatement`, `FunctionExpression`) gets a resolution:
    resolved_internal | builtin | not_in_input | ambiguous | unresolved
  `v_tab(i)` on a declared collection is a collection access, not a call;
  `name_list('a', 'b')` on a type declared in scope is a type constructor, not a call.
* relations named in FROM, joins, subqueries and DML targets become read/write
  uses. CTE names are not relations; the CTE's own query supplies the base
  relations. A named cursor's query counts where the cursor is opened/looped.
  Dynamic SQL text is never parsed: its location is recorded instead.

Nothing here guesses a schema: a `column_candidate` is not a validated column.
"""

from __future__ import annotations

from dataclasses import dataclass, field, fields

from ..ast import nodes as n
from ..ast.walk import child_statement_lists
from ..diagnostics.model import Disposition, IssueCollector, Severity, Span, Stage
from . import builtins
from .symbols import Scope, Symbol, SymbolIndex

SYMBOL_CLASS = {"parameter": "parameter", "variable": "variable", "constant": "constant",
                "loop_index": "loop_index", "loop_record": "loop_record", "cursor": "cursor",
                "exception": "exception", "type": "type", "subtype": "type", "label": "label"}


@dataclass(frozen=True, slots=True)
class RelationUse:
    relation: str              # canonical id: [SCHEMA.]NAME[@LINK]
    source_text: str           # as written
    access: str                # read | write | trigger
    operation: str             # SELECT | SELECT_INTO | INSERT | UPDATE | DELETE | MERGE | CURSOR | TRIGGER
    span: Span
    via_cursor: str | None = None
    in_preserved: bool = False  # found inside a statement whose SQL shape is preserved


@dataclass(frozen=True, slots=True)
class CallReference:
    callee: str                # canonical
    source_text: str
    resolution: str            # resolved_internal | builtin | not_in_input | ambiguous | unresolved
    kind: str                  # procedure_call | function_call
    span: Span
    target_unit_ids: tuple[str, ...] = ()


@dataclass(slots=True)
class UnitReferences:
    unit_id: str
    relations: list[RelationUse] = field(default_factory=list)
    calls: list[CallReference] = field(default_factory=list)
    dynamic_sql: list[Span] = field(default_factory=list)
    name_classes: dict[str, int] = field(default_factory=dict)

    def reads(self) -> list[str]:
        return _ordered({r.relation for r in self.relations if r.access == "read"}, self.relations)

    def writes(self) -> list[str]:
        return _ordered({r.relation for r in self.relations if r.access == "write"}, self.relations)


def _ordered(names: set[str], uses: list[RelationUse]) -> list[str]:
    out: list[str] = []
    for u in uses:
        if u.relation in names and u.relation not in out:
            out.append(u.relation)
    return out


def relation_id(name: n.Name) -> str:
    rid = name.canonical
    return f"{rid}@{name.db_link.upper()}" if name.db_link else rid


DUAL = {"DUAL", "SYS.DUAL", "PUBLIC.DUAL"}


def is_dual(src) -> bool:
    """Oracle's one-row helper table (SELECT ... FROM dual). It holds no business data, so it is not
    counted as a table the code reads, and it has no columns a name could refer to."""
    return isinstance(src, n.RelationReference) and not src.is_cte and relation_id(src.name) in DUAL


@dataclass(slots=True)
class _Level:
    """One SQL query level: its relations and the names that qualify columns."""
    base_relations: list[str]                      # canonical ids of non-CTE relation sources
    qualifiers: dict[str, str | None]              # alias / relation name -> relation id (None: subquery/CTE)
    source_count: int


def resolve_references(units: list[n.ProgramUnit], packages: list[n.Package], index: SymbolIndex,
                       issues: IssueCollector) -> dict[str, UnitReferences]:
    cursors = _cursor_declarations(units, packages)
    result: dict[str, UnitReferences] = {}
    by_id: dict[str, n.ProgramUnit] = {}

    def index_units(us):
        for u in us:
            by_id[u.unit_id] = u
            index_units(u.nested_units)
    index_units(units)
    for p in packages:
        index_units(p.members)
    _Resolver.units_by_id = by_id
    for pkg in packages:
        scope = index.package_scopes.get(pkg.name)
        if scope is not None:
            _Resolver(index, cursors, issues, UnitReferences(pkg.name), scope).declarations(pkg.declarations, scope)
    for unit in units:
        _resolve_unit(unit, index, cursors, issues, result)
    return result


def _resolve_unit(unit, index, cursors, issues, result):
    refs = UnitReferences(unit.unit_id)
    result[unit.unit_id] = refs
    scope = index.unit_scopes.get(unit.unit_id)
    if scope is None:
        return
    r = _Resolver(index, cursors, issues, refs, scope)
    r.trigger = unit.trigger is not None
    for p in unit.parameters:
        if p.default is not None:
            r.expr(p.default, scope, [])
    r.declarations(unit.declarations, scope)
    if unit.trigger is not None:
        if unit.trigger.table is not None:
            refs.relations.append(RelationUse(relation_id(unit.trigger.table), unit.trigger.table.text, "trigger",
                                              "TRIGGER", unit.trigger.table.span))
        if unit.trigger.when_condition is not None:
            r.expr(unit.trigger.when_condition, scope, [])
    if unit.body is not None:
        r.statements([unit.body], scope)
    for nested in unit.nested_units:
        _resolve_unit(nested, index, cursors, issues, result)


def _cursor_declarations(units, packages) -> dict[Span, n.Declaration]:
    out: dict[Span, n.Declaration] = {}

    def add(decls):
        for d in decls:
            if d.kind == "CURSOR" and d.cursor_query is not None:
                out[d.span] = d

    def walk_unit(u):
        add(u.declarations)
        if u.body is not None:
            stack = [u.body]
            while stack:
                st = stack.pop()
                if isinstance(st, n.Block):
                    add(st.declarations)
                for lst in child_statement_lists(st):
                    stack.extend(lst)
        for nu in u.nested_units:
            walk_unit(nu)

    for p in packages:
        add(p.declarations)
    for u in units:
        walk_unit(u)
    return out


class _Resolver:
    units_by_id: dict = {}

    def __init__(self, index: SymbolIndex, cursors: dict[Span, n.Declaration], issues: IssueCollector,
                 refs: UnitReferences, unit_scope: Scope):
        self.index, self.cursors, self.issues, self.refs = index, cursors, issues, refs
        self.unit_scope = unit_scope
        self.preserved = False
        self.trigger = False          # NEW/OLD correlation names are visible

    # ------------------------------------------------------------------ declarations

    def declarations(self, decls: list[n.Declaration], scope: Scope) -> None:
        for d in decls:
            if d.default is not None:
                self.expr(d.default, scope, [])
            if d.cursor_query is not None:
                cscope = Scope("block", scope.owner, parent=scope)
                for p in d.cursor_parameters:
                    cscope.add(Symbol(p.name, "parameter", scope.owner, p.span, p.datatype))
                saved, self.refs = self.refs, UnitReferences("<cursor>")   # relations count where used
                try:
                    self.query(d.cursor_query, cscope, [])
                finally:
                    self.refs = saved

    # ------------------------------------------------------------------ statements

    def statements(self, stmts: list[n.Statement], fallback: Scope) -> None:
        for st in stmts:
            scope = self.index.scope_of(st) or fallback
            self.statement(st, scope)

    def statement(self, st: n.Statement, scope: Scope) -> None:
        if isinstance(st, n.FallbackNode):
            return
        was = self.preserved
        self.preserved = st.disposition == Disposition.PRESERVED
        try:
            self._statement(st, scope)
        finally:
            self.preserved = was

    def _statement(self, st: n.Statement, scope: Scope) -> None:
        if isinstance(st, n.Block):
            inner = scope
            if st.declarations:
                first = st.statements[0] if st.statements else None
                inner = (self.index.scope_of(first) if first is not None else None) or scope
                self.declarations(st.declarations, inner)
            self.statements(st.statements, inner)
            if st.exception_block is not None:
                for h in st.exception_block.handlers:
                    self.statements(h.body, inner)
            return
        if isinstance(st, n.DmlStatement):
            self.dml(st, scope)
        elif isinstance(st, n.CallStatement):
            self.call(st, st.callee, st.arguments, scope, [], statement=True)
        elif isinstance(st, n.CursorLoop):
            for a in st.cursor_arguments:
                self.expr(a, scope, [])
            for t in st.fetch_targets:
                self.expr(t, scope, [])
            if st.query is not None:
                self.query(st.query, scope, [], operation="SELECT")
            elif st.cursor:
                self.cursor_reads(st.cursor, scope, st.span)
        elif isinstance(st, n.CursorOperation):
            for e in [*st.arguments, *st.into_targets]:
                self.expr(e, scope, [])
            if st.operation == "OPEN":
                self.cursor_reads(st.cursor, scope, st.span)
        elif isinstance(st, n.DynamicSql):
            if st.kind != "DBMS_SQL" or st.sql_expression is not None:   # DBMS_SQL: count PARSE only
                self.refs.dynamic_sql.append(st.span)
            self.generic(st, scope, [])
            if st.dbms_sql_call is not None:
                self.statement(st.dbms_sql_call, scope)
        else:
            self.generic(st, scope, [])
        body_scope_lists = list(child_statement_lists(st))
        if isinstance(st, n.CursorLoop):
            body_scope_lists = [st.body]          # suppressed mechanics carry no new references
        for lst in body_scope_lists:
            self.statements(lst, scope)

    def generic(self, node, scope: Scope, levels: list[_Level]) -> None:
        """Walk every expression-valued field of a node that has no special rule."""
        for f in fields(node):
            if f.name in ("span", "disposition", "label"):
                continue
            self._walk_value(getattr(node, f.name), scope, levels)

    def _walk_value(self, v, scope, levels) -> None:
        if isinstance(v, n.Expr):
            self.expr(v, scope, levels)
        elif isinstance(v, n.Argument):
            self.expr(v.value, scope, levels)
        elif isinstance(v, n.QueryExpression):
            self.query(v, scope, levels)
        elif isinstance(v, (list, tuple)):
            for item in v:
                if not isinstance(item, n.Statement):
                    self._walk_value(item, scope, levels)

    # ------------------------------------------------------------------ DML and queries

    def dml(self, st: n.DmlStatement, scope: Scope) -> None:
        op = st.operation
        if op in ("SELECT_INTO", "OPEN_FOR_QUERY"):
            if st.query is not None:
                self.query(st.query, scope, [], operation="SELECT_INTO" if op == "SELECT_INTO" else "SELECT")
            return
        level_sources: list[n.Node] = []
        if st.target is not None:
            self.source(st.target, scope, [], access="write", operation=op)
            level_sources.append(st.target)
        if op == "MERGE" and st.merge_source is not None:
            self.source(st.merge_source, scope, [], access="read", operation=op)
            level_sources.append(st.merge_source)
        level = self.level(level_sources)
        if op == "INSERT":
            for v in st.values:
                self.expr(v, scope, [])
            if st.query is not None:
                self.query(st.query, scope, [], operation="INSERT")
        if op == "MERGE" and st.query is not None and not isinstance(st.merge_source, n.SubquerySource):
            self.query(st.query, scope, [], operation="MERGE")
        for e in [st.merge_condition, st.where, *(v for _, v in st.assignments), *st.merge_insert_values,
                  *st.returning]:
            if e is not None:
                self.expr(e, scope, [level])
        for e in st.returning_into:
            self.expr(e, scope, [])

    def source(self, src, scope, levels, *, access: str, operation: str) -> None:
        if isinstance(src, n.RelationReference):
            if not src.is_cte and not is_dual(src):
                self.refs.relations.append(RelationUse(relation_id(src.name), src.name.text, access, operation,
                                                       src.span, in_preserved=self.preserved))
        elif isinstance(src, n.SubquerySource):
            self.query(src.query, scope, levels, operation=operation)

    def level(self, sources) -> _Level:
        base, quals = [], {}
        sources = [s for s in sources if not is_dual(s)]
        for s in sources:
            if isinstance(s, n.RelationReference):
                rid = None if s.is_cte else relation_id(s.name)
                if rid:
                    base.append(rid)
                quals[s.name.parts[-1]] = rid
                quals[s.name.canonical] = rid
                if s.alias:
                    quals[s.alias] = rid
            elif s is not None and getattr(s, "alias", None):
                quals[s.alias] = None
        return _Level(base, quals, len(sources))

    def query(self, q: n.QueryExpression, scope: Scope, levels: list[_Level], operation: str = "SELECT") -> None:
        for cte in q.ctes:
            self.query(cte.query, scope, levels, operation)
        sources = [*q.sources, *(j.source for j in q.joins)]
        for s in sources:
            self.source(s, scope, levels, access="read", operation=operation)
        lv = [self.level(sources), *levels]
        for item in q.select_list:
            if item.expression is not None:
                self.expr(item.expression, scope, lv)
        for e in q.into_targets:
            self.expr(e, scope, [])
        for e in [*(j.condition for j in q.joins), q.where, *q.group_by, q.having,
                  *(o.expression for o in q.order_by)]:
            if e is not None:
                self.expr(e, scope, lv)
        for _, sq in q.set_operations:
            self.query(sq, scope, levels, operation)

    def cursor_reads(self, cursor: str, scope: Scope, span: Span) -> None:
        syms = [s for s in scope.lookup(cursor) if s.kind == "cursor"]
        decl = self.cursors.get(syms[0].span) if len(syms) == 1 and syms[0].span else None
        if decl is None:
            return
        collector = UnitReferences("<cursor>")
        _collect_relations(decl.cursor_query, collector)
        for u in collector.relations:
            self.refs.relations.append(RelationUse(u.relation, u.source_text, u.access, "CURSOR", u.span,
                                                   via_cursor=cursor, in_preserved=self.preserved
                                                   or bool(decl.cursor_query.preserved_features)))

    # ------------------------------------------------------------------ expressions

    def expr(self, e: n.Expr, scope: Scope, levels: list[_Level]) -> None:
        if isinstance(e, n.NameReference):
            self.name(e, scope, levels)
        elif isinstance(e, n.FunctionExpression):
            self.call(e, e.name, e.arguments, scope, levels, statement=False)
        elif isinstance(e, n.SubqueryExpression):
            self.query(e.query, scope, levels)
        else:
            self.generic(e, scope, levels)

    def _count(self, cls: str) -> None:
        self.refs.name_classes[cls] = self.refs.name_classes.get(cls, 0) + 1

    def name(self, ref: n.NameReference, scope: Scope, levels: list[_Level]) -> None:
        parts = ref.name.parts
        cls, relation = self._classify(parts, scope, levels)
        if cls == "function":                      # parameterless call written without brackets
            syms = scope.lookup(parts[0]) if len(parts) == 1 else self.index.resolve(parts, scope)
            self._record_call(ref.name, syms, scope, "function_call")
            cls = "call"
        ref.classification, ref.relation = cls, relation
        self._count(cls)

    def _classify(self, parts, scope, levels) -> tuple[str, str | None]:
        in_sql = bool(levels)
        if len(parts) >= 2:
            if parts[-1] in builtins.SEQUENCE_PSEUDO_COLUMNS:
                return "sequence_value", None
            if self.trigger and parts[0] in ("NEW", "OLD", "PARENT") and not scope.lookup(parts[0]):
                return "record_field", None
            if in_sql:
                for lv in levels:
                    if parts[0] in lv.qualifiers:
                        return "column", lv.qualifiers[parts[0]]
                    if len(parts) >= 3 and ".".join(parts[:2]) in lv.qualifiers:
                        return "column", lv.qualifiers[".".join(parts[:2])]
            head = scope.lookup(parts[0])
            if head:
                kinds = {s.kind for s in head}
                if "package" in kinds:
                    member = self.index.resolve(parts, scope)
                    if member and member[0].kind in ("function",):
                        return "function", None
                    return ("package_member" if member else "unresolved"), None
                if kinds & {"variable", "parameter", "loop_record", "constant"}:
                    if parts[-1] in builtins.COLLECTION_METHODS and any(s.is_collection for s in head):
                        return "collection_method", None
                    return "record_field", None
                return "unresolved", None
            if parts[0] in self.index.package_scopes:
                member = self.index.resolve(parts, scope)
                if member and member[0].kind == "function":
                    return "function", None
                return ("package_member" if member else "unresolved"), None
            if builtins.is_builtin_call(parts):
                return "builtin", None
            return "unresolved", None
        name = parts[0]
        syms = scope.lookup(name)
        if syms:
            kind = syms[0].kind
            if kind in ("function", "procedure"):
                return ("ambiguous" if in_sql and levels[0].source_count else "function"), None
            if in_sql and levels[0].source_count and kind not in ("loop_index",):
                return "ambiguous", None
            return SYMBOL_CLASS.get(kind, kind), None
        if name in builtins.PSEUDO_COLUMNS:
            return "builtin", None
        if in_sql:
            lv = levels[0]
            only = lv.base_relations[0] if lv.source_count == 1 and len(lv.base_relations) == 1 else None
            return "column_candidate", only
        return "unresolved", None

    def call(self, node, name: n.Name, args: list[n.Argument], scope: Scope, levels: list[_Level],
             *, statement: bool) -> None:
        for a in args:
            self.expr(a.value, scope, levels)
        parts = name.parts
        head = scope.lookup(parts[0])
        data_syms = [s for s in head if s.kind in ("variable", "parameter", "constant", "loop_record")]
        if data_syms:
            if len(parts) == 1 and not statement:
                node.is_collection_access = True
                node.resolution = "resolved_internal"
                self._count("collection_access")
                return
            if len(parts) >= 2 and parts[-1] in builtins.COLLECTION_METHODS:
                node.resolution = "resolved_internal"
                if statement:
                    node.collection_method = True
                self._count("collection_method")
                return
        syms = self.index.resolve(parts, scope)
        types = [s for s in (head if len(parts) == 1 else syms) if s.kind in ("type", "subtype")]
        if types and not statement and not [s for s in syms if s.kind in ("procedure", "function")]:
            # a collection/object type declared in scope: building a value, not calling a program
            node.is_type_constructor = True
            node.resolution = "resolved_internal"
            self._count("type_constructor")
            return
        node.resolution, node.target_unit_ids = self._record_call(
            name, syms, scope, "procedure_call" if statement else "function_call",
            syntactic_call=statement or node.has_parentheses or len(parts) > 1, args=args)

    def _narrow_overloads(self, units: list[Symbol], args: list[n.Argument]) -> list[Symbol]:
        keep = []
        for s in units:
            u = self.units_by_id.get(s.unit_id)
            if u is None or _accepts(u, args):
                keep.append(s)
        return keep

    def _record_call(self, name: n.Name, syms: list[Symbol], scope: Scope, kind: str, *,
                     syntactic_call: bool = True, args: list[n.Argument] | None = None) -> tuple[str, list[str]]:
        units = [s for s in syms if s.kind in ("procedure", "function")]
        if len(units) > 1 and args is not None:
            units = self._narrow_overloads(units, args) or units
        targets = sorted({s.unit_id for s in units if s.unit_id})
        if units:
            owners = {s.owner for s in units}
            files = {s.span.file for s in units if s.span}
            resolution = "resolved_internal" if len(owners) == 1 and len(files) <= 1 else "ambiguous"
            if resolution == "ambiguous":
                self.issues.add(Severity.WARNING, Stage.LOOKUP, "ambiguous_call",
                                f"{name.canonical} matches {len(targets)} supplied definitions", unit_id=self.refs.unit_id,
                                location=name.span)
        elif builtins.is_builtin_call(name.parts):
            resolution = "builtin"
        elif syntactic_call:
            resolution = "not_in_input"
        else:
            resolution = "unresolved"
        self.refs.calls.append(CallReference(name.canonical, _callee_text(name), resolution, kind, name.span,
                                             tuple(targets)))
        return resolution, targets


def _accepts(unit: n.ProgramUnit, args: list[n.Argument]) -> bool:
    """Could this overload accept these arguments? Checks names and counts only;
    argument types are not known without a database (so ties stay unresolved)."""
    params = unit.parameters
    names = {p.name for p in params}
    positional = [a for a in args if a.name is None]
    named = [a.name for a in args if a.name is not None]
    if any(nm not in names for nm in named) or len(positional) > len(params):
        return False
    supplied = {p.name for p in params[:len(positional)]} | set(named)
    return all(p.default is not None or p.name in supplied for p in params)


def _callee_text(name: n.Name) -> str:
    return name.text.split("(", 1)[0].strip()


def _collect_relations(q: n.QueryExpression, refs: UnitReferences) -> None:
    """Relations of a query (and its subqueries) without name resolution."""
    for cte in q.ctes:
        _collect_relations(cte.query, refs)
    for s in [*q.sources, *(j.source for j in q.joins)]:
        if isinstance(s, n.RelationReference) and not s.is_cte and not is_dual(s):
            refs.relations.append(RelationUse(relation_id(s.name), s.name.text, "read", "CURSOR", s.span))
        elif isinstance(s, n.SubquerySource):
            _collect_relations(s.query, refs)
    for _, sq in q.set_operations:
        _collect_relations(sq, refs)
    stack: list = [*(i.expression for i in q.select_list), q.where, q.having,
                   *(j.condition for j in q.joins)]
    while stack:
        e = stack.pop()
        if e is None:
            continue
        if isinstance(e, n.SubqueryExpression):
            _collect_relations(e.query, refs)
            continue
        if isinstance(e, n.Argument):
            stack.append(e.value)
            continue
        if isinstance(e, n.Node):
            for f in fields(e):
                v = getattr(e, f.name)
                if isinstance(v, (n.Expr, n.Argument)):
                    stack.append(v)
                elif isinstance(v, (list, tuple)):
                    for item in v:
                        if isinstance(item, (n.Expr, n.Argument)):
                            stack.append(item)
                        elif isinstance(item, tuple):
                            stack.extend(x for x in item if isinstance(x, n.Expr))
