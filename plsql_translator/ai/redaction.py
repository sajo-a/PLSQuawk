"""Secret detectors, Standard redaction profile (detectors_version 1).

High-confidence secrets BLOCK submission until the item is removed or switched off. Medium-confidence
matches are masked as "[secret masked #n]" and listed for review. The same detectors run over the
AI response (C6 rule 8). Patterns are deliberately simple and versioned: changing them changes
detectors_version.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

DETECTORS_VERSION = "1"

BLOCKING = [
    ("private_key", re.compile(r"-----BEGIN (?:[A-Z]+ )*PRIVATE KEY-----")),
    ("aws_access_key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("api_key_sk", re.compile(r"\bsk-[A-Za-z0-9_\-]{20,}")),
    ("github_token", re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{30,}|\bgithub_pat_[A-Za-z0-9_]{20,}")),
    ("slack_token", re.compile(r"\bxox[abprs]-[A-Za-z0-9\-]{10,}")),
    ("google_api_key", re.compile(r"\bAIza[0-9A-Za-z_\-]{35}\b")),
    ("url_with_password", re.compile(r"\b[a-z][a-z0-9+.\-]*://[^/\s:@'\"]+:[^/\s@'\"]+@", re.I)),
    ("identified_by", re.compile(r"\bIDENTIFIED\s+BY\s+(?:\"[^\"]+\"|[^\s;'\"]+)", re.I)),
    ("password_assignment", re.compile(r"\b(?:password|passwd|pwd)\s*[:=]\s*['\"]?[^\s'\";,)]{3,}", re.I)),
]
MASKED = [
    ("jwt", re.compile(r"\beyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}")),
    ("bearer_token", re.compile(r"\bBearer\s+[A-Za-z0-9._\-]{20,}")),
    ("named_secret", re.compile(r"\b(?:secret|token|api_?key|access_?key)\s*[:=]\s*['\"]?[A-Za-z0-9_\-+/]{12,}",
                                re.I)),
]


@dataclass(frozen=True, slots=True)
class Finding:
    severity: str          # blocking | masked
    detector: str
    where: str             # path inside the payload, e.g. units[0].steps[2].english
    unit_id: str | None


class Redactor:
    """Walks a JSON-like structure; returns a copy with medium matches masked, and records findings."""

    def __init__(self) -> None:
        self.findings: list[Finding] = []
        self._n = 0

    def text(self, value: str, where: str, unit_id: str | None) -> str:
        for name, rx in BLOCKING:
            if rx.search(value):
                self.findings.append(Finding("blocking", name, where, unit_id))
        for name, rx in MASKED:
            def mask(_m, name=name):
                self._n += 1
                self.findings.append(Finding("masked", name, where, unit_id))
                return f"[secret masked #{self._n}]"
            value = rx.sub(mask, value)
        return value

    def walk(self, obj, where: str = "", unit_id: str | None = None):
        if isinstance(obj, str):
            return self.text(obj, where, unit_id)
        if isinstance(obj, list):
            return [self.walk(v, f"{where}[{i}]", unit_id) for i, v in enumerate(obj)]
        if isinstance(obj, dict):
            uid = obj.get("unit_id", unit_id) if isinstance(obj.get("unit_id"), str) else unit_id
            return {k: self.walk(v, f"{where}.{k}" if where else k, uid) for k, v in obj.items()}
        return obj

    @property
    def blocking(self) -> list[Finding]:
        return [f for f in self.findings if f.severity == "blocking"]

    @property
    def masked(self) -> list[Finding]:
        return [f for f in self.findings if f.severity == "masked"]


def scan(text: str) -> tuple[str, list[Finding]]:
    """Mask every match (blocking or medium) in a response text; used on AI output, which is never sent on."""
    found: list[Finding] = []
    n = 0
    for severity, table in (("blocking", BLOCKING), ("masked", MASKED)):
        for name, rx in table:
            def mask(_m, name=name, severity=severity):
                nonlocal n
                n += 1
                found.append(Finding(severity, name, "response", None))
                return f"[secret masked #{n}]"
            text = rx.sub(mask, text)
    return text, found
