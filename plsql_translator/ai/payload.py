"""Generation payload: built locally and deterministically from a run's evidence.

Order of work: select units -> apply the per-item switches -> redaction (Standard profile) ->
manifest and limitations. The canonical bytes (sorted keys, UTF-8, no spaces) are hashed; the same
inputs always give the same bytes.
"""

from __future__ import annotations

import copy
import hashlib
import json
import math
from dataclasses import dataclass, field

from .. import __version__
from ..application.results_service import RunView
from .redaction import DETECTORS_VERSION, Finding, Redactor

SWITCH_KINDS = ("preserved_sql", "string_literal", "issue_snippet")
DETAIL_LEVELS = ("summary", "standard", "detailed")
TERMINOLOGY = ("glossary", "source", "both")
SEND_MODES = ("analysis", "code", "improve")       # anything else means analysis
MAX_FIELD_CHARS = 4000
ESTIMATOR_VERSION = "chars4-v1"


class PayloadError(Exception):
    """The request cannot be built (bad input or scope). The message is shown to the user."""


@dataclass(slots=True)
class UserContext:
    document_title: str
    audience: str
    purpose: str
    detail_level: str = "detailed"
    terminology: str = "both"
    fields: dict[str, str] = field(default_factory=dict)
    notes: str = ""
    additional_instructions: str = ""

    def as_dict(self) -> dict:
        return {"document_title": self.document_title, "audience": self.audience, "purpose": self.purpose,
                "detail_level": self.detail_level, "terminology": self.terminology,
                "fields": {k: v for k, v in sorted(self.fields.items()) if v},
                "notes": self.notes, "additional_instructions": self.additional_instructions}


@dataclass(slots=True)
class BuiltPayload:
    payload: dict
    findings: list[Finding]
    canonical: bytes

    @property
    def sha256(self) -> str:
        return hashlib.sha256(self.canonical).hexdigest()


def canonical_bytes(obj) -> bytes:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def run_id(run: RunView) -> str:
    """A stable id for a results folder without a workspace: derived from its coverage report, never its path."""
    return "run_" + hashlib.sha256(canonical_bytes(run.coverage)).hexdigest()[:12]


def estimate_tokens(*texts: str) -> int:
    return math.ceil(sum(len(t) for t in texts) / 4)


def check_user_context(uc: UserContext, template_def: dict) -> None:
    for name in template_def["required_fields"]:
        if not getattr(uc, name).strip():
            raise PayloadError(f"'{name.replace('_', ' ')}' is required")
    if uc.detail_level not in DETAIL_LEVELS:
        raise PayloadError(f"detail level must be one of {', '.join(DETAIL_LEVELS)}")
    if uc.terminology not in TERMINOLOGY:
        raise PayloadError(f"terminology must be one of {', '.join(TERMINOLOGY)}")
    allowed = {f["id"] for f in template_def["optional_fields"]}
    unknown = set(uc.fields) - allowed
    if unknown:
        raise PayloadError(f"unknown field(s): {', '.join(sorted(unknown))}")
    texts = [uc.document_title, uc.audience, uc.purpose, uc.notes, uc.additional_instructions, *uc.fields.values()]
    if any(len(t) > MAX_FIELD_CHARS for t in texts):
        raise PayloadError(f"each text field is limited to {MAX_FIELD_CHARS} characters")


def _apply_switches(unit: dict, switches: dict[str, bool], excluded: dict[str, int]) -> dict:
    """A switched-off kind is replaced, by exact substring, with a placeholder; `quoted` keeps {kind, line}."""
    uid = unit["unit_id"]

    def strip(item: dict, text_keys: tuple[str, ...]) -> None:
        kept = []
        for q in item.get("quoted", []):
            if switches.get(q["kind"], True):
                kept.append(q)
                continue
            line = q.get("line", item.get("line_start"))
            placeholder = f"[{q['kind']} omitted: {uid} line {line}]"
            for key in text_keys:
                if isinstance(item.get(key), str):
                    item[key] = item[key].replace(q["text"], placeholder)
            kept.append({"kind": q["kind"], "line": line})
            excluded[q["kind"]] = excluded.get(q["kind"], 0) + 1
        item["quoted"] = kept

    for key in ("steps", "handler_steps"):
        for step in unit.get(key, []):
            strip(step, ("english",))
    for issue in unit.get("issues", []):
        strip(issue, ("reason",))
    return unit


