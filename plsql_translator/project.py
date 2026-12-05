"""Whole-run analysis: per-file front end, then cross-file linkage and symbol index."""

from __future__ import annotations

from dataclasses import dataclass, field

from .ast import nodes as n
from .diagnostics.model import IssueCollector
from .pipeline import FileAnalysis
from .resolve.linkage import LinkageResult, link_packages
from .resolve.references import UnitReferences, resolve_references
from .resolve.symbols import SymbolIndex, build_index


@dataclass(slots=True)
class ProjectAnalysis:
    files: list[FileAnalysis]
    units: list[n.ProgramUnit] = field(default_factory=list)            # executable artifacts
    packages: list[n.Package] = field(default_factory=list)
    linkage: LinkageResult = field(default_factory=LinkageResult)
    index: SymbolIndex | None = None
    issues: IssueCollector = field(default_factory=IssueCollector)      # cross-file issues
    references: dict[str, UnitReferences] = field(default_factory=dict)  # by unit_id, nested units included


def analyse_project(files: list[FileAnalysis]) -> ProjectAnalysis:
    project = ProjectAnalysis(files=files)
    for fa in files:
        project.units.extend(fa.units)
        project.packages.extend(fa.packages)
    project.linkage = link_packages(project.packages, project.issues)
    project.index = build_index(project.units, project.packages)
    _report_duplicates(project)
    project.references = resolve_references(project.units, project.packages, project.index, project.issues)
    _restore_substitutions(project)
    return project


def _restore_substitutions(project: ProjectAnalysis) -> None:
    """Relation names containing SQL*Plus placeholders (S_name_) are reported
    with the original `&name.` text, so reports show what the source shows."""
    from dataclasses import replace

    subs = {fa.path: sorted({(s.placeholder, s.original) for s in fa.substitutions}, key=lambda x: -len(x[0]))
            for fa in project.files if fa.substitutions}
    if not subs:
        return

    def restore(text: str, pairs) -> str:
        for ph, orig in pairs:
            text = text.replace(ph.upper(), orig).replace(ph, orig)
        return text

    for refs in project.references.values():
        for i, r in enumerate(refs.relations):
            pairs = subs.get(r.span.file)
            if pairs:
                refs.relations[i] = replace(r, relation=restore(r.relation, pairs),
                                            source_text=restore(r.source_text, pairs))


def _report_duplicates(project: ProjectAnalysis) -> None:
    """Same-named standalone units in different files are all kept and reported."""
    from collections import defaultdict

    from .diagnostics.model import Severity, Stage

    by_name: dict[str, list[n.ProgramUnit]] = defaultdict(list)
    for u in project.units:
        if u.package is None and u.kind in ("PROCEDURE", "FUNCTION", "TRIGGER"):
            by_name[u.name].append(u)
    for name, units in sorted(by_name.items()):
        files = {u.span.file for u in units}
        if len(files) > 1:
            project.issues.add(Severity.WARNING, Stage.LOOKUP, "duplicate_unit",
                               f"{name} is defined in {len(files)} files: {', '.join(sorted(files))}; all are kept "
                               "and calls to it are ambiguous", location=units[0].span)
