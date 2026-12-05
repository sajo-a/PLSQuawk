"""Symbol index over the supplied source set. Not a database inventory.

Scopes nest exactly as PL/SQL name resolution does:

    global (every supplied standalone unit and package)
      └ package (spec + body declarations, member subprograms)
          └ unit (parameters, declarations, nested subprograms)
              └ block (inner DECLARE ... BEGIN ... END)
              └ loop (FOR index / record, visible only inside the loop)

Lookups walk outwards, so a local declaration shadows an outer one and a
unit's locals are invisible to every other unit. `scope_of` maps each
statement to the innermost scope that encloses it; resolution passes (Phase 3)
use that to classify the names inside the statement.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass, field

from ..ast import nodes as n
from ..ast.walk import child_statement_lists
from ..diagnostics.model import Span

_COLLECTION_TYPE = re.compile(r"\bIS\s+(?:TABLE\s+OF|VARRAY|VARYING\s+ARRAY)\b", re.IGNORECASE)


@dataclass(frozen=True, slots=True)
class Symbol:
    name: str                    # canonical
    kind: str                    # parameter | variable | constant | cursor | exception | type | subtype |
                                 # procedure | function | package | loop_index | loop_record | label
    owner: str                   # unit_id, package name or "<global>"
    span: Span | None = None
    datatype: str | None = None
    is_collection: bool = False
    unit_id: str | None = None   # for procedure/function symbols: the unit they denote


@dataclass(slots=True, eq=False)
class Scope:
    kind: str                    # global | package | unit | block | loop
    owner: str
    parent: "Scope | None" = None
    symbols: dict[str, list[Symbol]] = field(default_factory=dict)

    def add(self, symbol: Symbol) -> None:
        self.symbols.setdefault(symbol.name, []).append(symbol)

    def lookup(self, name: str) -> list[Symbol]:
        """Candidates from the innermost scope that declares `name`."""
        scope: Scope | None = self
        while scope is not None:
            found = scope.symbols.get(name)
            if found:
                return list(found)
            scope = scope.parent
        return []

    def chain(self) -> Iterable["Scope"]:
        scope: Scope | None = self
        while scope is not None:
            yield scope
            scope = scope.parent


@dataclass(slots=True)
class SymbolIndex:
    global_scope: Scope
    package_scopes: dict[str, Scope] = field(default_factory=dict)
    unit_scopes: dict[str, Scope] = field(default_factory=dict)
    _statement_scopes: dict[int, Scope] = field(default_factory=dict)

    def scope_of(self, statement: n.Statement) -> Scope | None:
        return self._statement_scopes.get(id(statement))

    def resolve(self, parts: tuple[str, ...], scope: Scope) -> list[Symbol]:
        """Resolve a possibly qualified name: x, pkg.x, unit_label.x, schema.pkg.x."""
        if not parts:
            return []
        if len(parts) == 1:
            return scope.lookup(parts[0])
        head = scope.lookup(parts[0])
        packages = [s for s in head if s.kind == "package"]
        if packages:
            pkg_scope = self.package_scopes.get(packages[0].name)
            return list(pkg_scope.symbols.get(parts[1], [])) if pkg_scope else []
        if not head and len(parts) >= 3:  # schema.pkg.member: schema ignored without a catalogue
            return self.resolve(parts[1:], scope)
        if not head:
            pkg_scope = self.package_scopes.get(parts[0])
            if pkg_scope is not None:
                return list(pkg_scope.symbols.get(parts[1], []))
        return []


def build_index(units: list[n.ProgramUnit], packages: list[n.Package]) -> SymbolIndex:
    """`units` are executable top-level artifacts (standalone units and package-body
    members); `packages` are specs and bodies (spec members carry declarations).
    Run package linkage first: a spec declaration matched to a body implementation
    is represented once, by the implementation."""
    index = SymbolIndex(global_scope=Scope("global", "<global>"))
    g = index.global_scope
    linked_specs = {u.spec_unit_id for u in units if u.spec_unit_id}

    for pkg in sorted(packages, key=lambda p: (p.name, p.kind)):
        if pkg.name not in index.package_scopes:
            g.add(Symbol(pkg.name, "package", "<global>", pkg.span))
            index.package_scopes[pkg.name] = Scope("package", pkg.name, parent=g)
        scope = index.package_scopes[pkg.name]
        _add_declarations(scope, pkg.declarations, pkg.name)
        for member in pkg.members:
            if member.declaration_only and member.unit_id not in linked_specs:
                scope.add(_unit_symbol(member, pkg.name))

    for unit in units:
        if unit.package and unit.package in index.package_scopes:
            parent = index.package_scopes[unit.package]
            if unit.kind != "PACKAGE_INITIALIZATION":
                parent.add(_unit_symbol(unit, unit.package))
        else:
            parent = g
            if unit.kind in ("PROCEDURE", "FUNCTION"):
                g.add(_unit_symbol(unit, "<global>"))
        _index_unit(index, unit, parent)
    return index


def _unit_symbol(unit: n.ProgramUnit, owner: str) -> Symbol:
    return Symbol(unit.name, "function" if unit.kind == "FUNCTION" else "procedure", owner, unit.span,
                  datatype=unit.returns, unit_id=unit.unit_id)


def _index_unit(index: SymbolIndex, unit: n.ProgramUnit, parent: Scope) -> None:
    scope = Scope("unit", unit.unit_id, parent=parent)
    index.unit_scopes[unit.unit_id] = scope
    for p in unit.parameters:
        scope.add(Symbol(p.name, "parameter", unit.unit_id, p.span, p.datatype))
    _add_declarations(scope, unit.declarations, unit.unit_id)
    for nested in unit.nested_units:
        scope.add(_unit_symbol(nested, unit.unit_id))
    for nested in unit.nested_units:
        _index_unit(index, nested, scope)
    if unit.body is not None:
        _index_statements(index, [unit.body], scope, unit.unit_id)


def _add_declarations(scope: Scope, declarations: list[n.Declaration], owner: str) -> None:
    collection_types = {d.name for d in declarations if d.kind == "TYPE" and _COLLECTION_TYPE.search(d.raw_text)}
    collection_types |= {s.name for sym in scope.chain() for lst in sym.symbols.values() for s in lst
                         if s.kind == "type" and s.is_collection}
    kinds = {"VARIABLE": "variable", "CONSTANT": "constant", "CURSOR": "cursor", "EXCEPTION": "exception",
             "TYPE": "type", "SUBTYPE": "subtype"}
    for d in declarations:
        kind = kinds.get(d.kind)
        if kind is None or d.name is None:
            continue
        is_collection = (kind == "type" and d.name in collection_types) or (
            kind in ("variable", "constant") and d.datatype is not None
            and d.datatype.upper().split(".")[-1] in collection_types)
        scope.add(Symbol(d.name, kind, owner, d.span, d.datatype, is_collection))


def _index_statements(index: SymbolIndex, statements: list[n.Statement], scope: Scope, owner: str) -> None:
    for st in statements:
        inner = scope
        if isinstance(st, n.Block) and st.declarations:
            inner = Scope("block", owner, parent=scope)
            _add_declarations(inner, st.declarations, owner)
        index._statement_scopes[id(st)] = scope
        if st.label:
            scope.add(Symbol(st.label, "label", owner, st.span))
        if isinstance(st, n.CursorLoop):
            loop_scope = Scope("loop", owner, parent=scope)
            if not st.explicit:  # explicit loops fetch into already-declared variables
                loop_scope.add(Symbol(st.record, "loop_record", owner, st.span))
            index._statement_scopes[id(st)] = scope
            for m in st.suppressed_mechanics:
                index._statement_scopes[id(m)] = scope
            _index_statements(index, st.body, loop_scope, owner)
            continue
        if isinstance(st, n.BoundedOrWhileLoop) and st.index:
            loop_scope = Scope("loop", owner, parent=scope)
            loop_scope.add(Symbol(st.index, "loop_index", owner, st.span))
            _index_statements(index, st.body, loop_scope, owner)
            continue
        if isinstance(st, n.Forall):
            loop_scope = Scope("loop", owner, parent=scope)
            loop_scope.add(Symbol(st.index, "loop_index", owner, st.span))
            if st.dml is not None:
                _index_statements(index, [st.dml], loop_scope, owner)
            continue
        for sub in child_statement_lists(st):
            _index_statements(index, sub, inner, owner)
