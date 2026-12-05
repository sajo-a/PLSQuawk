"""Coverage and issues reports: files, units, statement
dispositions, gaps, reference-resolution counts and grouping (package spread)."""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass

from .ast import nodes as n
from .ast.walk import executable_statements
from .diagnostics.model import Disposition, TranslationIssue
from .discovery import Discovery
from .pipeline import FailedChunk, FileAnalysis
from .project import ProjectAnalysis

REPORT_SCHEMA = "1.0"
_NAME_HINT = re.compile(r"\b(?:PROCEDURE|FUNCTION|PACKAGE\s+BODY|PACKAGE|TRIGGER|TYPE\s+BODY)\s+"
                        r"((?:\"[^\"]+\"|[\w$#]+)(?:\s*\.\s*(?:\"[^\"]+\"|[\w$#]+))?)", re.IGNORECASE)


@dataclass(slots=True)
class UnitRecord:
    unit_id: str
    kind: str
    status: str            # complete | partial | failed
    file: str
    line_start: int
    line_end: int
    counts: dict[str, int]


def disposition_counts(unit: n.ProgramUnit) -> dict[str, int]:
    c = Counter(s.disposition.value for s in executable_statements(unit))
    return {d.value: c.get(d.value, 0) for d in Disposition}


def unit_status(counts: dict[str, int]) -> str:
    gaps = counts[Disposition.PRESERVED.value] + counts[Disposition.FAILED_FALLBACK.value]
    return "partial" if gaps else "complete"


def failed_unit_id(file: str, chunk: FailedChunk) -> str:
    return f"{file}::FAILED@L{chunk.span.line_start}-{chunk.span.line_end}"


def unit_records(project: ProjectAnalysis) -> list[UnitRecord]:
    records = []
    for u in project.units:
        counts = disposition_counts(u)
        records.append(UnitRecord(u.unit_id, u.kind, unit_status(counts), u.span.file, u.span.line_start,
                                  u.span.line_end, counts))
    for fa in project.files:
        for ch in fa.failed_chunks:
            records.append(UnitRecord(failed_unit_id(fa.path, ch), "UNKNOWN", "failed", fa.path,
                                      ch.span.line_start, ch.span.line_end, {d.value: 0 for d in Disposition}))
    return sorted(records, key=lambda r: (r.file, r.line_start, r.unit_id))


def all_issues(project: ProjectAnalysis) -> list[TranslationIssue]:
    issues = [i for fa in project.files for i in fa.issues.issues] + list(project.issues.issues)

    def key(i: TranslationIssue):
        loc = i.location
        return (loc.file if loc else "", loc.line_start if loc else 0, loc.col_start if loc else 0,
                i.stage.value, i.construct, i.reason)
    return sorted(issues, key=key)


def issue_data(i: TranslationIssue) -> dict:
    loc = i.location
    return {
        "severity": i.severity.value, "stage": i.stage.value, "unit_id": i.unit_id,
        "location": None if loc is None else {"file": loc.file, "line_start": loc.line_start,
                                              "col_start": loc.col_start, "line_end": loc.line_end,
                                              "col_end": loc.col_end},
        "construct": i.construct, "reason": i.reason, "raw_snippet": i.raw_snippet,
    }


def file_status_counts(files: list[FileAnalysis]) -> dict[str, int]:
    c = Counter(fa.status for fa in files)
    return {k: c.get(k, 0) for k in ("parsed", "partial", "failed", "skipped")}


def references_summary(project: ProjectAnalysis) -> dict:
    """Name classes and call resolutions over every unit."""
    names, calls = Counter(), Counter()
    for refs in project.references.values():
        names.update(refs.name_classes)
        calls.update(c.resolution for c in refs.calls)
    return {"names": dict(sorted(names.items())), "calls": dict(sorted(calls.items())),
            "dynamic_sql": sum(len(r.dynamic_sql) for r in project.references.values())}


