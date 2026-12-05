"""Internal AST. Grammar-independent: nothing here imports ANTLR.

Conventions
  * Every node has a `span` (original file coordinates).
  * Executable statements carry exactly one `disposition`. The AST
    builder sets the *intended* disposition; the renderer (Phase 2) may only move
    a statement to `preserved`/`failed_fallback`, never drop it.
  * Names are kept twice: `text` exactly as written, `canonical` per Oracle rules
    (unquoted -> upper case, quoted -> exact without quotes).
  * Expressions are binary trees. `A AND (B OR C)` and `(A AND B) OR C` are
    structurally different; `parenthesized` records explicit source brackets.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Union

from ..diagnostics.model import Disposition, Span


@dataclass(slots=True, kw_only=True)
class Node:
    span: Span


# --------------------------------------------------------------------------- names

@dataclass(slots=True, kw_only=True)
class Name(Node):
    """A possibly dotted name: `x`, `o.order_id`, `pkg.proc`, `schema.table@link`."""

    text: str                       # as written, e.g. 'o.Order_Id'
    parts: tuple[str, ...]          # canonical parts, e.g. ('O', 'ORDER_ID')
    db_link: str | None = None

    @property
    def canonical(self) -> str:
        return ".".join(self.parts)


# --------------------------------------------------------------------------- expressions

@dataclass(slots=True, kw_only=True)
class Expr(Node):
    parenthesized: bool = False


@dataclass(slots=True, kw_only=True)
class Literal(Expr):
    literal_type: str               # string | number | null | boolean | date | timestamp | interval
    value: str                      # original source text, e.g. "'P'" or "-20001"


@dataclass(slots=True, kw_only=True)
class NameReference(Expr):
    """A name used as a value. Whether it is a column, variable, parameter,
    constant or package member is decided by the resolver, not here:
    `status` in `SET status = 'P'` and `v_rate` in `amount * v_rate` look the same
    to the parser."""

    name: Name
    classification: str = "unresolved"   # set by resolve.references
    outer_join: bool = False             # Oracle (+) marker on this reference
    relation: str | None = None          # canonical relation id when syntactically certain


@dataclass(slots=True, kw_only=True)
class BindVariable(Expr):
    text: str                       # ':NEW.status', ':b1'


@dataclass(slots=True, kw_only=True)
class Argument(Node):
    name: str | None                # canonical parameter name for `p => x`
    value: Expr


@dataclass(slots=True, kw_only=True)
class FunctionExpression(Expr):
    """`name(args)` or a parameterless call such as SYSDATE. `v_ids(i)` has the
    same syntax; resolution may reclassify it as collection access."""

    name: Name
    arguments: list[Argument] = field(default_factory=list)
    has_parentheses: bool = True
    resolution: str = "unresolved"
    is_collection_access: bool = False
    is_type_constructor: bool = False       # `name_list('a', 'b')` where name_list is a type in scope
    target_unit_ids: list[str] = field(default_factory=list)
    distinct: bool = False                  # COUNT(DISTINCT x), SUM(DISTINCT x)


@dataclass(slots=True, kw_only=True)
class BinaryExpression(Expr):
    operator: str                   # + - * / ** || MOD
    left: Expr
    right: Expr


@dataclass(slots=True, kw_only=True)
class BooleanExpression(Expr):
    operator: str                   # AND | OR  (always exactly two operands; never flattened)
    left: Expr
    right: Expr


@dataclass(slots=True, kw_only=True)
class UnaryExpression(Expr):
    operator: str                   # NOT | - | + | PRIOR | EXISTS
    operand: Expr


@dataclass(slots=True, kw_only=True)
class ComparisonExpression(Expr):
    """operator: = <> < > <= >= | IN | NOT IN | BETWEEN | NOT BETWEEN | LIKE | NOT LIKE |
    IS NULL | IS NOT NULL. `right` holds 0 (IS NULL), 1, 2 (BETWEEN) or n (IN list) operands."""

    operator: str
    left: Expr
    right: list[Expr] = field(default_factory=list)


@dataclass(slots=True, kw_only=True)
class CaseExpression(Expr):
    subject: Expr | None            # simple CASE x WHEN ...; None for searched CASE
    whens: list[tuple[Expr, Expr]]
    else_value: Expr | None = None


@dataclass(slots=True, kw_only=True)
class CursorAttribute(Expr):
    cursor: str                     # canonical cursor name, or 'SQL' for the implicit cursor
    attribute: str                  # FOUND | NOTFOUND | ROWCOUNT | ISOPEN | BULK_ROWCOUNT ...


@dataclass(slots=True, kw_only=True)
class SubqueryExpression(Expr):
    query: "QueryExpression"
    depth: int                      # 1 = directly inside a top-level statement


@dataclass(slots=True, kw_only=True)
class RawExpression(Expr):
    """An expression form the builder does not model; shown verbatim."""

    text: str
    construct: str                  # grammar construct hint, for coverage reporting


ExprT = Union[Literal, NameReference, BindVariable, FunctionExpression, BinaryExpression,
              BooleanExpression, UnaryExpression, ComparisonExpression, CaseExpression,
              CursorAttribute, SubqueryExpression, RawExpression]


# --------------------------------------------------------------------------- queries

@dataclass(slots=True, kw_only=True)
class RelationReference(Node):
    """A relation named in FROM or as a DML target. Not claimed to be a
    table, view or synonym."""

    name: Name
    alias: str | None = None        # canonical alias
    is_cte: bool = False            # name refers to a CTE in scope, not a base relation


@dataclass(slots=True, kw_only=True)
class SubquerySource(Node):
    query: "QueryExpression"
    alias: str | None = None


@dataclass(slots=True, kw_only=True)
class RawSource(Node):
    """TABLE(...), JSON_TABLE, LATERAL ... kept verbatim."""

    text: str
    alias: str | None = None


SourceT = Union[RelationReference, SubquerySource, RawSource]


@dataclass(slots=True, kw_only=True)
class Join(Node):
    join_type: str                  # INNER | LEFT OUTER | RIGHT OUTER | FULL OUTER | CROSS | NATURAL ...
    source: SourceT
    condition: Expr | None = None
    using_columns: list[str] = field(default_factory=list)


@dataclass(slots=True, kw_only=True)
class SelectItem(Node):
    expression: Expr | None         # None for '*'
    alias: str | None = None
    star_qualifier: str | None = None   # 't' in t.*; '' for bare *


@dataclass(slots=True, kw_only=True)
class OrderItem(Node):
    expression: Expr
    direction: str | None = None    # ASC | DESC
    nulls: str | None = None        # FIRST | LAST


@dataclass(slots=True, kw_only=True)
class CommonTableExpression(Node):
    name: str
    query: "QueryExpression"


@dataclass(slots=True, kw_only=True)
class QueryExpression(Node):
    distinct: bool = False
    select_list: list[SelectItem] = field(default_factory=list)
    into_targets: list[Expr] = field(default_factory=list)
    bulk_collect: bool = False
    sources: list[SourceT] = field(default_factory=list)
    joins: list[Join] = field(default_factory=list)
    where: Expr | None = None
    group_by: list[Expr] = field(default_factory=list)
    having: Expr | None = None
    order_by: list[OrderItem] = field(default_factory=list)
    ctes: list[CommonTableExpression] = field(default_factory=list)
    set_operations: list[tuple[str, "QueryExpression"]] = field(default_factory=list)
    for_update: bool = False
    # SQL shapes the MVP preserves verbatim: cte, analytic, set_operator,
    # connect_by, pivot, unpivot, model, deep_subquery, ...
    preserved_features: list[str] = field(default_factory=list)
    raw_text: str = ""              # verbatim query text, for preserved rendering


# --------------------------------------------------------------------------- statements

@dataclass(slots=True, kw_only=True)
class Statement(Node):
    disposition: Disposition = Disposition.TRANSLATED
    label: str | None = None        # <<label>> immediately before the statement


@dataclass(slots=True, kw_only=True)
class Assignment(Statement):
    target: Expr
    value: Expr


@dataclass(slots=True, kw_only=True)
class NullStatement(Statement):
    pass


@dataclass(slots=True, kw_only=True)
class IfStatement(Statement):
    branches: list[tuple[Expr, list[Statement]]]    # IF + each ELSIF, in source order
    else_body: list[Statement] | None = None


@dataclass(slots=True, kw_only=True)
class CaseStatement(Statement):
    subject: Expr | None
    whens: list[tuple[Expr, list[Statement]]]
    else_body: list[Statement] | None = None


@dataclass(slots=True, kw_only=True)
class CursorLoop(Statement):
    record: str
    cursor: str | None = None               # named cursor, or None for an inline query
    cursor_arguments: list[Expr] = field(default_factory=list)
    query: QueryExpression | None = None    # inline (SELECT ...) source
    body: list[Statement] = field(default_factory=list)
    explicit: bool = False                  # normalised from OPEN/FETCH/EXIT/CLOSE
    fetch_targets: list[Expr] = field(default_factory=list)       # explicit loops: FETCH ... INTO targets
    suppressed_mechanics: list[Statement] = field(default_factory=list)  # OPEN/FETCH/EXIT/CLOSE, kept so nothing is lost
    absorbed_loop_span: Span | None = None  # the LOOP ... END LOOP folded into this node


@dataclass(slots=True, kw_only=True)
class BoundedOrWhileLoop(Statement):
    loop_kind: str                          # FOR_RANGE | WHILE | BASIC
    index: str | None = None
    lower: Expr | None = None
    upper: Expr | None = None
    reverse: bool = False
    condition: Expr | None = None
    body: list[Statement] = field(default_factory=list)


@dataclass(slots=True, kw_only=True)
class LoopControl(Statement):
    control: str                            # EXIT | CONTINUE
    target_label: str | None = None
    condition: Expr | None = None


@dataclass(slots=True, kw_only=True)
class DmlStatement(Statement):
    operation: str                          # SELECT_INTO | INSERT | UPDATE | DELETE | MERGE
    target: SourceT | None = None           # INSERT/UPDATE/DELETE/MERGE target
    query: QueryExpression | None = None    # SELECT INTO query, INSERT ... SELECT, MERGE USING (subquery)
    merge_source: SourceT | None = None
    merge_condition: Expr | None = None
    columns: list[str] = field(default_factory=list)            # INSERT column list
    values: list[Expr] = field(default_factory=list)            # INSERT VALUES
    assignments: list[tuple[str, Expr]] = field(default_factory=list)  # UPDATE SET / MERGE UPDATE
    where: Expr | None = None
    merge_insert_columns: list[str] = field(default_factory=list)
    merge_insert_values: list[Expr] = field(default_factory=list)
    returning: list[Expr] = field(default_factory=list)
    returning_into: list[Expr] = field(default_factory=list)
    cursor: str | None = None               # OPEN_FOR_QUERY: the cursor variable opened


@dataclass(slots=True, kw_only=True)
class CursorOperation(Statement):
    """Explicit OPEN / FETCH / CLOSE not folded into a CursorLoop."""

    operation: str                          # OPEN | FETCH | CLOSE
    cursor: str
    arguments: list[Expr] = field(default_factory=list)
    into_targets: list[Expr] = field(default_factory=list)


@dataclass(slots=True, kw_only=True)
class BulkCollect(Statement):
    """FETCH ... BULK COLLECT INTO ... [LIMIT n]."""

    cursor: str
    collections: list[Expr]
    limit: Expr | None = None


@dataclass(slots=True, kw_only=True)
class Forall(Statement):
    index: str
    bounds: str                             # RANGE | INDICES OF | VALUES OF
    lower: Expr | None = None
    upper: Expr | None = None
    collection: Expr | None = None
    save_exceptions: bool = False
    dml: Statement | None = None


@dataclass(slots=True, kw_only=True)
class DynamicSql(Statement):
    kind: str                               # EXECUTE_IMMEDIATE | OPEN_FOR | DBMS_SQL
    sql_expression: Expr | None
    cursor: str | None = None               # OPEN cursor FOR ...
    bind_arguments: list[tuple[str, Expr]] = field(default_factory=list)  # (mode, expr)
    into_targets: list[Expr] = field(default_factory=list)
    dbms_sql_call: "CallStatement | None" = None


@dataclass(slots=True, kw_only=True)
class CallStatement(Statement):
    callee: Name
    arguments: list[Argument] = field(default_factory=list)
    resolution: str = "unresolved"
    target_unit_ids: list[str] = field(default_factory=list)
    collection_method: bool = False      # v_tab.EXTEND(1), v_tab.DELETE: not a call


@dataclass(slots=True, kw_only=True)
class Raise(Statement):
    exception: Name | None = None           # None + not application error = re-raise
    application_error: bool = False
    error_code: Expr | None = None
    message: Expr | None = None


@dataclass(slots=True, kw_only=True)
class Return(Statement):
    value: Expr | None = None


@dataclass(slots=True, kw_only=True)
class TransactionControl(Statement):
    operation: str                          # COMMIT | ROLLBACK | SAVEPOINT
    savepoint: str | None = None


@dataclass(slots=True, kw_only=True)
class ExceptionHandler(Node):
    exceptions: list[Name]                  # WHEN a OR b THEN ...; OTHERS is a Name too
    body: list[Statement]


@dataclass(slots=True, kw_only=True)
class ExceptionBlock(Node):
    handlers: list[ExceptionHandler]


@dataclass(slots=True, kw_only=True)
class Block(Statement):
    """BEGIN ... [EXCEPTION ...] END, with optional DECLARE section."""

    declarations: list["Declaration"] = field(default_factory=list)
    statements: list[Statement] = field(default_factory=list)
    exception_block: ExceptionBlock | None = None


@dataclass(slots=True, kw_only=True)
class FallbackNode(Statement):
    """A construct kept verbatim: unsupported in the MVP (disposition `preserved`)
    or recovered from a syntax error (disposition `failed_fallback`)."""

    construct: str
    reason: str
    raw_snippet: str


# --------------------------------------------------------------------------- declarations & units

@dataclass(slots=True, kw_only=True)
class Parameter(Node):
    name: str
    mode: str = "IN"                        # IN | OUT | IN OUT
    nocopy: bool = False
    datatype: str | None = None
    default: Expr | None = None


@dataclass(slots=True, kw_only=True)
class Declaration(Node):
    kind: str                               # VARIABLE | CONSTANT | CURSOR | EXCEPTION | TYPE | SUBTYPE | PRAGMA
    name: str | None
    datatype: str | None = None
    not_null: bool = False
    default: Expr | None = None
    cursor_parameters: list[Parameter] = field(default_factory=list)
    cursor_query: QueryExpression | None = None
    pragma: str | None = None               # AUTONOMOUS_TRANSACTION | EXCEPTION_INIT | ...
    pragma_arguments: list[str] = field(default_factory=list)
    raw_text: str = ""


@dataclass(slots=True, kw_only=True)
class TriggerInfo(Node):
    timing: str                             # BEFORE | AFTER | INSTEAD OF | COMPOUND | other
    events: list[str]                       # INSERT | UPDATE OF col,... | DELETE
    table: Name | None
    for_each_row: bool = False
    when_condition: Expr | None = None


@dataclass(slots=True, kw_only=True)
class ProgramUnit(Node):
    unit_id: str
    kind: str          # PROCEDURE | FUNCTION | TRIGGER | ANONYMOUS_BLOCK | PACKAGE_INITIALIZATION | TYPE_BODY
    name: str          # canonical
    source_name: str   # as written
    schema: str | None = None
    package: str | None = None
    parent_unit: str | None = None          # lexical parent unit_id, for NestedUnit
    declaration_only: bool = False          # package-spec declaration with no body
    parameters: list[Parameter] = field(default_factory=list)
    returns: str | None = None
    trigger: TriggerInfo | None = None
    declarations: list[Declaration] = field(default_factory=list)
    body: Block | None = None
    nested_units: list["ProgramUnit"] = field(default_factory=list)
    autonomous_transaction: bool = False
    header_comment: str | None = None
    # package linkage, filled by resolve.linkage
    visibility: str | None = None           # public | private | unknown (package members only)
    spec_unit_id: str | None = None         # matched specification declaration
    declaration_span: Span | None = None


@dataclass(slots=True, kw_only=True)
class Package(Node):
    """A package specification or body: container for its declarations and members."""

    kind: str                               # PACKAGE_SPEC | PACKAGE_BODY
    name: str
    source_name: str
    schema: str | None = None
    declarations: list[Declaration] = field(default_factory=list)
    members: list[ProgramUnit] = field(default_factory=list)
    header_comment: str | None = None
