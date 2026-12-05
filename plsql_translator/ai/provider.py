"""Provider adapters.

A provider gets one request and gives one answer: no tools, no function calling, no conversation.
FakeProvider never opens a connection. The real adapter, with the endpoint, model and key the user sets,
is in http_provider.py.
"""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Protocol

ERROR_KINDS = ("auth", "model_unavailable", "rate_limit", "quota", "too_large", "timeout", "network", "server",
               "malformed", "refused", "rejected", "cancelled_or_unknown")
RETRYABLE = {"rate_limit", "timeout", "network", "server"}
BACKOFF_S = (2, 8)                      # up to 2 retries
TIME_LIMIT_S = 180                      # the longest one document waits, retries included
TIME_LIMIT_RANGE = (60, 900)
# What the request is doing, reported as it happens and shown while the user waits.
STAGES = {
    "sending": "Sending to AI",
    "connected": "AI connection successful",
    "waiting": "Awaiting AI response",
    "processing": "Processing AI response",
    "retrying": "The AI service was busy; trying again",
    "repair": "Asking the AI to correct its answer",
}
MIN_ATTEMPT_S = 10                      # no new attempt with less time than this left
USER_MESSAGES = {
    "auth": "The provider refused the API key.",
    "model_unavailable": "The selected model is not available to this key.",
    "rate_limit": "The provider is limiting requests; try again later.",
    "quota": "The key has no remaining quota.",
    "too_large": "The request is too large for the model; narrow the scope.",
    "timeout": ("The provider did not answer within the time limit. Try again later, choose fewer programs, or "
                "raise the time limit of this connection in AI settings."),
    "network": "The provider could not be reached.",
    "server": "The provider reported an internal error.",
    "malformed": "The provider's answer could not be read.",
    "refused": "The model declined to answer this request.",
    "rejected": "The provider rejected the request; check the model name and the endpoint.",
    "cancelled_or_unknown": "The request was cancelled or failed for an unknown reason.",
}


@dataclass(frozen=True, slots=True)
class ProviderRequest:
    model: str
    system_text: str
    user_text: str
    max_output_tokens: int = 16000
    timeout_s: int = TIME_LIMIT_S


@dataclass(frozen=True, slots=True)
class ProviderResponse:
    text: str
    input_tokens: int | None = None
    output_tokens: int | None = None
    request_id: str | None = None
    finish_reason: str = "stop"


class ProviderError(Exception):
    def __init__(self, kind: str, detail: str = ""):
        if kind not in ERROR_KINDS:
            kind = "cancelled_or_unknown"
        super().__init__(f"{kind}: {detail}" if detail else kind)
        self.kind = kind
        self.detail = detail


class Provider(Protocol):
    id: str
    label: str
    sends_data: bool          # False only for the offline fake: the consent screen says so

    def generate(self, request: ProviderRequest, cancel: threading.Event | None = None) -> ProviderResponse: ...


def call_with_retries(provider: Provider, request: ProviderRequest, cancel: threading.Event | None = None,
                      sleep: Callable[[float], None] = time.sleep, deadline: float | None = None,
                      clock: Callable[[], float] = time.monotonic,
                      progress: Callable[[str], None] | None = None) -> tuple[ProviderResponse, int]:
    """(response, retries used). Retries only rate_limit/timeout/network/server; never changes the model.

    With a deadline (a clock() value) every attempt gets only the time that is left, and no attempt or
    retry starts with less than MIN_ATTEMPT_S left: the whole call ends by the deadline with "timeout".
    progress receives STAGES keys; a provider that can tell when it has connected and when the answer
    arrives (reports_progress) reports those itself."""
    report = progress or (lambda stage: None)
    detailed = getattr(provider, "reports_progress", False)
    for attempt in range(len(BACKOFF_S) + 1):
        if cancel is not None and cancel.is_set():
            raise ProviderError("cancelled_or_unknown", "cancelled")
        this = request
        if deadline is not None:
            left = deadline - clock()
            if left < MIN_ATTEMPT_S:
                raise ProviderError("timeout", "the time limit was reached")
            this = replace(request, timeout_s=max(1, int(min(request.timeout_s, left))))
        try:
            if detailed:
                return provider.generate(this, cancel, progress=report), attempt
            report("sending")
            response = provider.generate(this, cancel)
            report("processing")
            return response, attempt
        except ProviderError as exc:
            if exc.kind not in RETRYABLE or attempt == len(BACKOFF_S):
                raise
            if deadline is not None and deadline - clock() - BACKOFF_S[attempt] < MIN_ATTEMPT_S:
                raise
            report("retrying")
            sleep(BACKOFF_S[attempt])
    raise ProviderError("cancelled_or_unknown")     # not reached


