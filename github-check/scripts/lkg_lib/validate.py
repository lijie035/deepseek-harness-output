"""Independent consistency checks for exported graph/result documents."""
from __future__ import annotations

from collections import Counter
from typing import Any, Mapping

from .schema import (
    ATTRIBUTIONS,
    ENTITY_TYPES,
    QUERY_OPERATIONS,
    RELATION_TYPES,
    SCOPES,
    EvidenceIndex,
)
from .util import GRAPH_SCHEMA, LKGError, RESULT_SCHEMA


def validate_graph_document(graph: Mapping[str, Any], idx: EvidenceIndex) -> dict[str, Any]:
    errors: list[str] = []
    warnings: list[str] = []
    if not isinstance(graph, dict):
        return {"ok": False, "errors": ["Graph document is not a JSON object."], "warnings": []}
    if graph.get("schema_version") != GRAPH_SCHEMA:
        warnings.append(f"Unexpected graph schema_version: {graph.get('schema_version')!r}")
    case_id = graph.get("case_id")
    if not case_id:
        errors.append("Graph has no case_id.")
    nodes_list = graph.get("nodes")
    edges_list = graph.get("edges")
    if not isinstance(nodes_list, list):
        errors.append("Graph.nodes must be a list.")
        nodes_list = []
    if not isinstance(edges_list, list):
        errors.append("Graph.edges must be a list.")
        edges_list = []
    nodes: dict[str, dict[str, Any]] = {}
    for n in nodes_list:
        if not isinstance(n, dict):
            errors.append("Graph.nodes contains a non-object entry.")
            continue
        nid = n.get("id")
        if not nid:
            errors.append("A node is missing id.")
            continue
        if nid in nodes:
            errors.append(f"Duplicate node id {nid!r}.")
        nodes[str(nid)] = n
        if n.get("type") not in ENTITY_TYPES:
            errors.append(f"Node {nid}: unknown type {n.get('type')!r}.")
        if n.get("scope") not in SCOPES:
            errors.append(f"Node {nid}: invalid scope {n.get('scope')!r}.")
        if not isinstance(n.get("label"), str) or not n.get("label", "").strip():
            errors.append(f"Node {nid}: missing label.")
        evidence = n.get("evidence")
        if not isinstance(evidence, list) or not evidence:
            errors.append(f"Node {nid}: no evidence.")
            evidence = []
        source_ids = [str(x) for x in (n.get("source_ids") or [])]
        if not source_ids:
            errors.append(f"Node {nid}: source_ids is empty.")
        for i, ev in enumerate(evidence, 1):
            try:
                checked = idx.validate(ev, context_source=ev.get("source_id"), where=f"node {nid}.evidence[{i}]")
            except LKGError as exc:
                errors.append(str(exc))
                continue
            if checked.get("source_id") not in source_ids:
                errors.append(f"Node {nid}: evidence source {checked.get('source_id')!r} not in source_ids.")
            if ev.get("evidence_id") and checked.get("evidence_id") != ev.get("evidence_id"):
                warnings.append(f"Node {nid}: evidence_id does not match recomputed value.")
        refs = n.get("member_refs") or []
        if not isinstance(refs, list) or not refs:
            errors.append(f"Node {nid}: member_refs is empty.")
        else:
            ref_pairs = set()
            for ref in refs:
                if not isinstance(ref, dict) or not ref.get("source_id") or not ref.get("local_id"):
                    errors.append(f"Node {nid}: malformed member_ref.")
                    continue
                ref_pairs.add((str(ref["source_id"]), str(ref["local_id"])))
            if len(ref_pairs) != len(refs):
                warnings.append(f"Node {nid}: duplicate member_refs.")
            ref_sources = {s for s, _ in ref_pairs}
            if ref_sources != set(source_ids):
                warnings.append(f"Node {nid}: source_ids differs from derived member_ref sources.")
        if n.get("merged"):
            alids = n.get("alignment_ids") or []
            if not alids:
                warnings.append(f"Node {nid}: marked merged but has no alignment_ids.")
        if n.get("status") not in ("supported", "uncertain"):
            warnings.append(f"Node {nid}: unusual status {n.get('status')!r}.")

    edge_ids: set[str] = set()
    edge_type_defs = graph.get("relation_types")
    if not isinstance(edge_type_defs, dict):
        edge_type_defs = RELATION_TYPES
    for e in edges_list:
        if not isinstance(e, dict):
            errors.append("Graph.edges contains a non-object entry.")
            continue
        eid = e.get("id")
        if not eid:
            errors.append("An edge is missing id.")
            continue
        if eid in edge_ids:
            errors.append(f"Duplicate edge id {eid!r}.")
        edge_ids.add(str(eid))
        sid = e.get("source_id")
        if sid not in idx.sources:
            errors.append(f"Edge {eid}: unknown source_id {sid!r}.")
        subj, obj = e.get("subject"), e.get("object")
        if subj not in nodes:
            errors.append(f"Edge {eid}: subject node {subj!r} does not exist.")
        if obj not in nodes:
            errors.append(f"Edge {eid}: object node {obj!r} does not exist.")
        if subj and subj in nodes and obj and obj in nodes:
            for role, nid in (("subject", subj), ("object", obj)):
                refs = nodes[nid].get("member_refs") or []
                if not any(isinstance(r, dict) and str(r.get("source_id")) == str(sid) for r in refs):
                    errors.append(
                        f"Edge {eid}: {role} node {nid} has no paper-local member from edge source {sid!r}; "
                        "an edge must belong to the paper that states it."
                    )
        if e.get("type") not in edge_type_defs and e.get("type") not in RELATION_TYPES:
            errors.append(f"Edge {eid}: unknown relation type {e.get('type')!r}.")
        if e.get("direction") not in ("subject_to_object", "symmetric"):
            errors.append(f"Edge {eid}: invalid direction {e.get('direction')!r}.")
        if e.get("attribution") not in ATTRIBUTIONS:
            errors.append(f"Edge {eid}: invalid attribution {e.get('attribution')!r}.")
        if e.get("strength") != "explicit":
            errors.append(f"Edge {eid}: non-explicit strength {e.get('strength')!r} must not be an edge.")
        evidence = e.get("evidence")
        if not isinstance(evidence, list) or not evidence:
            errors.append(f"Edge {eid}: no evidence.")
            evidence = []
        for i, ev in enumerate(evidence, 1):
            if ev.get("source_id") != sid:
                errors.append(f"Edge {eid}: evidence[{i}] source_id {ev.get('source_id')!r} != edge source {sid!r}.")
            try:
                checked = idx.validate(ev, context_source=sid, where=f"edge {eid}.evidence[{i}]")
            except LKGError as exc:
                errors.append(str(exc))
                continue
            if ev.get("evidence_id") and checked.get("evidence_id") != ev.get("evidence_id"):
                warnings.append(f"Edge {eid}: evidence_id does not match recomputed value.")

    excluded = graph.get("excluded_relations") or []
    for ex in excluded:
        if not isinstance(ex, dict):
            errors.append("excluded_relations contains a non-object entry.")
            continue
        for role in ("subject", "object"):
            if ex.get(role) not in nodes:
                errors.append(f"Excluded relation {ex.get('id')}: {role} node missing.")
        if ex.get("source_id") not in idx.sources:
            errors.append(f"Excluded relation {ex.get('id')}: unknown source_id.")
        for ev in ex.get("evidence") or []:
            try:
                idx.validate(ev, context_source=ex.get("source_id"), where=f"excluded relation {ex.get('id')}")
            except LKGError as exc:
                errors.append(str(exc))

    alignment = graph.get("alignment") or {}
    for key in ("merges", "do_not_merge", "uncertain"):
        for al in alignment.get(key) or []:
            if not isinstance(al, dict):
                errors.append(f"alignment.{key} contains a non-object entry.")
                continue
            for m in al.get("members") or []:
                if not isinstance(m, dict) or not m.get("source_id") or not m.get("local_id"):
                    errors.append(f"Alignment {al.get('alignment_id')}: malformed member.")
                elif not any(
                    isinstance(r, dict)
                    and str(r.get("source_id")) == str(m["source_id"])
                    and str(r.get("local_id")) == str(m["local_id"])
                    for n in nodes.values()
                    for r in (n.get("member_refs") or [])
                ):
                    errors.append(
                        f"Alignment {al.get('alignment_id')}: member {m['source_id']}/{m['local_id']} "
                        "does not exist in the graph."
                    )
            for ev in al.get("evidence") or []:
                try:
                    idx.validate(ev, where=f"alignment {al.get('alignment_id')}")
                except LKGError as exc:
                    errors.append(str(exc))

    for ut in graph.get("uncertainties") or []:
        for ev in ut.get("evidence") or []:
            try:
                idx.validate(ev, where=f"uncertainty {ut.get('id')}")
            except LKGError as exc:
                errors.append(str(exc))
    for cf in graph.get("conflicts") or []:
        for ev in cf.get("evidence") or []:
            try:
                idx.validate(ev, where=f"conflict {cf.get('id')}")
            except LKGError as exc:
                errors.append(str(exc))

    seen_qids: set[str] = set()
    for q in graph.get("queries") or []:
        if not isinstance(q, dict):
            errors.append("Graph.queries contains a non-object entry.")
            continue
        qid = q.get("query_id")
        if not qid:
            errors.append("A graph query is missing query_id.")
        elif qid in seen_qids:
            errors.append(f"Duplicate query_id {qid!r}.")
        else:
            seen_qids.add(str(qid))
        if q.get("operation") not in QUERY_OPERATIONS:
            errors.append(f"Query {qid}: unknown operation {q.get('operation')!r}.")

    if not nodes_list:
        warnings.append("Graph has no nodes.")
    if not edges_list:
        warnings.append("Graph has no edges.")
    if not case_id:
        errors.append("Graph has no case_id.")
    return {
        "ok": not errors,
        "errors": errors,
        "warnings": warnings,
        "counts": {
            "nodes": len(nodes_list),
            "edges": len(edges_list),
            "excluded_relations": len(excluded),
            "alignment_merges": len(alignment.get("merges") or []),
            "alignment_do_not_merge": len(alignment.get("do_not_merge") or []),
            "alignment_uncertain": len(alignment.get("uncertain") or []),
            "queries": len(graph.get("queries") or []),
        },
    }


