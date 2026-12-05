"""Generation: preview, consent, submit, validate, store.

build_preview is fully local and never touches the network. submit is the ONLY function that
calls a provider. It rebuilds the request from the same inputs and refuses if the bytes differ from the
ones the user previewed, if a blocking secret remains, if the scope is over budget, or
without consent.

Stored per generation, in a folder the user chose (never inside the results folder): generation.json
(record), payload.sha256, response.json (the parsed answer, secrets masked) and document.md. The payload
text, the prompt and credentials are never stored.
"""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import tempfile
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from ..ai import document, excerpts as ex, payload as pl, templates
from ..ai.provider import (MIN_ATTEMPT_S, TIME_LIMIT_S, USER_MESSAGES, FakeProvider, Provider, ProviderError,
                           ProviderRequest, call_with_retries)
from ..ai.redaction import Finding
from ..ai.validation import ValidationReport, validate
from .results_service import RunView

INPUT_TOKEN_BUDGET = 100_000          # thin slice: refuse over-budget scopes, never chunk (P1-4)
GENERATION_SCHEMA = "1.0"


class GenerationError(Exception):
    """Refused before or instead of a provider call. The message is shown to the user."""


@dataclass(slots=True)
class GenerationInputs:
    unit_ids: list[str]
    scope_type: str                       # project | group | units
    group_ids: list[str]
    user_context: pl.UserContext
    switches: dict[str, bool]
    template_id: str = "technical_design_document"
    template_version: str = "1.0"
    send_mode: str = "analysis"                       # analysis | code | improve
    excerpt_options: ex.ExcerptOptions | None = None  # code mode: where the source is, what to strip
    existing_document: dict | None = None             # improve mode: {kind, label, text}


SEND_MODE_LABELS = {"analysis": "🛡 Analysis only", "code": "⚠ Analysis + source code",
                    "improve": "✎ Improve a document"}


def send_mode_of(value: str | None) -> str:
    """A missing or unknown choice means Analysis only."""
    return value if value in SEND_MODE_LABELS else "analysis"


def check_mode_for(provider: Provider, mode: str) -> None:
    """The offline demo offers Analysis only."""
    if mode != "analysis" and not provider.sends_data:
        raise GenerationError("the offline demo can only use Analysis only; choose your own AI to send source code "
                              "or improve a document")


def english_document(run: RunView, unit_ids: list[str]) -> dict:
    """The analyser's English for the chosen programs, as a document to improve."""
    parts = []
    for uid in sorted(unit_ids):
        u = run.units[uid]
        lines = [f"## {u['unit_type'].replace('_', ' ').title()} {u['name']} ({uid})", "", u.get("english_summary") or ""]
        steps = u.get("english_steps") or []
        if steps:
            lines += ["", "Steps:", *[s if isinstance(s, str) else json.dumps(s, ensure_ascii=False) for s in steps]]
        handling = u.get("english_exception_handling") or []
        if handling:
            lines += ["", "If something goes wrong:",
                      *([handling] if isinstance(handling, str) else
                        [h if isinstance(h, str) else json.dumps(h, ensure_ascii=False) for h in handling])]
        parts.append("\n".join(lines))
    return {"kind": "english_translation", "label": "English translation of the chosen programs",
            "text": "\n\n".join(parts)}


def design_document(folder: Path) -> dict:
    """An earlier document (its document.md) as a document to improve. The file is only read, never changed."""
    md = Path(folder) / "document.md"
    if not md.is_file():
        raise GenerationError(f"{folder.name} has no document to improve")
    return {"kind": "design_document", "label": f"Earlier document {folder.name}",
            "text": md.read_text(encoding="utf-8")}


@dataclass(slots=True)
class Preview:
    inputs: GenerationInputs
    template: templates.Template
    built: pl.BuiltPayload
    system_text: str
    user_text: str
    token_estimate: int
    budget: int

    @property
    def request_sha256(self) -> str:
        return request_hash(self.system_text, self.user_text)

    @property
    def blocking(self) -> list[Finding]:
        return [f for f in self.built.findings if f.severity == "blocking"]

    @property
    def masked(self) -> list[Finding]:
        return [f for f in self.built.findings if f.severity == "masked"]

    @property
    def reasons(self) -> list[str]:
        """Why this request cannot be sent yet (empty = it can)."""
        out = [f"possible secret ({f.detector}) in {f.unit_id or 'user context'}: {f.where}" for f in self.blocking]
        if self.token_estimate > self.budget:
            out.append(f"the request is about {self.token_estimate:,} tokens, over the {self.budget:,} budget; "
                       "narrow the scope")
        return out


