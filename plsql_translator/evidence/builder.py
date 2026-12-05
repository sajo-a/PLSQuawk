"""`evidence/evidence.json`: per-unit facts for AI document generation.

Written only with `--evidence`. Every fact comes from the AST, the resolver, the
grouping and the English the renderer already produced; nothing is parsed back
out of English prose. The output is deterministic (units sorted by unit_id, as in
the group JSON; lists in source order).

Source text policy. Whole units of raw source are never written here.
Source text that the English already quotes is listed per step under `quoted`,
tagged `string_literal` or `preserved_sql`, and issue snippets are tagged
`issue_snippet`, so the payload builder can switch each kind off. Dynamic SQL is
listed as metadata only; its expression text appears only inside step English.
"""

from __future__ import annotations

import re
from dataclasses import fields

from .. import __version__
from ..ast import nodes as n
from ..ast.walk import iter_statements, unit_statements
from ..diagnostics.model import Disposition
from ..glossary.loader import Glossary
from ..group.documents import Grouping, UnitEntry, _issue_owner, all_units, unit_reads_writes
from ..project import ProjectAnalysis
from ..render.english import comment_text
from ..reports import all_issues

EVIDENCE_SCHEMA_VERSION = "1.0"
EVIDENCE_PATH = "evidence/evidence.json"

# Closed list of step kinds, in the order they are reported.
KINDS = ("dml", "predicate", "call", "assignment", "loop", "exception", "transaction", "dynamic_sql",
         "output", "return", "declaration", "control")
_STEP_HEAD = re.compile(r"^(\d+)\. ")
_LINES_TAIL = re.compile(r" \*\((?:line|lines) [\d-]+\)\*$")
_FENCE = re.compile(r"```sql\n.*?\n *```", re.DOTALL)


def build_evidence(project: ProjectAnalysis, grouping: Grouping, captured: dict[str, dict],
                   glossary: Glossary | None) -> dict:
    units = {u.unit_id: u for u in all_units(project)}
    issues = _issue_owner(all_issues(project), grouping.entries)
    out = []
    for e in grouping.entries:
        unit = units.get(e.unit_id)
        entry = _base(e, grouping.group_of(e))
        if unit is None or e.english is None:          # a region that could not be parsed
            entry["unparsed_reason"] = e.unparsed_reason
        else:
            entry.update(_unit_facts(unit, e, captured.get(e.unit_id, {}), glossary or Glossary()))
        entry["issues"] = [_issue(i) for i in issues.get(e.unit_id, [])]
        out.append(entry)
    return {"evidence_schema_version": EVIDENCE_SCHEMA_VERSION, "tool_version": __version__,
            "glossary_applied": glossary is not None, "units": out}


# ------------------------------------------------------------------ unit facts


def _base(e: UnitEntry, gid: str) -> dict:
    return {"unit_id": e.unit_id, "name": e.name, "unit_type": e.unit_type, "package": e.package,
            "parent_unit_id": e.parent_unit_id, "source_file": e.source_file, "line_start": e.line_start,
            "line_end": e.line_end, "translation_status": e.status,
            "dependencies_incomplete": e.dependencies_incomplete, "group_id": gid}


def _unit_facts(u: n.ProgramUnit, e: UnitEntry, cap: dict, glossary: Glossary) -> dict:
    refs = e.refs
    literals = _string_literals(u)
    return {
        "visibility": u.visibility,
        "header_comment": comment_text(u.header_comment) if u.header_comment else None,
        "parameters": [{"name": p.name, "mode": p.mode, "datatype": p.datatype, "has_default": p.default is not None}
                       for p in u.parameters],
        "returns": u.returns,
        "trigger": _trigger(u, cap),
        "autonomous_transaction": u.autonomous_transaction,
        "reads": _relations(refs, glossary, ("read", "trigger"), unit_reads_writes(refs)[0]),
        "writes": _relations(refs, glossary, ("write",), unit_reads_writes(refs)[1]),
        "calls": _calls(refs),
        "builtins": sorted({c.callee for c in refs.calls if c.resolution == "builtin"}) if refs else [],
        "raises": _raises(u),
        "handlers": _handlers(u),
        "transactions": _transactions(u),
        "dynamic_sql": [{"kind": d["kind"], "line_start": d["line_start"], "line_end": d["line_end"],
                         "cursor": d["cursor"], "dbms_sql_call": d["dbms_sql_call"],
                         "bind_count": len(d["bind_arguments"]), "into_count": len(d["into_targets"])}
                        for d in e.dynamic_sql],
        "steps": [_step(st, lines, cap.get("gaps", []), literals) for st, lines in cap.get("step_records", [])],
        "handler_steps": [_handler_step(k, h, lines, literals)
                          for k, (h, lines) in enumerate(cap.get("handler_records", []), 1)],
        "gaps": [{"kind": "preserved_sql" if g.kind == "PRESERVED SQL" else "untranslated",
                  "line_start": g.line_start, "line_end": g.line_end, "construct": g.construct, "reason": g.reason}
                 for g in cap.get("gaps", [])],
    }


