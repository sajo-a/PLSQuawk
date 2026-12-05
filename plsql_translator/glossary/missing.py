"""reports/glossary_missing.xlsx.

Lists, ready to fill in and pass back with --glossary:
  * every relation without a glossary entry;
  * identifiers matching --cryptic-pattern (default ^XX) without an entry:
    relations, columns and called programs.
Each row has the glossary columns (labels left blank) plus `found_as`,
`occurrences` and `example_location`, which the loader ignores.
The workbook carries fixed document properties, so identical runs give
identical bytes.
"""

from __future__ import annotations

import io
import re
import zipfile
from collections import Counter
from dataclasses import fields
from datetime import datetime

from ..ast import nodes as n
from ..project import ProjectAnalysis
from .loader import FIELDS, Glossary

FIXED_TIME = datetime(2000, 1, 1)
EXTRA = ("found_as", "occurrences", "example_location")


def missing_rows(project: ProjectAnalysis, glossary: Glossary | None, cryptic: re.Pattern) -> list[dict]:
    g = glossary or Glossary()
    counts: Counter = Counter()
    first_seen: dict[tuple, tuple] = {}
    shown: dict[tuple, str] = {}

    def note(kind: str, token: str, text: str, span, scope: str | None = None):
        key = (kind, token, scope)
        counts[key] += 1
        pos = (span.file, span.line_start) if span is not None else ("", 0)
        if key not in first_seen or pos < first_seen[key]:
            first_seen[key] = pos
            shown[key] = text

    for refs in project.references.values():
        for r in refs.relations:
            if g.relation(r.relation) is None:
                note("relation", r.relation, r.source_text, r.span)
        for c in refs.calls:
            if c.resolution != "builtin" and cryptic.search(c.callee.rsplit(".", 1)[-1]) \
                    and g.named("program_unit", c.callee) is None:
                note("program_unit", c.callee, c.source_text, c.span)

    def walk(obj):
        if isinstance(obj, n.NameReference):
            if obj.classification in ("column", "column_candidate"):
                col = obj.name.parts[-1]
                if cryptic.search(col) and g.column(obj.relation, col) is None:
                    note("column", col, obj.name.text.rsplit(".", 1)[-1], obj.span, obj.relation)
            return
        if isinstance(obj, n.Node):
            for f in fields(obj):
                walk(getattr(obj, f.name))
        elif isinstance(obj, (list, tuple)):
            for item in obj:
                walk(item)

    def walk_unit(u: n.ProgramUnit):
        walk(u.declarations)
        walk(u.body)
        for nu in u.nested_units:
            walk_unit(nu)

    for u in project.units:
        walk_unit(u)

    rows = []
    for key in sorted(counts, key=lambda k: (k[0], k[1], k[2] or "")):
        kind, token, scope = key
        if kind != "relation" and not cryptic.search(token.rsplit(".", 1)[-1]):
            continue
        file, line = first_seen[key]
        rows.append({
            "source_token": token, "english_label": "", "category": "", "scope": scope or "",
            "domain": "", "first_occurrence_only": "", "ignore_in_grouping": "",
            "notes": {"relation": "relation: table or view not determined from source",
                      "column": "column", "program_unit": "called program"}[kind],
            "found_as": shown[key], "occurrences": counts[key], "example_location": f"{file}:{line}",
        })
    return rows


def workbook_bytes(rows: list[dict]) -> bytes:
    from openpyxl import Workbook
    from openpyxl.styles import Font

    wb = Workbook()
    ws = wb.active
    ws.title = "glossary_missing"
    header = list(FIELDS) + list(EXTRA)
    ws.append(header)
    for cell in ws[1]:
        cell.font = Font(bold=True)
    for r in rows:
        ws.append([r.get(h, "") for h in header])
    for col, width in zip("ABCDEFGHIJK", (32, 28, 14, 28, 18, 12, 12, 40, 28, 12, 28)):
        ws.column_dimensions[col].width = width
    ws.freeze_panes = "A2"
    wb.properties.creator = "plsql-translator"
    wb.properties.created = FIXED_TIME
    wb.properties.modified = FIXED_TIME
    wb.properties.lastModifiedBy = None
    buf = io.BytesIO()
    wb.save(buf)
    return _normalise_zip(buf.getvalue())


def _normalise_zip(data: bytes) -> bytes:
    """openpyxl stamps the save time into docProps/core.xml and the zip entries;
    replace both with fixed values so identical runs give identical bytes."""
    src = zipfile.ZipFile(io.BytesIO(data))
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as dst:
        for info in src.infolist():
            content = src.read(info.filename)
            if info.filename == "docProps/core.xml":
                content = re.sub(rb"(<dcterms:(?:created|modified)[^>]*>)[^<]*(<)",
                                 rb"\g<1>2000-01-01T00:00:00Z\g<2>", content)
            zi = zipfile.ZipInfo(info.filename, date_time=(1980, 1, 1, 0, 0, 0))
            zi.compress_type = zipfile.ZIP_DEFLATED
            zi.external_attr = 0o600 << 16
            dst.writestr(zi, content)
    return out.getvalue()
