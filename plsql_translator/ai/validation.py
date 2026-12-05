"""Validate an AI answer against the output contract. Fully local.

Rules, in order; each failure becomes a listed reason:
  1 JSON with document_schema_version 1.0     5 every ref inside the manifest and the unit's lines
  2 every model section exactly once          6 a section about code cites at least one ref
  3 closed lists for origin and evidence_type 7 every code observation has a valid ref
  4 every [[n]] has a ref, every ref is used  8 secret detectors over the answer (masked, flagged)
Refs that fail rules 4/5 are kept but shown as "unverified reference", never as verified.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field

from .redaction import scan

CONTENT_ORIGINS = ("source_fact", "analysis_fact", "glossary_context", "user_context", "ai_synthesis",
                   "not_available")
EVIDENCE_TYPES = ("dml", "predicate", "call", "assignment", "loop", "exception", "transaction", "dynamic_sql",
                  "output", "return", "declaration", "control")
OBSERVATION_KINDS = ("risk", "question")
MARKER = re.compile(r"\[\[(\d+)\]\]")
_FENCE = re.compile(r"^\s*```(?:json)?\s*\n(.*)\n\s*```\s*$", re.S)


@dataclass(slots=True)
class ValidationReport:
    document: dict | None
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    unverified: set[tuple[str, int]] = field(default_factory=set)     # (section_id or "obs:<i>", ref)
    valid_sections: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.document is not None and not self.errors


def parse(text: str) -> tuple[dict | None, list[str], list[str]]:
    warnings = []
    m = _FENCE.match(text)
    if m:                                    # tolerated, but the contract asks for a bare object
        text = m.group(1)
        warnings.append("the answer was wrapped in a code fence")
    try:
        doc = json.loads(text)
    except ValueError as exc:
        return None, [f"rule 1: the answer is not valid JSON ({exc.msg} at line {exc.lineno})"], warnings
    if not isinstance(doc, dict):
        return None, ["rule 1: the answer is not a JSON object"], warnings
    return doc, [], warnings


def validate(text: str, *, model_section_ids: list[str], manifest: list[dict], template_id: str,
             template_version: str) -> ValidationReport:
    text, secrets = scan(text)                                   # rule 8 first, so nothing unmasked is kept
    doc, errors, warnings = parse(text)
    report = ValidationReport(doc, errors, warnings)
    if secrets:
        report.warnings.append(f"rule 8: {len(secrets)} possible secret(s) in the answer were masked")
    if doc is None:
        return report
    if doc.get("document_schema_version") != "1.0":
        report.errors.append(f"rule 1: document_schema_version is {doc.get('document_schema_version')!r}, "
                             "expected '1.0'")
    if doc.get("template_id") != template_id or doc.get("template_version") != template_version:
        report.errors.append("rule 1: template_id or template_version does not match the request")
    for key in ("assumptions", "open_questions", "limitations"):
        if not isinstance(doc.get(key, []), list) or not all(isinstance(x, str) for x in doc.get(key, [])):
            report.errors.append(f"rule 1: {key} must be a list of text items")
    spans = {m["unit_id"]: (m["line_start"], m["line_end"]) for m in manifest}

    sections = doc.get("sections")
    if not isinstance(sections, list):
        report.errors.append("rule 2: sections is missing or not a list")
        sections = []
    seen: dict[str, int] = {}
    for s in sections:
        sid = s.get("section_id") if isinstance(s, dict) else None
        seen[sid] = seen.get(sid, 0) + 1
    for sid in model_section_ids:
        if seen.get(sid, 0) == 0:
            report.errors.append(f"rule 2: section {sid} is missing")
        elif seen[sid] > 1:
            report.errors.append(f"rule 2: section {sid} appears {seen[sid]} times")
    for sid in seen:
        if sid not in model_section_ids:
            report.errors.append(f"rule 2: section {sid!r} is not one the model should write")

    for s in sections:
        if not isinstance(s, dict) or s.get("section_id") not in model_section_ids:
            continue
        sid = s["section_id"]
        before = len(report.errors)
        content = s.get("content_markdown")
        if not isinstance(content, str):
            report.errors.append(f"rule 1: {sid}: content_markdown must be text")
            content = ""
        origin = s.get("content_origin")
        if origin not in CONTENT_ORIGINS:
            report.errors.append(f"rule 3: {sid}: content_origin {origin!r} is not allowed")
        refs = s.get("evidence_refs", [])
        if not isinstance(refs, list):
            report.errors.append(f"rule 1: {sid}: evidence_refs must be a list")
            refs = []
        _check_refs(report, sid, content, refs, spans)
        if origin not in ("not_available", "user_context") and not refs:
            report.errors.append(f"rule 6: {sid}: describes code ({origin}) but cites no evidence")
        if len(report.errors) == before:
            report.valid_sections.append(sid)

    observations = doc.get("code_observations", [])
    if not isinstance(observations, list):
        report.errors.append("rule 7: code_observations must be a list")
        observations = []
    for i, o in enumerate(observations):
        key = f"obs:{i}"
        if not isinstance(o, dict) or not isinstance(o.get("text"), str):
            report.errors.append(f"rule 7: code observation {i + 1} has no text")
            continue
        if o.get("kind") not in OBSERVATION_KINDS:
            report.errors.append(f"rule 7: code observation {i + 1}: kind {o.get('kind')!r} is not risk or question")
        refs = o.get("evidence_refs", [])
        refs = refs if isinstance(refs, list) else []
        before = len(report.unverified)
        _check_refs(report, key, o["text"], refs, spans, label=f"code observation {i + 1}")
        valid = len(refs) - (len(report.unverified) - before)
        if valid < 1:
            report.errors.append(f"rule 7: code observation {i + 1} has no valid evidence reference")
    return report


def _check_refs(report: ValidationReport, key: str, content: str, refs: list, spans: dict,
                label: str | None = None) -> None:
    label = label or key
    numbers = set()
    for r in refs:
        if not isinstance(r, dict) or not isinstance(r.get("ref"), int):
            report.errors.append(f"rule 4: {label}: a reference has no number")
            continue
        n = r["ref"]
        if n in numbers:
            report.errors.append(f"rule 4: {label}: reference [[{n}]] is defined twice")
        numbers.add(n)
        if r.get("evidence_type") not in EVIDENCE_TYPES:
            report.errors.append(f"rule 3: {label}: reference [[{n}]] has evidence_type "
                                 f"{r.get('evidence_type')!r}")
        span = spans.get(r.get("unit_id"))
        a, b = r.get("line_start"), r.get("line_end")
        if span is None:
            report.errors.append(f"rule 5: {label}: reference [[{n}]] cites unit {r.get('unit_id')!r}, "
                                 "which is not in the evidence")
            report.unverified.add((key, n))
        elif not (isinstance(a, int) and isinstance(b, int) and span[0] <= a <= b <= span[1]):
            report.errors.append(f"rule 5: {label}: reference [[{n}]] lines {a}-{b} are outside "
                                 f"{r['unit_id']} (lines {span[0]}-{span[1]})")
            report.unverified.add((key, n))
    used = {int(m) for m in MARKER.findall(content)}
    for n in sorted(used - numbers):
        report.errors.append(f"rule 4: {label}: marker [[{n}]] has no matching reference")
        report.unverified.add((key, n))
    for n in sorted(numbers - used):
        report.errors.append(f"rule 4: {label}: reference [[{n}]] is never cited in the text")
