"""One Markdown document per source file (`english/`).

Order follows the source file: packages (specification declarations or body
members), standalone units, then regions that could not be parsed. Every unit
and every failed region of the file appears, so nothing is silently dropped.
SQL*Plus substitution placeholders are shown as the original `&name` text.
"""

from __future__ import annotations

from ..ast import nodes as n
from ..diagnostics.model import truncate_snippet
from ..pipeline import FileAnalysis
from ..project import ProjectAnalysis
from .english import UnitRenderer, comment_text
from .labels import SourceLabels


def make_renderer(project: ProjectAnalysis, labels: SourceLabels | None) -> UnitRenderer:
    package_decls: dict[str, list[n.Declaration]] = {}
    for p in sorted(project.packages, key=lambda p: p.kind != "PACKAGE_SPEC"):   # spec first, then body
        package_decls.setdefault(p.name, []).extend(p.declarations)
    return UnitRenderer(labels, unit_display_names(project), project.references, package_decls)


def render_all(project: ProjectAnalysis, glossary=None, first_occurrence: str = "unit"):
    """English for every file: {display path: markdown}. With a glossary, two
    passes decide first occurrences by source position (see glossary_labels).
    Returns (documents, labels, per-unit captured parts for the group JSON)."""
    files = sorted(project.files, key=lambda f: f.path)
    labels: SourceLabels = SourceLabels()
    if glossary is not None:
        from .glossary_labels import GlossaryLabels
        recorder = GlossaryLabels(glossary, first_occurrence)
        rec_renderer = make_renderer(project, recorder)
        for fa in files:
            render_file(fa, project, renderer=rec_renderer)
        labels = GlossaryLabels(glossary, first_occurrence, first=recorder.first)
    renderer = make_renderer(project, labels)
    docs = {}
    for fa in files:
        text = render_file(fa, project, renderer=renderer)
        if text is not None:
            docs[fa.path] = text
    return docs, labels, renderer.captured


def english_path(display: str) -> str:
    return f"english/{display}.md"


def unit_display_names(project: ProjectAnalysis) -> dict[str, str]:
    names: dict[str, str] = {}

    def add(u: n.ProgramUnit, parent: str | None = None):
        base = f"{u.package.lower()}.{u.source_name}" if u.package else u.source_name
        names[u.unit_id] = f"{parent}.{u.source_name}" if parent else f"{base} in {u.span.file}"
        for nu in u.nested_units:
            add(nu, base if parent is None else f"{parent}.{u.source_name}")

    for u in project.units:
        add(u)
    for p in project.packages:
        for m in p.members:
            if m.unit_id not in names:
                names[m.unit_id] = f"{p.name.lower()}.{m.source_name} in {m.span.file}"
    return names


def render_file(fa: FileAnalysis, project: ProjectAnalysis, labels: SourceLabels | None = None,
                renderer: UnitRenderer | None = None) -> str | None:
    if fa.status == "skipped":
        return None
    if renderer is None:
        renderer = make_renderer(project, labels)
    lines = [f"# {fa.path}", ""]
    status = {"parsed": "parsed", "partial": "partially parsed", "failed": "could not be parsed"}[fa.status]
    lines.append(f"File status: {status}" + (f" ({fa.reason})" if fa.reason else "") + ".")
    blocks: list[tuple[int, list[str]]] = []
    in_packages = set()
    for pkg in fa.packages:
        blocks.append((pkg.span.line_start, package_section(pkg, renderer, project)))
        in_packages.update(m.unit_id for m in pkg.members)
    for u in fa.units:
        if u.unit_id in in_packages:
            continue
        blocks.append((u.span.line_start, renderer.render_unit(u, project.references.get(u.unit_id), "##")))
    for ch in fa.failed_chunks:
        lines_txt = f"lines {ch.span.line_start}-{ch.span.line_end}"
        body = ["## [UNTRANSLATED] " + lines_txt, "",
                f"This region could not be parsed, so it is not translated: {ch.reason}.", ""]
        body += ["```sql", *truncate_snippet(ch.source.strip("\n")).splitlines(), "```"] if not ch.wrapped else \
            ["The source is wrapped (obfuscated), so it cannot be read."]
        blocks.append((ch.span.line_start, body))
    for _, b in sorted(blocks, key=lambda x: x[0]):
        lines += [""] + b
    text = "\n".join(lines).rstrip() + "\n"
    for sub in sorted({(s.placeholder, s.original) for s in fa.substitutions}, key=lambda x: -len(x[0])):
        text = text.replace(sub[0], sub[1]).replace(sub[0].lower(), sub[1]).replace(sub[0].upper(), sub[1])
    return text


def package_section(pkg: n.Package, renderer: UnitRenderer, project: ProjectAnalysis) -> list[str]:
    spec = pkg.kind == "PACKAGE_SPEC"
    out = [f"## PACKAGE {'SPECIFICATION' if spec else 'BODY'} {pkg.source_name}", ""]
    if pkg.header_comment:
        out.append(f'- **Purpose (quoted from the source comment; not verified):** "{comment_text(pkg.header_comment)}"')
    decls = renderer_declarations(pkg.declarations, renderer)
    if decls:
        out += (["", "**Package-level declarations**", ""] if out[-1] != "" else ["**Package-level declarations**", ""]) + decls
    if spec:
        members = [m for m in pkg.members if m.declaration_only]
        if members:
            out += ["", "**Declares**", ""]
            impl = {u.spec_unit_id: u for u in project.units if u.spec_unit_id}
            for m in members:
                params = ", ".join((f"{p.name.lower()} {(p.mode + ' ') if p.mode != 'IN' else ''}"
                                    f"{(p.datatype or '').lower()}").strip()
                                   + (f" default {renderer.ex.value(p.default)}" if p.default is not None else "")
                                   for p in m.parameters)
                ret = f" returning {m.returns.lower()}" if m.returns else ""
                where = f"implemented in {impl[m.unit_id].span.file}" if m.unit_id in impl else \
                    "no implementation in the supplied files (declaration only)"
                kind = m.kind.lower()
                out.append(f"- {kind} {m.source_name}" + (f"({params})" if params else "") + ret + f": {where}")
        return out
    for m in pkg.members:
        if m.declaration_only:
            continue
        out += [""] + renderer.render_unit(m, project.references.get(m.unit_id), "###")
    return out


def renderer_declarations(decls: list[n.Declaration], renderer: UnitRenderer) -> list[str]:
    out = []
    for d in decls:
        if d.name is None:
            continue
        if d.kind == "CONSTANT" and d.default is not None:
            out.append(f"- {d.name.lower()} is the constant {renderer.ex.value(d.default)}")
        elif d.kind == "VARIABLE":
            init = f", starting as {renderer.ex.value(d.default)}" if d.default is not None else ""
            dt = f" ({d.datatype.lower()})" if d.datatype else ""
            out.append(f"- {d.name.lower()}{dt} is a package variable{init}")
        elif d.kind == "CURSOR" and d.cursor_query is not None:
            out.append(f"- cursor {d.name.lower()} selects {renderer.inline(d.cursor_query, with_columns=True)}")
        elif d.kind == "EXCEPTION":
            out.append(f"- {d.name.lower()} is a named exception")
        elif d.kind in ("TYPE", "SUBTYPE"):
            out.append(f"- type {d.name.lower()}: `{' '.join(d.raw_text.split())}`")
    return out
