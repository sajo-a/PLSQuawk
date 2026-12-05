"""Package specification/body linkage.

A spec declaration and a body implementation are linked when the package name,
subprogram name and signature match (parameter names, modes and datatypes, plus
the return type). The executable body member is the artifact; the matched spec
declaration is recorded on it (`spec_unit_id`, `declaration_span`) and is not
emitted again. Unmatched declarations remain declaration artifacts with a
diagnostic. Body members with no spec declaration are private (`visibility`).
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field

from ..ast import nodes as n
from ..diagnostics.model import IssueCollector, Severity, Stage


@dataclass(slots=True)
class LinkageResult:
    declaration_artifacts: list[n.ProgramUnit] = field(default_factory=list)  # unmatched spec declarations
    linked: int = 0


def _norm(text: str | None) -> str:
    return " ".join((text or "").upper().split())


def signature(unit: n.ProgramUnit) -> tuple:
    return (tuple((p.name, p.mode, _norm(p.datatype)) for p in unit.parameters), _norm(unit.returns))


def link_packages(packages: list[n.Package], issues: IssueCollector) -> LinkageResult:
    result = LinkageResult()
    specs: dict[str, list[n.Package]] = defaultdict(list)
    bodies: dict[str, list[n.Package]] = defaultdict(list)
    for pkg in packages:
        (specs if pkg.kind == "PACKAGE_SPEC" else bodies)[pkg.name].append(pkg)

    for name in sorted(set(specs) | set(bodies)):
        s_list, b_list = specs.get(name, []), bodies.get(name, [])
        if len(s_list) > 1 or len(b_list) > 1:
            where = ", ".join(str(p.span) for p in s_list + b_list)
            issues.add(Severity.WARNING, Stage.LOOKUP, "package_linkage",
                       f"package {name} has {len(s_list)} specification(s) and {len(b_list)} body/bodies in the "
                       f"input ({where}); not linked, calls into it may be ambiguous",
                       location=(s_list + b_list)[0].span)
            for spec in s_list:
                result.declaration_artifacts.extend(m for m in spec.members if m.declaration_only)
            for body in b_list:
                for m in body.members:
                    m.visibility = "unknown"
            continue
        spec = s_list[0] if s_list else None
        body = b_list[0] if b_list else None
        if body is None:
            issues.add(Severity.INFO, Stage.LOOKUP, "package_linkage",
                       f"package {name}: specification supplied without its body; declarations kept as "
                       "declaration artifacts", location=spec.span)
            result.declaration_artifacts.extend(m for m in spec.members if m.declaration_only)
            continue
        if spec is None:
            issues.add(Severity.INFO, Stage.LOOKUP, "package_linkage",
                       f"package {name}: body supplied without its specification; member visibility unknown",
                       location=body.span)
            for m in body.members:
                if m.kind != "PACKAGE_INITIALIZATION":
                    m.visibility = "unknown"
            continue
        _link_pair(spec, body, issues, result)
    return result


def _link_pair(spec: n.Package, body: n.Package, issues: IssueCollector, result: LinkageResult) -> None:
    candidates = [m for m in body.members if m.kind in ("PROCEDURE", "FUNCTION")]
    taken: set[int] = set()
    for decl in (m for m in spec.members if m.declaration_only):
        sig = signature(decl)
        match = next((m for m in candidates if id(m) not in taken and m.name == decl.name
                      and m.kind == decl.kind and signature(m) == sig), None)
        if match is None:
            issues.add(Severity.WARNING, Stage.LOOKUP, "package_linkage",
                       f"{decl.kind.lower()} {spec.name}.{decl.name} is declared in the specification but no body "
                       "member with the same signature was found", unit_id=decl.unit_id, location=decl.span)
            result.declaration_artifacts.append(decl)
            continue
        taken.add(id(match))
        match.spec_unit_id = decl.unit_id
        match.declaration_span = decl.span
        match.visibility = "public"
        result.linked += 1
    for m in candidates:
        if id(m) not in taken:
            m.visibility = "private"
