OUTPUT CONTRACT
Return exactly one JSON object:
{
  "document_schema_version": "1.0",
  "template_id": "technical_design_document",
  "template_version": "1.0",
  "title": "<document title>",
  "sections": [
    { "section_id": "<one of the ids listed>",
      "content_markdown": "<Markdown; cite with [[n]]>",
      "evidence_refs": [ { "ref": n, "unit_id": "<from EVIDENCE_MANIFEST>", "line_start": a, "line_end": b,
                           "evidence_type": "dml|predicate|call|assignment|loop|exception|transaction|dynamic_sql|output|return|declaration|control" } ],
      "content_origin": "source_fact|analysis_fact|glossary_context|user_context|ai_synthesis|not_available" }
  ],
  "code_observations": [ { "text": "...", "kind": "risk|question", "evidence_refs": [ ... ] } ],
  "assumptions": [ "..." ],
  "open_questions": [ "..." ],
  "limitations": [ "..." ]
}

=== DATA: EVIDENCE_MANIFEST ===
{{evidence_manifest_json}}
=== DATA: EVIDENCE ===
{{evidence_json}}
=== DATA: LIMITATIONS ===
{{limitations_json}}
=== DATA: USER CONTEXT (unverified, supplied by the user) ===
{{user_context_json}}
=== DATA: SOURCE EXCERPTS ===
{{source_excerpts_json_or_"none"}}
=== END OF DATA ===