def _trigger(u: n.ProgramUnit, cap: dict) -> dict | None:
    t = u.trigger
    if t is None:
        return None
    fires = next((line.split("**Fires:** ", 1)[1] for line in cap.get("summary", []) if "**Fires:** " in line), None)
    return {"timing": t.timing, "events": list(t.events), "table": t.table.canonical if t.table else None,
            "for_each_row": t.for_each_row, "fires_english": fires}


def _relations(refs, glossary: Glossary, access: tuple[str, ...], ids: list[str]) -> list[dict]:
    out = []
    for rid in ids:
        lines = sorted({r.span.line_start for r in refs.relations if r.relation == rid and r.access in access})
        entry = glossary.relation(rid)
        out.append({"relation_id": rid, "label": entry.english_label if entry else None, "lines": lines})
    return out


def _calls(refs) -> list[dict]:
    seen: dict[tuple, dict] = {}
    for c in refs.calls if refs is not None else []:
        if c.resolution == "builtin":
            continue
        item = seen.setdefault((c.callee, c.resolution), {"callee": c.callee, "resolution": c.resolution,
                                                          "target_unit_ids": list(c.target_unit_ids), "lines": []})
        if c.span.line_start not in item["lines"]:
            item["lines"].append(c.span.line_start)
    for item in seen.values():
        item["lines"].sort()
    return sorted(seen.values(), key=lambda c: (c["callee"], c["resolution"]))


# ------------------------------------------------------------------ errors and transactions


def _handler_bodies(u: n.ProgramUnit) -> list[tuple[n.ExceptionHandler, list[n.Statement]]]:
    out = []
    for st in unit_statements(u, include_nested=False):
        if isinstance(st, n.Block) and st.exception_block is not None:
            out += [(h, h.body) for h in st.exception_block.handlers]
    return out


def _in_handler_ids(u: n.ProgramUnit) -> set[int]:
    return {id(s) for _, body in _handler_bodies(u) for s in iter_statements(body)}


def _raises(u: n.ProgramUnit) -> list[dict]:
    in_handler = _in_handler_ids(u)
    out = []
    for st in unit_statements(u, include_nested=False):
        if not isinstance(st, n.Raise):
            continue
        if st.application_error:
            code = st.error_code.value if isinstance(st.error_code, n.Literal) else "expression"
            msg = None if st.message is None else (
                "string_literal" if isinstance(st.message, n.Literal) and st.message.literal_type == "string"
                else "expression")
            item = {"kind": "application_error", "code": code, "exception": None, "message_kind": msg}
        elif st.exception is not None:
            item = {"kind": "named", "code": None, "exception": st.exception.canonical, "message_kind": None}
        else:
            item = {"kind": "reraise", "code": None, "exception": None, "message_kind": None}
        item.update(line_start=st.span.line_start, line_end=st.span.line_end, in_handler=id(st) in in_handler)
        out.append(item)
    return out


def _handlers(u: n.ProgramUnit) -> list[dict]:
    """Every handler in the unit. `reraises`: the handler body raises (a re-raise, a
    named exception or an application error). `swallows`: it does not, so the error
    stops here. Both are syntactic facts; a call that raises is not followed."""
    out = []
    for h, body in _handler_bodies(u):
        statements = list(iter_statements(body))
        raises = any(isinstance(s, n.Raise) for s in statements)
        out.append({"exceptions": [e.canonical for e in h.exceptions], "line_start": h.span.line_start,
                    "line_end": h.span.line_end, "actions": _kinds(statements), "reraises": raises,
                    "swallows": not raises})
    return out


def _transactions(u: n.ProgramUnit) -> list[dict]:
    in_handler = _in_handler_ids(u)
    return [{"operation": st.operation, "savepoint": st.savepoint, "line": st.span.line_start,
             "in_handler": id(st) in in_handler}
            for st in unit_statements(u, include_nested=False) if isinstance(st, n.TransactionControl)]


# ------------------------------------------------------------------ steps