class FakeProvider:
    """Deterministic and offline.

    * scripted: returns the given items in order; a ProviderError item is raised (for tests).
    * demo (no script): assembles a valid Technical Design Document answer from the EVIDENCE in the
      request, so the whole flow can be tried without an AI. Every section says it was not written by an AI.
    """

    id = "fake"
    label = "Offline demo (no AI; nothing leaves this computer)"
    sends_data = False

    def __init__(self, script: list | None = None):
        self.script = list(script) if script is not None else None
        self.requests: list[ProviderRequest] = []

    def generate(self, request: ProviderRequest, cancel: threading.Event | None = None) -> ProviderResponse:
        self.requests.append(request)
        if self.script is not None:
            if not self.script:
                raise ProviderError("cancelled_or_unknown", "fake script exhausted")
            item = self.script.pop(0)
            if isinstance(item, ProviderError):
                raise item
            text = item if isinstance(item, str) else json.dumps(item)
            return ProviderResponse(text=text, input_tokens=None, output_tokens=None, request_id="fake")
        return ProviderResponse(text=json.dumps(demo_response(request.user_text), indent=1), request_id="fake-demo")


# ------------------------------------------------------------------ demo answer


DEMO_NOTE = "_Offline demo: assembled from the evidence by the fake provider, not written by an AI._"


def _data_block(user_text: str, name: str):
    start = user_text.index(f"=== DATA: {name} ===") + len(f"=== DATA: {name} ===")
    end = user_text.index("=== DATA:", start) if "=== DATA:" in user_text[start:] else user_text.index("=== END")
    return json.loads(user_text[start:end].strip())


