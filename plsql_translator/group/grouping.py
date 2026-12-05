"""Domain grouping.

Per unit, each relation counts once:
  * the glossary entry says ignore_in_grouping   -> ignored (weight 0)
  * the glossary entry has a domain               -> scored: write 3, read 1
  * otherwise                                     -> unclassified, not scored
Write beats read for the same relation. A trigger's triggering table counts as
a read. Relations inside preserved SQL are scored like any other.

Assignment:
  highest domain score; on a tie, more distinct written relations; still tied
  -> MIXED with the candidates. No score: UNCLASSIFIED when a non-ignored
  relation exists, SHARED_UTILITY when every relation is ignored,
  NO_DATA_ACCESS when there is none. Unparsed regions -> UNPARSED.
Ties are never broken alphabetically or by source order.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from ..glossary.loader import Glossary
from ..resolve.references import UnitReferences

WRITE_WEIGHT = 3
READ_WEIGHT = 1

MIXED = "MIXED"
UNCLASSIFIED = "UNCLASSIFIED"
SHARED_UTILITY = "SHARED_UTILITY"
NO_DATA_ACCESS = "NO_DATA_ACCESS"
UNPARSED = "UNPARSED"
SPECIAL_GROUPS = {MIXED: "grp_mixed", UNCLASSIFIED: "grp_unclassified", SHARED_UTILITY: "grp_shared_utility",
                  NO_DATA_ACCESS: "grp_no_data_access", UNPARSED: "grp_unparsed"}


@dataclass(slots=True)
class RelationClass:
    relation_id: str
    access: str               # read | write (trigger counts as read)
    classification: str       # scored | ignored | unclassified
    domain: str | None
    weight: int


@dataclass(slots=True)
class Assignment:
    unit_id: str
    group: str                # a domain value, or one of the special group names
    special: bool
    rule: str                 # highest_score | tie_more_writes | tie_mixed | unclassified | shared_utility | no_data_access | unparsed
    relations: list[RelationClass] = field(default_factory=list)
    domain_scores: dict[str, int] = field(default_factory=dict)
    tie_candidates: list[dict] = field(default_factory=list)

    def explanation(self, group_id: str) -> dict:
        return {
            "assigned_group": group_id,
            "assigned_domain": None if self.special else self.group,
            "rule": self.rule,
            "scored_relations": [{"relation_id": r.relation_id, "classification": r.access, "weight": r.weight,
                                  "domain": r.domain} for r in self.relations if r.classification == "scored"],
            "ignored_relations": [{"relation_id": r.relation_id, "classification": r.access, "weight": 0}
                                  for r in self.relations if r.classification == "ignored"],
            "unclassified_relations": [{"relation_id": r.relation_id, "classification": r.access}
                                       for r in self.relations if r.classification == "unclassified"],
            "tie_candidates": self.tie_candidates,
        }


def relation_accesses(refs: UnitReferences | None) -> dict[str, str]:
    """relation_id -> read | write, once per relation, write winning."""
    out: dict[str, str] = {}
    for r in refs.relations if refs is not None else []:
        access = "write" if r.access == "write" else "read"
        if out.get(r.relation) != "write":
            out[r.relation] = access
    return dict(sorted(out.items()))


def classify_unit(unit_id: str, refs: UnitReferences | None, glossary: Glossary | None,
                  weights: dict[str, int] | None = None) -> Assignment:
    g = glossary or Glossary()
    w_write, w_read = (weights["write"], weights["read"]) if weights else (WRITE_WEIGHT, READ_WEIGHT)
    rels: list[RelationClass] = []
    for rid, access in relation_accesses(refs).items():
        entry = g.relation(rid)
        if entry is not None and entry.ignore_in_grouping:
            rels.append(RelationClass(rid, access, "ignored", entry.domain, 0))
        elif entry is not None and entry.domain:
            rels.append(RelationClass(rid, access, "scored", entry.domain,
                                      w_write if access == "write" else w_read))
        else:
            rels.append(RelationClass(rid, access, "unclassified", None, 0))

    scores: dict[str, int] = {}
    writes: dict[str, int] = {}
    for r in rels:
        if r.classification == "scored":
            scores[r.domain] = scores.get(r.domain, 0) + r.weight
            writes[r.domain] = writes.get(r.domain, 0) + (r.access == "write")
    scores = dict(sorted(scores.items()))

    def done(group, special, rule, ties=()):
        return Assignment(unit_id, group, special, rule, rels, scores, list(ties))

    if not scores:
        if not rels:
            return done(NO_DATA_ACCESS, True, "no_data_access")
        if all(r.classification == "ignored" for r in rels):
            return done(SHARED_UTILITY, True, "shared_utility")
        return done(UNCLASSIFIED, True, "unclassified")
    top = max(scores.values())
    leaders = [d for d, s in scores.items() if s == top]
    if len(leaders) == 1:
        return done(leaders[0], False, "highest_score")
    most = max(writes[d] for d in leaders)
    by_writes = [d for d in leaders if writes[d] == most]
    ties = [{"domain": d, "score": scores[d], "written_relations": writes[d]} for d in leaders]
    if len(by_writes) == 1:
        return done(by_writes[0], False, "tie_more_writes", ties)
    return done(MIXED, True, "tie_mixed", [t for t in ties if t["domain"] in by_writes])


def unparsed_assignment(unit_id: str) -> Assignment:
    return Assignment(unit_id, UNPARSED, True, "unparsed")


def group_id(a: Assignment, ids: dict[str, str]) -> str:
    return SPECIAL_GROUPS[a.group] if a.special else ids[a.group]


def group_ids(domains: set[str]) -> dict[str, str]:
    """Stable group id per domain value: grp_<slug>; special ids are reserved and
    slug collisions get _2, _3 ... in sorted domain order."""
    out: dict[str, str] = {}
    taken = set(SPECIAL_GROUPS.values())
    for d in sorted(domains):
        base = "grp_" + (re.sub(r"[^a-z0-9]+", "_", d.lower()).strip("_") or "domain")
        gid, k = base, 1
        while gid in taken:
            k += 1
            gid = f"{base}_{k}"
        taken.add(gid)
        out[d] = gid
    return out
