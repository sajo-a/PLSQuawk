"""Assemble the final Markdown document.

document_control, relation_matrix, call_matrix and traceability are built here from the evidence, never
by the model (P1-2). Model sections are rendered with [[n]] markers turned into "(UNIT, lines a-b)";
a reference that failed validation is shown as "unverified reference".
"""

from __future__ import annotations

import re

from .validation import MARKER, ValidationReport

ORIGIN_LABELS = {"source_fact": "source fact", "analysis_fact": "analysis fact",
                 "glossary_context": "glossary context", "user_context": "user context (unverified)",
                 "ai_synthesis": "AI synthesis", "not_available": "not available"}


def _md_cell(text) -> str:
    return str(text if text is not None else "").replace("|", "\\|").replace("\n", " ")


def _unit_names(payload: dict) -> dict[str, str]:
    out = {}
    for u in payload["evidence"]["units"]:
        out[u["unit_id"]] = f"{u['package']}.{u['name']}" if u.get("package") else u["name"]
    return out


def _cite(ref: dict | None, names: dict[str, str], verified: bool) -> str:
    if ref is None or not verified:
        return "(unverified reference)"
    name = names.get(ref["unit_id"], ref["unit_id"])
    a, b = ref["line_start"], ref["line_end"]
    return f"({name}, line {a})" if a == b else f"({name}, lines {a}-{b})"


def _render_markers(text: str, refs: list[dict], key: str, report: ValidationReport, names: dict[str, str]) -> str:
    by_n = {r.get("ref"): r for r in refs if isinstance(r, dict)}

    def sub(m: re.Match) -> str:
        n = int(m.group(1))
        return _cite(by_n.get(n), names, (key, n) not in report.unverified)
    return MARKER.sub(sub, text)


def document_control(record: dict, payload: dict) -> list[str]:
    p = payload["privacy"]
    switches = ", ".join(f"{k.replace('_', ' ')} {'on' if v else 'off'}" for k, v in p["switches"].items())
    scope = payload["scope"]
    scope_text = {"project": "everything in the results", "group": "groups " + ", ".join(scope["group_ids"]),
                  "units": "chosen programs"}.get(scope["scope_type"], scope["scope_type"])
    n = len(scope["unit_ids"])
    rows = [
        ("Status", f"**{record['status']}**: AI draft, review required before use"),
        ("Generated", record["created_at"]),
        ("Template", f"{payload['template']['template_id']} {payload['template']['template_version']} "
                     f"(prompt sha256 {record['template']['prompt_sha256'][:12]}…)"),
        ("Provider and model", f"{record['provider']['id']} / {record['provider']['model']}"),
        ("Application version", payload["application_version"]),
        ("Analysis run", payload["analysis_run_id"]),
        ("Scope", f"{scope_text}; {n} program{'' if n == 1 else 's'}"),
        ("Evidence", f"{payload['evidence_mode']}; payload sha256 {record['payload_sha256'][:12]}…"),
        ("What was sent", {"code": "analysis and source code", "improve": "analysis and an existing document to "
                            "improve"}.get(p.get("send_mode", "analysis"), "analysis only")),
        ("Privacy", f"profile {p['redaction_profile']}, detectors v{p['detectors_version']}; {switches}; "
                    f"raw source excerpts {'on' if p['raw_source_excerpts'] else 'off'}; "
                    f"{p['secrets_masked']} secret(s) masked"),
        ("Purpose", payload["user_context"]["purpose"]),
        ("Audience", payload["user_context"]["audience"]),
    ]
    return ["| Item | Value |", "| :-- | :-- |", *[f"| {k} | {_md_cell(v)} |" for k, v in rows]]


def relation_matrix(payload: dict) -> list[str]:
    names = _unit_names(payload)
    rows = []
    for u in payload["evidence"]["units"]:
        access: dict[str, set[str]] = {}
        labels: dict[str, str] = {}
        for kind, key in (("read", "reads"), ("write", "writes")):
            for r in u.get(key, []):
                access.setdefault(r["relation_id"], set()).add(kind)
                labels[r["relation_id"]] = r.get("label") or ""
        for rel in sorted(access):
            lines = sorted({ln for key in ("reads", "writes") for r in u.get(key, []) if r["relation_id"] == rel
                            for ln in r["lines"]})
            rows.append(f"| {_md_cell(names[u['unit_id']])} | {_md_cell(rel)} | {_md_cell(labels[rel])} | "
                        f"{' and '.join(sorted(access[rel]))} | {', '.join(map(str, lines))} |")
    if not rows:
        return ["No table or view access in the selected units."]
    return ["| Unit | Relation | Label | Access | Lines |", "| :-- | :-- | :-- | :-- | :-- |", *rows]