def _kind(st: n.Statement) -> str | None:
    if isinstance(st, (n.DmlStatement, n.BulkCollect)):
        return "dml"
    if isinstance(st, (n.IfStatement, n.CaseStatement)):
        return "predicate"
    if isinstance(st, n.CallStatement):
        if st.collection_method:
            return "assignment"
        return "output" if st.callee.canonical.startswith("DBMS_OUTPUT.") else "call"
    if isinstance(st, n.Assignment):
        return "assignment"
    if isinstance(st, (n.CursorLoop, n.BoundedOrWhileLoop, n.Forall)):
        return "loop"
    if isinstance(st, n.Raise):
        return "exception"
    if isinstance(st, n.TransactionControl):
        return "transaction"
    if isinstance(st, n.DynamicSql):
        return "dynamic_sql"
    if isinstance(st, n.Return):
        return "return"
    if isinstance(st, (n.LoopControl, n.NullStatement, n.CursorOperation)):
        return "control"
    if isinstance(st, n.Block) and st.exception_block is not None:
        return "exception"
    return None


def _kinds(statements) -> list[str]:
    found = {k for k in (_kind(s) for s in statements) if k}
    return [k for k in KINDS if k in found]


def _disposition(statements: list[n.Statement]) -> str:
    """translated only when every statement in the step is; otherwise the first other one."""
    for s in statements:
        if s.disposition not in (Disposition.TRANSLATED, Disposition.DELIBERATELY_SUPPRESSED):
            return s.disposition.value
    return Disposition.TRANSLATED.value


def _step(st: n.Statement, lines: list[str], gaps, literals: dict[str, int]) -> dict:
    head = lines[0]
    m = _STEP_HEAD.match(head)
    number = m.group(1) if m else ""
    head = _LINES_TAIL.sub("", head[m.end():] if m else head)
    text = "\n".join([head] + lines[1:])
    statements = list(iter_statements([st]))
    return {"number": number, "line_start": st.span.line_start, "line_end": st.span.line_end,
            "kinds": _kinds(statements), "disposition": _disposition(statements), "english": text,
            "quoted": _quoted(text, st.span, gaps, literals)}


def _handler_step(k: int, h: n.ExceptionHandler, lines: list[str], literals: dict[str, int]) -> dict:
    head = lines[0].strip().replace("**", "")
    head = head[2:] if head.startswith("- ") else head
    text = "\n".join([head] + lines[1:])
    statements = list(iter_statements(h.body))
    return {"number": f"H{k}", "line_start": h.span.line_start, "line_end": h.span.line_end,
            "kinds": _kinds(statements) or ["exception"], "disposition": _disposition(statements),
            "english": text, "quoted": _quoted(text, h.span, [], literals)}


def _quoted(text: str, span, gaps, literals: dict[str, int]) -> list[dict]:
    """Source text that appears verbatim in this English text: fenced preserved or
    untranslated SQL first, then string literals in the order the unit declares them."""
    out: list[dict] = []
    inside = [g for g in gaps if span.line_start <= g.line_start and g.line_end <= span.line_end]
    for k, block in enumerate(_FENCE.findall(text)):
        line = inside[k].line_start if k < len(inside) else span.line_start
        out.append({"kind": "preserved_sql", "text": block, "line": line})
    outside = _FENCE.sub("", text)
    for lit, line in literals.items():
        forms = [lit, f'"{lit[1:-1]}"']
        core = lit[1:-1].strip("%")
        if core and core != lit[1:-1]:
            forms.append(f"'{core}'")     # a LIKE pattern shown as "contains 'X'": still source text
        for form in forms:
            if form in outside and not any(q["text"] == form for q in out):
                out.append({"kind": "string_literal", "text": form, "line": line})
    return out


def _string_literals(u: n.ProgramUnit) -> dict[str, int]:
    """String literals of the unit (declarations and body, not nested units), as
    written, in source order, without duplicates -> the line of the first one."""
    found: list[tuple[int, int, str]] = []

    def walk(obj):
        if isinstance(obj, n.Literal) and obj.literal_type == "string":
            found.append((obj.span.line_start, obj.span.col_start, obj.value))
        if isinstance(obj, n.ProgramUnit) and obj is not u:
            return
        if isinstance(obj, n.Node):
            for f in fields(obj):
                walk(getattr(obj, f.name))
        elif isinstance(obj, (list, tuple)):
            for item in obj:
                walk(item)

    walk(u.declarations)
    walk(u.body)
    first: dict[str, int] = {}
    for line, _, value in sorted(found):
        if len(value) >= 2:
            first.setdefault(value, line)
    return first


def _issue(i: dict) -> dict:
    loc = i.get("location") or {}
    item = {"severity": i["severity"], "stage": i["stage"], "construct": i["construct"], "reason": i["reason"],
            "line_start": loc.get("line_start"), "line_end": loc.get("line_end"), "quoted": []}
    if i.get("raw_snippet"):
        item["quoted"].append({"kind": "issue_snippet", "text": i["raw_snippet"]})
    return item
