"""Discovery and analysis runs.

`run_analysis` is the body that used to live in `cli.translate`, moved without
any change to what is read, computed or written: the CLI output files are
byte-identical. Usage problems raise AnalysisError with the exact message the CLI
printed before; OutputError, GlossaryError and ConfigError propagate unchanged.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from threading import Event
from typing import Callable

from ..config import Settings
from ..diagnostics.model import IssueCollector, set_snippet_max_lines
from ..evidence.builder import EVIDENCE_PATH, build_evidence
from ..discovery import Discovery
from ..discovery import discover as _discover
from ..glossary.loader import load_glossaries
from ..glossary.missing import missing_rows, workbook_bytes
from ..graph.cypher import graph_cypher
from ..group.documents import build_grouping, group_documents, grouping_summary
from ..output import OutputWriter
from ..pipeline import analyse_bytes
from ..project import analyse_project
from ..render.markdown import english_path, render_all
from ..reports import all_issues, coverage_report, issue_data, summary_markdown

EXIT_OK, EXIT_GAPS, EXIT_USAGE, EXIT_CRASH = 0, 1, 2, 3

Progress = Callable[[int, int, str], None]   # (file number, total files, display path)


class AnalysisError(Exception):
    """The run cannot start (exit code 2). The message is shown as 'error: <message>'."""


@dataclass(slots=True)
class RunResult:
    exit_code: int
    out_dir: Path | None = None
    coverage: dict = field(default_factory=dict)      # the coverage.json content
    collisions: list[str] = field(default_factory=list)
    cancelled: bool = False


def discover(inputs: list[str], settings: Settings) -> Discovery:
    """Candidate files and exclusions; reads no file content (the --dry-run view)."""
    return _discover(inputs, recursive=settings.recursive, include=settings.include, exclude=settings.exclude,
                     output_dir=settings.out)


def run_analysis(disc: Discovery, settings: Settings, *, force: bool = False,
                 progress: Progress | None = None, cancel: Event | None = None) -> RunResult:
    """Analyse the discovered files and write every v2.2 output through the
    manifest-safe writer. A cancel is honoured between files, before anything is
    written; the run then returns exit code 2 with cancelled=True."""
    if not settings.out:
        raise AnalysisError("--out is required (on the command line or in --config)")
    if not disc.candidates:
        raise AnalysisError("no input files matched")
    set_snippet_max_lines(settings.snippet_max_lines)
    try:
        cryptic = re.compile(settings.cryptic_pattern, re.IGNORECASE)
    except re.error as exc:
        raise AnalysisError(f"invalid --cryptic-pattern: {exc}") from exc
    glossary_issues = IssueCollector()
    glossary = load_glossaries(settings.glossary, glossary_issues) if settings.glossary else None
    writer = OutputWriter.open(settings.out, force)
    files, unreadable = [], []
    total = len(disc.candidates)
    for k, cand in enumerate(disc.candidates, 1):
        if cancel is not None and cancel.is_set():
            return RunResult(EXIT_USAGE, Path(settings.out), cancelled=True)
        if progress is not None:
            progress(k, total, cand.display)
        try:
            raw = cand.path.read_bytes()
        except OSError as exc:
            unreadable.append((cand.display, f"unreadable file: {exc.strerror}"))
            continue
        files.append(analyse_bytes(cand.display, raw, settings.encoding))
    project = analyse_project(files)
    project.issues.issues.extend(glossary_issues.issues)
    docs, _labels, captured = render_all(project, glossary, settings.first_occurrence)
    grouping = build_grouping(project, glossary, captured, settings.scoring_weights)
    coverage = coverage_report(disc, project, unreadable, grouping_summary(project, grouping), settings.report())
    writer.write_json("reports/coverage.json", coverage)
    writer.write_json("reports/issues.json", [issue_data(i) for i in all_issues(project)])
    writer.write_text("reports/summary.md", summary_markdown(coverage))
    writer.write_bytes("reports/glossary_missing.xlsx",
                       workbook_bytes(missing_rows(project, glossary, cryptic)))
    for path, text in docs.items():
        writer.write_text(english_path(path), text)
    for gid, doc in group_documents(project, grouping, glossary).items():
        writer.write_json(f"groups/{gid}.json", doc)
    writer.write_text("graph/graph.cypher", graph_cypher(project, grouping, glossary))
    if settings.evidence:
        writer.write_json(EVIDENCE_PATH, build_evidence(project, grouping, captured, glossary))
    writer.finish()

    u = coverage["units"]
    errors = coverage["issues_by_severity"].get("error", 0)
    gaps = u["partial"] or u["failed"] or errors or writer.collisions or unreadable
    return RunResult(EXIT_GAPS if gaps else EXIT_OK, Path(settings.out), coverage, list(writer.collisions))
