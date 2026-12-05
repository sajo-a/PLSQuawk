DOCUMENT: Technical Design Document (template technical_design_document, version 1.0)
AUDIENCE: {{audience}}        PURPOSE: {{purpose}}        DETAIL LEVEL: {{detail_level}}
TERMINOLOGY: {{terminology}}  (glossary labels, source identifiers, or both, as "label (IDENTIFIER)")

Write these sections, using these exact section_ids. Do NOT write relation_matrix, call_matrix,
traceability or document_control: the application builds those from the evidence.

executive_summary        What the selected units do as a whole, in a few paragraphs, with citations.
scope_inventory          The selected units: name, type, package, file and lines; status; group.
component_context        Only what USER CONTEXT says about the system, plus what the evidence shows
                         about packages and visibility. Otherwise not_available.
unit_catalogue           One entry per unit: purpose as shown by its steps (not by guesswork), inputs,
                         returns, relations read and written, calls.
processing_flow          The control flow of each unit in order, following the numbered steps. Keep
                         every condition exactly as given; do not simplify or merge conditions.
data_access              How each relation is read or changed (which step, which conditions), using
                         the reads and writes lists.
transactions             Every COMMIT, ROLLBACK, SAVEPOINT and autonomous transaction, and where it
                         happens (normal path or handler). If there are none, say so.
error_handling           Raised errors (codes and messages), handlers, which handlers re-raise and which
                         swallow the error (the evidence gives "reraises" and "swallows").
dynamic_and_unresolved   Dynamic SQL, not_in_input, ambiguous and unresolved calls, and units with
                         incomplete dependencies, each explained as a known gap.
environment_assumptions  Only USER CONTEXT environment facts; everything else is not_available.
limitations              Partial or failed units, omitted text, summary-only evidence, and the fact that
                         no database was connected.
code_observations        Use the code_observations array, not a section, for risks or likely defects
                         that the evidence shows. For example: a handler that swallows an error raised
                         in the same block; a commit inside a procedure; a check that cannot catch
                         empty values. Each needs a citation and kind "risk" or "question". Do not
                         present an observation as a confirmed bug.
risks_questions          Open questions for the code owner, written from the gaps above.

USER CONTEXT FIELDS SUPPLIED: {{optional_fields_list}}