def coverage_report(discovery: Discovery, project: ProjectAnalysis, unreadable: list[tuple[str, str]],
                    grouping: dict | None = None, configuration: dict | None = None) -> dict:
    """Deterministic: same inputs give byte-identical JSON. Run time is shown on the console only."""
    records = unit_records(project)
    stmt_totals = Counter()
    for r in records:
        stmt_totals.update(r.counts)
    gap_constructs = Counter(i.construct for i in all_issues(project)
                             if i.construct in _GAP_CONSTRUCTS or i.construct.startswith("preserved"))
    explicit = {c.display for c in discovery.candidates if c.explicit}
    file_details = [
        {"path": fa.path, "status": fa.status, "reason": fa.reason, "encoding": fa.encoding,
         "explicit": fa.path in explicit, "units": len(fa.units),
         "packages": [f"{p.kind}:{p.name}" for p in fa.packages],
         "failed_regions": [{"unit_id": failed_unit_id(fa.path, ch), "line_start": ch.span.line_start,
                             "line_end": ch.span.line_end, "reason": ch.reason,
                             "name_hint": _name_hint(ch.source)} for ch in fa.failed_chunks],
         "non_plsql_items": [{"kind": it.kind, "line_start": it.span.line_start} for it in fa.script_items]}
        for fa in project.files
    ] + [{"path": path, "status": "failed", "reason": reason, "encoding": None, "explicit": path in explicit,
          "units": 0, "packages": [], "failed_regions": [], "non_plsql_items": []} for path, reason in unreadable]
    file_details.sort(key=lambda d: d["path"])
    statuses = Counter(r.status for r in records)
    return {
        "schema_version": REPORT_SCHEMA,
        "configuration": configuration,
        "files": {
            "discovered": len(discovery.candidates),
            "read": len(project.files),
            **{k: v for k, v in file_status_counts(project.files).items()},
            "unreadable": len(unreadable),
        },
        "file_details": file_details,
        "exclusions": [{"path": e.display, "reason": e.reason} for e in discovery.exclusions],
        "units": {
            "total": len(records),
            "complete": statuses.get("complete", 0),
            "partial": statuses.get("partial", 0),
            "failed": statuses.get("failed", 0),
            "declaration_artifacts": [u.unit_id for u in project.linkage.declaration_artifacts],
        },
        "unit_details": [
            {"unit_id": r.unit_id, "kind": r.kind, "status": r.status, "file": r.file,
             "line_start": r.line_start, "line_end": r.line_end, "statements": r.counts}
            for r in records
        ],
        "statements": {**{d.value: stmt_totals.get(d.value, 0) for d in Disposition},
                       "total": sum(stmt_totals.values())},
        "top_gap_constructs": [{"construct": k, "count": v}
                               for k, v in sorted(gap_constructs.items(), key=lambda kv: (-kv[1], kv[0]))[:10]],
        "issues_by_severity": dict(sorted(Counter(i.severity.value for i in all_issues(project)).items())),
        "references": references_summary(project),
        "grouping": grouping,
    }


_GAP_CONSTRUCTS = {"syntax_error", "unit_parse_failure", "wrapped_source", "goto", "pipe_row",
                   "conditional_compilation", "object_type_body", "multi_table_insert", "chained_call",
                   "compound_or_call_trigger", "call_spec", "explicit_cursor", "unrepresented_statement"}


def _name_hint(source: str) -> str | None:
    m = _NAME_HINT.search(source)
    return " ".join(m.group(1).split()) if m else None


def summary_markdown(coverage: dict) -> str:
    f, u, s = coverage["files"], coverage["units"], coverage["statements"]
    lines = [
        "# Run summary", "",
        f"- Files: {f['discovered']} discovered, {f['parsed']} parsed, {f['partial']} partially parsed, "
        f"{f['failed']} failed, {f['skipped']} skipped, {f['unreadable']} unreadable",
        f"- Units: {u['total']} ({u['complete']} complete, {u['partial']} partial, {u['failed']} failed); "
        f"{len(u['declaration_artifacts'])} specification-only declarations",
        f"- Statements: {s['total']} ({s['translated']} translatable, {s['deliberately_suppressed']} suppressed "
        f"cursor mechanics, {s['preserved']} preserved, {s['failed_fallback']} failed fallback)",
        "",
        "## Files not parsed", "",
    ]
    not_parsed = [d for d in coverage["file_details"] if d["status"] != "parsed"]
    lines += [f"- `{d['path']}`: {d['status']}: {d['reason']}" for d in not_parsed] or ["- none"]
    lines += ["", "## Top gap constructs", ""]
    lines += [f"- {g['construct']}: {g['count']}" for g in coverage["top_gap_constructs"]] or ["- none"]
    refs = coverage["references"]
    lines += ["", "## References", "",
              "- Calls: " + (", ".join(f"{k} {v}" for k, v in refs["calls"].items()) or "none"),
              "- Names: " + (", ".join(f"{k} {v}" for k, v in refs["names"].items()) or "none"),
              f"- SQL built at run time: {refs['dynamic_sql']}"]
    grp = coverage.get("grouping")
    if grp:
        lines += ["", "## Groups", ""]
        lines += [f"- {g}: {c} unit(s)" for g, c in grp["groups"].items()] or ["- none"]
        lines.append(f"- Units whose dependencies may be incomplete: {grp['dependencies_incomplete']}")
        lines += ["", "## Package domain spread", ""]
        lines += [f"- {p}: " + ", ".join(f"{g} {c}" for g, c in spread.items())
                  for p, spread in grp["package_spread"].items()] or ["- none"]
    return "\n".join(lines) + "\n"