@dataclass(slots=True)
class GenerationResult:
    generation_id: str
    folder: Path
    record: dict
    report: ValidationReport | None
    markdown: str | None = None
    errors: list[str] = field(default_factory=list)


def request_hash(system_text: str, user_text: str) -> str:
    return hashlib.sha256(system_text.encode("utf-8") + b"\n\0\n" + user_text.encode("utf-8")).hexdigest()


def providers() -> dict[str, Callable[[], Provider]]:
    """Provider id -> factory for the built-in providers. The user's own provider ("byo") is built by the
    GUI from the saved settings and key, and passed to submit()."""
    return {"fake": FakeProvider}


def build_preview(run: RunView, inputs: GenerationInputs, budget: int = INPUT_TOKEN_BUDGET) -> Preview:
    try:
        template = templates.load(inputs.template_id, inputs.template_version)
        if inputs.scope_type not in template.definition["scopes"]:
            raise GenerationError(f"this template does not support a {inputs.scope_type} scope")
        mode = inputs.send_mode
        source = None
        if mode == "code":
            if inputs.excerpt_options is None:
                raise GenerationError("choose the folder that holds the source code")
            source = ex.read_excerpts([run.units[u] for u in sorted(inputs.unit_ids) if u in run.units],
                                      inputs.excerpt_options)
        built = pl.build(run, inputs.unit_ids, inputs.scope_type, inputs.group_ids, template.definition,
                         inputs.user_context, inputs.switches, send_mode=mode, source_excerpts=source,
                         existing_document=inputs.existing_document if mode == "improve" else None)
    except (pl.PayloadError, templates.TemplateError, ex.ExcerptError) as exc:
        raise GenerationError(str(exc)) from exc
    system_text, user_text = templates.render(template, built.payload)
    return Preview(inputs, template, built, system_text, user_text,
                   pl.estimate_tokens(system_text, user_text), budget)


def check_documents_dir(run: RunView, folder: str) -> Path:
    path = Path(folder.strip().strip('"'))
    if not path.is_absolute():
        raise GenerationError("the documents folder must be a full path, for example C:\\docs\\payroll")
    path = Path(os.path.normpath(path))
    results = Path(os.path.normpath(run.out_dir.resolve()))
    if path == results or results in path.parents:
        raise GenerationError("choose a documents folder outside the results folder: the results folder holds "
                              "only what translate wrote")
    if not path.parent.is_dir():
        raise GenerationError(f"the parent folder {path.parent} does not exist")
    return path


def default_documents_dir(run: RunView) -> Path:
    out = run.out_dir.resolve()
    return out.parent / f"{out.name}-documents"


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _write_atomic(path: Path, text: str) -> None:
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".tmp-", suffix=path.suffix)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


REPAIR_HEADER = ("=== YOUR PREVIOUS ANSWER FAILED VALIDATION ===\n"
                 "Fix these problems and return the complete corrected JSON object, and nothing else:\n")


