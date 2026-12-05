"""Group JSON documents: groups/<group_id>.json.

One document per group, units sorted by unit_id, keys in a fixed order.
`reads` / `writes` hold canonical relation ids; glossary labels only
appear as relation metadata. Built-in calls stay in `calls`.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field, fields

from ..ast import nodes as n
from ..diagnostics.model import Span, TranslationIssue, truncate_snippet
from ..glossary.loader import Glossary
from ..project import ProjectAnalysis
from ..reports import _name_hint, all_issues, disposition_counts, failed_unit_id, issue_data, unit_status
from ..resolve.references import UnitReferences
from .grouping import Assignment, classify_unit, group_id, group_ids, unparsed_assignment

SCHEMA_VERSION = "1.0"
_STEP = re.compile(r"^\d+\. ")


@dataclass(slots=True)
class UnitEntry:
    """Everything the group JSON and the graph need about one grouped unit."""

    unit_id: str
    name: str
    unit_type: str
    package: str | None
    parent_unit_id: str | None
    source_file: str
    line_start: int
    line_end: int
    status: str
    dependencies_incomplete: bool
    refs: UnitReferences | None
    assignment: Assignment
    english: dict | None
    unparsed_reason: str | None = None
    dynamic_sql: list[dict] = field(default_factory=list)


@dataclass(slots=True)
class Grouping:
    entries: list[UnitEntry]                 # sorted by unit_id
    ids: dict[str, str]                      # domain -> group_id

    def group_of(self, entry: UnitEntry) -> str:
        return group_id(entry.assignment, self.ids)


def all_units(project: ProjectAnalysis) -> list[n.ProgramUnit]:
    """Executable units, nested subprograms included."""
    out: list[n.ProgramUnit] = []

    def add(u: n.ProgramUnit):
        out.append(u)
        for nu in u.nested_units:
            add(nu)
    for u in project.units:
        add(u)
    return out


def dependencies_incomplete(unit: n.ProgramUnit, refs: UnitReferences | None) -> bool:
    """Run-time SQL, a fallback construct or a raw FROM source means the
    listed reads/writes/calls may not be all the unit uses."""
    if refs is not None and refs.dynamic_sql:
        return True
    found = False

    def walk(obj):
        nonlocal found
        if found:
            return
        if isinstance(obj, (n.FallbackNode, n.RawSource, n.DynamicSql)):
            found = True
            return
        if isinstance(obj, n.ProgramUnit) and obj is not unit:
            return                                         # nested units are judged on their own
        if isinstance(obj, n.Node):
            for f in fields(obj):
                walk(getattr(obj, f.name))
        elif isinstance(obj, (list, tuple)):
            for item in obj:
                walk(item)

    walk(unit.declarations)
    walk(unit.body)
    return found


def span_text(lines: list[str], span: Span | None) -> str | None:
    """The source text of an inclusive span, exactly as written (preprocessing keeps offsets)."""
    if span is None or not lines or span.line_start < 1 or span.line_end > len(lines):
        return None
    if span.line_start == span.line_end:
        return lines[span.line_start - 1][span.col_start - 1:span.col_end]
    parts = [lines[span.line_start - 1][span.col_start - 1:]]
    parts += lines[span.line_start:span.line_end - 1]
    parts.append(lines[span.line_end - 1][:span.col_end])
    return "\n".join(parts)


def dynamic_sql_entries(unit: n.ProgramUnit, lines: list[str]) -> list[dict]:
    """SQL built at run time, with its expression and bind metadata as written.
    The SQL text itself is not analysed; nested units list their own."""
    found: list[n.DynamicSql] = []

    def walk(obj):
        if isinstance(obj, n.DynamicSql):
            found.append(obj)
        if isinstance(obj, n.ProgramUnit) and obj is not unit:
            return
        if isinstance(obj, n.Node):
            for f in fields(obj):
                walk(getattr(obj, f.name))
        elif isinstance(obj, (list, tuple)):
            for item in obj:
                walk(item)

    walk(unit.declarations)
    walk(unit.body)

    def text(e):
        t = span_text(lines, e.span) if e is not None else None
        return truncate_snippet(t) if t is not None else None

    out = []
    for d in sorted(found, key=lambda d: (d.span.line_start, d.span.col_start)):
        out.append({
            "kind": d.kind,
            "line_start": d.span.line_start,
            "line_end": d.span.line_end,
            "cursor": d.cursor,
            "dbms_sql_call": d.dbms_sql_call.callee.canonical if d.dbms_sql_call is not None else None,
            "sql_expression": text(d.sql_expression),
            "bind_arguments": [{"mode": m or "IN", "expression": text(e)} for m, e in d.bind_arguments],
            "into_targets": [text(e) for e in d.into_targets],
        })
    return out


def build_grouping(project: ProjectAnalysis, glossary: Glossary | None,
                   captured: dict[str, dict] | None = None, weights: dict[str, int] | None = None) -> Grouping:
    captured = captured or {}
    lines = {fa.path: fa.source_text.splitlines() for fa in project.files}
    entries: list[UnitEntry] = []
    for u in all_units(project):
        refs = project.references.get(u.unit_id)
        entries.append(UnitEntry(
            u.unit_id, u.name, u.kind, u.package, u.parent_unit, u.span.file, u.span.line_start, u.span.line_end,
            unit_status(disposition_counts(u)), dependencies_incomplete(u, refs), refs,
            classify_unit(u.unit_id, refs, glossary, weights), captured.get(u.unit_id),
            dynamic_sql=dynamic_sql_entries(u, lines.get(u.span.file, []))))
    for fa in project.files:
        for ch in fa.failed_chunks:
            uid = failed_unit_id(fa.path, ch)
            entries.append(UnitEntry(uid, _name_hint(ch.source) or "", "UNKNOWN", None, None, fa.path,
                                     ch.span.line_start, ch.span.line_end, "failed", True, None,
                                     unparsed_assignment(uid), None, ch.reason))
    entries.sort(key=lambda e: e.unit_id)
    domains = {e.assignment.group for e in entries if not e.assignment.special}
    return Grouping(entries, group_ids(domains))


# ------------------------------------------------------------------ JSON documents


def _summary_text(lines: list[str]) -> str:
    parts = []
    for line in lines:
        t = line.strip()
        t = t[2:] if t.startswith("- ") else t
        t = t.replace("**", "").strip()
        if t and t[-1] not in ".:;!?":
            t += "."
        if t:
            parts.append(t)
    return " ".join(parts)


def _numbered(lines: list[str]) -> list[str]:
    """Top-level numbered steps, each with its indented detail lines."""
    steps: list[str] = []
    for line in lines:
        if _STEP.match(line) or not steps:
            steps.append(line)
        else:
            steps[-1] += "\n" + line
    return steps


def _issue_owner(issues: list[TranslationIssue], entries: list[UnitEntry]) -> dict[str, list[dict]]:
    """Issues by unit: the issue's own unit_id, else the innermost unit whose
    lines contain the issue location."""
    known = {e.unit_id for e in entries}
    by_file: dict[str, list[UnitEntry]] = {}
    for e in entries:
        by_file.setdefault(e.source_file, []).append(e)
    out: dict[str, list[dict]] = {}
    for i in issues:
        owner = i.unit_id if i.unit_id in known else None
        if owner is None and i.location is not None:
            inside = [e for e in by_file.get(i.location.file, [])
                      if e.line_start <= i.location.line_start and i.location.line_end <= e.line_end]
            if inside:
                owner = min(inside, key=lambda e: (e.line_end - e.line_start, e.unit_id)).unit_id
        if owner is not None:
            out.setdefault(owner, []).append(issue_data(i))
    return out


def _calls(refs: UnitReferences | None) -> list[dict]:
    seen: dict[tuple, dict] = {}
    for c in refs.calls if refs is not None else []:
        key = (c.callee, c.resolution)
        if key not in seen:
            seen[key] = {"name": c.callee, "resolution": c.resolution, "kind": c.kind,
                         "target_unit_ids": list(c.target_unit_ids), "first_line": c.span.line_start}
    return sorted(seen.values(), key=lambda c: (c["name"], c["resolution"]))


def unit_reads_writes(refs: UnitReferences | None) -> tuple[list[str], list[str]]:
    """Reads include a trigger's triggering table; a relation both read
    and written appears in both lists (the source shows both)."""
    if refs is None:
        return [], []
    reads = sorted({r.relation for r in refs.relations if r.access in ("read", "trigger")})
    writes = sorted({r.relation for r in refs.relations if r.access == "write"})
    return reads, writes


def unit_document(e: UnitEntry, gid: str, issues: list[dict]) -> dict:
    reads, writes = unit_reads_writes(e.refs)
    if e.english is not None:
        summary = _summary_text(e.english["summary"])
        steps = _numbered(e.english["steps"])
        handlers = e.english["handlers"]
    else:
        summary = f"Not translated: this part of {e.source_file} could not be parsed ({e.unparsed_reason}). " \
                  "The source is preserved in the issues report."
        steps, handlers = [], []
    return {
        "unit_id": e.unit_id,
        "name": e.name,
        "unit_type": e.unit_type,
        "package": e.package,
        "parent_unit_id": e.parent_unit_id,
        "source_file": e.source_file,
        "line_start": e.line_start,
        "line_end": e.line_end,
        "translation_status": e.status,
        "dependencies_incomplete": e.dependencies_incomplete,
        "reads": reads,
        "writes": writes,
        "calls": _calls(e.refs),
        "dynamic_sql": e.dynamic_sql,
        "english_summary": summary,
        "english_steps": steps,
        "english_exception_handling": handlers,
        "domain_scores": e.assignment.domain_scores,
        "grouping_explanation": e.assignment.explanation(gid),
        "issues": issues,
    }


def _relation_details(entries: list[UnitEntry], glossary: Glossary | None) -> list[dict]:
    g = glossary or Glossary()
    names: dict[str, set[str]] = {}
    spans: dict[str, set[tuple]] = {}
    for e in entries:
        for r in e.refs.relations if e.refs is not None else []:
            names.setdefault(r.relation, set()).add(r.source_text)
            spans.setdefault(r.relation, set()).add((r.span.file, r.span.line_start, r.span.line_end))
    out = []
    for rid in sorted(names):
        entry = g.relation(rid)
        out.append({
            "relation_id": rid,
            "source_names": sorted(names[rid]),
            "glossary_label": entry.english_label if entry else None,
            "domain": entry.domain if entry else None,
            "ignored": bool(entry and entry.ignore_in_grouping),
            "source_spans": [{"file": f, "line_start": a, "line_end": b} for f, a, b in sorted(spans[rid])],
        })
    return out


def group_documents(project: ProjectAnalysis, grouping: Grouping, glossary: Glossary | None) -> dict[str, dict]:
    """group_id -> document, sorted by group_id."""
    issues = _issue_owner(all_issues(project), grouping.entries)
    members: dict[str, list[UnitEntry]] = {}
    for e in grouping.entries:
        members.setdefault(grouping.group_of(e), []).append(e)
    docs = {}
    for gid in sorted(members):
        units = members[gid]
        first = units[0].assignment
        ignored, unclassified = set(), set()
        for e in units:
            for r in e.assignment.relations:
                (ignored if r.classification == "ignored" else
                 unclassified if r.classification == "unclassified" else set()).add(r.relation_id)
        docs[gid] = {
            "schema_version": SCHEMA_VERSION,
            "group_id": gid,
            "group_type": "special" if first.special else "domain",
            "domain": first.group,
            "unit_count": len(units),
            "ignored_grouping_relations": sorted(ignored),
            "unclassified_relations": sorted(unclassified),
            "relations": _relation_details(units, glossary),
            "units": [unit_document(e, gid, issues.get(e.unit_id, [])) for e in units],
        }
    return docs


def grouping_summary(project: ProjectAnalysis, grouping: Grouping) -> dict:
    """Report data: units per group, and the spread of groups per package."""
    per_group: dict[str, int] = {}
    packages: dict[str, dict[str, int]] = {}
    for e in grouping.entries:
        gid = grouping.group_of(e)
        per_group[gid] = per_group.get(gid, 0) + 1
        if e.package:
            spread = packages.setdefault(e.package, {})
            spread[gid] = spread.get(gid, 0) + 1
    return {
        "groups": dict(sorted(per_group.items())),
        "package_spread": {p: dict(sorted(s.items())) for p, s in sorted(packages.items())},
        "dependencies_incomplete": sum(e.dependencies_incomplete for e in grouping.entries),
    }

