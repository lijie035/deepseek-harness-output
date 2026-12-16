"""Compose the final result.json (including case-specific contract fields)."""
from __future__ import annotations

import json
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, Mapping

from .util import (
    RESULT_SCHEMA,
    TOOL_VERSION,
    LKGError,
    now_iso,
    read_json,
    sha256_text,
    unique_preserve,
    write_json,
)

STATUS_ZH = {
    "success": "成功",
    "partial": "部分完成",
    "cannot_determine": "无法判断",
    "refused": "拒答",
}
STATUS_ALIASES = {
    "success": "success", "complete": "success", "completed": "success", "成功": "success",
    "partial": "partial", "partially_complete": "partial", "部分完成": "partial",
    "cannot_determine": "cannot_determine", "unknown": "cannot_determine",
    "not_determinable": "cannot_determine", "无法判断": "cannot_determine",
    "refused": "refused", "refuse": "refused", "拒答": "refused",
}
PROTECTED_FIELDS = {
    "schema_version", "case_id", "generated_at", "generator", "status", "status_zh",
    "status_reason", "summary", "input", "main_results", "graph", "queries",
    "query_execution", "evidence", "sources", "limitations", "uncertainties", "conflicts",
    "change_log", "outputs", "run", "unresolved_fields", "excluded_relations", "alignment",
    "input_contract", "required_fields", "warnings", "policy",
}
DEFAULT_LIMITATIONS = [
    "The graph contains only explicitly annotated relations that passed evidence validation; "
    "absence from the graph is not evidence that a relationship is absent from the papers.",
    "Evidence locations use organization-provided JATS paragraph IDs. No PDF page number is "
    "available in these inputs and none is inferred.",
    "Cross-paper concept merges align terminology only; they do not assert shared samples, "
    "model instances, datasets, experimental conditions, or study-specific conclusions.",
    "Cross-source path traversal is disabled by default; a graph path through a merged concept "
    "is not a cross-paper scientific claim.",
]


