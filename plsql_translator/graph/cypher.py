"""graph/graph.cypher.

Layout: uniqueness constraints first, then nodes (MERGE on the key, SET the
other properties), then relationships (MATCH both ends, MERGE the pattern).
Relationship identity is endpoints + type, so a reload adds nothing; CALLS
carries `resolution`, set after the MERGE.

Every value is written as an escaped Cypher string/number/boolean/list
literal; source text is never interpolated as Cypher. Output is sorted, so
identical input gives identical bytes.

Calls: resolved_internal with one target -> ProgramUnit; not_in_input ->
ExternalUnit(callee); ambiguous -> ExternalUnit('AMBIGUOUS::callee');
resolved_internal matching several overloads -> ExternalUnit('OVERLOAD::<file>::<package>.<name>')
with resolution 'ambiguous'. Built-ins and unresolved names are not graphed
(they stay in the group JSON).
"""

from __future__ import annotations

from ..glossary.loader import Glossary
from ..project import ProjectAnalysis
from ..group.documents import Grouping, unit_reads_writes

CONSTRAINTS = (
    ("program_unit_unit_id", "ProgramUnit", "unit_id"),
    ("relation_relation_id", "Relation", "relation_id"),
    ("domain_group_group_id", "DomainGroup", "group_id"),
    ("external_unit_external_id", "ExternalUnit", "external_id"),
)
KEYS = {label: key for _, label, key in CONSTRAINTS}


def literal(value) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, (list, tuple)):
        return "[" + ", ".join(literal(v) for v in value) + "]"
    out = []
    for ch in str(value):
        if ch == "\\":
            out.append("\\\\")
        elif ch == "'":
            out.append("\\'")
        elif ch == "\n":
            out.append("\\n")
        elif ch == "\r":
            out.append("\\r")
        elif ch == "\t":
            out.append("\\t")
        elif ord(ch) < 0x20 or 0x7F <= ord(ch) < 0xA0 or ch in "  ":
            out.append(f"\\u{ord(ch):04x}")
        else:
            out.append(ch)
    return "'" + "".join(out) + "'"


def _node(label: str, key_value: str, props: dict) -> str:
    stmt = f"MERGE (n:{label} {{{KEYS[label]}: {literal(key_value)}}})"
    sets = [f"n.{k} = {literal(v)}" for k, v in sorted(props.items()) if v is not None]
    return stmt + (" SET " + ", ".join(sets) if sets else "") + ";"


def _edge(a: tuple[str, str], rel: str, b: tuple[str, str], resolution: str | None = None) -> str:
    (la, ka), (lb, kb) = a, b
    stmt = (f"MATCH (a:{la} {{{KEYS[la]}: {literal(ka)}}}) MATCH (b:{lb} {{{KEYS[lb]}: {literal(kb)}}}) "
            f"MERGE (a)-[r:{rel}]->(b)")
    if resolution is not None:
        stmt += f" SET r.resolution = {literal(resolution)}"
    return stmt + ";"


def call_endpoint(callee: str, resolution: str, targets: tuple[str, ...]) -> tuple[str, str, str] | None:
    """(label, key, resolution) of a call's graph endpoint, or None if not graphed."""
    if resolution == "resolved_internal":
        if len(targets) == 1:
            return ("ProgramUnit", targets[0], "resolved_internal")
        bases = sorted({t.rsplit("~", 1)[0] for t in targets})
        return ("ExternalUnit", f"OVERLOAD::{bases[0] if len(bases) == 1 else callee}", "ambiguous")
    if resolution == "ambiguous":
        return ("ExternalUnit", f"AMBIGUOUS::{callee}", "ambiguous")
    if resolution == "not_in_input":
        return ("ExternalUnit", callee, "not_in_input")
    return None                                        # builtin / unresolved


def graph_cypher(project: ProjectAnalysis, grouping: Grouping, glossary: Glossary | None) -> str:
    g = glossary or Glossary()
    units: dict[str, dict] = {}
    relations: dict[str, set[str]] = {}
    groups: dict[str, dict] = {}
    externals: dict[str, dict] = {}
    edges: set[tuple] = set()

    for e in grouping.entries:
        gid = grouping.group_of(e)
        units[e.unit_id] = {"name": e.name, "unit_type": e.unit_type, "package": e.package,
                            "parent_unit_id": e.parent_unit_id, "source_file": e.source_file,
                            "line_start": e.line_start, "line_end": e.line_end, "translation_status": e.status,
                            "dependencies_incomplete": e.dependencies_incomplete, "declaration_only": False}
        groups[gid] = {"domain": e.assignment.group, "group_type": "special" if e.assignment.special else "domain"}
        edges.add((("ProgramUnit", e.unit_id), "BELONGS_TO_GROUP", ("DomainGroup", gid), None))
        if e.refs is None:
            continue
        for r in e.refs.relations:
            relations.setdefault(r.relation, set()).add(r.source_text)
        reads, writes = unit_reads_writes(e.refs)
        for rid in reads:
            edges.add((("ProgramUnit", e.unit_id), "READS", ("Relation", rid), None))
        for rid in writes:
            edges.add((("ProgramUnit", e.unit_id), "WRITES", ("Relation", rid), None))
        for c in e.refs.calls:
            end = call_endpoint(c.callee, c.resolution, c.target_unit_ids)
            if end is None:
                continue
            label, key, resolution = end
            if label == "ExternalUnit":
                externals[key] = {"name": c.callee, "category": resolution}
            edges.add((("ProgramUnit", e.unit_id), "CALLS", (label, key), resolution))

    # specification-only declarations: graph nodes, not grouped
    for d in project.linkage.declaration_artifacts:
        units.setdefault(d.unit_id, {"name": d.name, "unit_type": d.kind, "package": d.package,
                                     "parent_unit_id": None, "source_file": d.span.file,
                                     "line_start": d.span.line_start, "line_end": d.span.line_end,
                                     "translation_status": None, "dependencies_incomplete": None,
                                     "declaration_only": True})

    lines = ["// Generated by plsql-translator. Load into Neo4j 5.x (e.g. cypher-shell -f graph.cypher).",
             "// Reloading is idempotent: every node and relationship is MERGEd on its key.", ""]
    for name, label, key in CONSTRAINTS:
        lines.append(f"CREATE CONSTRAINT {name} IF NOT EXISTS FOR (n:{label}) REQUIRE n.{key} IS UNIQUE;")
    lines.append("")
    for gid in sorted(groups):
        lines.append(_node("DomainGroup", gid, groups[gid]))
    for rid in sorted(relations):
        entry = g.relation(rid)
        lines.append(_node("Relation", rid, {
            "source_names": sorted(relations[rid]),
            "label": entry.english_label if entry else None,
            "domain": entry.domain if entry else None,
            "ignored_in_grouping": bool(entry and entry.ignore_in_grouping)}))
    for uid in sorted(units):
        lines.append(_node("ProgramUnit", uid, units[uid]))
    for xid in sorted(externals):
        lines.append(_node("ExternalUnit", xid, externals[xid]))
    lines.append("")
    rel_order = {"BELONGS_TO_GROUP": 0, "READS": 1, "WRITES": 2, "CALLS": 3}
    for a, rel, b, resolution in sorted(edges, key=lambda x: (x[0][1], rel_order[x[1]], x[2][0], x[2][1])):
        lines.append(_edge(a, rel, b, resolution))
    return "\n".join(lines) + "\n"
