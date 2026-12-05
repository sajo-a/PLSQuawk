"""Program units in English: summary template and steps.

The renderer describes source-grounded syntax and control flow only.
It never states why code exists, what a table means, or what will happen at
run time beyond what the statements say. Every executable statement produces
output: translated statements as steps, preserved/failed ones as an inline
[PRESERVED SQL] / [UNTRANSLATED] marker repeated in the closing gaps section.
Suppressed cursor mechanics (OPEN/FETCH/EXIT/CLOSE folded into a loop) are the
only statements rendered silently, and they are counted in the status line.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from ..ast import nodes as n
from ..diagnostics.model import Disposition, truncate_snippet
from ..resolve.references import UnitReferences, is_dual
from .expressions import ExpressionRenderer, callee_text
from .labels import SourceLabels

COLLECTION_METHOD_PHRASE = {"EXTEND": "Add {n} empty element(s) to collection {c}",
                            "DELETE": "Remove all elements from collection {c}",
                            "TRIM": "Remove {n} element(s) from the end of collection {c}"}
SQL_FALLBACK_CONSTRUCTS = {"preserved_sql", "multi_table_insert"}
BUILTIN_CALL_PHRASE = {"DBMS_OUTPUT.PUT_LINE": "Write {args} to the debug output (DBMS_OUTPUT.PUT_LINE)."}


@dataclass(slots=True)
class Gap:
    kind: str            # PRESERVED SQL | UNTRANSLATED
    line_start: int
    line_end: int
    construct: str
    reason: str
    text: str


@dataclass(slots=True)
class RenderContext:
    unit: n.ProgramUnit
    refs: UnitReferences
    gaps: list[Gap] = field(default_factory=list)
    suppressed: int = 0
    # Which AST node produced each top-level step and handler, for the evidence export.
    # Recording them changes no rendered text.
    step_records: list = field(default_factory=list)       # (statement, rendered lines)
    handler_records: list = field(default_factory=list)    # (handler, rendered lines)


class UnitRenderer:
    def __init__(self, labels: SourceLabels | None = None, unit_names: dict[str, str] | None = None,
                 all_refs: dict[str, UnitReferences] | None = None,
                 package_declarations: dict[str, list[n.Declaration]] | None = None):
        self.labels = labels or SourceLabels()
        self.captured: dict[str, dict] = {}
        self.all_refs = all_refs or {}
        self.package_declarations = package_declarations or {}
        self.ex = ExpressionRenderer(self.labels)
        self.ex.query_renderer = self
        self.unit_names = unit_names or {}      # unit_id -> display name, for "defined in"

    # ================================================================== unit

    def render_unit(self, unit: n.ProgramUnit, refs: UnitReferences, heading: str = "##",
                    package_visibility: bool = True) -> list[str]:
        ctx = RenderContext(unit, refs)
        self.labels.begin_unit(unit.unit_id)
        self.ex.begin_unit(self.value_types(unit))
        steps: list[str] = []
        handlers: list[str] = []
        if unit.body is not None:
            steps = self.statements(unit.body.statements, ctx, "")
            if unit.body.exception_block is not None:
                handlers = self.handlers(unit.body.exception_block, ctx, "")
        kind = unit.kind.replace("_", " ")
        title = unit.source_name if unit.package is None else f"{unit.package.lower()}.{unit.source_name}"
        if unit.kind == "PACKAGE_INITIALIZATION":
            title = f"{unit.package.lower()} (initialisation section)"
        if unit.kind == "ANONYMOUS_BLOCK":
            title = f"at lines {unit.span.line_start}-{unit.span.line_end}"
        out = [f"{heading} {kind} {title}", ""]
        summary = self.summary(unit, refs, ctx, package_visibility)
        out += summary
        # Same text, kept per unit for the group JSON (one terminology mapping).
        self.captured[unit.unit_id] = {"summary": summary, "steps": steps, "handlers": handlers,
                                       "gaps": list(ctx.gaps), "status": "partial" if ctx.gaps else "complete",
                                       "step_records": ctx.step_records, "handler_records": ctx.handler_records}
        constants = self.business_declarations(unit)
        if constants:
            out += ["", "**Constants, initial values and named exceptions**", ""] + constants
        out += ["", "**Steps**", ""]
        out += steps or ["- No executable statements."]
        if handlers:
            out += ["", "**Exception handling**", ""] + handlers
        if ctx.gaps:
            out += ["", "**Gaps**", ""]
            for g in ctx.gaps:
                lines = f"line {g.line_start}" if g.line_start == g.line_end else f"lines {g.line_start}-{g.line_end}"
                out.append(f"- [{g.kind}] {lines}: {g.reason}")
        for nested in unit.nested_units:
            nested_refs = self.all_refs.get(nested.unit_id, UnitReferences(nested.unit_id))
            out += [""] + self.render_unit(nested, nested_refs, heading + "#", False)
        return out

    # ================================================================== summary

    def summary(self, unit: n.ProgramUnit, refs: UnitReferences, ctx: RenderContext, show_visibility: bool) -> list[str]:
        out: list[str] = []
        if unit.header_comment:
            quoted = comment_text(unit.header_comment)
            out.append(f'- **Purpose (quoted from the source comment; not verified):** "{quoted}"')
        if unit.parent_unit:
            out.append(f"- **Defined inside:** {self.unit_names.get(unit.parent_unit, unit.parent_unit)}")
        if unit.package and show_visibility and unit.visibility:
            vis = {"public": "public (declared in the package specification)",
                   "private": "private (not declared in a supplied package specification)",
                   "unknown": "unknown (no package specification supplied)"}.get(unit.visibility, unit.visibility)
            out.append(f"- **Visibility:** {vis}")
        if unit.trigger is not None:
            out.append(f"- **Fires:** {self.trigger_text(unit.trigger)}")
        ins = [p for p in unit.parameters if p.mode == "IN"]
        outs = [p for p in unit.parameters if p.mode == "OUT"]
        inouts = [p for p in unit.parameters if p.mode == "IN OUT"]
        if ins:
            out.append(f"- **Inputs:** {self.params(ins)}")
        if outs:
            out.append(f"- **Outputs:** {self.params(outs)}")
        if inouts:
            out.append(f"- **Inputs and outputs:** {self.params(inouts)}")
        if unit.returns:
            out.append(f"- **Returns:** {unit.returns.lower()}")
        reads = self.relation_list(refs, "read")
        writes = self.relation_list(refs, "write")
        if reads:
            out.append(f"- **Reads:** {reads}")
        if writes:
            out.append(f"- **Writes:** {writes}")
        calls = self.call_list(refs)
        if calls:
            out.append(f"- **Calls:** {calls}")
        if refs.dynamic_sql:
            k = len(refs.dynamic_sql)
            out.append(f"- **SQL built at run time:** {_count(k, 'statement')}; the tables and calls inside "
                       f"{'them' if k > 1 else 'it'} are not analysed")
        raised, handled = self.errors(unit)
        if raised:
            out.append(f"- **Errors raised:** {'; '.join(raised)}")
        if handled:
            out.append(f"- **Errors handled:** {', '.join(handled)}")
        tx = self.transactions(unit)
        if tx:
            out.append(f"- **Transactions:** {tx}")
        out.append(f"- **Status:** {self.status_text(unit, refs, ctx)}")
        return out

    def params(self, params: list[n.Parameter]) -> str:
        parts = []
        for p in params:
            info = [p.datatype.lower()] if p.datatype else []
            if p.default is not None:
                info.append(f"default {self.ex.value(p.default)}")
            parts.append(p.name.lower() + (f" ({', '.join(info)})" if info else ""))
        return ", ".join(parts)

    def relation_list(self, refs: UnitReferences, access: str) -> str:
        seen: dict[str, list] = {}
        for r in refs.relations:
            if r.access == access:
                seen.setdefault(r.relation, []).append(r)
        items = []
        for rid, uses in seen.items():
            text = self.labels.reference_form("relation", rid, uses[0].source_text)
            notes = []
            cursors = sorted({u.via_cursor.lower() for u in uses if u.via_cursor})
            if cursors and all(u.via_cursor for u in uses):
                notes.append(f"through cursor {', '.join(cursors)}")
            if all(u.in_preserved for u in uses):
                notes.append("inside preserved SQL")
            items.append(text + (f" ({'; '.join(notes)})" if notes else ""))
        return ", ".join(items)

    def call_list(self, refs: UnitReferences) -> str:
        seen: dict[str, object] = {}
        for c in sorted(refs.calls, key=lambda c: c.resolution == "builtin"):   # own code first, built-ins last
            seen.setdefault(c.callee, c)
        items = []
        builtin_names = [c.source_text for c in seen.values() if c.resolution == "builtin"]
        for c in seen.values():
            if c.resolution == "builtin":
                continue
            text = self.labels.reference_form("program_unit", c.callee, c.source_text)
            if c.resolution == "resolved_internal":
                where = sorted({self.unit_names.get(t, t) for t in c.target_unit_ids})
                note = f"defined as {', '.join(where)}" if where else "defined in the supplied files"
                if len(c.target_unit_ids) > 1:
                    note += f"; {len(c.target_unit_ids)} versions (overloads), the one used depends on the argument types"
            elif c.resolution == "not_in_input":
                note = "not found in the supplied files"
            elif c.resolution == "builtin":
                note = "Oracle built-in"
            elif c.resolution == "ambiguous":
                note = "several definitions in the supplied files match"
            else:
                note = "could not be identified"
            items.append(f"{text} ({note})")
        if builtin_names:
            items.append(f"Oracle built-ins: {', '.join(builtin_names)}")
        return "; ".join(items)

    def errors(self, unit: n.ProgramUnit) -> tuple[list[str], list[str]]:
        raised, handled = [], []
        from ..ast.walk import unit_statements
        for st in unit_statements(unit, include_nested=False):
            if isinstance(st, n.Raise):
                if st.application_error:
                    raised.append(self.app_error(st))
                elif st.exception is not None:
                    name = self.labels.reference_form("exception", st.exception.canonical, st.exception.text)
                    raised.append(f"the {name} exception")
                else:
                    raised.append("passes on the exception being handled")
        blocks = [s for s in unit_statements(unit, include_nested=False) if isinstance(s, n.Block)]
        for b in blocks:
            if b.exception_block is not None:
                for h in b.exception_block.handlers:
                    for e in h.exceptions:
                        name = self.labels.reference_form("exception", e.canonical, e.text) \
                            if e.parts != ("OTHERS",) else "OTHERS (all other exceptions)"
                        if name not in handled:
                            handled.append(name)
        return list(dict.fromkeys(raised)), handled

    def app_error(self, st: n.Raise) -> str:
        code = self.ex.value(st.error_code)
        if isinstance(st.message, n.Literal) and st.message.literal_type == "string":
            return f'error {code} "{_unquote(st.message.value)}"'
        if st.message is not None:
            return f"error {code} with the message {self.ex.value(st.message)}"
        return f"error {code}"

    def transactions(self, unit: n.ProgramUnit) -> str:
        from ..ast.walk import unit_statements
        ops = []
        for st in unit_statements(unit, include_nested=False):
            if isinstance(st, n.TransactionControl):
                ops.append({"COMMIT": "makes changes permanent (commit)",
                            "ROLLBACK": "undoes uncommitted changes (rollback)" if not st.savepoint
                            else f"undoes changes back to savepoint {st.savepoint.lower()}",
                            "SAVEPOINT": f"marks savepoint {(st.savepoint or '').lower()}"}.get(st.operation,
                                                                                            st.operation.lower()))
        ops = list(dict.fromkeys(ops))
        if unit.autonomous_transaction:
            ops.insert(0, "runs as an autonomous transaction")
        return "; ".join(ops)

    def status_text(self, unit: n.ProgramUnit, refs: UnitReferences, ctx: RenderContext) -> str:
        preserved = sum(1 for g in ctx.gaps if g.kind == "PRESERVED SQL")
        failed = sum(1 for g in ctx.gaps if g.kind == "UNTRANSLATED")
        gaps = preserved + failed
        status = "complete" if gaps == 0 else "partial"
        text = f"{status}, {gaps} translation gap{'s' if gaps != 1 else ''}"
        detail = []
        if preserved:
            detail.append(f"{preserved} preserved SQL")
        if failed:
            detail.append(f"{failed} untranslated")
        if detail:
            text += f" ({', '.join(detail)})"
        notes = []
        nii = len({c.callee for c in refs.calls if c.resolution == "not_in_input"})
        if nii:
            notes.append(f"{_count(nii, 'called program')} not found in the supplied files")
        amb = len({c.callee for c in refs.calls if c.resolution == "ambiguous"})
        if amb:
            notes.append(f"{_count(amb, 'called program')} with several matching definitions")
        if refs.dynamic_sql:
            notes.append(f"{_count(len(refs.dynamic_sql), 'run-time SQL statement')} not analysed")
        if notes:
            text += "; " + "; ".join(notes)
        return text

    def trigger_text(self, t: n.TriggerInfo) -> str:
        events = " or ".join(e.lower().replace("update of", "update of") for e in t.events) or "its event"
        from ..resolve.references import relation_id
        table = f" on {self.labels.relation(relation_id(t.table), t.table.text, t.table.span)}" if t.table else ""
        text = f"{t.timing.lower()} {events}{table}"
        if t.for_each_row:
            text += ", for each row"
        if t.when_condition is not None:
            text += f", only when {self.ex.condition(t.when_condition)}"
        return text

    def business_declarations(self, unit: n.ProgramUnit) -> list[str]:
        """Constants and literal defaults carry meaning; cursor plumbing does not."""
        out = []
        for d in unit.declarations:
            if d.name is None:
                continue
            if d.kind == "CONSTANT" and d.default is not None:
                out.append(f"- {d.name.lower()} is the constant {self.ex.value(d.default)}")
            elif d.kind == "VARIABLE" and isinstance(d.default, n.Literal) and d.default.literal_type != "null":
                out.append(f"- {d.name.lower()} starts as {self.ex.value(d.default)}")
            elif d.kind == "EXCEPTION":
                init = ""
                for p in unit.declarations:
                    if p.pragma == "EXCEPTION_INIT" and p.pragma_arguments and \
                            p.pragma_arguments[0].upper() == d.name and len(p.pragma_arguments) > 1:
                        init = f", linked to Oracle error {p.pragma_arguments[1]}"
                out.append(f"- {d.name.lower()} is a named exception declared here{init}")
        return out

    # ================================================================== statements

    def statements(self, stmts: list[n.Statement], ctx: RenderContext, indent: str) -> list[str]:
        out: list[str] = []
        k = 0
        for st in stmts:
            marker = f"{k + 1}." if indent == "" else "-"
            sub = " " * (len(marker) + 1) if indent == "" else indent + "  "
            lines = self.statement(st, ctx, indent, sub)
            if not lines:
                continue
            k += 1
            first, rest = lines[0], lines[1:]
            label = f"<<{st.label.lower()}>> " if st.label else ""
            if indent == "":
                first += f" *({_lines(st.span.line_start, st.span.line_end)})*"
            out.append(f"{indent}{marker} {label}{first}")
            out.extend(rest)
            if indent == "":
                ctx.step_records.append((st, [out[-1 - len(rest)]] + rest))
        return out

    def statement(self, st: n.Statement, ctx: RenderContext, indent: str, sub: str | None = None) -> list[str]:
        if sub is None:
            sub = indent + ("   " if indent == "" else "  ")
        if st.disposition == Disposition.DELIBERATELY_SUPPRESSED:
            ctx.suppressed += 1
            return []
        if isinstance(st, n.FallbackNode):
            return self.fallback(st, ctx, sub)
        if st.disposition == Disposition.PRESERVED and isinstance(st, n.DmlStatement):
            return self.dml(st, ctx, sub)
        method = getattr(self, "st_" + type(st).__name__, None)
        if method is None:
            return [f"[UNTRANSLATED] {type(st).__name__} (no English rule)"]
        return method(st, ctx, sub)

    def fallback(self, st: n.FallbackNode, ctx: RenderContext, sub: str) -> list[str]:
        # [PRESERVED SQL] only for SQL kept verbatim; any other construct shown as written is [UNTRANSLATED].
        sql = st.construct in SQL_FALLBACK_CONSTRUCTS
        kind = "PRESERVED SQL" if st.disposition == Disposition.PRESERVED and sql else "UNTRANSLATED"
        ctx.gaps.append(Gap(kind, st.span.line_start, st.span.line_end, st.construct, st.reason, st.raw_snippet))
        return [f"[{kind}] {st.reason}"] + self.code_block(st.raw_snippet, sub)

    def code_block(self, text: str, indent: str) -> list[str]:
        body = truncate_snippet(text.strip("\n")).splitlines()
        return [f"{indent}```sql", *(f"{indent}{line}" for line in body), f"{indent}```"]

    # -- simple statements

    def st_Assignment(self, st, ctx, sub):
        return [f"Set {self.target(st.target)} to {self.ex.value(st.value)}."]

    def st_NullStatement(self, st, ctx, sub):
        return ["Do nothing."]

    def st_Return(self, st, ctx, sub):
        return [f"Return {self.ex.value(st.value)}." if st.value is not None else "Return."]

    def st_TransactionControl(self, st, ctx, sub):
        if st.operation == "COMMIT":
            return ["Make all changes so far permanent (commit)."]
        if st.operation == "ROLLBACK":
            return [f"Undo the changes made since savepoint {st.savepoint.lower()} (roll back to the savepoint)."
                    if st.savepoint else "Undo all changes not yet made permanent (roll back)."]
        return [f"Mark savepoint {(st.savepoint or '').lower()}, a point that later changes can be undone back to."]

    def st_Raise(self, st, ctx, sub):
        if st.application_error:
            return [f"Raise {self.app_error(st)}."]
        if st.exception is not None:
            name = self.labels.exception(st.exception.canonical, st.exception.text, st.exception.span)
            return [f"Raise the {name} exception."]
        return ["Pass on the exception being handled (re-raise it)."]

    def st_LoopControl(self, st, ctx, sub):
        target = f" <<{st.target_label.lower()}>>" if st.target_label else ""
        verb = "Stop the loop" if st.control == "EXIT" else "Skip to the next round of the loop"
        verb = verb.replace("the loop", f"loop{target}") if target else verb
        if st.condition is not None:
            return [f"{verb} if {self.ex.condition(st.condition)}."]
        return [f"{verb}."]

    def st_CallStatement(self, st, ctx, sub):
        name = callee_text(st.callee)
        if st.collection_method:
            coll = ".".join(name.split(".")[:-1])
            method = st.callee.parts[-1]
            num = self.ex.value(st.arguments[0].value) if st.arguments else "1"
            if method in COLLECTION_METHOD_PHRASE and (method != "DELETE" or not st.arguments):
                return [COLLECTION_METHOD_PHRASE[method].format(n=num, c=coll) + "."]
            return [f"Apply {method} to collection {coll}" + (f" with {self.ex.arguments(st.arguments)}."
                                                              if st.arguments else ".")]
        if st.resolution == "builtin" and st.callee.canonical in BUILTIN_CALL_PHRASE:
            return [BUILTIN_CALL_PHRASE[st.callee.canonical].format(args=self.ex.arguments(st.arguments))]
        label = self.labels.program_unit(st.callee.canonical, name, st.callee.span)
        if st.arguments:
            return [f"Call {label} with {self.ex.arguments(st.arguments)}."]
        return [f"Call {label}."]

    def st_DynamicSql(self, st, ctx, sub):
        if st.kind == "DBMS_SQL" and st.dbms_sql_call is not None:
            c = st.dbms_sql_call
            note = " (SQL built at run time; its text is not analysed)" if st.sql_expression is not None else ""
            return [f"Call {callee_text(c.callee)} with {self.ex.arguments(c.arguments)}{note}."]
        text = f"Run a SQL statement built at run time from {self.ex.value(st.sql_expression)}"
        if st.kind == "OPEN_FOR":
            text = f"Open cursor {st.cursor.lower() if st.cursor else ''} for a query built at run time from " \
                   f"{self.ex.value(st.sql_expression)}"
        if st.bind_arguments:
            binds = ", ".join((m.lower() + " " if m and m != "IN" else "") + self.ex.value(e) for m, e in st.bind_arguments)
            text += f", passing {binds}"
        if st.into_targets:
            text += f", and keep the result in {', '.join(self.target(t) for t in st.into_targets)}"
        return [text + "; its text is not analysed."]

    def st_CursorOperation(self, st, ctx, sub):
        cur = st.cursor.lower()
        if st.operation == "OPEN":
            args = f" (given {', '.join(self.ex.value(a) for a in st.arguments)})" if st.arguments else ""
            return [f"Open cursor {cur}{args}{self.cursor_query_suffix(st.cursor, ctx)}."]
        if st.operation == "FETCH":
            return [f"Read the next record from cursor {cur} into {', '.join(self.target(t) for t in st.into_targets)}."]
        return [f"Close cursor {cur}."]

    def st_BulkCollect(self, st, ctx, sub):
        into = ", ".join(self.target(t) for t in st.collections)
        if st.limit is not None:
            return [f"Read the next batch of up to {self.ex.value(st.limit)} records from cursor "
                    f"{st.cursor.lower()} into {into}."]
        return [f"Read all remaining records from cursor {st.cursor.lower()} into {into}."]

    # -- compound statements

    def st_Block(self, st, ctx, sub):
        out = ["Run the following block:"]
        for d in st.declarations:
            if d.kind == "CONSTANT" and d.default is not None and d.name:
                out.append(f"{sub}- ({d.name.lower()} is the constant {self.ex.value(d.default)})")
        out += self.statements(st.statements, ctx, sub)
        if st.exception_block is not None:
            out += self.handlers(st.exception_block, ctx, sub, scope="this block")
        return out

    def st_IfStatement(self, st, ctx, sub):
        """ELSIF/ELSE are paragraphs inside the same list item, preceded by a blank
        line so Markdown does not merge them into the previous bullet."""
        lines: list[str] = []
        for i, (cond, body) in enumerate(st.branches):
            cl = self.ex.condition_lines(cond, sub)
            head = ("If " if i == 0 else "Otherwise, if ") + cl[0] + ":" if len(cl) == 1 else                 ("If " if i == 0 else "Otherwise, if ") + cl[0]
            if i == 0:
                lines.append(head)
            else:
                lines += ["", f"{sub}{head}"]
            lines += cl[1:]
            lines += self.statements(body, ctx, sub) or [f"{sub}- Do nothing."]
        if st.else_body is not None:
            lines += ["", f"{sub}Otherwise:"]
            lines += self.statements(st.else_body, ctx, sub) or [f"{sub}- Do nothing."]
        return lines

    def st_CaseStatement(self, st, ctx, sub):
        out = [f"Depending on {self.ex.value(st.subject)}:" if st.subject is not None else "Check the cases in order:"]
        for when, body in st.whens:
            cond = f"When it is {self.ex.value(when)}:" if st.subject is not None else \
                f"When {self.ex.condition(when)}:"
            out.append(f"{sub}- {cond}")
            out += self.statements(body, ctx, sub + "  ")
        if st.else_body is not None:
            out.append(f"{sub}- Otherwise:")
            out += self.statements(st.else_body, ctx, sub + "  ")
        else:
            out.append(f"{sub}- Otherwise: raise the CASE_NOT_FOUND exception (no ELSE branch).")
        return out

    def st_CursorLoop(self, st, ctx, sub):
        rec = st.record.lower()
        if st.query is not None:
            head = f"For each record {self.inline(st.query, verb=False)} (called {rec}):"
        else:
            args = f" (given {', '.join(self.ex.value(a) for a in st.cursor_arguments)})" if st.cursor_arguments else ""
            suffix = self.cursor_query_suffix(st.cursor, ctx)
            decl = self._cursor_decl(st.cursor, ctx.unit)
            long_query = len(suffix) > LONG_LINE and decl is not None and decl.cursor_query is not None
            src = f"cursor {st.cursor.lower()}{args}{'' if long_query else suffix}"
            if st.explicit and st.fetch_targets:
                into = ", ".join(self.target(t) for t in st.fetch_targets)
                head = f"For each record returned by {src}, read into {into}:"
            else:
                head = f"For each record returned by {src} (called {rec}):"
            if long_query:
                # A long cursor query is one bullet per part, each joined sub-query nested under its join.
                for m in st.suppressed_mechanics:
                    ctx.suppressed += 1
                found = [f"{sub}- The cursor finds:"] + self.query_lines(decl.cursor_query, sub + "  ")
                return [head] + found + (self.statements(st.body, ctx, sub) or [f"{sub}- Do nothing."])
        for m in st.suppressed_mechanics:
            ctx.suppressed += 1
        return [head] + (self.statements(st.body, ctx, sub) or [f"{sub}- Do nothing."])

    def cursor_query_suffix(self, cursor: str, ctx: RenderContext) -> str:
        decl = self._cursor_decl(cursor, ctx.unit)
        if decl is None or decl.cursor_query is None:
            return ""
        if decl.cursor_query.preserved_features:
            return " (its query is preserved SQL, see the cursor declaration)"
        return f", which finds {self.inline(decl.cursor_query, verb=False, with_columns=True)}"

    def value_types(self, unit: n.ProgramUnit) -> dict[str, str]:
        """Variables, constants and parameters declared as numbers or dates. Package-level ones first,
        so a unit's own declaration wins. %TYPE and other anchored types stay unknown."""
        from .expressions import DATE_TYPES, NUMERIC_TYPES
        types: dict[str, str] = {}
        items = [*self.package_declarations.get(unit.package or "", []), *unit.declarations, *unit.parameters]
        for d in items:
            if getattr(d, "kind", "VARIABLE") not in ("VARIABLE", "CONSTANT") or not d.name or not d.datatype:
                continue
            m = re.match(r"[A-Za-z_]+", d.datatype)
            word = m.group(0).upper() if m else ""
            if "%" in d.datatype:
                continue
            if word in NUMERIC_TYPES:
                types[d.name.upper()] = "number"
            elif word in DATE_TYPES:
                types[d.name.upper()] = "date"
        return types

    def _cursor_decl(self, cursor: str, unit: n.ProgramUnit):
        for d in unit.declarations:
            if d.kind == "CURSOR" and d.name == cursor:
                return d
        pkg_decls = self.package_declarations.get(unit.package or "", [])
        for d in pkg_decls:
            if d.kind == "CURSOR" and d.name == cursor:
                return d
        return None

    def st_BoundedOrWhileLoop(self, st, ctx, sub):
        if st.loop_kind == "FOR_RANGE":
            lo, hi = self.ex.value(st.lower), self.ex.value(st.upper)
            head = f"For {st.index.lower()} from {hi} down to {lo}:" if st.reverse else \
                f"For {st.index.lower()} from {lo} to {hi}:"
        elif st.loop_kind == "WHILE":
            head = f"While {self.ex.condition(st.condition)}, repeat:"
        else:
            head = "Repeat the following until the loop is stopped:"
        return [head] + (self.statements(st.body, ctx, sub) or [f"{sub}- Do nothing."])

    def st_Forall(self, st, ctx, sub):
        if st.bounds == "RANGE":
            rng = f"from {self.ex.value(st.lower)} to {self.ex.value(st.upper)}"
        else:
            rng = f"in the {st.bounds.lower()} {self.ex.value(st.collection)}"
        save = ", saving errors and continuing (SAVE EXCEPTIONS)" if st.save_exceptions else ""
        head = f"For each {st.index.lower()} {rng}, as one bulk operation{save}:"
        body = self.statements([st.dml], ctx, sub) if st.dml is not None else []
        return [head] + body

    # -- exception handlers

    def handlers(self, eb: n.ExceptionBlock, ctx: RenderContext, indent: str, scope: str = "the block") -> list[str]:
        out = []
        for h in eb.handlers:
            names = [e for e in h.exceptions]
            if any(e.parts == ("OTHERS",) for e in names):
                head = "For all other exceptions not matched by a preceding handler:"
            else:
                listed = " or ".join(f"the {self.labels.exception(e.canonical, e.text, e.span)} exception"
                                     for e in names)
                head = f"If {listed} is raised anywhere in {scope}:"
            body = self.statements(h.body, ctx, indent + ("   " if indent == "" else "  "))
            out.append(f"{indent}- **{head}**" if indent == "" else f"{indent}- {head}")
            out += body
            if indent == "":
                ctx.handler_records.append((h, [out[-1 - len(body)]] + body))
        return out

    # ================================================================== DML and queries

    def st_DmlStatement(self, st, ctx, sub):
        return self.dml(st, ctx, sub)

    def dml(self, st: n.DmlStatement, ctx: RenderContext, sub: str) -> list[str]:
        preserved_block: list[str] = []
        if st.disposition == Disposition.PRESERVED:
            q = st.query
            feats = ", ".join(sorted(set(q.preserved_features))) if q is not None else "unsupported SQL"
            raw = q.raw_text if q is not None and q.raw_text else ""
            ctx.gaps.append(Gap("PRESERVED SQL", st.span.line_start, st.span.line_end, "preserved_sql",
                                f"{st.operation.replace('_', ' ').lower()} uses {feats}; the query is shown as written",
                                raw))
            preserved_block = [f"{sub}[PRESERVED SQL] query uses {feats}:"] + self.code_block(raw, sub)
        op = st.operation
        target = self.source_text(st.target) if st.target is not None else ""
        if op == "OPEN_FOR_QUERY":
            cur = (st.cursor or "").lower()
            if st.disposition == Disposition.PRESERVED:
                return [f"Open cursor variable {cur} for the query below."] + preserved_block
            return [f"Open cursor variable {cur} to find {self.inline(st.query, with_columns=True)}."]
        if op == "SELECT_INTO":
            if st.disposition == Disposition.PRESERVED:
                into = ", ".join(self.target(t) for t in st.query.into_targets)
                return [f"Find values with the query below, and keep them in {into}."] + preserved_block
            text = self.select_into(st.query)
            if len(text) > LONG_LINE and (st.query.where is not None or st.query.joins):
                return [self.select_into_head(st.query) + ":"] + self.query_clause_lines(st.query, sub)
            return [text + "."]
        if op == "INSERT":
            if st.query is not None:
                cols = f" ({', '.join(c.lower() for c in st.columns)})" if st.columns else ""
                if st.disposition == Disposition.PRESERVED:
                    return [f"Add to {target}{cols} the records found by the query below."] + preserved_block
                q = st.query
                return [f"Add to {target}{cols} a copy of {self.select_columns(q)} for each record "
                        f"{self.query_tail(q)}."]
            if st.columns and len(st.columns) == len(st.values):
                lines = [f"Add a record to {target} with:"]
                for c, v in zip(st.columns, st.values):
                    lines.append(f"{sub}- {self.labels.column(self._rid(st.target), c, c.lower(), v.span)} set to "
                                 f"{self._status_assign(st.target, c, v)}")
                return lines + self.returning(st, sub)
            values = ", ".join(self.ex.value(v) for v in st.values)
            return [f"Add a record to {target} with the values ({values})."] + self.returning(st, sub)
        if op == "UPDATE":
            lines = [f"Update the records in {target} where {self.ex.condition(st.where)}:" if st.where is not None
                     else f"Update every record in {target}:"]
            for col, v in st.assignments:
                lines.append(f"{sub}- set {self.labels.column(self._rid(st.target), col, col.lower(), v.span)} to "
                             f"{self._status_assign(st.target, col, v)}")
            return lines + self.returning(st, sub) + preserved_block
        if op == "DELETE":
            if st.where is not None:
                return [f"Delete the records in {target} where {self.ex.condition(st.where)}."] \
                    + self.returning(st, sub) + preserved_block
            return [f"Delete every record in {target}."] + self.returning(st, sub) + preserved_block
        if op == "MERGE":
            values = self.dual_values(st.merge_source)
            if values is not None:
                # MERGE ... USING (SELECT ... FROM dual): the source is a set of values, not a table.
                alias = st.merge_source.alias
                called = f" (called {alias.lower()})" if alias else ""
                lines = [f"Combine the values below{called} into {target}, matching records where "
                         f"{self.ex.condition(st.merge_condition)}:", f"{sub}- using these values:"]
                lines += [f"{sub}  - {v}" for v in values]
            else:
                src = self.source_text(st.merge_source) if st.merge_source is not None else "the source"
                lines = [f"Combine {src} into {target}, matching records where "
                         f"{self.ex.condition(st.merge_condition)}:"]
            if st.assignments:
                lines.append(f"{sub}- if a matching record exists, update it:")
                for col, v in st.assignments:
                    lines.append(f"{sub}  - set {self.labels.column(self._rid(st.target), col, col.lower(), v.span)} "
                                 f"to {self._status_assign(st.target, col, v)}")
            if st.merge_insert_values:
                cols = f" ({', '.join(c.lower() for c in st.merge_insert_columns)})" if st.merge_insert_columns else ""
                lines.append(f"{sub}- if no matching record exists, add a record{cols} with the values "
                             f"({', '.join(self.ex.value(v) for v in st.merge_insert_values)})")
            if st.where is not None:
                lines.append(f"{sub}- only where {self.ex.condition(st.where)}")
            return lines + preserved_block
        return [f"[UNTRANSLATED] {op}"]

    def returning(self, st: n.DmlStatement, sub: str) -> list[str]:
        if not st.returning:
            return []
        return [f"{sub}- then read back {', '.join(self.ex.value(e) for e in st.returning)} into "
                f"{', '.join(self.target(t) for t in st.returning_into)}"]

    def _rid(self, src) -> str | None:
        from ..resolve.references import relation_id
        return relation_id(src.name) if isinstance(src, n.RelationReference) and not src.is_cte else None

    def _status_assign(self, target, column: str, v: n.Expr) -> str:
        rendered = self.ex.value(v)
        if isinstance(v, n.Literal) and v.literal_type in ("string", "number"):
            return self.labels.status_value(self._rid(target), column, rendered, v.span)
        return rendered

    def _found_and_kept(self, q: n.QueryExpression) -> tuple[str, str]:
        """('conversion_rate', 'keep it in v_rate'), or a paired form for several columns."""
        targets = [self.target(t) for t in q.into_targets]
        exprs = [it for it in q.select_list if it.expression is not None]
        if q.bulk_collect:
            return f"all {_wrap(self.select_columns(q))}", f"keep them in {_and(targets)}"
        if len(q.select_list) == 1 and q.select_list[0].expression is None:
            return "the whole record", f"keep it in {_and(targets)}"
        if len(exprs) == len(q.select_list) == len(targets) > 1 and not q.distinct:
            pairs = [f"{_wrap(self.ex.value(it.expression))} (kept in {t})" for it, t in zip(exprs, targets)]
            return _and(pairs), ""
        if len(targets) == 1:
            return _wrap(self.select_columns(q)), f"keep it in {targets[0]}"
        return _wrap(self.select_columns(q)), f"keep them in {_and(targets)}"

    def select_into(self, q: n.QueryExpression) -> str:
        found, kept = self._found_and_kept(q)
        text = f"Find {found} {self.query_tail(q)}".strip()
        return f"{text}, and {kept}" if kept else text

    def select_into_head(self, q: n.QueryExpression) -> str:
        found, kept = self._found_and_kept(q)
        return f"Find {found}" + (f" and {kept}" if kept else "")

    def select_columns(self, q: n.QueryExpression, as_list: bool = False):
        items = []
        for it in q.select_list:
            if it.expression is None:
                items.append("all columns" if not it.star_qualifier else f"all columns of {it.star_qualifier.lower()}")
            else:
                v = self.ex.value(it.expression)
                items.append(f"{v} (called {it.alias.lower()})" if it.alias else v)
        if as_list:
            return items
        prefix = "distinct " if q.distinct else ""
        if len(items) > 1:
            items = [f"({i})" if ", " in i else i for i in items]
        return prefix + ", ".join(items)

    def query_tail(self, q: n.QueryExpression) -> str:
        parts = []
        srcs = [self.source_text(s) for s in q.sources if not is_dual(s)]
        if srcs:
            parts.append("in " + " together with ".join(srcs))
        for j in q.joins:
            parts.append(self.join_text(j))
        if q.where is not None:
            parts.append(f"where {self.ex.condition(q.where)}")
        if q.group_by:
            keys = [self.ex.value(g) for g in q.group_by]
            parts.append(f"grouped by {_and(keys)}")
        if q.having is not None:
            parts.append(f"keeping only those where {self.ex.condition(q.having)}")
        if q.order_by:
            parts.append("sorted by " + ", ".join(
                self._order_key(o.expression) + (", descending" if o.direction == "DESC" else "")
                + (f" (records with no value {o.nulls.lower()})" if o.nulls else "") for o in q.order_by))
        text = " ".join(parts)
        if q.for_update:
            text += " (locking the records found)"
        return text

    def _long_subquery(self, s) -> bool:
        return isinstance(s, n.SubquerySource) and not s.query.preserved_features \
            and len(self.source_text(s)) > LONG_LINE

    @staticmethod
    def _called(s) -> str:
        return f" (called {s.alias.lower()})" if s.alias else ""

    def dual_values(self, s) -> list[str] | None:
        """['emp_rec.employee_id (called employee_id)', ...] for (SELECT ... FROM dual); else None."""
        if not isinstance(s, n.SubquerySource):
            return None
        q = s.query
        if q.preserved_features or len(q.sources) != 1 or not is_dual(q.sources[0]) or q.joins \
                or q.where is not None or q.group_by or q.set_operations:
            return None
        return self.select_columns(q, as_list=True)

    def join_text(self, j: n.Join, src: str | None = None) -> str:
        jt = " ".join(j.join_type.lower().split())
        src = src or self.source_text(j.source)
        cond = ""
        if j.condition is not None:
            cond = f", matched where {self.ex.condition(j.condition)}"
        elif j.using_columns:
            cond = f", matched on equal {_and([c.lower() for c in j.using_columns])}"
        if jt in ("left outer", "left"):
            return f"plus any matching records in {src}{cond} (kept even when nothing matches)"
        if jt in ("right outer", "right"):
            return f"together with every record in {src}{cond} (kept even when nothing matches)"
        if jt in ("full outer", "full"):
            return f"together with {src}{cond} (unmatched records from both sides are kept)"
        if jt == "cross":
            return f"combined with every record in {src}"
        return f"together with {src}{cond}"

    def _order_key(self, e: n.Expr) -> str:
        if isinstance(e, n.Literal) and e.literal_type == "number":
            ordinal = {"1": "first", "2": "second", "3": "third", "4": "fourth", "5": "fifth"}.get(e.value)
            return f"the {ordinal} value found" if ordinal else f"value number {e.value} of those found"
        return self.ex.value(e)

    def query_lines(self, q: n.QueryExpression, sub: str) -> list[str]:
        """A long query as bullets: what it finds, then one bullet per clause."""
        cols = self.select_columns(q)
        if len(cols) > LONG_LINE and len(q.select_list) > 1:
            items = self.select_columns(q, as_list=True)
            head = "these distinct values:" if q.distinct else "these values:"
            out = [f"{sub}- {head}"] + [f"{sub}  - {i}" for i in items]
        else:
            out = [f"{sub}- {cols}"]
        return out + self.query_clause_lines(q, sub)

    def query_clause_lines(self, q: n.QueryExpression, sub: str) -> list[str]:
        """Long queries: one bullet per clause, conditions as nested bullets. A long sub-query in FROM or
        JOIN is nested under its own bullet instead of being one bracketed phrase."""
        out = []
        srcs = [s for s in q.sources if not is_dual(s)]
        if len(srcs) == 1 and self._long_subquery(srcs[0]):
            out.append(f"{sub}- in the results of this query{self._called(srcs[0])}:")
            out += self.query_lines(srcs[0].query, sub + "  ")
        elif srcs:
            out.append(f"{sub}- in {' together with '.join(self.source_text(s) for s in srcs)}")
        for j in q.joins:
            if self._long_subquery(j.source):
                out.append(f"{sub}- {self.join_text(j, 'the results of this query' + self._called(j.source))}:")
                out += self.query_lines(j.source.query, sub + "  ")
            else:
                out.append(f"{sub}- {self.join_text(j)}")
        if q.where is not None:
            cl = self.ex.condition_lines(q.where, sub)
            out.append(f"{sub}- where {cl[0]}")
            out += cl[1:]
        rest = n.QueryExpression(span=q.span, group_by=q.group_by, having=q.having, order_by=q.order_by,
                                 for_update=q.for_update)
        out += [f"{sub}- {part}" for part in _split_tail(self.query_tail(rest))]
        return out

    def inline(self, q: n.QueryExpression, verb: bool = True, with_columns: bool = False) -> str:
        """A query as a phrase: 'conversion_rate in gl_daily_rates_v where ...'."""
        if q.preserved_features:
            return "with a query shown as written"
        tail = self.query_tail(q)
        if with_columns or verb:
            return f"{self.select_columns(q)} {tail}".strip()
        return tail

    def exists_phrase(self, q: n.QueryExpression) -> str:
        return self.query_tail(q)

    def values_phrase(self, q: n.QueryExpression, single: bool = False) -> str:
        """'customer_id values found in syn_customers where ...' (IN / = subqueries)."""
        noun = "value" if single else "values"
        if q.preserved_features:
            return f"{noun} found by a query shown as written"
        return f"{self.select_columns(q)} {noun} found {self.query_tail(q)}"

    def source_text(self, s) -> str:
        if isinstance(s, n.RelationReference):
            from ..resolve.references import relation_id
            text = s.name.text if s.is_cte else self.labels.relation(relation_id(s.name), s.name.text, s.span)
            if s.is_cte:
                text = f"the named subquery {s.name.text}"
            return f"{text} ({s.alias.lower()})" if s.alias else text
        if isinstance(s, n.SubquerySource):
            inner = self.inline(s.query, with_columns=True)
            return f"[{inner}]" + (f" (called {s.alias.lower()})" if s.alias else "")
        if isinstance(s, n.RawSource):
            return f"`{' '.join(s.text.split())}`" + (f" ({s.alias.lower()})" if s.alias else "")
        return "?"

    def target(self, e: n.Expr) -> str:
        if isinstance(e, n.NameReference):
            return e.name.text
        return self.ex.value(e)


