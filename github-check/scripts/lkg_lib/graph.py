"""Assemble a validated, source-bound literature knowledge graph."""
from __future__ import annotations

from collections import Counter, defaultdict
from typing import Any, Iterable, Mapping

from .util import (
    GRAPH_SCHEMA,
    TOOL_VERSION,
    BuildError,
    LKGError,
    normalize_for_quote,
    normalize_label,
    now_iso,
    sha256_text,
    unique_preserve,
)
from .schema import (
    ATTRIBUTIONS,
    EvidenceIndex,
    RELATION_TYPES,
    validate_analysis,
)

EVIDENCE_POLICY = {
    "locator": "Organization-provided JATS paragraph IDs only. No PDF page number is inferred.",
    "quote": "Verbatim short excerpt; only whitespace and Unicode width are normalized for matching.",
    "relation_strength": "Only strength='explicit' becomes an edge. indirect/cooccurrence are retained in excluded_relations for audit.",
    "cross_paper_edges": "None by construction. Every edge belongs to exactly one paper; merged concept nodes do not create cross-paper claims.",
    "merge_policy": (
        "Cross-paper concept merges require an explicit reviewed alignment. "
        "Cross-paper instance merges require a shared persistent identifier or explicit identity text."
    ),
    "metadata_isolation": "Each source keeps its own DOI/title/authors/license. Metadata is never copied from the other paper.",
    "author_vs_other": "edge.attribution and edge.status separate this-paper assertions from cited/background/hypothesis claims.",
}


class UnionFind:
    def __init__(self) -> None:
        self.parent: dict[tuple[str, str], tuple[str, str]] = {}
        self.rank: dict[tuple[str, str], int] = {}

    def add(self, item: tuple[str, str]) -> None:
        if item not in self.parent:
            self.parent[item] = item
            self.rank[item] = 0

    def find(self, item: tuple[str, str]) -> tuple[str, str]:
        self.add(item)
        parent = self.parent[item]
        if parent != item:
            self.parent[item] = self.find(parent)
        return self.parent[item]

    def union(self, a: tuple[str, str], b: tuple[str, str]) -> None:
        ra, rb = self.find(a), self.find(b)
        if ra == rb:
            return
        if self.rank[ra] < self.rank[rb]:
            ra, rb = rb, ra
        self.parent[rb] = ra
        if self.rank[ra] == self.rank[rb]:
            self.rank[ra] += 1

    def groups(self) -> dict[tuple[str, str], list[tuple[str, str]]]:
        out: dict[tuple[str, str], list[tuple[str, str]]] = {}
        for item in self.parent:
            out.setdefault(self.find(item), []).append(item)
        return out


def _dedupe_evidence(items: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    seen = set()
    out = []
    for item in items:
        key = item.get("evidence_id") or json_key(item)
        if key in seen:
            continue
        seen.add(key)
        out.append(dict(item))
    return out


def json_key(obj: Any) -> str:
    import json
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, default=str)


def _merge_alignment_members(al: Mapping[str, Any]) -> list[tuple[str, str]]:
    return [(str(m["source_id"]), str(m["local_id"])) for m in al["members"]]


def _edge_status(attribution: str, hedge: str) -> tuple[str, str]:
    if attribution == "this_paper":
        if hedge in ("speculative", "counterfactual"):
            return "hypothesis", "this_paper_hypothesis"
        if hedge == "hedged":
            return "hedged", "this_paper"
        return "asserted", "this_paper"
    if attribution == "cited":
        return "attributed", "cited_work"
    if attribution == "background":
        return "background", "background_literature"
    if attribution == "hypothesis":
        return "hypothesis", "this_paper_hypothesis"
    return "unclear", "unknown"


def _resolved_relation_type(rel_type: str, relation_types: Mapping[str, Mapping[str, Any]]) -> dict[str, Any]:
    return dict(relation_types.get(rel_type, RELATION_TYPES.get(rel_type, {"symmetric": False, "description": ""})))