def demo_response(user_text: str) -> dict:
    evidence = _data_block(user_text, "EVIDENCE")
    context = _data_block(user_text, "USER CONTEXT (unverified, supplied by the user)")
    units = evidence["units"]

    def section(sid: str, lines: list[str], refs: list[dict], origin: str = "analysis_fact") -> dict:
        if not refs and origin not in ("not_available", "user_context"):
            origin = "not_available"           # a section that cites nothing must not claim to describe code
        return {"section_id": sid, "content_markdown": "\n".join([DEMO_NOTE, "", *lines]),
                "evidence_refs": refs, "content_origin": origin}

    def ref_list(items: list[tuple[str, int, int, str]]) -> tuple[list[str], list[dict]]:
        refs = [{"ref": i + 1, "unit_id": u, "line_start": a, "line_end": b, "evidence_type": t}
                for i, (u, a, b, t) in enumerate(items)]
        return [f"[[{i + 1}]]" for i in range(len(items))], refs

    unit_items = [(u["unit_id"], u["line_start"], u["line_end"], "declaration") for u in units]
    marks, unit_refs = ref_list(unit_items)
    inventory = [f"- {u['name']} ({u['unit_type'].lower()}), {u['source_file']} lines {u['line_start']}-"
                 f"{u['line_end']}, status {u['translation_status']}, group {u['group_id']} {m}"
                 for u, m in zip(units, marks)]

    step_items, flow = [], []
    for u in units:
        title = (f"Anonymous block (lines {u['line_start']}-{u['line_end']})"
                 if str(u.get("unit_type", "")).lower() == "anonymous_block" else u["name"])
        flow.append(f"**{title}**")
        for s in u.get("steps", []):
            step_items.append((u["unit_id"], s["line_start"], s["line_end"], "control"))
            first, *rest = s["english"].splitlines() or [""]
            flow.append(f"{s['number']}. {first} [[{len(step_items)}]]")
            flow.extend(line for line in rest if line.strip())       # keep the sub-steps, already indented
    flow_refs = ref_list(step_items)[1]

    access, access_items = [], []
    for u in units:
        for kind, key in (("reads", "reads"), ("writes", "writes")):
            for r in u.get(key, []):
                line = min(r["lines"]) if r["lines"] else u["line_start"]
                access_items.append((u["unit_id"], line, line, "dml"))
                access.append(f"- {u['name']} {kind} {r['label'] or r['relation_id']} ({r['relation_id']}) "
                              f"[[{len(access_items)}]]")
    access_refs = ref_list(access_items)[1]

    tx, tx_items = [], []
    for u in units:
        for t in u.get("transactions", []):
            tx_items.append((u["unit_id"], t["line"], t["line"], "transaction"))
            where = " (in an exception handler)" if t["in_handler"] else ""
            tx.append(f"- {u['name']}: {t['operation']}{where} [[{len(tx_items)}]]")
    tx_refs = ref_list(tx_items)[1]

    eh, eh_items, observations = [], [], []
    for u in units:
        for h in u.get("handlers", []):
            eh_items.append((u["unit_id"], h["line_start"], h["line_end"], "exception"))
            n = len(eh_items)
            what = "re-raises" if h["reraises"] else "swallows the error" if h["swallows"] else "handles"
            eh.append(f"- {u['name']}: handler for {', '.join(h['exceptions'])} {what} [[{n}]]")
            if h["swallows"]:
                observations.append({"text": f"{u['name']}: the handler for {', '.join(h['exceptions'])} does not "
                                             "raise the error again, so a caller is not told it failed [[1]].",
                                     "kind": "risk",
                                     "evidence_refs": [{"ref": 1, "unit_id": u["unit_id"],
                                                        "line_start": h["line_start"], "line_end": h["line_end"],
                                                        "evidence_type": "exception"}]})
    eh_refs = ref_list(eh_items)[1]

    gaps, gap_items = [], []
    for u in units:
        if u["dependencies_incomplete"] or any(c["resolution"] not in ("resolved_internal", "builtin")
                                               for c in u.get("calls", [])):
            gap_items.append((u["unit_id"], u["line_start"], u["line_end"], "call"))
            calls = [f"{c['callee']} ({c['resolution'].replace('_', ' ')})" for c in u.get("calls", [])
                     if c["resolution"] not in ("resolved_internal", "builtin")]
            gaps.append(f"- {u['name']}: {', '.join(calls) or 'dependencies incomplete'} [[{len(gap_items)}]]")
    gap_refs = ref_list(gap_items)[1]

    fields = context.get("fields", {})
    env = [f"- {k.replace('_', ' ')}: {v}" for k, v in fields.items() if k == "environment"]
    sections = [
        section("executive_summary", [f"The selected scope has {len(units)} program{'' if len(units) == 1 else 's'}:", *inventory], unit_refs),
        section("scope_inventory", inventory, unit_refs),
        section("component_context",
                [f"- {k.replace('_', ' ')}: {v}" for k, v in fields.items()] or ["Not supplied."], [],
                "user_context" if fields else "not_available"),
        section("unit_catalogue", inventory, unit_refs),
        section("processing_flow", flow or ["No steps."], flow_refs if flow_refs else unit_refs),
        section("data_access", access or ["No table access."], access_refs if access_refs else unit_refs),
        section("transactions", tx or ["No commit, rollback or savepoint in the selected units."],
                tx_refs if tx_refs else unit_refs),
        section("error_handling", eh or ["No exception handlers."], eh_refs if eh_refs else unit_refs),
        section("dynamic_and_unresolved", gaps or ["No dynamic SQL or unresolved calls."],
                gap_refs if gap_refs else unit_refs),
        section("environment_assumptions", env or ["Not supplied."], [],
                "user_context" if env else "not_available"),
        section("limitations", ["No database was connected; the evidence comes from the source files only."], [],
                "not_available"),
        section("risks_questions", ["See the code observations and the dynamic and unresolved section."], [],
                "not_available"),
    ]
    for s in sections:
        # Every reference must be cited (C6 rule 4): add markers for any the text does not already use.
        unused = [r["ref"] for r in s["evidence_refs"] if f"[[{r['ref']}]]" not in s["content_markdown"]]
        if unused:
            s["content_markdown"] += "\n\nEvidence: " + " ".join(f"[[{n}]]" for n in unused)
    return {"document_schema_version": "1.0", "template_id": "technical_design_document", "template_version": "1.0",
            "title": context.get("document_title", "Technical Design Document"), "sections": sections,
            "code_observations": observations, "assumptions": [],
            "open_questions": [], "limitations": ["Offline demo: no AI was used."]}
