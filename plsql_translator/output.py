"""Manifest-safe output writing.

* A non-empty output folder requires --force.
* --force replaces only files listed in the tool's manifest from an earlier run.
  A generated path that collides with a file the tool does not own is reported
  and that export fails; the unowned file is never touched.
* Files owned by an earlier run but not produced by this run are removed, so the
  folder always reflects one run. Nothing else is ever deleted.
* Text files are written as UTF-8 with LF newlines (byte-identical across OSes).
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path

MANIFEST_NAME = ".plsql-translator-manifest.json"
MANIFEST_SCHEMA = "1.0"


class OutputError(Exception):
    """The output folder cannot be used (exit code 2)."""


@dataclass(slots=True)
class OutputWriter:
    root: Path
    force: bool = False
    owned_before: set[str] = field(default_factory=set)
    written: list[str] = field(default_factory=list)
    collisions: list[str] = field(default_factory=list)

    @classmethod
    def open(cls, root: str | Path, force: bool) -> "OutputWriter":
        root = Path(root)
        writer = cls(root=root, force=force)
        if root.exists() and not root.is_dir():
            raise OutputError(f"output path {root} exists and is not a folder")
        if root.exists() and any(root.iterdir()):
            if not force:
                raise OutputError(f"output folder {root} is not empty; use --force to replace files generated "
                                  "by an earlier run (other files are never touched)")
            writer.owned_before = _read_manifest(root)
        root.mkdir(parents=True, exist_ok=True)
        return writer

    def write_text(self, rel_path: str, text: str) -> bool:
        """Write one generated file. Returns False (and records a collision) if the
        path is occupied by a file this tool does not own."""
        rel = rel_path.replace("\\", "/")
        target = self.root / rel
        if target.exists() and rel not in self.owned_before:
            self.collisions.append(rel)
            return False
        target.parent.mkdir(parents=True, exist_ok=True)
        with open(target, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
        self.written.append(rel)
        return True

    def write_bytes(self, rel_path: str, data: bytes) -> bool:
        rel = rel_path.replace("\\", "/")
        target = self.root / rel
        if target.exists() and rel not in self.owned_before:
            self.collisions.append(rel)
            return False
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        self.written.append(rel)
        return True

    def write_json(self, rel_path: str, data) -> bool:
        return self.write_text(rel_path, json.dumps(data, indent=2, ensure_ascii=False, sort_keys=False) + "\n")

    def finish(self) -> list[str]:
        """Remove stale owned files, then write the manifest. Returns removed paths."""
        removed = []
        for rel in sorted(self.owned_before - set(self.written)):
            target = self.root / rel
            if target.is_file():
                target.unlink()
                removed.append(rel)
        manifest = {"tool": "plsql-translator", "schema_version": MANIFEST_SCHEMA,
                    "files": sorted(set(self.written))}
        with open(self.root / MANIFEST_NAME, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(json.dumps(manifest, indent=2) + "\n")
        return removed


def _read_manifest(root: Path) -> set[str]:
    path = root / MANIFEST_NAME
    if not path.is_file():
        return set()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return set()
    files = data.get("files", []) if isinstance(data, dict) else []
    # Only accept plain relative paths inside the output folder.
    return {f for f in files if isinstance(f, str) and not f.startswith(("/", "\\")) and ".." not in f.split("/")}