def _find_incremental_node_map(previous_graph: Mapping[str, Any] | None) -> dict[tuple[str, str], str]:
    if not previous_graph:
        return {}
    out: dict[tuple[str, str], str] = {}
    for node in previous_graph.get("nodes") or []:
        if not isinstance(node, dict):
            continue
        nid = node.get("id")
        if not nid:
            continue
        for member in node.get("member_refs") or node.get("members") or []:
            if isinstance(member, dict) and member.get("source_id") and member.get("local_id"):
                out[(str(member["source_id"]), str(member["local_id"]))] = str(nid)
            elif isinstance(member, str) and ":" in member:
                sid, lid = member.split(":", 1)
                out[(sid, lid)] = str(nid)
    return out


def build_graph(
    analysis: Mapping[str, Any],
    idx: EvidenceIndex,
    *,
    source_case_id: str,
    previous_graph: Mapping[str, Any] | None = None,
    allow_empty: bool = False,
) -> tuple[dict[str, Any], dict[str, Any]]:
    validated = validate_analysis(analysis, idx, source_case_id=source_case_id)
    source_order = {sid: i for i, sid in enumerate(idx.sources)}
    report: dict[str, Any] = {
        "schema_version": "lkg-build-report/1.0",
        "generated_at": now_iso(),
        "ok": False,
        "case_id": str(source_case_id),
        "stage": "validation",
        "counts": {},
        "warnings": list(validated["warnings"]),
        "errors": list(validated["errors"]),
        "excluded_relations": [],
        "alignment_candidates": [],
        "source_coverage": [],
        "queries_defined": [
            {"query_id": q["query_id"], "operation": q["operation"], "question": q.get("question")}
            for q in validated["queries"]
        ],
    }
    if validated["errors"]:
        raise BuildError(
            f"Annotation validation failed with {len(validated['errors'])} error(s). First error: "
            + validated["errors"][0],
            report=report,
        )

    # Sort papers into normalized source order for deterministic node/group ordering.
    papers = sorted(validated["papers"], key=lambda p: source_order.get(p["source_id"], 10_000))

    # Register all entities in display/document order.
    entity_by_ref: dict[tuple[str, str], dict[str, Any]] = {}
    ordered_refs: list[tuple[str, str]] = []
    for paper in papers:
        for ent in paper["entities"]:
            ref = (paper["source_id"], ent["local_id"])
            entity_by_ref[ref] = ent
            ordered_refs.append(ref)

    if not ordered_refs:
        if allow_empty:
            warnings = list(validated["warnings"])
            warnings.append(
                "No entities were annotated; an empty graph was created because --allow-empty was set. "
                "A result built from it should be partial/cannot_determine, not success."
            )
            empty_source_coverage = []
            for s in idx.sources.values():
                sid = s["source_id"]
                empty_source_coverage.append({
                    "source_id": sid,
                    "entities": 0,
                    "relation_annotations": 0,
                    "edges": 0,
                    "excluded_relations": 0,
                    "paragraphs_total": len(idx.by_source.get(sid, {})),
                    "paragraphs_with_evidence": 0,
                })
            empty_stats = {
                "source_count": len(idx.sources),
                "paragraph_count": len(idx.paragraphs),
                "node_count": 0,
                "edge_count": 0,
                "excluded_relation_count": 0,
                "merged_node_count": 0,
                "cross_source_merged_node_count": 0,
                "entity_evidence_count": 0,
                "edge_evidence_count": 0,
                "unique_evidence_count": 0,
                "paragraphs_referenced": 0,
                "nodes_by_type": {},
                "edges_by_type": {},
                "edges_by_source": {},
                "queries_defined": len(validated["queries"]),
                "merge_alignment_count": 0,
                "non_merge_alignment_count": 0,
                "uncertain_alignment_count": 0,
                "alignment_candidate_count": 0,
                "uncertainty_count": len(validated["uncertainties"]),
                "conflict_count": len(validated["conflicts"]),
            }
            graph = {
                "schema_version": GRAPH_SCHEMA,
                "case_id": str(source_case_id),
                "generated_at": now_iso(),
                "generator": {"name": "lkg", "version": TOOL_VERSION},
                "policy": EVIDENCE_POLICY,
                "relation_types": validated["relation_types"],
                "sources": list(idx.sources.values()),
                "nodes": [],
                "edges": [],
                "excluded_relations": [],
                "alignment": {
                    "merges": [], "do_not_merge": [], "uncertain": [], "candidates": [],
                    "candidate_count": 0, "candidates_truncated": False, "node_id_to_members": {},
                },
                "uncertainties": validated["uncertainties"],
                "conflicts": validated["conflicts"],
                "stats": empty_stats,
                "warnings": warnings,
                "notes": validated.get("notes"),
                "queries": validated["queries"],
                "change_log": validated["change_log"],
                "assessment": validated.get("assessment"),
            }
            report.update({
                "ok": True,
                "stage": "built_empty",
                "generated_at": now_iso(),
                "counts": empty_stats,
                "warnings": warnings,
                "errors": [],
                "excluded_relations": [],
                "alignment_candidates": [],
                "alignment_candidate_count": 0,
                "alignment_candidates_truncated": False,
                "source_coverage": empty_source_coverage,
                "relation_types_used": [],
                "custom_relation_types": {
                    k: v for k, v in validated["relation_types"].items() if k not in RELATION_TYPES
                },
                "validation": {
                    "annotated_papers": len(papers),
                    "annotated_entities": 0,
                    "annotated_relations": 0,
                    "admitted_edges": 0,
                    "excluded_relations": 0,
                    "alignment_decisions": 0,
                    "queries": len(validated["queries"]),
                },
                "input": {
                    "annotations_files": validated.get("_loaded_files", []),
                    "normalized_sources": list(idx.sources.keys()),
                },
            })
            return graph, report
        raise BuildError(
            "No entities were annotated. The graph cannot be built without at least one source-bound entity.",
            report=report,
        )

    # Union merge decisions (transitive identity is permitted and audited later).
    uf = UnionFind()
    for ref in ordered_refs:
        uf.add(ref)
    merge_alignments = [a for a in validated["alignments"] if a["decision"] == "merge"]
    nonmerge_alignments = [a for a in validated["alignments"] if a["decision"] == "do_not_merge"]
    uncertain_alignments = [a for a in validated["alignments"] if a["decision"] == "uncertain"]
    for al in merge_alignments:
        members = _merge_alignment_members(al)
        if len(members) < 2:
            continue
        first = members[0]
        for other in members[1:]:
            if first not in entity_by_ref or other not in entity_by_ref:
                raise BuildError(
                    f"Alignment {al['alignment_id']} references an entity that does not exist.",
                    report=report,
                )
            uf.union(first, other)

    groups = uf.groups()
    group_members: dict[tuple[str, str], list[tuple[str, str]]] = {}
    for root, members in groups.items():
        # Preserve the original paper/entity order inside every group.
        member_set = set(members)
        group_members[root] = [r for r in ordered_refs if r in member_set]

    group_by_entity: dict[tuple[str, str], tuple[str, str]] = {}
    for root, members in group_members.items():
        for ref in members:
            group_by_entity[ref] = root

    merge_alignments_by_group: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for al in merge_alignments:
        members = _merge_alignment_members(al)
        if members:
            root = group_by_entity[members[0]]
            merge_alignments_by_group[root].append(al)

    merge_alignment_group_node: dict[str, str] = {}

    # Single-node IDs must be known before choosing group IDs to detect collisions.
    single_ids = {f"{sid}:{lid}" for (sid, lid) in ordered_refs if len(group_members[group_by_entity[(sid, lid)]]) == 1}
    used_ids: set[str] = set(single_ids)

    # Validate group-level invariants that a chain of pairwise alignments can violate.
    group_info: dict[tuple[str, str], dict[str, Any]] = {}
    group_errors: list[str] = []
    for al in [*nonmerge_alignments, *uncertain_alignments]:
        members = _merge_alignment_members(al)
        roots = {group_by_entity.get(m) for m in members}
        if len(roots) == 1 and next(iter(roots)) is not None:
            group_errors.append(
                f"Alignment {al['alignment_id']} ({al['decision']}) conflicts with a merge chain that puts "
                "its members in the same node group."
            )
    for root, members in group_members.items():
        entities = [entity_by_ref[r] for r in members]
        types = {e["type"] for e in entities}
        scopes = {e["scope"] for e in entities}
        if len(types) != 1:
            group_errors.append(
                f"Merge group {', '.join(f'{s}/{l}' for s, l in members)} has multiple entity types: {sorted(types)}"
            )
            continue
        if len(scopes) != 1:
            group_errors.append(
                f"Merge group {', '.join(f'{s}/{l}' for s, l in members)} mixes concept and instance scopes"
            )
            continue
        id_values: dict[str, set[str]] = defaultdict(set)
        for e in entities:
            for k, v in e.get("identifiers", {}).items():
                id_values[normalize_label(k).replace(" ", "_")].add(normalize_for_quote(v).casefold())
        conflicting = {k: sorted(v) for k, v in id_values.items() if len(v) > 1}
        if conflicting:
            group_errors.append(
                f"Merge group {', '.join(f'{s}/{l}' for s, l in members)} has conflicting identifiers: {conflicting}"
            )
            continue
        alignments = merge_alignments_by_group.get(root, [])
        group_ids = {al["group_id"] for al in alignments if al.get("group_id")}
        if len(group_ids) > 1:
            group_errors.append(
                f"Merge group for {members[0][0]}/{members[0][1]} has multiple group_id values: {sorted(group_ids)}"
            )
            continue
        preferred_labels = {al["preferred_label"] for al in alignments if al.get("preferred_label")}
        if len(preferred_labels) > 1:
            group_errors.append(
                f"Merge group for {members[0][0]}/{members[0][1]} has multiple preferred_label values: "
                f"{sorted(preferred_labels)}"
            )
            continue
        if len(members) == 1:
            node_id = f"{members[0][0]}:{members[0][1]}"
        elif group_ids:
            node_id = next(iter(group_ids))
        else:
            first_aid = min(alignments, key=lambda a: a["alignment_id"])["alignment_id"] if alignments else "unknown"
            node_id = f"GROUP:{first_aid}"
        if len(members) > 1 and node_id in single_ids:
            group_errors.append(
                f"Chosen merge node ID '{node_id}' collides with an unmerged entity ID. Set a different group_id."
            )
            continue
        if len(members) > 1 and node_id in used_ids:
            group_errors.append(f"Duplicate node ID '{node_id}' among merge groups")
            continue
        used_ids.add(node_id)
        for al in alignments:
            merge_alignment_group_node[al["alignment_id"]] = node_id
        group_info[root] = {
            "node_id": node_id,
            "members": members,
            "entities": entities,
            "type": next(iter(types)),
            "scope": next(iter(scopes)),
            "preferred_label": next(iter(preferred_labels)) if preferred_labels else None,
            "alignments": alignments,
        }
    if group_errors:
        report["errors"] = group_errors
        report["warnings"] = validated["warnings"]
        raise BuildError(
            f"Graph assembly failed with {len(group_errors)} group invariant error(s). First error: {group_errors[0]}",
            report=report,
        )

    # Optional incremental node-ID preservation: a previous node covering any
    # member keeps its ID when the group's membership is unchanged.
    previous_map = _find_incremental_node_map(previous_graph)
    if previous_map:
        for root, info in group_info.items():
            members = info["members"]
            if all(previous_map.get(ref) == previous_map.get(members[0]) for ref in members) and previous_map.get(members[0]):
                new_id = previous_map[members[0]]
                old_id = info["node_id"]
                if new_id != old_id and new_id not in {v["node_id"] for k, v in group_info.items() if k != root}:
                    info["node_id"] = new_id
                    for al in info["alignments"]:
                        merge_alignment_group_node[al["alignment_id"]] = new_id

    # ---- nodes ----------------------------------------------------------
    nodes: list[dict[str, Any]] = []
    node_by_id: dict[str, dict[str, Any]] = {}
    ref_to_node: dict[tuple[str, str], str] = {}
    for root, info in group_info.items():
        members = info["members"]
        entities = info["entities"]
        node_id = info["node_id"]
        all_names = [e["name"] for e in entities]
        label = info["preferred_label"]
        if label is None:
            if len(entities) > 1:
                label = sorted(all_names, key=lambda x: (-len(x), x))[0]
            else:
                label = entities[0]["name"]
        labels_norm = {normalize_label(label)}
        aliases: list[str] = []
        alias_seen = set()
        for e in entities:
            for name in [e["name"], *e.get("aliases", [])]:
                norm = normalize_label(name)
                if not norm or norm in labels_norm or norm in alias_seen:
                    continue
                alias_seen.add(norm)
                aliases.append(name)
        identifiers: dict[str, str] = {}
        for e in entities:
            for k, v in e.get("identifiers", {}).items():
                identifiers.setdefault(k, v)
        evidence = []
        for e in entities:
            evidence.extend(e.get("mentions", []))
        evidence = _dedupe_evidence(evidence)
        attributes_by_source = []
        member_refs = []
        notes_parts = []
        for ref, e in zip(members, entities):
            member_refs.append({"source_id": ref[0], "local_id": ref[1], "name": e["name"]})
            if e.get("attributes") not in (None, "", {}, []):
                attributes_by_source.append({
                    "source_id": ref[0],
                    "local_id": ref[1],
                    "values": e["attributes"],
                })
            if e.get("notes"):
                notes_parts.append({"source_id": ref[0], "local_id": ref[1], "note": e["notes"]})
            ref_to_node[ref] = node_id
        alignments = info["alignments"]
        merged = len(members) > 1
        node = {
            "id": node_id,
            "label": label,
            "type": info["type"],
            "scope": info["scope"],
            "aliases": aliases,
            "identifiers": identifiers,
            "source_ids": unique_preserve([r[0] for r in members]),
            "member_refs": member_refs,
            "merged": merged,
            "alignment_ids": [a["alignment_id"] for a in alignments] if merged else [],
            "merge_basis": [a["basis"] for a in alignments] if merged else [],
            "merge_rationale": [a["rationale"] for a in alignments] if merged else [],
            "evidence": evidence,
            "attributes_by_source": attributes_by_source,
            "status": "uncertain" if any(e.get("uncertain") for e in entities) else "supported",
            "notes": notes_parts or None,
        }
        nodes.append(node)
        node_by_id[node_id] = node

    # ---- edges ----------------------------------------------------------
    edges: list[dict[str, Any]] = []
    excluded_relations: list[dict[str, Any]] = []
    edge_ids: set[str] = set()
    edge_source_ids: dict[str, str] = {}
    for paper in papers:
        sid = paper["source_id"]
        for rel in paper["relations"]:
            subj_ref = (sid, rel["subject"])
            obj_ref = (sid, rel["object"])
            subj_node = ref_to_node.get(subj_ref)
            obj_node = ref_to_node.get(obj_ref)
            if not subj_node or not obj_node:
                raise BuildError(
                    f"Relation {sid}:{rel['local_id']} refers to an entity that was not assigned to a node.",
                    report=report,
                )
            if rel["strength"] != "explicit":
                excluded_relations.append({
                    "id": f"{sid}:{rel['local_id']}",
                    "source_id": sid,
                    "type": rel["type"],
                    "subject": subj_node,
                    "object": obj_node,
                    "subject_label": node_by_id[subj_node]["label"],
                    "object_label": node_by_id[obj_node]["label"],
                    "reason": f"strength={rel['strength']}",
                    "evidence": rel["evidence"],
                    "notes": "Not admitted as a graph edge because the relation is not explicitly stated evidence.",
                })
                continue
            eid = f"{sid}:{rel['local_id']}"
            if eid in edge_ids:
                raise BuildError(f"Duplicate edge ID {eid!r}", report=report)
            edge_ids.add(eid)
            relation_def = _resolved_relation_type(rel["type"], validated["relation_types"])
            status, claim_owner = _edge_status(rel["attribution"], rel["hedge"])
            if rel["attribution"] == "cited":
                claim_owner = rel.get("attributed_to") or "cited_work_unspecified"
            elif rel["attribution"] == "background":
                claim_owner = "background_literature"
            elif rel["attribution"] == "unknown":
                claim_owner = "unknown"
            elif rel["attribution"] == "this_paper" and rel["hedge"] in ("speculative", "counterfactual"):
                claim_owner = "this_paper_hypothesis"
            edge = {
                "id": eid,
                "type": rel["type"],
                "subject": subj_node,
                "object": obj_node,
                "subject_label": node_by_id[subj_node]["label"],
                "object_label": node_by_id[obj_node]["label"],
                "source_id": sid,
                "direction": "symmetric" if relation_def.get("symmetric") else "subject_to_object",
                "attribution": rel["attribution"],
                "claim_owner": claim_owner,
                "attributed_to": rel.get("attributed_to"),
                "strength": "explicit",
                "hedge": rel["hedge"],
                "confidence": rel.get("confidence"),
                "conditions": rel.get("conditions"),
                "evidence": rel["evidence"],
                "status": status,
                "notes": rel.get("notes"),
            }
            edges.append(edge)
            edge_source_ids[eid] = sid

    # ---- alignment ledger ----------------------------------------------
    ledger_merges = []
    for al in merge_alignments:
        item = dict(al)
        item["canonical_node_id"] = merge_alignment_group_node.get(al["alignment_id"])
        ledger_merges.append(item)
    ledger_non_merges = [dict(a) for a in nonmerge_alignments]
    ledger_uncertain = [dict(a) for a in uncertain_alignments]

    # ---- cross-paper alignment candidates (never auto-merged) ----------
    decided_pairs: set[frozenset] = set()
    for al in validated["alignments"]:
        members = _merge_alignment_members(al)
        for i in range(len(members)):
            for j in range(i + 1, len(members)):
                decided_pairs.add(frozenset((members[i], members[j])))
    candidates: list[dict[str, Any]] = []
    seen_candidates: set[frozenset] = set()
    refs_by_source: dict[str, list[tuple[str, str]]] = defaultdict(list)
    for ref in ordered_refs:
        refs_by_source[ref[0]].append(ref)
    source_ids = list(idx.sources.keys())
    cand_index = 0
    for ai, sid_a in enumerate(source_ids):
        for sid_b in source_ids[ai + 1:]:
            for ref_a in refs_by_source.get(sid_a, []):
                for ref_b in refs_by_source.get(sid_b, []):
                    ent_a, ent_b = entity_by_ref[ref_a], entity_by_ref[ref_b]
                    if ent_a["type"] != ent_b["type"] or ent_a["scope"] != ent_b["scope"]:
                        continue
                    pair = frozenset((ref_a, ref_b))
                    if pair in decided_pairs or pair in seen_candidates:
                        continue
                    if group_by_entity.get(ref_a) == group_by_entity.get(ref_b):
                        continue
                    labels_a = {normalize_label(ent_a["name"])} | {normalize_label(x) for x in ent_a.get("aliases", [])}
                    labels_b = {normalize_label(ent_b["name"])} | {normalize_label(x) for x in ent_b.get("aliases", [])}
                    labels_a.discard("")
                    labels_b.discard("")
                    shared_labels = sorted(labels_a & labels_b)
                    ids_a = {
                        (normalize_label(k).replace(" ", "_"), normalize_for_quote(v).casefold())
                        for k, v in ent_a.get("identifiers", {}).items()
                    }
                    ids_b = {
                        (normalize_label(k).replace(" ", "_"), normalize_for_quote(v).casefold())
                        for k, v in ent_b.get("identifiers", {}).items()
                    }
                    shared_ids = sorted(ids_a & ids_b)
                    if not shared_labels and not shared_ids:
                        continue
                    if shared_ids:
                        suggested = "shared_identifier"
                    elif shared_labels:
                        suggested = "exact_name" if normalize_label(ent_a["name"]) == normalize_label(ent_b["name"]) else "shared_alias"
                    else:
                        suggested = "manual_review"
                    safe = True
                    requires = None
                    if ent_a["scope"] == "instance" and not shared_ids:
                        safe = False
                        requires = (
                            "A shared persistent identifier or explicit identity evidence is required; "
                            "the same generic label is not enough for a paper-local instance."
                        )
                    cand_index += 1
                    candidates.append({
                        "candidate_id": f"CAND:{cand_index:04d}",
                        "left": {"source_id": ref_a[0], "local_id": ref_a[1], "name": ent_a["name"]},
                        "right": {"source_id": ref_b[0], "local_id": ref_b[1], "name": ent_b["name"]},
                        "type": ent_a["type"],
                        "scope": ent_a["scope"],
                        "shared_labels": shared_labels,
                        "shared_identifiers": [
                            {"key": k, "value": v} for k, v in shared_ids
                        ],
                        "suggested_basis": suggested,
                        "safe_to_merge_without_review": safe,
                        "requires": requires,
                        "note": (
                            "Candidate only; not merged. Review and add a merge/do_not_merge/uncertain alignment "
                            "with rationale and identity evidence if needed."
                        ),
                    })
                    seen_candidates.add(pair)
    # Cap the candidate list; counts are preserved.
    total_candidates = len(candidates)
    candidate_limit = 200
    candidates = candidates[:candidate_limit]

    # ---- evidence/coverage statistics ----------------------------------
    node_evidence_count = sum(len(n["evidence"]) for n in nodes)
    edge_evidence_count = sum(len(e["evidence"]) for e in edges)
    all_evidence = []
    for n in nodes:
        all_evidence.extend(n["evidence"])
    for e in edges:
        all_evidence.extend(e["evidence"])
    unique_evidence_ids = {ev.get("evidence_id") for ev in all_evidence if ev.get("evidence_id")}
    referenced_paragraphs = {(ev["source_id"], ev["paragraph_id"]) for ev in all_evidence}

    source_coverage = []
    for s in idx.sources.values():
        sid = s["source_id"]
        ents = [r for r in ordered_refs if r[0] == sid]
        rels = [r for p in papers if p["source_id"] == sid for r in p["relations"]]
        admitted = [e for e in edges if e["source_id"] == sid]
        excluded = [e for e in excluded_relations if e["source_id"] == sid]
        covered_paras = sorted({pid for (ss, pid) in referenced_paragraphs if ss == sid})
        total_paras = len(idx.by_source.get(sid, {}))
        source_coverage.append({
            "source_id": sid,
            "entities": len(ents),
            "relation_annotations": len(rels),
            "edges": len(admitted),
            "excluded_relations": len(excluded),
            "paragraphs_total": total_paras,
            "paragraphs_with_evidence": len(covered_paras),
        })

    stats = {
        "source_count": len(idx.sources),
        "paragraph_count": len(idx.paragraphs),
        "node_count": len(nodes),
        "edge_count": len(edges),
        "excluded_relation_count": len(excluded_relations),
        "merged_node_count": sum(1 for n in nodes if n["merged"]),
        "cross_source_merged_node_count": sum(1 for n in nodes if len(n["source_ids"]) > 1),
        "entity_evidence_count": node_evidence_count,
        "edge_evidence_count": edge_evidence_count,
        "unique_evidence_count": len(unique_evidence_ids),
        "paragraphs_referenced": len(referenced_paragraphs),
        "nodes_by_type": dict(Counter(n["type"] for n in nodes)),
        "edges_by_type": dict(Counter(e["type"] for e in edges)),
        "edges_by_source": dict(Counter(e["source_id"] for e in edges)),
        "queries_defined": len(validated["queries"]),
        "merge_alignment_count": len(merge_alignments),
        "non_merge_alignment_count": len(nonmerge_alignments),
        "uncertain_alignment_count": len(uncertain_alignments),
        "alignment_candidate_count": total_candidates,
        "uncertainty_count": len(validated["uncertainties"]),
        "conflict_count": len(validated["conflicts"]),
    }

    graph = {
        "schema_version": GRAPH_SCHEMA,
        "case_id": str(source_case_id),
        "generated_at": now_iso(),
        "generator": {"name": "lkg", "version": TOOL_VERSION},
        "policy": EVIDENCE_POLICY,
        "relation_types": validated["relation_types"],
        "sources": list(idx.sources.values()),
        "nodes": nodes,
        "edges": edges,
        "excluded_relations": excluded_relations,
        "alignment": {
            "merges": ledger_merges,
            "do_not_merge": ledger_non_merges,
            "uncertain": ledger_uncertain,
            "candidates": candidates,
            "candidate_count": total_candidates,
            "candidates_truncated": total_candidates > len(candidates),
            "node_id_to_members": {n["id"]: n["member_refs"] for n in nodes if n["merged"]},
        },
        "uncertainties": validated["uncertainties"],
        "conflicts": validated["conflicts"],
        "stats": stats,
        "warnings": list(validated["warnings"]),
        "notes": validated.get("notes"),
        "queries": validated["queries"],
        "change_log": validated["change_log"],
        "assessment": validated.get("assessment"),
    }

    report.update({
        "ok": True,
        "stage": "built",
        "generated_at": now_iso(),
        "counts": stats,
        "warnings": list(validated["warnings"]),
        "errors": [],
        "excluded_relations": excluded_relations,
        "alignment_candidates": candidates,
        "alignment_candidate_count": total_candidates,
        "alignment_candidates_truncated": total_candidates > len(candidates),
        "source_coverage": source_coverage,
        "relation_types_used": sorted({e["type"] for e in edges} | {r["type"] for r in excluded_relations}),
        "custom_relation_types": {
            k: v for k, v in validated["relation_types"].items() if k not in RELATION_TYPES
        },
        "validation": {
            "annotated_papers": len(papers),
            "annotated_entities": len(ordered_refs),
            "annotated_relations": sum(len(p["relations"]) for p in papers),
            "admitted_edges": len(edges),
            "excluded_relations": len(excluded_relations),
            "alignment_decisions": len(validated["alignments"]),
            "queries": len(validated["queries"]),
        },
        "input": {
            "annotations_files": validated.get("_loaded_files", []),
            "normalized_sources": list(idx.sources.keys()),
        },
    })
    if not edges:
        report["warnings"].append(
            "The graph has no admitted explicit edges. Either the material has no explicit relations in scope "
            "or relations still need annotation; do not present cooccurrence as a conclusion."
        )
    if not validated["queries"]:
        report["warnings"].append("No queries are defined; query_results.json and result.json will be incomplete.")
    report["warnings"] = unique_preserve(report["warnings"])
    return graph, report


def write_graph_exports(graph: Mapping[str, Any], export_dir: Any) -> dict[str, str]:
    """Write JSONL node/edge tables for inspection and reuse."""
    from pathlib import Path
    from .util import write_jsonl
    export_dir = Path(export_dir)
    nodes_path = export_dir / "nodes.jsonl"
    edges_path = export_dir / "edges.jsonl"
    write_jsonl(nodes_path, graph.get("nodes") or [])
    write_jsonl(edges_path, graph.get("edges") or [])
    return {"nodes_jsonl": str(nodes_path), "edges_jsonl": str(edges_path)}