def submit(run: RunView, inputs: GenerationInputs, *, previewed_request_sha256: str, consent: bool,
           provider_id: str, documents_dir: str, model: str = "fake-demo",
           budget: int = INPUT_TOKEN_BUDGET, provider: Provider | None = None,
           sleep: Callable[[float], None] = time.sleep, cancel: threading.Event | None = None,
           clock: Callable[[], float] = time.monotonic,
           progress: Callable[[str], None] | None = None) -> GenerationResult:
    if not consent:
        raise GenerationError("tick the consent box after reviewing what will be sent")
    folder_root = check_documents_dir(run, documents_dir)
    preview = build_preview(run, inputs, budget)
    if preview.request_sha256 != previewed_request_sha256:
        raise GenerationError("the request changed since you previewed it (the results or the inputs differ); "
                              "preview it again before sending")
    if preview.reasons:
        raise GenerationError("cannot send: " + "; ".join(preview.reasons))
    factories = providers()
    if provider is None:
        if provider_id not in factories:
            raise GenerationError(f"unknown provider {provider_id!r}")
        provider = factories[provider_id]()
    check_mode_for(provider, inputs.send_mode)

    gen_id = f"gen_{datetime.now(timezone.utc):%Y%m%d_%H%M%S}_{secrets.token_hex(2)}"
    folder = folder_root / gen_id
    folder.mkdir(parents=True, exist_ok=False)
    tdef = preview.template.definition
    record = {
        "generation_schema_version": GENERATION_SCHEMA, "generation_id": gen_id, "created_at": _now(),
        "application_version": preview.built.payload["application_version"],
        "analysis_run_id": preview.built.payload["analysis_run_id"],
        "template": {"template_id": tdef["template_id"], "template_version": tdef["template_version"],
                     "prompt_sha256": preview.template.prompt_sha256},
        "payload_schema_version": preview.built.payload["payload_schema_version"],
        "payload_sha256": preview.built.sha256, "request_sha256": preview.request_sha256,
        "scope": preview.built.payload["scope"],
        "send_mode": inputs.send_mode,
        **({"existing_document": {"kind": inputs.existing_document["kind"],
                                  "label": inputs.existing_document["label"],
                                  "sha256": hashlib.sha256(inputs.existing_document["text"].encode("utf-8")).hexdigest()}}
           if inputs.send_mode == "improve" and inputs.existing_document else {}),
        **({"source_options": {"strip_comments": inputs.excerpt_options.strip_comments,
                               "strip_strings": inputs.excerpt_options.strip_strings}}
           if inputs.send_mode == "code" and inputs.excerpt_options else {}),
        "provider": {"id": provider.id, "model": model, "sends_data": provider.sends_data,
                     **({"host": provider.host} if getattr(provider, "host", None) else {}),
                     **({"connection": provider.connection} if getattr(provider, "connection", None) else {})},
        "consent": {"given_at": _now(), "provider_id": provider.id, "sends_data": provider.sends_data,
                    "switches": preview.built.payload["privacy"]["switches"], "send_mode": inputs.send_mode,
                    "raw_source_excerpts": preview.built.payload["privacy"]["raw_source_excerpts"],
                    "secrets_masked": len(preview.masked), "token_estimate": preview.token_estimate},
        "attempts": [], "status": "running", "validation": {"errors": [], "warnings": []},
    }
    _write_atomic(folder / "payload.sha256", preview.built.sha256 + "\n")

    report: ValidationReport | None = None
    user_text = preview.user_text
    limit = getattr(provider, "time_limit_s", None) or TIME_LIMIT_S
    record["time_limit_s"] = limit
    deadline = clock() + limit                 # the whole document, retries and repair included
    for kind in ("initial", "repair"):
        if kind == "repair" and deadline - clock() < MIN_ATTEMPT_S:
            record["repair_skipped"] = "the time limit was reached before the answer could be corrected"
            break
        if kind == "repair" and progress is not None:
            progress("repair")
        request = ProviderRequest(model=model, system_text=preview.system_text, user_text=user_text,
                                  timeout_s=limit)
        started = time.monotonic()
        try:
            response, retries = call_with_retries(provider, request, cancel, sleep, deadline=deadline, clock=clock,
                                                  progress=progress)
        except ProviderError as exc:
            record["attempts"].append({"kind": kind, "error_kind": exc.kind, "retries": None,
                                       "seconds": round(time.monotonic() - started, 2)})
            record["provider_error"] = {"kind": exc.kind, "message": USER_MESSAGES[exc.kind]}
            break
        record["attempts"].append({"kind": kind, "finish_reason": response.finish_reason, "retries": retries,
                                   "input_tokens": response.input_tokens, "output_tokens": response.output_tokens,
                                   "request_id": response.request_id,
                                   "seconds": round(time.monotonic() - started, 2)})
        report = validate(response.text, model_section_ids=preview.template.model_section_ids(),
                          manifest=preview.built.payload["evidence_manifest"],
                          template_id=tdef["template_id"], template_version=tdef["template_version"])
        if report.ok or kind == "repair":
            break
        previous = json.dumps(report.document, ensure_ascii=False) if report.document is not None else "(not JSON)"
        user_text = (preview.user_text + "\n\n" + REPAIR_HEADER + "\n".join(f"- {e}" for e in report.errors)
                     + "\n=== YOUR PREVIOUS ANSWER (data) ===\n" + previous + "\n=== END OF PREVIOUS ANSWER ===\n")

    if report is None:
        record["status"] = "failed"
    elif report.ok:
        record["status"] = "succeeded"
    elif report.document is not None and report.valid_sections:
        record["status"] = "partial"
    else:
        record["status"] = "failed"
    markdown = None
    if report is not None:
        record["validation"] = {"errors": report.errors, "warnings": report.warnings,
                                "valid_sections": report.valid_sections}
        if report.document is not None:
            _write_atomic(folder / "response.json", json.dumps(report.document, ensure_ascii=False, indent=2) + "\n")
            markdown = document.render(tdef, preview.built.payload, record, report)
            _write_atomic(folder / "document.md", markdown)
    _write_atomic(folder / "generation.json", json.dumps(record, ensure_ascii=False, indent=2) + "\n")
    return GenerationResult(gen_id, folder, record, report, markdown)