def build(run: RunView, unit_ids: list[str], scope_type: str, group_ids: list[str], template_def: dict,
          user_context: UserContext, switches: dict[str, bool], *, send_mode: str = "analysis",
          source_excerpts: list[dict] | None = None, existing_document: dict | None = None) -> BuiltPayload:
    """send_mode: "analysis" sends the analysis only; "code" adds source_excerpts (read and checked by
    ai.excerpts); "improve" adds existing_document ({kind, label, text}) for the AI to improve. Any other value,
    or a mode without its material, is refused rather than quietly sent as something else."""
    if run.evidence_mode != "full":
        raise PayloadError("this results folder was made without --evidence; run translate again with "
                           "--evidence to create documents from it")
    if not unit_ids:
        raise PayloadError("the selected scope is empty")
    missing = [u for u in unit_ids if u not in run.evidence]
    if missing:
        raise PayloadError(f"no evidence for: {', '.join(missing)}")
    check_user_context(user_context, template_def)
    switches = {k: bool(switches.get(k, True)) for k in SWITCH_KINDS}
    if send_mode not in SEND_MODES:
        raise PayloadError(f"unknown send mode {send_mode!r}")
    if send_mode == "code" and not source_excerpts:
        raise PayloadError("Analysis + source code needs the source code of the chosen programs")
    if send_mode != "code" and source_excerpts:
        raise PayloadError("source code is sent only in the Analysis + source code mode")
    if send_mode == "improve" and not (existing_document and existing_document.get("text", "").strip()):
        raise PayloadError("Improve a document needs the document to improve")
    if send_mode != "improve" and existing_document:
        raise PayloadError("a document to improve is sent only in the Improve a document mode")

    excluded: dict[str, int] = {}
    units = [_apply_switches(copy.deepcopy(run.evidence[u]), switches, excluded) for u in sorted(unit_ids)]
    chosen_groups = sorted({u["group_id"] for u in units}) if scope_type != "group" else sorted(group_ids)
    groups = []
    for gid in chosen_groups:
        doc = run.groups.get(gid)
        if doc is None:
            continue
        groups.append({"group_id": gid, "group_type": doc["group_type"], "domain": doc["domain"],
                       "relations": [{"relation_id": r["relation_id"], "label": r.get("glossary_label"),
                                      "domain": r.get("domain"), "ignored": r.get("ignored", False)}
                                     for r in doc["relations"]]})

    redactor = Redactor()
    evidence = redactor.walk({"units": units, "groups": groups,
                              "source_excerpts": list(source_excerpts or [])}, "evidence")
    uc = redactor.walk(user_context.as_dict(), "user_context")
    existing = None
    if existing_document:
        existing = redactor.walk({"kind": existing_document["kind"], "label": existing_document["label"],
                                  "text": existing_document["text"]}, "existing_document")

    payload = {
        "payload_schema_version": "1.0",
        "application_version": __version__,
        "analysis_run_id": run_id(run),
        "evidence_mode": run.evidence_mode,
        "template": {"template_id": template_def["template_id"], "template_version": template_def["template_version"]},
        "scope": {"scope_type": scope_type, "group_ids": sorted(group_ids), "unit_ids": sorted(unit_ids)},
        "user_context": uc,
        "evidence": evidence,
        **({"existing_document": existing} if existing is not None else {}),
        "evidence_manifest": [{"unit_id": u["unit_id"], "line_start": u["line_start"], "line_end": u["line_end"]}
                              for u in units],
        "limitations": {
            "database_connected": False,
            "dynamic_sql_resolved": False,
            "incomplete_unit_ids": [u["unit_id"] for u in units if u["dependencies_incomplete"]],
            "partial_or_failed_unit_ids": [u["unit_id"] for u in units if u["translation_status"] != "complete"],
            "not_in_input_calls": sorted({c["callee"] for u in units for c in u.get("calls", [])
                                          if c["resolution"] == "not_in_input"}),
            "excluded_evidence": [{"what": k, "count": excluded[k], "reason": "switch off"} for k in sorted(excluded)],
        },
        "privacy": {
            "redaction_profile": "standard", "detectors_version": DETECTORS_VERSION, "switches": switches,
            "send_mode": send_mode, "raw_source_excerpts": bool(source_excerpts), "absolute_paths_included": False,
            "secrets_masked": len(redactor.masked), "secrets_blocking": len(redactor.blocking),
        },
    }
    return BuiltPayload(payload, redactor.findings, canonical_bytes(payload))
