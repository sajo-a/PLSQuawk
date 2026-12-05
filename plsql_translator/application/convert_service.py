"""Convert pasted code, and run a folder analysis in the background.

Both go through analysis_service.run_analysis, the same code path as `translate`,
with evidence always on. Nothing here interprets code itself.

  * convert_text writes the pasted text to a private working folder as one .sql
    file, analyses it into a results folder next to it and loads that run.
  * FolderJob runs a folder analysis in a thread, reporting progress and
    honouring Cancel between files (run_analysis already supports both).
"""

from __future__ import annotations

import shutil
import threading
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace

from ..config import ConfigError, resolve_settings
from ..glossary.loader import GlossaryError
from ..output import OutputError
from . import analysis_service, results_service as rs

MAX_PASTE_CHARS = 1_000_000
PASTED_NAME = "pasted_code.sql"


class ConvertError(Exception):
    """Shown to the user as is."""


def settings_for(out: str, glossary: list[str], recursive: bool = True):
    args = SimpleNamespace(out=out, glossary=list(glossary), recursive=recursive, evidence=True)
    return resolve_settings(args, None, None)


def parse_paths(text: str) -> list[str]:
    """One path per line; surrounding quotes (from "Copy as path") are removed."""
    return [line.strip().strip('"') for line in (text or "").splitlines() if line.strip().strip('"')]


def _check_glossaries(paths: list[str]) -> None:
    missing = [p for p in paths if not Path(p).is_file()]
    if missing:
        raise ConvertError("Glossary file not found: " + ", ".join(missing))


# ------------------------------------------------------------------ pasted code


def convert_text(code: str, glossary: list[str], workdir: Path) -> rs.RunView:
    """Analyse pasted code. `workdir` is private to this GUI session and is replaced on every call."""
    if not code.strip():
        raise ConvertError("Paste some PL/SQL or SQL first.")
    if len(code) > MAX_PASTE_CHARS:
        raise ConvertError(f"That is more than {MAX_PASTE_CHARS:,} characters. Use Convert a folder for large code.")
    _check_glossaries(glossary)
    if workdir.exists():
        shutil.rmtree(workdir)
    src, out = workdir / "src", workdir / "results"
    src.mkdir(parents=True)
    (src / PASTED_NAME).write_text(code.replace("\r\n", "\n"), encoding="utf-8", newline="\n")
    settings = settings_for(str(out), glossary, recursive=False)
    try:
        disc = analysis_service.discover([str(src / PASTED_NAME)], settings)
        analysis_service.run_analysis(disc, settings)
    except (analysis_service.AnalysisError, OutputError, GlossaryError, ConfigError) as exc:
        raise ConvertError(str(exc)) from exc
    return rs.load_run(out)


def english_markdown(run: rs.RunView) -> str:
    """The English file(s) the run wrote, unchanged."""
    parts = [p.read_text(encoding="utf-8") for p in sorted((run.out_dir / "english").rglob("*.md"))]
    return "\n\n".join(parts)


# ------------------------------------------------------------------ folder runs


def default_results_dir(source: str) -> str:
    p = Path(source)
    return str(p.parent / f"{p.name}-results")


@dataclass
class FolderJob:
    source: str
    out: str
    glossary: list[str]
    recursive: bool = True
    force: bool = False
    total: int = 0
    done: int = 0
    current: str = ""
    state: str = "starting"            # starting | running | done | failed | cancelled
    message: str = ""
    exit_code: int | None = None
    cancel: threading.Event = field(default_factory=threading.Event)
    thread: threading.Thread | None = None

    @property
    def finished(self) -> bool:
        return self.state in ("done", "failed", "cancelled")

    @property
    def percent(self) -> int:
        return int(100 * self.done / self.total) if self.total else 0


def check_folder_inputs(source: str, out: str, glossary: list[str]) -> None:
    if not source:
        raise ConvertError("Choose the folder that holds the code.")
    s = Path(source)
    if not s.is_absolute() or not s.is_dir():
        raise ConvertError(f"The code folder must be a full path to an existing folder: {source}")
    if not out:
        raise ConvertError("Choose where to save the results.")
    o = Path(out)
    if not o.is_absolute():
        raise ConvertError(f"The results folder must be a full path, for example C:\\results\\payroll: {out}")
    if o.resolve() == s.resolve():
        raise ConvertError("Save the results in a different folder from the code.")
    if not o.parent.is_dir():
        raise ConvertError(f"The folder that should contain the results does not exist: {o.parent}")
    _check_glossaries(glossary)


def start_folder_job(job: FolderJob) -> FolderJob:
    check_folder_inputs(job.source, job.out, job.glossary)

    def progress(k: int, total: int, display: str) -> None:
        job.state, job.total, job.done, job.current = "running", total, k - 1, display

    def work() -> None:
        try:
            settings = settings_for(job.out, job.glossary, job.recursive)
            disc = analysis_service.discover([job.source], settings)
            job.total = len(disc.candidates)
            result = analysis_service.run_analysis(disc, settings, force=job.force, progress=progress,
                                                   cancel=job.cancel)
        except (analysis_service.AnalysisError, OutputError, GlossaryError, ConfigError) as exc:
            job.state, job.message = "failed", _friendly(str(exc))
            return
        except Exception as exc:  # noqa: BLE001 - shown to the user instead of a silent dead thread
            job.state, job.message = "failed", f"Unexpected failure: {type(exc).__name__}: {exc}"
            return
        job.exit_code = result.exit_code
        if result.cancelled:
            job.state, job.message = "cancelled", "Stopped. Nothing was written."
            return
        job.done = job.total
        u = result.coverage["units"]
        job.state = "done"
        job.message = (f"{u['total']} programs: {u['complete']} complete, {u['partial']} partial, "
                       f"{u['failed']} failed.")

    job.thread = threading.Thread(target=work, name="folder-analysis", daemon=True)
    job.thread.start()
    return job


def _friendly(message: str) -> str:
    if "no input files matched" in message:
        return "No PL/SQL or SQL files were found in that folder (tick 'Include subfolders' if they are deeper)."
    if "is not empty" in message:
        folder = message.split("output folder ", 1)[-1].split(" is not empty", 1)[0]
        return (f"The results folder {folder} already has files in it. Tick 'Replace earlier results in that "
                "folder', or choose an empty folder.")
    return message
