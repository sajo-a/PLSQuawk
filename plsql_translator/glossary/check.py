"""`plsql-translator check-glossary FILE...`.

Validates glossary files with exactly the rules `translate --glossary` uses
and prints, per file, the rows applied and every invalid or duplicate row;
then, across files, which entries a later file overrides and the
domains and ignored relations that grouping will use.

Exit codes: 0 every row valid; 1 some rows invalid or duplicated (they would
be skipped); 2 a file cannot be read.
"""

from __future__ import annotations

from collections import Counter
from pathlib import Path

from ..diagnostics.model import IssueCollector
from .loader import CATEGORIES, Glossary, load_glossaries


def check_glossaries(paths: list[str]) -> tuple[list[str], int]:
    """Returns (report lines, exit code). Raises GlossaryError for an unreadable file."""
    lines: list[str] = []
    problems = 0
    per_file: list[tuple[str, Glossary]] = []
    for path in paths:
        issues = IssueCollector()
        g = load_glossaries([path], issues)
        name = Path(path).name
        per_file.append((name, g))
        problems += len(issues.issues)
        lines.append(f"{name}: {len(g.entries)} entr{'y' if len(g.entries) == 1 else 'ies'} applied, "
                     f"{len(issues.issues)} row(s) skipped")
        for i in issues.issues:
            lines.append(f"  - {i.construct}: {i.reason}")

    if len(per_file) > 1:
        overridden = []
        for k, (name, g) in enumerate(per_file):
            for later_name, later in per_file[k + 1:]:
                for key in sorted(set(g.entries) & set(later.entries), key=lambda x: (x[0], x[1], x[2] or "")):
                    e = later.entries[key]
                    overridden.append(f"  - {e.category} {e.source_token!r}"
                                      + (f" (scope {e.scope})" if e.scope else "") + f": {later_name} overrides {name}")
        lines.append(f"Overrides between files: {len(overridden)}")
        lines += overridden

    merged = load_glossaries(paths, IssueCollector())
    by_cat = Counter(e.category for e in merged.entries.values())
    lines.append("Entries used: " + (", ".join(f"{c} {by_cat[c]}" for c in CATEGORIES if by_cat[c]) or "none"))
    domains = Counter(e.domain for e in merged.entries.values()
                      if e.group == "relation" and e.domain and not e.ignore_in_grouping)
    lines.append("Domains: " + (", ".join(f"{d} ({n} relation{'s' if n != 1 else ''})"
                                         for d, n in sorted(domains.items())) or "none"))
    ignored = sorted(e.source_token for e in merged.entries.values() if e.group == "relation" and e.ignore_in_grouping)
    lines.append("Ignored in grouping: " + (", ".join(ignored) or "none"))
    no_domain = sorted(e.source_token for e in merged.entries.values()
                       if e.group == "relation" and not e.domain and not e.ignore_in_grouping)
    if no_domain:
        lines.append("Relations without a domain (grouped as UNCLASSIFIED unless another relation scores): "
                     + ", ".join(no_domain))
    return lines, (1 if problems else 0)