def validate_result_document(result: Mapping[str, Any], idx: EvidenceIndex) -> dict[str, Any]:
    errors: list[str] = []
    warnings: list[str] = []
    if not isinstance(result, dict):
        return {"ok": False, "errors": ["Result is not a JSON object."], "warnings": []}
    graph = result.get("graph")
    if isinstance(graph, dict):
        g = validate_graph_document(graph, idx)
        errors.extend("graph: " + e for e in g["errors"])
        warnings.extend("graph: " + w for w in g["warnings"])
    else:
        errors.append("Result has no graph object.")
    if result.get("case_id") in (None, ""):
        errors.append("Result has no case_id.")
    required = result.get("required_fields") or []
    for field in required:
        if field not in result:
            errors.append(f"Required output field {field!r} is missing.")
        elif result.get(field) is None:
            warnings.append(f"Required output field {field!r} is null and listed as unresolved.")
    status = result.get("status")
    if status not in ("success", "partial", "cannot_determine", "refused"):
        errors.append(f"Invalid result status {status!r}.")
    unresolved = result.get("unresolved_fields") or []
    if status == "success" and unresolved:
        errors.append("Result status is success but unresolved_fields is non-empty.")
    queries = result.get("queries")
    if not isinstance(queries, list):
        errors.append("Result.queries must be a list.")
        queries = []
    if len(queries) < 3:
        warnings.append(f"Only {len(queries)} query/queries in the result; at least 3 are required by the task.")
    for q in queries:
        if not isinstance(q, dict):
            errors.append("Result.queries contains a non-object entry.")
            continue
        if q.get("status") in ("error", "ambiguous"):
            errors.append(f"Query {q.get('query_id')}: status {q.get('status')!r} requires attention.")
    evidence = result.get("evidence")
    if not isinstance(evidence, dict) or not isinstance(evidence.get("items"), list):
        errors.append("Result.evidence.items is missing.")
    else:
        for i, ev in enumerate(evidence["items"], 1):
            try:
                idx.validate(ev, where=f"result.evidence.items[{i}]")
            except LKGError as exc:
                errors.append(str(exc))
    if not isinstance(result.get("limitations"), list):
        errors.append("Result.limitations must be a list.")
    if result.get("schema_version") != RESULT_SCHEMA:
        warnings.append(f"Unexpected result schema_version: {result.get('schema_version')!r}")
    return {
        "ok": not errors,
        "errors": errors,
        "warnings": warnings,
        "counts": {
            "queries": len(queries),
            "evidence_items": len((result.get("evidence") or {}).get("items") or []),
            "sources": len(result.get("sources") or []),
        },
    }
