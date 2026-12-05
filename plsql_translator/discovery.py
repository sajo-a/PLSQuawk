"""Input discovery.

Rules
  * Inputs are any mix of files, directories and glob patterns.
  * A directory is read at its top level unless --recursive.
  * --include/--exclude are repeatable globs, matched case-insensitively against
    the path relative to its input root. For files found through a directory or
    glob, exclude wins over include. An explicitly named file is always read.
  * Hidden folders, version-control folders and the output folder are skipped;
    symbolic links are not followed; unreadable entries are reported.
  * Results are sorted by display path and de-duplicated.
  * Display path (used in unit_id): relative to its input root; with several
    roots it starts with the root folder name, made unique if two roots share a
    name. An explicitly named file uses its file name.
"""

from __future__ import annotations

import fnmatch
import glob
import os
from dataclasses import dataclass, field
from pathlib import Path

VCS_DIRS = {".git", ".svn", ".hg", "CVS", ".bzr"}
GLOB_CHARS = set("*?[")


@dataclass(frozen=True, slots=True)
class Candidate:
    path: Path            # absolute
    display: str          # relative display path with forward slashes
    explicit: bool        # named directly by the user


@dataclass(slots=True)
class Exclusion:
    display: str
    reason: str


@dataclass(slots=True)
class Discovery:
    candidates: list[Candidate] = field(default_factory=list)
    exclusions: list[Exclusion] = field(default_factory=list)   # pattern exclusions and filesystem skips
    unmatched_inputs: list[str] = field(default_factory=list)


def _matches(rel: str, patterns: list[str]) -> bool:
    rel_l = rel.lower()
    for pat in patterns:
        p = pat.lower().replace("\\", "/")
        if fnmatch.fnmatchcase(rel_l, p) or fnmatch.fnmatchcase(rel_l.rsplit("/", 1)[-1], p):
            return True
        if p.endswith("/**") and (rel_l == p[:-3] or rel_l.startswith(p[:-3] + "/")):
            return True
        if p.startswith("**/") and fnmatch.fnmatchcase(rel_l, p[3:]):
            return True
    return False


def discover(inputs: list[str], *, recursive: bool = False, include: list[str] | None = None,
             exclude: list[str] | None = None, output_dir: str | None = None) -> Discovery:
    include, exclude = include or [], exclude or []
    out_abs = Path(output_dir).resolve() if output_dir else None
    result = Discovery()
    roots: list[tuple[Path, list[tuple[Path, bool]]]] = []   # (root dir, [(file, explicit)])

    for raw in inputs:
        path = Path(raw)
        if path.is_symlink():
            result.exclusions.append(Exclusion(raw, "symbolic link not followed"))
            continue
        if path.is_file():
            roots.append((path.resolve().parent, [(path.resolve(), True)]))
        elif path.is_dir():
            roots.append((path.resolve(), _walk(path.resolve(), recursive, out_abs, result)))
        elif any(c in raw for c in GLOB_CHARS):
            base = _glob_base(raw)
            matches = sorted(Path(m) for m in glob.glob(raw, recursive=True))
            files = [(m.resolve(), False) for m in matches if m.is_file() and not m.is_symlink()]
            if not files:
                result.unmatched_inputs.append(raw)
            roots.append((base.resolve(), files))
        else:
            result.unmatched_inputs.append(raw)

    dir_roots = [r for r, files in roots if files and not (len(files) == 1 and files[0][1])]
    names = _unique_root_names(dir_roots) if len(dir_roots) > 1 else {}
    seen: dict[Path, Candidate] = {}
    used_displays: set[str] = set()
    for root, files in roots:
        for file, explicit in files:
            if explicit:
                display = _unique(file.name, used_displays)
            else:
                rel = file.relative_to(root).as_posix()
                if include and not _matches(rel, include):
                    result.exclusions.append(Exclusion(rel, "not matched by --include"))
                    continue
                if _matches(rel, exclude):
                    result.exclusions.append(Exclusion(rel, "matched --exclude"))
                    continue
                display = f"{names[root]}/{rel}" if root in names else rel
            if file in seen:
                continue  # a file named twice is processed once
            cand = Candidate(file, display, explicit)
            seen[file] = cand
            used_displays.add(display)
    result.candidates = sorted(seen.values(), key=lambda c: c.display)
    if exclude and any(c.explicit and _matches(c.display, exclude) for c in result.candidates):
        for c in result.candidates:
            if c.explicit and _matches(c.display, exclude):
                result.exclusions.append(Exclusion(c.display, "matches --exclude but read: named explicitly"))
    return result


def _walk(root: Path, recursive: bool, out_abs: Path | None, result: Discovery) -> list[tuple[Path, bool]]:
    files: list[tuple[Path, bool]] = []
    stack = [root]
    while stack:
        current = stack.pop()
        try:
            entries = sorted(os.scandir(current), key=lambda e: e.name)
        except OSError as exc:
            result.exclusions.append(Exclusion(_rel(root, Path(current)), f"unreadable folder: {exc.strerror}"))
            continue
        for e in entries:
            p = Path(e.path)
            rel = _rel(root, p)
            if e.is_symlink():
                result.exclusions.append(Exclusion(rel, "symbolic link not followed"))
                continue
            if e.is_dir(follow_symlinks=False):
                if out_abs is not None and p.resolve() == out_abs:
                    result.exclusions.append(Exclusion(rel + "/", "output folder"))
                elif e.name in VCS_DIRS:
                    result.exclusions.append(Exclusion(rel + "/", "version-control folder"))
                elif e.name.startswith("."):
                    result.exclusions.append(Exclusion(rel + "/", "hidden folder"))
                elif recursive:
                    stack.append(p)
                continue
            if e.is_file(follow_symlinks=False):
                files.append((p.resolve(), False))
    return files


def _rel(root: Path, p: Path) -> str:
    try:
        return p.relative_to(root).as_posix()
    except ValueError:
        return p.as_posix()


def _glob_base(pattern: str) -> Path:
    parts = Path(pattern).parts
    base: list[str] = []
    for part in parts:
        if any(c in part for c in GLOB_CHARS):
            break
        base.append(part)
    return Path(*base) if base else Path(".")


def _unique_root_names(roots: list[Path]) -> dict[Path, str]:
    names: dict[Path, str] = {}
    used: set[str] = set()
    for r in roots:
        names[r] = _unique(r.name or "root", used)
        used.add(names[r])
    return names


def _unique(name: str, used: set[str]) -> str:
    if name not in used:
        return name
    k = 2
    while f"{name}_{k}" in used:
        k += 1
    return f"{name}_{k}"
