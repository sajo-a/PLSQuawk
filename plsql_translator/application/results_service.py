"""Read an existing analysis run for display.

Reads only the artefacts a run already wrote: reports/coverage.json,
reports/issues.json, groups/*.json and, if present, evidence/evidence.json.
It never reads source files and never re-parses anything. Every number shown
comes from those files; filters only select, they never recompute.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path

from ..evidence.builder import EVIDENCE_PATH
from ..output import MANIFEST_NAME

SUPPORTED_MAJOR = "1"          # coverage, group JSON and evidence schema major version this reader understands
STATUSES = ("complete", "partial", "failed")


class RunLoadError(Exception):
    """The folder is not a readable analysis run. The message is shown to the user."""


@dataclass(slots=True)
class RunView:
    out_dir: Path
    coverage: dict
    groups: dict[str, dict]                      # group_id -> group document, sorted by group_id
    units: dict[str, dict]                       # unit_id -> unit entry (from its group document), sorted
    unit_group: dict[str, str]                   # unit_id -> group_id
    issues: list[dict]
    evidence: dict[str, dict] = field(default_factory=dict)   # unit_id -> evidence entry
    evidence_mode: str = "summary_only"          # full | summary_only
    notes: list[str] = field(default_factory=list)


@dataclass(slots=True)
class UnitFilter:
    group: str | None = None
    status: str | None = None
    file: str | None = None
    text: str | None = None
    has_issues: bool = False
    incomplete: bool = False
    issue_construct: str | None = None


# ------------------------------------------------------------------ loading


def _read_json(path: Path, what: str):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise RunLoadError(f"{what} is missing ({path.name})") from None
    except (OSError, ValueError) as exc:
        raise RunLoadError(f"{what} cannot be read: {exc}") from exc


def _major(version) -> str:
    return str(version or "").split(".", 1)[0]


def load_run(out_dir: str | Path) -> RunView:
    root = Path(out_dir)
    if not root.is_dir():
        raise RunLoadError(f"{root} is not a folder")
    if not (root / MANIFEST_NAME).is_file() or not (root / "reports" / "coverage.json").is_file():
        raise RunLoadError(f"{root} does not look like plsql-translator results "
                           "(no manifest or reports/coverage.json)")
    coverage = _read_json(root / "reports" / "coverage.json", "coverage report")
    if _major(coverage.get("schema_version")) != SUPPORTED_MAJOR:
        raise RunLoadError(f"coverage report version {coverage.get('schema_version')} is not supported "
                           f"by this version of the tool")
    groups: dict[str, dict] = {}
    for path in sorted((root / "groups").glob("*.json")):
        doc = _read_json(path, f"group file {path.name}")
        if _major(doc.get("schema_version")) != SUPPORTED_MAJOR:
            raise RunLoadError(f"group file {path.name} has unsupported version {doc.get('schema_version')}")
        groups[doc["group_id"]] = doc
    units, unit_group = {}, {}
    for gid, doc in groups.items():
        for u in doc["units"]:
            units[u["unit_id"]] = u
            unit_group[u["unit_id"]] = gid
    issues_path = root / "reports" / "issues.json"
    issues = _read_json(issues_path, "issues report") if issues_path.is_file() else []
    run = RunView(root, coverage, groups, dict(sorted(units.items())), unit_group, issues)
    ev_path = root / EVIDENCE_PATH
    if ev_path.is_file():
        ev = _read_json(ev_path, "evidence file")
        if _major(ev.get("evidence_schema_version")) == SUPPORTED_MAJOR:
            run.evidence = {u["unit_id"]: u for u in ev.get("units", [])}
            run.evidence_mode = "full"
        else:
            run.notes.append(f"evidence file version {ev.get('evidence_schema_version')} is newer than this "
                             "tool understands; showing summaries only")
    else:
        run.notes.append("this run was made without --evidence, so detailed evidence is not available "
                         "(summaries and steps are)")
    return run


# ------------------------------------------------------------------ graph for Neo4j

GRAPH_PATH = "graph/graph.cypher"
_NODE_LABELS = {"ProgramUnit": "programs", "Relation": "tables", "DomainGroup": "groups", "ExternalUnit": "external"}


def graph_summary(run: RunView) -> dict | None:
    """What graph/graph.cypher holds, counted from the file itself; None when the run has no graph."""
    import re

    path = (run.out_dir / GRAPH_PATH).resolve()     # absolute, so the copied command works from any folder
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return None
    counts = {key: 0 for key in _NODE_LABELS.values()}
    for label in re.findall(r"^MERGE \(n:(\w+) ", text, re.M):
        if label in _NODE_LABELS:
            counts[_NODE_LABELS[label]] += 1
    links: dict[str, int] = {}
    for kind in re.findall(r"MERGE \(a\)-\[r:(\w+)\]->", text):
        links[kind] = links.get(kind, 0) + 1
    return {"path": path, "folder": path.parent, "nodes": counts, "links": dict(sorted(links.items())),
            "link_total": sum(links.values()), "size_kb": max(1, round(path.stat().st_size / 1024))}


def neo4j_command(path: Path, database: str = "neo4j") -> str:
    """The cypher-shell line that loads the graph. It asks for the password itself; nothing here holds one."""
    return f'cypher-shell -a neo4j://127.0.0.1:7687 -u neo4j -d {database} -f "{path}"'


# On Windows, cypher-shell run with -f may not ask for the password and then loads nothing. This line asks
# for it with hidden typing in PowerShell, gives it to cypher-shell for this one run through NEO4J_PASSWORD (the
# variable cypher-shell reads), prints the exit code and clears the variable. The program never sees the password.
_ASK_PASSWORD = ("$env:NEO4J_PASSWORD = [Runtime.InteropServices.Marshal]::PtrToStringBSTR("
                 "[Runtime.InteropServices.Marshal]::SecureStringToBSTR((Read-Host 'Neo4j password' -AsSecureString)))")


def neo4j_powershell_command(path: Path, database: str = "neo4j") -> str:
    """The PowerShell line that asks for the password, loads the graph and reports the exit code."""
    quoted = "'" + str(path).replace("'", "''") + "'"           # single quotes: PowerShell expands nothing inside
    return (f"{_ASK_PASSWORD}; cypher-shell -a neo4j://127.0.0.1:7687 -u neo4j -d {database} -f {quoted}; "
            f'"exit code: $LASTEXITCODE"; Remove-Item Env:NEO4J_PASSWORD')


# Queries shown on the graph page. The viewing queries return paths, so the relationships are drawn in
# any Neo4j viewer; returning only nodes (RETURN p, t) depends on a viewer setting and can show bare nodes.
CHECK_QUERY = "MATCH ()-[r]->() RETURN type(r) AS connection, count(*) AS how_many ORDER BY connection"
VIEW_QUERIES = (
    ("Which programs change which tables", "MATCH path = (:ProgramUnit)-[:WRITES]->(:Relation) RETURN path"),
    ("Which programs read which tables", "MATCH path = (:ProgramUnit)-[:READS]->(:Relation) RETURN path"),
    ("Which programs call which", "MATCH path = (:ProgramUnit)-[:CALLS]->() RETURN path"),
    ("Everything except the group links",
     "MATCH path = ()-[r]->() WHERE type(r) <> 'BELONGS_TO_GROUP' RETURN path LIMIT 2000"),
)


# ------------------------------------------------------------------ dashboard


def dashboard(run: RunView) -> dict:
    c = run.coverage
    st = c["statements"]
    calls = c["references"]["calls"]
    reads = sum(len(u["reads"]) for u in run.units.values())
    writes = sum(len(u["writes"]) for u in run.units.values())
    translated_pct = round(100 * st["translated"] / st["total"], 1) if st["total"] else None
    return {
        "files": c["files"],
        "units": {k: c["units"][k] for k in ("total", "complete", "partial", "failed")},
        "statements": st,
        "translated_pct": translated_pct,
        "fallbacks": st["preserved"] + st["failed_fallback"],
        "group_count": len(c["grouping"]["groups"]),
        "groups": c["grouping"]["groups"],
        "read_relations": reads,
        "write_relations": writes,
        "calls": {k: calls.get(k, 0) for k in ("not_in_input", "ambiguous", "unresolved", "resolved_internal")},
        "dynamic_sql": c["references"].get("dynamic_sql", 0),
        "dependencies_incomplete": c["grouping"]["dependencies_incomplete"],
        "top_gap_constructs": c["top_gap_constructs"],
        "issues_by_severity": c["issues_by_severity"],
        "configuration": c.get("configuration", {}),
    }


# ------------------------------------------------------------------ groups and units


def list_groups(run: RunView) -> list[dict]:
    cards = []
    for gid, doc in run.groups.items():
        units = doc["units"]
        status = {s: sum(1 for u in units if u["translation_status"] == s) for s in STATUSES}
        cards.append({
            "group_id": gid, "domain": doc["domain"], "group_type": doc["group_type"],
            "unit_count": doc["unit_count"], "relation_count": len(doc["relations"]),
            "reads": sorted({r for u in units for r in u["reads"]}),
            "writes": sorted({r for u in units for r in u["writes"]}),
            "status": status,
            "incomplete": sum(1 for u in units if u["dependencies_incomplete"]),
            "has_explanations": all(u.get("grouping_explanation") for u in units),
        })
    return cards


def unit_card(run: RunView, u: dict) -> dict:
    return {
        "unit_id": u["unit_id"], "name": u["name"], "unit_type": u["unit_type"], "package": u["package"],
        "source_file": u["source_file"], "line_start": u["line_start"], "line_end": u["line_end"],
        "parent_unit_id": u.get("parent_unit_id"),
        "parent_name": (run.units.get(u.get("parent_unit_id")) or {}).get("name"),
        "group_id": run.unit_group[u["unit_id"]], "status": u["translation_status"],
        "reads": u["reads"], "writes": u["writes"],
        "calls": [c["name"] for c in u["calls"] if c["resolution"] != "builtin"],
        "dependencies_incomplete": u["dependencies_incomplete"], "issue_count": len(u["issues"]),
    }


def list_units(run: RunView, f: UnitFilter | None = None) -> list[dict]:
    f = f or UnitFilter()
    text = (f.text or "").strip().lower()
    out = []
    for u in run.units.values():
        if f.group and run.unit_group[u["unit_id"]] != f.group:
            continue
        if f.status and u["translation_status"] != f.status:
            continue
        if f.file and u["source_file"] != f.file:
            continue
        if f.has_issues and not u["issues"]:
            continue
        if f.incomplete and not u["dependencies_incomplete"]:
            continue
        if f.issue_construct and not any(i.get("construct") == f.issue_construct for i in u["issues"]):
            continue
        if text and text not in f"{u['unit_id']} {u['name']} {u['source_file']}".lower():
            continue
        out.append(unit_card(run, u))
    return out


def nested_count(cards: list[dict]) -> int:
    """Programs declared inside another program. coverage.json counts only top-level programs (and failed
    regions), so the dashboard totals leave these out while the program list shows them."""
    return sum(1 for c in cards if c["parent_unit_id"])


def get_unit_detail(run: RunView, unit_id: str) -> dict | None:
    u = run.units.get(unit_id)
    if u is None:
        return None
    return {"unit": u, "card": unit_card(run, u), "group": run.groups[run.unit_group[unit_id]],
            "evidence": run.evidence.get(unit_id)}


def list_issues(run: RunView, severity: str | None = None, stage: str | None = None,
                construct: str | None = None, file: str | None = None) -> list[dict]:
    out = []
    for i in run.issues:
        loc = i.get("location") or {}
        if severity and i.get("severity") != severity:
            continue
        if stage and i.get("stage") != stage:
            continue
        if construct and i.get("construct") != construct:
            continue
        if file and loc.get("file") != file:
            continue
        out.append(i)
    return out


def files(run: RunView) -> list[str]:
    return sorted({u["source_file"] for u in run.units.values()})


# ------------------------------------------------------------------ scope


def resolve_scope(run: RunView, *, project: bool = False, group_ids: list[str] = (),
                  unit_ids: list[str] = ()) -> list[str]:
    """Selected scope -> sorted, de-duplicated unit_ids. Unknown ids are an error, never ignored."""
    unknown = [g for g in group_ids if g not in run.groups] + [u for u in unit_ids if u not in run.units]
    if unknown:
        raise KeyError(", ".join(unknown))
    if project:
        return list(run.units)
    chosen = set(unit_ids)
    for gid in group_ids:
        chosen.update(u["unit_id"] for u in run.groups[gid]["units"])
    return sorted(chosen)
