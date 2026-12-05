"""Deterministic AST -> plain dict/JSON (golden tests, debugging, later exporters)."""

from __future__ import annotations

import dataclasses
import json
from enum import Enum

from ..diagnostics.model import Span


def to_data(obj, *, spans: bool = True):
    if isinstance(obj, Span):
        return f"{obj.line_start}:{obj.col_start}-{obj.line_end}:{obj.col_end}" if spans else None
    if isinstance(obj, Enum):
        return obj.value
    if dataclasses.is_dataclass(obj):
        out = {"node": type(obj).__name__}
        for f in dataclasses.fields(obj):
            value = getattr(obj, f.name)
            if f.name == "span" and not spans:
                continue
            if value is None or value == [] or value is False or value == "" or value == ():
                continue  # omit empty fields: keeps dumps readable and stable
            out[f.name] = to_data(value, spans=spans)
        return out
    if isinstance(obj, dict):
        return {k: to_data(v, spans=spans) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [to_data(v, spans=spans) for v in obj]
    return obj


def to_json(obj, *, spans: bool = True) -> str:
    return json.dumps(to_data(obj, spans=spans), indent=2, ensure_ascii=False) + "\n"
