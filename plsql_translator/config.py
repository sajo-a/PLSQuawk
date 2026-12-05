"""`translate --config FILE`: JSON defaults for the other options.

Precedence: a command-line option overrides the config file, which overrides
the built-in default. A list option given on the command line (--include,
--exclude, --glossary) replaces the config list rather than adding to it.
Relative paths in the file (out, glossary) are relative to the config file.
`--force` and `--dry-run` cannot be set in a config file: overwriting output
and skipping work stay explicit choices on the command line.

Keys
  out                 string
  recursive           boolean
  include, exclude    list of glob strings
  encoding            string
  glossary            list of file paths
  first_occurrence    "unit" | "run"
  cryptic_pattern     regular expression string
  scoring_weights     {"write": int >= 0, "read": int >= 0}   (default 3 / 1)
  snippet_max_lines   int >= 1                                (default 40)
  evidence            boolean: also write evidence/evidence.json
"""

from __future__ import annotations

import copy
import json
from dataclasses import dataclass, field
from pathlib import Path

DEFAULTS = {
    "out": None, "recursive": False, "include": [], "exclude": [], "encoding": None, "glossary": [],
    "first_occurrence": "unit", "cryptic_pattern": "^XX", "scoring_weights": {"write": 3, "read": 1},
    "snippet_max_lines": 40, "evidence": False,
}
_LISTS = ("include", "exclude", "glossary")
_STRINGS = ("out", "encoding", "cryptic_pattern")


class ConfigError(Exception):
    """The config file cannot be read or holds an invalid value (exit code 2)."""


@dataclass(slots=True)
class Settings:
    out: str | None
    recursive: bool
    include: list[str]
    exclude: list[str]
    encoding: str | None
    glossary: list[str]
    first_occurrence: str
    cryptic_pattern: str
    scoring_weights: dict[str, int]
    snippet_max_lines: int
    evidence: bool = False
    config_file: str | None = None
    from_config: list[str] = field(default_factory=list)      # keys whose value came from the file

    def report(self) -> dict:
        """Effective settings for coverage.json: no absolute paths, nothing machine-specific."""
        report = {
            "config_file": self.config_file,
            "recursive": self.recursive,
            "include": self.include,
            "exclude": self.exclude,
            "encoding": self.encoding,
            "glossary_files": [Path(g).name for g in self.glossary],
            "first_occurrence": self.first_occurrence,
            "cryptic_pattern": self.cryptic_pattern,
            "scoring_weights": self.scoring_weights,
            "snippet_max_lines": self.snippet_max_lines,
        }
        if self.evidence:                 # only when set, so runs without it stay byte-identical
            report["evidence"] = True
        return report


def load_config(path: str) -> dict:
    p = Path(path)
    if not p.is_file():
        raise ConfigError(f"config file not found: {path}")
    try:
        data = json.loads(p.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        raise ConfigError(f"cannot read config {p.name}: {exc}") from exc
    if not isinstance(data, dict):
        raise ConfigError(f"{p.name}: expected a JSON object")
    unknown = sorted(set(data) - set(DEFAULTS))
    if unknown:
        hint = " (--force and --dry-run can only be given on the command line)" \
            if {"force", "dry_run"} & set(unknown) else ""
        raise ConfigError(f"{p.name}: unknown key(s) {', '.join(unknown)}{hint}")
    base = p.resolve().parent
    out = {}
    for key, value in data.items():
        out[key] = _check(p.name, key, value)
    if "out" in out and out["out"] is not None:
        out["out"] = str((base / out["out"]).resolve()) if not Path(out["out"]).is_absolute() else out["out"]
    if "glossary" in out:
        out["glossary"] = [str((base / g).resolve()) if not Path(g).is_absolute() else g for g in out["glossary"]]
    return out


def _check(file: str, key: str, value):
    def bad(expected: str):
        raise ConfigError(f"{file}: {key} must be {expected}, got {value!r}")

    if key in _LISTS:
        if not isinstance(value, list) or not all(isinstance(v, str) and v.strip() for v in value):
            bad("a list of non-empty strings")
        return value
    if key in _STRINGS:
        if value is not None and not (isinstance(value, str) and value.strip()):
            bad("a non-empty string")
        return value
    if key in ("recursive", "evidence"):
        if not isinstance(value, bool):
            bad("true or false")
        return value
    if key == "first_occurrence":
        if value not in ("unit", "run"):
            bad('"unit" or "run"')
        return value
    if key == "scoring_weights":
        if not isinstance(value, dict) or set(value) != {"write", "read"} or not all(
                isinstance(v, int) and not isinstance(v, bool) and v >= 0 for v in value.values()):
            bad('{"write": <int >= 0>, "read": <int >= 0>}')
        return {"write": value["write"], "read": value["read"]}
    if key == "snippet_max_lines":
        if not isinstance(value, int) or isinstance(value, bool) or value < 1:
            bad("a whole number of at least 1")
        return value
    raise ConfigError(f"{file}: unknown key {key}")       # pragma: no cover - guarded above


def resolve_settings(args, config: dict | None, config_file: str | None) -> Settings:
    """Command line over config file over defaults. `args` uses None for "not given"."""
    config = config or {}
    values, from_config = {}, []
    for key, default in DEFAULTS.items():
        cli = getattr(args, key, None)
        if cli is not None and not (key in _LISTS and cli == []):
            values[key] = cli
        elif key in config:
            values[key] = config[key]
            from_config.append(key)
        else:
            values[key] = copy.deepcopy(default)
    return Settings(**values, config_file=Path(config_file).name if config_file else None, from_config=from_config)
