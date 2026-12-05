"""Glossary files.

Formats
  * JSON: a list of row objects, or {"entries": [...]}.
  * XLSX: the first worksheet; row 1 holds the field names (any case, any order).
    Unknown columns (e.g. `occurrences` in a filled-in glossary_missing.xlsx)
    are ignored.

Rules
  * Required: source_token, category; english_label unless the row only sets
    ignore_in_grouping. status_code rows also need scope TABLE.COLUMN.
  * Invalid rows (missing field, unknown category, invalid boolean, bad scope)
    produce a diagnostic and are not applied.
  * Within one file the first row for a key wins; a later duplicate gives a
    warning and is not merged. A later --glossary file overrides an earlier one.
  * Matching key: category group + token + scope. Unquoted tokens are compared
    in upper case; "Quoted" tokens exactly. Status-code values are data
    and are compared exactly as written.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path

from ..diagnostics.model import IssueCollector, Severity, Stage

CATEGORIES = ("table", "view", "column", "status_code", "exception", "program_unit")
FIELDS = ("source_token", "english_label", "category", "scope", "domain", "first_occurrence_only",
          "ignore_in_grouping", "notes")
_TRUE = {"true", "yes", "y", "1"}
_FALSE = {"false", "no", "n", "0"}


class GlossaryError(Exception):
    """A glossary file cannot be read at all (exit code 2)."""


@dataclass(frozen=True, slots=True)
class GlossaryEntry:
    source_token: str               # as written in the glossary
    token_key: str                  # canonical: upper case, or exact for "quoted" / status values
    english_label: str | None
    category: str
    scope: str | None               # canonical scope: TABLE or SCHEMA.TABLE (column), TABLE.COLUMN (status_code)
    domain: str | None
    first_occurrence_only: bool
    ignore_in_grouping: bool
    notes: str | None
    source_file: str
    row: int

    @property
    def group(self) -> str:
        return "relation" if self.category in ("table", "view") else self.category

    @property
    def key(self) -> tuple[str, str, str | None]:
        return (self.group, self.token_key, self.scope)


@dataclass(slots=True)
class Glossary:
    entries: dict[tuple[str, str, str | None], GlossaryEntry] = field(default_factory=dict)
    files: list[str] = field(default_factory=list)

    # -------------------------------------------------------------- lookups

    def relation(self, relation_id: str) -> GlossaryEntry | None:
        rid = relation_id.split("@", 1)[0]
        hit = self.entries.get(("relation", rid, None))
        if hit is None and "." in rid:                       # schema-qualified source, unqualified entry
            hit = self.entries.get(("relation", rid.rsplit(".", 1)[1], None))
        return hit

    def column(self, relation_id: str | None, column: str) -> GlossaryEntry | None:
        if relation_id:
            rid = relation_id.split("@", 1)[0]
            for scope in (rid, rid.rsplit(".", 1)[-1]):
                hit = self.entries.get(("column", column, scope))
                if hit is not None:
                    return hit
        return self.entries.get(("column", column, None))

    def status_code(self, relation_id: str | None, column: str | None, value: str) -> GlossaryEntry | None:
        if not relation_id or not column:
            return None
        rid = relation_id.split("@", 1)[0]
        for table in (rid, rid.rsplit(".", 1)[-1]):
            hit = self.entries.get(("status_code", value, f"{table}.{column}"))
            if hit is not None:
                return hit
        return None

    def named(self, category: str, canonical: str) -> GlossaryEntry | None:
        hit = self.entries.get((category, canonical, None))
        if hit is None and "." in canonical:
            hit = self.entries.get((category, canonical.rsplit(".", 1)[1], None))
        return hit


def canonical_token(token: str) -> str:
    token = token.strip()
    parts = []
    for part in _split_dotted(token):
        if len(part) >= 2 and part[0] == '"' and part[-1] == '"':
            parts.append(part[1:-1])
        else:
            parts.append(part.upper())
    return ".".join(parts)


def _split_dotted(token: str) -> list[str]:
    parts, cur, quoted = [], "", False
    for ch in token:
        if ch == '"':
            quoted = not quoted
        if ch == "." and not quoted:
            parts.append(cur.strip())
            cur = ""
        else:
            cur += ch
    parts.append(cur.strip())
    return parts


def status_value(token: str) -> str:
    """Status-code token as data: 'P' and P both mean the literal P; exact case."""
    t = token.strip()
    if len(t) >= 2 and t[0] == "'" and t[-1] == "'":
        t = t[1:-1].replace("''", "'")
    return t


def load_glossaries(paths: list[str], issues: IssueCollector) -> Glossary:
    glossary = Glossary()
    for path in paths:
        rows = _read_rows(Path(path))
        glossary.files.append(Path(path).name)
        seen_in_file: dict[tuple, GlossaryEntry] = {}
        for row_no, raw in rows:
            entry = _validate(raw, Path(path).name, row_no, issues)
            if entry is None:
                continue
            if entry.key in seen_in_file:
                first = seen_in_file[entry.key]
                issues.add(Severity.WARNING, Stage.LOOKUP, "glossary_duplicate",
                           f"{entry.source_file} row {row_no}: duplicate of row {first.row} for "
                           f"{entry.category} {entry.source_token!r}; the first row is used")
                continue
            seen_in_file[entry.key] = entry
            glossary.entries[entry.key] = entry          # later file overrides earlier
    return glossary


def _read_rows(path: Path) -> list[tuple[int, dict]]:
    if not path.is_file():
        raise GlossaryError(f"glossary file not found: {path}")
    suffix = path.suffix.lower()
    try:
        if suffix == ".json":
            data = json.loads(path.read_text(encoding="utf-8-sig"))
            if isinstance(data, dict):
                data = data.get("entries")
            if not isinstance(data, list):
                raise GlossaryError(f"{path.name}: expected a JSON list of entries")
            return [(i + 1, row if isinstance(row, dict) else {"__invalid__": row}) for i, row in enumerate(data)]
        if suffix in (".xlsx", ".xlsm"):
            return _read_xlsx(path)
    except GlossaryError:
        raise
    except (OSError, ValueError) as exc:
        raise GlossaryError(f"cannot read glossary {path.name}: {exc}") from exc
    raise GlossaryError(f"unsupported glossary format {path.suffix!r} (use .json or .xlsx)")


def _read_xlsx(path: Path) -> list[tuple[int, dict]]:
    from openpyxl import load_workbook
    try:
        wb = load_workbook(path, read_only=True, data_only=True)
    except Exception as exc:  # noqa: BLE001 - openpyxl raises several types for bad files
        raise GlossaryError(f"cannot read glossary {path.name}: {exc}") from exc
    try:
        ws = wb.worksheets[0]
        rows = ws.iter_rows(values_only=True)
        header = next(rows, None)
        if not header:
            return []
        names = [str(h).strip().lower() if h is not None else "" for h in header]
        out = []
        for i, values in enumerate(rows, start=2):
            if values is None or all(v is None or str(v).strip() == "" for v in values):
                continue
            out.append((i, {names[k]: v for k, v in enumerate(values) if k < len(names) and names[k]}))
        return out
    finally:
        wb.close()


def _text(v) -> str | None:
    if v is None:
        return None
    if isinstance(v, float) and v.is_integer():
        v = int(v)
    s = str(v).strip()
    return s or None


def _bool(v, default: bool) -> bool | None:
    if v is None or (isinstance(v, str) and not v.strip()):
        return default
    if isinstance(v, bool):
        return v
    if isinstance(v, (int, float)) and v in (0, 1):
        return bool(v)
    s = str(v).strip().lower()
    if s in _TRUE:
        return True
    if s in _FALSE:
        return False
    return None


def _validate(raw: dict, file: str, row: int, issues: IssueCollector) -> GlossaryEntry | None:
    def bad(reason: str) -> None:
        issues.add(Severity.WARNING, Stage.LOOKUP, "glossary_invalid_row", f"{file} row {row}: {reason}; row ignored")

    if "__invalid__" in raw:
        bad("entry is not an object")
        return None
    row_data = {str(k).strip().lower(): v for k, v in raw.items()}
    token = _text(row_data.get("source_token"))
    category = (_text(row_data.get("category")) or "").lower()
    label = _text(row_data.get("english_label"))
    if not token:
        bad("source_token is missing")
        return None
    if category not in CATEGORIES:
        bad(f"unknown category {category!r} (expected one of {', '.join(CATEGORIES)})" if category
            else "category is missing")
        return None
    first = _bool(row_data.get("first_occurrence_only"), True)
    ignore = _bool(row_data.get("ignore_in_grouping"), False)
    if first is None:
        bad(f"first_occurrence_only {row_data.get('first_occurrence_only')!r} is not true/false")
        return None
    if ignore is None:
        bad(f"ignore_in_grouping {row_data.get('ignore_in_grouping')!r} is not true/false")
        return None
    if label is None and not ignore:
        bad("english_label is missing")
        return None
    scope_raw = _text(row_data.get("scope"))
    scope = canonical_token(scope_raw) if scope_raw else None
    if category == "status_code":
        if scope is None or scope.count(".") not in (1, 2):
            bad("status_code needs scope TABLE.COLUMN")
            return None
        token_key = status_value(token)
    else:
        if category != "column":
            scope = None                      # scope only qualifies columns and status codes
        token_key = canonical_token(token)
    return GlossaryEntry(token, token_key, label, category, scope, _text(row_data.get("domain")), first, ignore,
                         _text(row_data.get("notes")), file, row)