LONG_LINE = 160


def _lines(a: int, b: int) -> str:
    return f"line {a}" if a == b else f"lines {a}-{b}"


def _and(items: list[str]) -> str:
    items = list(items)
    if len(items) <= 1:
        return "".join(items)
    return ", ".join(items[:-1]) + " and " + items[-1]


def _split_tail(tail: str) -> list[str]:
    pieces = re.split(r" (?=grouped by |keeping only those where |sorted by |\(locking the records found\))", tail)
    return [p for p in pieces if p]


def _wrap(text: str) -> str:
    """Bracket a phrase that contains a comma so a following 'into'/'and' cannot attach to part of it."""
    return f"({text})" if ", " in text and not text.startswith("(") else text


def comment_text(comment: str) -> str:
    """Comment text without its comment markers, as one line."""
    text = comment.strip()
    if text.startswith("/*"):
        text = text[2:]
        if text.endswith("*/"):
            text = text[:-2]
    lines = []
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("--"):
            line = line[2:]
        lines.append(line.strip(" *"))
    return " ".join(" ".join(lines).split())


def _unquote(lit: str) -> str:
    if len(lit) >= 2 and lit[0] == "'" and lit[-1] == "'":
        return lit[1:-1].replace("''", "'")
    return lit


def _count(k: int, noun: str) -> str:
    words = {1: "one", 2: "two", 3: "three", 4: "four", 5: "five"}
    return f"{words.get(k, str(k))} {noun}{'s' if k != 1 else ''}"