def _normalize_status(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    key = value.strip().casefold().replace(" ", "_").replace("-", "_")
    return STATUS_ALIASES.get(key, key if key in STATUS_ZH else None)


def _as_contract_fields(extra: Mapping[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    """Split an extra-result object into contract fields and metadata."""
    fields: dict[str, Any] = {}
    meta: dict[str, Any] = {}
    nested = extra.get("contract_fields")
    if isinstance(nested, dict):
        fields.update(nested)
    for key, value in extra.items():
        if key == "contract_fields":
            continue
        if key in {"status", "status_reason", "summary", "limitations", "notes", "change_log",
                   "unresolved_fields", "warnings", "assessment"}:
            meta[key] = value
        else:
            fields[key] = value
    return fields, meta


def _aggregate_evidence(graph: Mapping[str, Any], queries: list[Mapping[str, Any]]) -> dict[str, Any]:
    records: dict[str, dict[str, Any]] = {}
    usage: dict[str, set[str]] = defaultdict(set)

    def add(ev: Mapping[str, Any], used_by: str) -> None:
        if not isinstance(ev, dict):
            return
        eid = ev.get("evidence_id")
        if not eid:
            return
        records.setdefault(eid, dict(ev))
        usage[eid].add(used_by)

    for node in graph.get("nodes") or []:
        for ev in node.get("evidence") or []:
            add(ev, f"node:{node.get('id')}")
    for edge in graph.get("edges") or []:
        for ev in edge.get("evidence") or []:
            add(ev, f"edge:{edge.get('id')}")
    alignment = graph.get("alignment") or {}
    for key in ("merges", "do_not_merge", "uncertain"):
        for al in alignment.get(key) or []:
            for ev in al.get("evidence") or []:
                add(ev, f"alignment:{al.get('alignment_id')}")
    for ut in graph.get("uncertainties") or []:
        for ev in ut.get("evidence") or []:
            add(ev, f"uncertainty:{ut.get('id')}")
    for cf in graph.get("conflicts") or []:
        for ev in cf.get("evidence") or []:
            add(ev, f"conflict:{cf.get('id')}")
    for q in queries:
        for ev in q.get("evidence") or []:
            add(ev, f"query:{q.get('query_id')}")
        for key in ("nodes", "edges"):
            for obj in q.get(key) or []:
                if key == "nodes" and isinstance(obj, dict):
                    for ev in obj.get("evidence") or []:
                        add(ev, f"query:{q.get('query_id')}")
                if key == "edges" and isinstance(obj, dict):
                    for ev in obj.get("evidence") or []:
                        add(ev, f"query:{q.get('query_id')}")
    items = []
    by_source: dict[str, dict[str, int]] = defaultdict(lambda: {"evidence_items": 0, "paragraphs": 0})
    paragraphs_by_source: dict[str, set[str]] = defaultdict(set)
    for eid in sorted(records):
        rec = records[eid]
        rec["used_by"] = sorted(usage[eid])
        items.append(rec)
        sid = rec.get("source_id")
        if sid is not None:
            by_source[str(sid)]["evidence_items"] += 1
            if rec.get("paragraph_id") is not None:
                paragraphs_by_source[str(sid)].add(str(rec["paragraph_id"]))
    for sid, pids in paragraphs_by_source.items():
        by_source[sid]["paragraphs"] = len(pids)
    locator_types = Counter(ev.get("locator_type") for ev in items)
    return {
        "policy": {
            "location": "organization JATS paragraph ID; no PDF page inferred",
            "quote": "verbatim substring, whitespace/Unicode-width normalized only",
            "strength": "only strength=explicit becomes an edge",
        },
        "total_unique": len(items),
        "by_source": dict(by_source),
        "locator_type_counts": dict(locator_types),
        "items": items,
    }


def _reason_list_to_text(reasons: list[str], prefix: str = "") -> str:
    return (prefix + " ") if prefix else "" + " ".join(reasons)


def _compute_objective_status(
    graph: Mapping[str, Any],
    query_results: Mapping[str, Any] | None,
    case_profile: Mapping[str, Any],
    missing_fields: list[str],
    unresolved: list[str],
    graph_hash: str,
) -> tuple[str, list[str]]:
    reasons: list[str] = []
    nodes = graph.get("nodes") or []
    edges = graph.get("edges") or []
    sources = graph.get("sources") or []
    graph_source_ids = {str(s.get("source_id")) for s in sources}
    expected_sources = [str(x) for x in (case_profile.get("expected_source_ids") or [])]
    missing_sources = [sid for sid in expected_sources if sid not in graph_source_ids]
    if missing_sources:
        reasons.append(
            "Source(s) declared in corpus-manifest but missing from the graph: " + ", ".join(missing_sources) + "."
        )
    if not nodes:
        reasons.append("The graph contains no nodes.")
        return "cannot_determine", reasons
    # Every source in the material should contribute at least one node.
    covered_sources = {sid for n in nodes for sid in (n.get("source_ids") or [])}
    uncovered = [str(s.get("source_id")) for s in sources if str(s.get("source_id")) not in covered_sources]
    if sources and uncovered:
        reasons.append("No entity was annotated from source(s): " + ", ".join(uncovered) + ".")
    if not edges:
        reasons.append("The graph contains no admitted explicit relation edges.")
    if not query_results:
        reasons.append("No query_results were supplied.")
    else:
        results = query_results.get("results") or []
        if len(results) < 3:
            reasons.append(f"Only {len(results)} query result(s) were executed; at least 3 are required.")
        bad = [r for r in results if r.get("status") in ("error", "ambiguous")]
        if bad:
            reasons.append(
                f"{len(bad)} query result(s) have status error/ambiguous: "
                + ", ".join(str(r.get("query_id")) for r in bad[:8])
            )
        qhash = query_results.get("graph_sha256")
        if qhash and qhash != graph_hash:
            reasons.append("query_results.graph_sha256 does not match the current graph; queries are stale.")
        defined_ids = {
            q.get("query_id") for q in (graph.get("queries") or []) if isinstance(q, dict) and q.get("query_id")
        }
        result_ids = {r.get("query_id") for r in results if isinstance(r, dict)}
        if defined_ids:
            missing = sorted(defined_ids - result_ids)
            if missing:
                reasons.append("Defined query(s) missing from query_results: " + ", ".join(missing) + ".")
    if missing_fields:
        reasons.append("Required output_contract field(s) missing: " + ", ".join(missing_fields) + ".")
    if unresolved:
        reasons.append("Agent-declared unresolved field(s): " + ", ".join(unresolved) + ".")
    return ("partial" if reasons else "success"), reasons


def finalize_result(
    graph: Mapping[str, Any],
    query_results: Mapping[str, Any] | None,
    case_profile: Mapping[str, Any],
    *,
    extra: Mapping[str, Any] | None = None,
    graph_path: str | Path | None = None,
    query_path: str | Path | None = None,
    output_dir: str | Path | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    extra = dict(extra or {})
    warnings: list[str] = []
    graph = dict(graph)
    queries: list[dict[str, Any]] = []
    if query_results and isinstance(query_results.get("results"), list):
        queries = [q for q in query_results["results"] if isinstance(q, dict)]
    elif query_results:
        warnings.append("query_results has no 'results' list; ignoring malformed query results.")
        query_results = None

    case_id = str(graph.get("case_id") or case_profile.get("case_id") or "")
    source_case = case_profile.get("case_id")
    if source_case not in (None, "") and str(source_case) != case_id:
        warnings.append(f"case_profile.case_id {source_case!r} differs from graph.case_id {case_id!r}; using graph.case_id.")
    if not case_id:
        raise LKGError("Cannot finalize: no case_id in graph or case_profile.")

    graph_hash = sha256_text(json.dumps(graph, ensure_ascii=False, sort_keys=True, default=str))
    extra_fields, meta = _as_contract_fields(extra)
    protected_attempts = [k for k in extra_fields if k in PROTECTED_FIELDS]
    if protected_attempts:
        warnings.append(
            "Ignored extra field(s) that would overwrite protected result fields: "
            + ", ".join(sorted(protected_attempts))
            + ". Use status/summary/limitations for assessments."
        )
    for key in PROTECTED_FIELDS:
        extra_fields.pop(key, None)

    required_fields = list(case_profile.get("required_fields") or [])
    missing_fields: list[str] = []
    # Pre-populate missing contract fields with explicit nulls; this guarantees
    # every field named by the contract is present even when the Agent could
    # not determine a value.  It never invents a value.
    unresolved_raw = meta.get("unresolved_fields") if isinstance(meta.get("unresolved_fields"), list) else []
    unresolved: list[str] = []
    for item in unresolved_raw:
        if isinstance(item, dict):
            unresolved.append(str(item.get("field") or item.get("name") or item.get("key") or item))
        elif item not in (None, ""):
            unresolved.append(str(item))
    for field in required_fields:
        # Base result fields are populated below; an extra empty placeholder
        # must never overwrite them.
        if field not in extra_fields and field not in PROTECTED_FIELDS:
            missing_fields.append(field)
            unresolved.append(field)
            extra_fields[field] = None

    objective_status, reasons = _compute_objective_status(
        graph, query_results, case_profile, missing_fields, unresolved, graph_hash
    )

    # Agent assessment (annotations) is lower priority than result_extra.
    assessment = graph.get("assessment") if isinstance(graph.get("assessment"), dict) else {}
    requested_status = _normalize_status(meta.get("status")) or _normalize_status(assessment.get("status"))
    status = objective_status
    status_override_note = None
    if requested_status:
        if requested_status in ("cannot_determine", "refused"):
            if objective_status == "success" or requested_status != objective_status:
                status = requested_status
                status_override_note = f"Agent assessment set status to '{requested_status}'."
        elif requested_status == "partial":
            if objective_status in ("success", "partial"):
                status = "partial"
                if objective_status == "success":
                    status_override_note = "Agent assessment lowered status to 'partial'."
        elif requested_status == "success":
            if objective_status == "success":
                status = "success"
            else:
                status = objective_status
                status_override_note = (
                    f"Agent requested 'success' but objective checks require '{objective_status}'; "
                    "keeping the stricter status."
                )
    elif objective_status != "success":
        status = objective_status

    # Determine summary and status reason.
    summary = (
        meta.get("summary")
        or assessment.get("summary")
        or None
    )
    if not summary:
        stats = graph.get("stats") or {}
        q_counts = Counter(q.get("status") for q in queries)
        summary = (
            f"Built an evidence-bound graph from {stats.get('source_count', len(graph.get('sources') or []))} "
            f"paper(s): {stats.get('node_count', len(graph.get('nodes') or []))} node(s), "
            f"{stats.get('edge_count', len(graph.get('edges') or []))} explicit edge(s), "
            f"{stats.get('excluded_relation_count', 0)} excluded non-explicit relation(s); "
            f"executed {len(queries)} query/queries with statuses {dict(q_counts)}."
        )
    status_reason = (
        meta.get("status_reason")
        or assessment.get("status_reason")
        or meta.get("reason")
        or (status_override_note if status_override_note else None)
        or ("; ".join(reasons) if reasons else "All structural checks passed.")
    )
    if status_override_note and requested_status == "success" and status != "success":
        # Never let an optimistic Agent reason stand next to the stricter
        # computed status without the objective explanation.
        base_reason = (
            meta.get("status_reason") or assessment.get("status_reason") or meta.get("reason") or ""
        ).strip()
        extra_reason = "Objective checks: " + "; ".join(reasons) if reasons else status_override_note
        status_reason = (base_reason + " " + extra_reason).strip() if base_reason else extra_reason

    limitations: list[str] = []
    for source in (meta.get("limitations"), assessment.get("limitations")):
        if isinstance(source, list):
            limitations.extend(str(x) for x in source if x)
    limitations.extend(DEFAULT_LIMITATIONS)
    limitations = unique_preserve(limitations)

    # Change log: preserve Agent-provided entries and record this assembly.
    change_log: list[Any] = []
    for source in (graph.get("change_log"), meta.get("change_log"), assessment.get("change_log")):
        if isinstance(source, list):
            change_log.extend(source)
    change_log.append({
        "at": graph.get("generated_at") or now_iso(),
        "event": "graph_assembled",
        "details": (
            f"{len(graph.get('nodes') or [])} nodes, {len(graph.get('edges') or [])} edges, "
            f"{len(graph.get('excluded_relations') or [])} excluded non-explicit relations."
        ),
    })
    change_log.append({
        "at": now_iso(),
        "event": "result_finalized",
        "details": f"status={status}; queries={len(queries)}; contract_fields_checked={len(required_fields)}.",
    })

    # Query execution summary.
    query_execution = {}
    if query_results:
        query_execution = {
            "schema_version": query_results.get("schema_version"),
            "generated_at": query_results.get("generated_at"),
            "case_id": query_results.get("case_id"),
            "graph_sha256": query_results.get("graph_sha256"),
            "execution": query_results.get("execution"),
            "warnings": query_results.get("warnings") or [],
        }
        warnings.extend(query_results.get("warnings") or [])

    query_answers = [
        {
            "query_id": q.get("query_id"),
            "question": q.get("question"),
            "status": q.get("status"),
            "answer": q.get("answer"),
            "limitations": q.get("limitations") or [],
        }
        for q in queries
    ]

    alignment = graph.get("alignment") or {}
    stats = graph.get("stats") or {}
    main_results = {
        "graph_summary": stats,
        "query_answers": query_answers,
        "alignment_summary": {
            "merged_nodes": stats.get("merged_node_count", 0),
            "cross_source_merged_nodes": stats.get("cross_source_merged_node_count", 0),
            "merge_decisions": len(alignment.get("merges") or []),
            "do_not_merge_decisions": len(alignment.get("do_not_merge") or []),
            "uncertain_decisions": len(alignment.get("uncertain") or []),
            "candidate_count": alignment.get("candidate_count", len(alignment.get("candidates") or [])),
        },
        "excluded_relation_count": stats.get("excluded_relation_count", 0),
        "status_reasons": reasons,
    }

    evidence = _aggregate_evidence(graph, queries)

    output_paths: dict[str, str] = {}
    if output_dir is not None:
        out_dir = Path(output_dir)
        for name in ("result.json", "graph.json", "nodes.jsonl", "edges.jsonl", "query_results.json", "build_report.json"):
            if name == "result.json" or (out_dir / name).exists():
                output_paths[name] = name

    graph_warnings = list(graph.get("warnings") or [])
    warnings = unique_preserve([*graph_warnings, *warnings])
    warnings.extend(
        [
            "The final result was assembled from the current graph and supplied query_results. "
            "If either changes, rerun finalize.",
        ]
    )

    result: dict[str, Any] = {
        "schema_version": RESULT_SCHEMA,
        "case_id": case_id,
        "generated_at": now_iso(),
        "generator": {"name": "lkg", "version": TOOL_VERSION},
        "status": status,
        "status_zh": STATUS_ZH[status],
        "status_reason": status_reason,
        "summary": summary,
        "input": {
            "case_id_source": case_profile.get("case_id_source"),
            "case_file": case_profile.get("case_file"),
            "task_file": case_profile.get("task_file"),
            "task_sha256": case_profile.get("task_sha256"),
            "output_contract_source_path": case_profile.get("output_contract_source_path"),
            "required_fields_mode": case_profile.get("required_fields_mode"),
            "required_fields": required_fields,
        },
        "input_contract": case_profile.get("output_contract"),
        "main_results": main_results,
        "graph": graph,
        "queries": queries,
        "query_execution": query_execution,
        "evidence": evidence,
        "sources": graph.get("sources") or [],
        "excluded_relations": graph.get("excluded_relations") or [],
        "alignment": alignment,
        "uncertainties": graph.get("uncertainties") or [],
        "conflicts": graph.get("conflicts") or [],
        "limitations": limitations,
        "warnings": warnings,
        "change_log": change_log,
        "unresolved_fields": unique_preserve(unresolved),
        "required_fields": required_fields,
        "outputs": output_paths,
        "run": {
            "tool": "lkg",
            "tool_version": TOOL_VERSION,
            "graph_generated_at": graph.get("generated_at"),
            "graph_sha256": graph_hash,
            "query_graph_sha256": (query_results or {}).get("graph_sha256"),
            "graph_path": Path(graph_path).name if graph_path else None,
            "query_results_path": Path(query_path).name if query_path else None,
            "contract_checked_at": now_iso(),
        },
        "policy": graph.get("policy"),
        "notes": meta.get("notes") if meta.get("notes") is not None else assessment.get("notes"),
    }

    # Copy Agent-provided contract fields (top-level).
    for field, value in extra_fields.items():
        result[field] = value

    # Track explicit nulls among required fields as unresolved without
    # overwriting an Agent's intentional null.
    for field in required_fields:
        if field not in result:
            result[field] = None
            if field not in unresolved:
                unresolved.append(field)
        elif result.get(field) is None and field not in unresolved:
            unresolved.append(field)
    result["unresolved_fields"] = unique_preserve(unresolved)
    if result["unresolved_fields"] and status == "success":
        # A null required value or an Agent-declared unresolved field is an
        # honest partial result, never a silent success.
        status = "partial"
        result["status"] = "partial"
        result["status_zh"] = STATUS_ZH["partial"]
        result["status_reason"] = (
            f"Unresolved field(s): {', '.join(result['unresolved_fields'])}. "
            + (result.get("status_reason") or "")
        ).strip()

    finalize_warnings = []
    if protected_attempts:
        finalize_warnings.append(
            "Protected fields were not overwritten from extra: " + ", ".join(sorted(protected_attempts))
        )
    if status_override_note:
        finalize_warnings.append(status_override_note)
    if isinstance(meta.get("warnings"), list):
        finalize_warnings.extend(str(x) for x in meta["warnings"])
    result["warnings"] = unique_preserve([*result.get("warnings", []), *finalize_warnings])

    report = {
        "schema_version": "lkg-finalize-report/1.0",
        "generated_at": now_iso(),
        "ok": True,
        "case_id": case_id,
        "objective_status": objective_status,
        "final_status": status,
        "status_reason": status_reason,
        "objective_reasons": reasons,
        "required_fields": required_fields,
        "missing_required_fields": missing_fields,
        "unresolved_fields": result["unresolved_fields"],
        "protected_fields_ignored": sorted(protected_attempts),
        "query_count": len(queries),
        "warnings": result["warnings"],
        "outputs": output_paths,
    }
    return result, report