def call_matrix(payload: dict) -> list[str]:
    names = _unit_names(payload)
    rows = []
    for u in payload["evidence"]["units"]:
        for c in u.get("calls", []):
            target = ", ".join(names.get(t, t) for t in c["target_unit_ids"]) or "-"
            rows.append(f"| {_md_cell(names[u['unit_id']])} | {_md_cell(c['callee'])} | "
                        f"{c['resolution'].replace('_', ' ')} | {_md_cell(target)} | {', '.join(map(str, c['lines']))} |")
    if not rows:
        return ["No calls to other programs in the selected units (Oracle built-ins are listed in the evidence)."]
    return ["| Caller | Called | Resolution | Defined in this scope as | Lines |",
            "| :-- | :-- | :-- | :-- | :-- |", *rows]


def traceability(doc: dict | None, payload: dict, report: ValidationReport, headings: dict[str, str]) -> list[str]:
    names = _unit_names(payload)
    cited: dict[str, set[str]] = {u: set() for u in names}
    lines = ["| Section | Evidence cited |", "| :-- | :-- |"]
    for s in (doc or {}).get("sections", []):
        if not isinstance(s, dict):
            continue
        sid = s.get("section_id")
        refs = [r for r in s.get("evidence_refs", []) if isinstance(r, dict)]
        shown = []
        for r in refs:
            ok = (sid, r.get("ref")) not in report.unverified and r.get("unit_id") in names
            shown.append(_cite(r, names, ok))
            if ok:
                cited[r["unit_id"]].add(headings.get(sid, sid))
        lines.append(f"| {_md_cell(headings.get(sid, sid))} | {_md_cell('; '.join(shown) or 'none')} |")
    lines += ["", "| Unit | Cited in |", "| :-- | :-- |"]
    for uid, where in cited.items():
        lines.append(f"| {_md_cell(names[uid])} | {_md_cell(', '.join(sorted(where)) or 'not cited')} |")
    return lines


def render(template_def: dict, payload: dict, record: dict, report: ValidationReport) -> str:
    doc = report.document or {}
    names = _unit_names(payload)
    headings = {s["section_id"]: s["heading"] for s in template_def["sections"]}
    by_id = {}
    for s in doc.get("sections", []) if isinstance(doc.get("sections"), list) else []:
        if isinstance(s, dict) and s.get("section_id") in headings and s["section_id"] not in by_id:
            by_id[s["section_id"]] = s
    title = doc.get("title") if isinstance(doc.get("title"), str) else payload["user_context"]["document_title"]
    out = [f"# {title}", "",
           "> AI-generated draft. Every statement about the code cites the analyser's evidence; check it before "
           "relying on it. Content marked \"user context\" was typed by the user and is not verified.", ""]
    if report.errors:
        out += ["> **Validation found problems; this document is incomplete.**", ">"]
        out += [f"> - {e}" for e in report.errors[:30]]
        out += [""]
    for n, s in enumerate(template_def["sections"], 1):
        sid = s["section_id"]
        out += [f"## {n}. {s['heading']}", ""]
        if sid == "document_control":
            out += document_control(record, payload)
        elif sid == "relation_matrix":
            out += relation_matrix(payload)
        elif sid == "call_matrix":
            out += call_matrix(payload)
        elif sid == "traceability":
            out += traceability(doc, payload, report, headings)
        elif sid == "code_observations":
            obs = doc.get("code_observations", []) if isinstance(doc.get("code_observations"), list) else []
            if not obs:
                out.append("None reported.")
            for i, o in enumerate(obs):
                if not isinstance(o, dict) or not isinstance(o.get("text"), str):
                    continue
                kind = "Risk" if o.get("kind") == "risk" else "Question"
                refs = o.get("evidence_refs", []) if isinstance(o.get("evidence_refs"), list) else []
                out.append(f"- **{kind} (unconfirmed):** {_render_markers(o['text'], refs, f'obs:{i}', report, names)}")
        else:
            sec = by_id.get(sid)
            if sec is None:
                out.append("_Missing: the AI did not write this section._")
            else:
                origin = ORIGIN_LABELS.get(sec.get("content_origin"), "unknown origin")
                refs = sec.get("evidence_refs", []) if isinstance(sec.get("evidence_refs"), list) else []
                body = sec.get("content_markdown") if isinstance(sec.get("content_markdown"), str) else ""
                out += [f"_Origin: {origin}_", "", _render_markers(body, refs, sid, report, names)]
        out.append("")
    for key, heading in (("assumptions", "Assumptions"), ("open_questions", "Open questions (AI)"),
                         ("limitations", "Limitations reported by the AI")):
        items = [x for x in doc.get(key, []) if isinstance(x, str)] if isinstance(doc.get(key), list) else []
        if items:
            out += [f"### {heading}", "", *[f"- {x}" for x in items], ""]
    return "\n".join(out).rstrip() + "\n"
