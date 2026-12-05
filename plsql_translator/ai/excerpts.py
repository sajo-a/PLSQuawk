"""Source excerpts for the "Analysis + source code" send mode.

Only used when the user chooses that mode for one document. The results never hold the source, so the
user names the source folder; each chosen program's lines (line_start..line_end of its source_file) are read
from it. An excerpt is sent only if it matches the analysis: the first lines must name the program (or start
an anonymous block). A mismatch (the file changed, or the wrong folder) refuses the request instead of sending
the wrong code. Comments and string literals can be removed before sending; line breaks are kept so the line
numbers still match the analysis.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from ..preprocess.source import SkippedFile, decode_source

MAX_FILE_BYTES = 20_000_000
STRING_PLACEHOLDER = "'[string removed]'"
_Q_CLOSE = {"[": "]", "{": "}", "(": ")", "<": ">"}


class ExcerptError(Exception):
    """The excerpts cannot be read or do not match the analysis. The message is shown to the user."""


@dataclass(slots=True)
class ExcerptOptions:
    source_dir: str
    strip_comments: bool = False
    strip_strings: bool = False


def find_file(source_dir: Path, rel: str) -> Path | None:
    """`rel` as the results name it, under source_dir; leading folders may be left out (the user may pick the
    project folder itself or the folder above it). Never a file outside source_dir."""
    root = source_dir.resolve()
    parts = Path(rel).parts
    for i in range(len(parts)):
        candidate = root.joinpath(*parts[i:]).resolve()
        if candidate.is_file() and candidate.is_relative_to(root):
            return candidate
    return None


def _matches(unit: dict, lines: list[str]) -> bool:
    head = " ".join(lines[:5]).upper()
    if unit["unit_type"] == "ANONYMOUS_BLOCK":
        return re.search(r"\b(DECLARE|BEGIN)\b", head) is not None
    return re.search(r"(?<![A-Z0-9_$#])" + re.escape(unit["name"].upper().strip('"')) + r"(?![A-Z0-9_$#])",
                     head.replace('"', "")) is not None


def strip_text(text: str, comments: bool, strings: bool) -> str:
    """Remove comments and/or string literals, keeping every line break."""
    if not (comments or strings):
        return text
    out: list[str] = []
    i, n = 0, len(text)
    while i < n:
        c, nxt = text[i], text[i + 1:i + 2]
        if c == "-" and nxt == "-":
            end = text.find("\n", i)
            end = n if end < 0 else end
            out.append("" if comments else text[i:end])
            i = end
        elif c == "/" and nxt == "*":
            end = text.find("*/", i + 2)
            end = n if end < 0 else end + 2
            piece = text[i:end]
            out.append("\n" * piece.count("\n") if comments else piece)
            i = end
        elif c in "qQ" and nxt == "'" and i + 2 < n and (i == 0 or not (text[i - 1].isalnum() or text[i - 1] == "_")):
            close = _Q_CLOSE.get(text[i + 2], text[i + 2]) + "'"
            end = text.find(close, i + 3)
            end = n if end < 0 else end + 2
            piece = text[i:end]
            out.append(STRING_PLACEHOLDER + "\n" * piece.count("\n") if strings else piece)
            i = end
        elif c == "'":
            j = i + 1
            while j < n:
                if text[j] == "'":
                    if text[j + 1:j + 2] == "'":
                        j += 2
                        continue
                    break
                j += 1
            end = min(j + 1, n)
            piece = text[i:end]
            out.append(STRING_PLACEHOLDER + "\n" * piece.count("\n") if strings else piece)
            i = end
        else:
            out.append(c)
            i += 1
    return "".join(out)


def read_excerpts(units: list[dict], options: ExcerptOptions) -> list[dict]:
    """One excerpt per unit, in the order given. Raises ExcerptError naming every problem."""
    folder = Path(options.source_dir.strip().strip('"')) if options.source_dir.strip() else None
    if folder is None or not folder.is_absolute():
        raise ExcerptError("give the full path of the folder that holds the source files")
    if not folder.is_dir():
        raise ExcerptError(f"the source folder {folder} does not exist")
    texts: dict[str, list[str]] = {}
    problems, excerpts = [], []
    for u in units:
        rel = u["source_file"]
        if rel not in texts:
            path = find_file(folder, rel)
            if path is None:
                problems.append(f"{rel} is not in {folder}")
                texts[rel] = []
                continue
            if path.stat().st_size > MAX_FILE_BYTES:
                problems.append(f"{rel} is too large to read")
                texts[rel] = []
                continue
            decoded = decode_source(rel, path.read_bytes())
            texts[rel] = [] if isinstance(decoded, SkippedFile) else decoded.text.split("\n")
        lines = texts[rel]
        if not lines:
            continue
        chunk = lines[u["line_start"] - 1:u["line_end"]]
        if len(chunk) != u["line_end"] - u["line_start"] + 1 or not _matches(u, chunk):
            problems.append(f"{u['unit_id']}: lines {u['line_start']}-{u['line_end']} of {rel} do not match the "
                            "analysis (the file changed since it was analysed, or this is another folder)")
            continue
        text = strip_text("\n".join(chunk), options.strip_comments, options.strip_strings)
        excerpts.append({"unit_id": u["unit_id"], "source_file": rel, "line_start": u["line_start"],
                         "line_end": u["line_end"], "text": text})
    if problems:
        raise ExcerptError("the source code cannot be added: " + "; ".join(problems[:5])
                           + (f"; and {len(problems) - 5} more" if len(problems) > 5 else ""))
    return excerpts
