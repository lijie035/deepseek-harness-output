#!/usr/bin/env python3
"""Literature Knowledge Graph (LKG) toolkit command line.

Typical Agent workflow:
    python3 lkg.py bootstrap --input /input --work /app/work
    # author /app/work/annotations.json
    python3 lkg.py build --annotations /app/work/annotations.json \
        --normalized /app/work/normalized --out /app/output/graph.json \
        --report /app/work/build_report.json --export-dir /app/output
    python3 lkg.py query --graph /app/output/graph.json \
        --queries /app/work/annotations.json --out /app/output/query_results.json
    python3 lkg.py finalize --graph /app/output/graph.json \
        --query-results /app/output/query_results.json --normalized /app/work/normalized \
        --extra /app/work/result_extra.json --out /app/output/result.json
    python3 lkg.py validate --graph /app/output/graph.json --result /app/output/result.json \
        --normalized /app/work/normalized
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

# Allow direct execution from any directory.
sys.path.insert(0, str(Path(__file__).resolve().parent))

# Keep CLI JSON readable on Windows consoles as well as Linux, where UTF-8 is
# already the default.  Status labels are emitted in Chinese as well as English.
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass

from lkg_lib import util  # noqa: E402
from lkg_lib.util import (  # noqa: E402
    LKGError,
    BuildError,
    now_iso,
    print_json,
    read_json,
    sanitize_filename,
    sha256_text,
    write_json,
    eprint,
)
from lkg_lib.ingest import bootstrap as bootstrap_fn  # noqa: E402
from lkg_lib.schema import (  # noqa: E402
    QUERY_OPERATIONS,
    EvidenceIndex,
    load_analysis,
    load_normalized,
    validate_analysis,
)
from lkg_lib.graph import build_graph, write_graph_exports  # noqa: E402
from lkg_lib.query import run_queries  # noqa: E402
from lkg_lib.finalize import finalize_result  # noqa: E402
from lkg_lib.validate import validate_graph_document, validate_result_document  # noqa: E402


def _default_input() -> str:
    env = os.environ.get("LKG_INPUT")
    if env:
        return env
    p = Path("/input")
    return str(p) if p.exists() else "input"


def _default_work() -> str:
    env = os.environ.get("LKG_WORK")
    if env:
        return env
    p = Path("/app/work")
    if p.exists():
        return str(p)
    return "work"


def _default_output() -> str:
    env = os.environ.get("LKG_OUTPUT")
    if env:
        return env
    p = Path("/app/output")
    return str(p) if p.exists() else "output"


def _load_case_profile(normalized: str | Path) -> dict[str, Any]:
    p = Path(normalized) / "case_profile.json"
    if not p.exists():
        raise LKGError(f"case_profile.json not found in {normalized}. Run bootstrap first.")
    return read_json(p)


def cmd_bootstrap(args: argparse.Namespace) -> int:
    try:
        report = bootstrap_fn(
            args.input,
            args.work,
            case_path=args.case,
            source_map_path=args.source_map,
        )
    except LKGError as exc:
        eprint(f"bootstrap: {exc}")
        return 1
    summary = {
        "ok": report["ok"],
        "case_id": report["case_id"],
        "sources": [
            {
                "source_id": s["source_id"],
                "role": s.get("role"),
                "paragraph_count": s["paragraph_count"],
                "official_paragraph_ids": s["official_paragraph_ids"],
                "reading_view": s["reading_view"],
            }
            for s in report["sources"]
        ],
        "warnings": report["warnings"],
        "errors": report["errors"],
        "paths": report["paths"],
        "bootstrap_report": str(Path(args.work) / "bootstrap_report.json"),
    }
    print_json(summary)
    return 0 if report["ok"] else 2


def cmd_scaffold(args: argparse.Namespace) -> int:
    sources = read_json(Path(args.normalized) / "sources.json")
    case_profile = _load_case_profile(args.normalized)
    out = Path(args.out)
    if args.split:
        if out.exists() and any(out.iterdir()) and not args.force:
            raise LKGError(f"{out} already exists and is not empty; use --force to overwrite the scaffold files")
        out.mkdir(parents=True, exist_ok=True)
        written = []
        used_names: set[str] = set()
        for i, source in enumerate(sources, 1):
            safe = sanitize_filename(str(source["source_id"]))
            name = f"{safe}.json"
            if name in used_names:
                name = f"{safe}-{i}.json"
            used_names.add(name)
            path = out / name
            write_json(path, {
                "source_id": source["source_id"],
                "entities": [],
                "relations": [],
                "notes": "",
            })
            written.append(str(path))
        global_path = out / "global.json"
        write_json(global_path, {
            "schema_version": "lkg-analysis/1.0",
            "case_id": case_profile.get("case_id"),
            "alignments": [],
            "queries": [],
            "uncertainties": [],
            "conflicts": [],
            "change_log": [
                {"at": now_iso(), "event": "annotation_scaffold_created", "details": "Empty skeleton; fill from actual paper reading."}
            ],
            "notes": "",
        })
        written.append(str(global_path))
        print_json({
            "ok": True,
            "split": True,
            "directory": str(out),
            "files": written,
            "source_ids": [s["source_id"] for s in sources],
            "note": "Empty per-paper and global skeletons. Build/query accept this directory.",
        })
        return 0
    if out.exists() and not args.force:
        raise LKGError(f"{out} already exists; use --force to overwrite")
    skeleton: dict[str, Any] = {
        "schema_version": "lkg-analysis/1.0",
        "case_id": case_profile.get("case_id"),
        "papers": [
            {
                "source_id": s["source_id"],
                "entities": [],
                "relations": [],
                "notes": "",
            }
            for s in sources
        ],
        "alignments": [],
        "queries": [],
        "uncertainties": [],
        "conflicts": [],
        "change_log": [
            {"at": now_iso(), "event": "annotation_scaffold_created", "details": "Empty skeleton; fill from actual paper reading."}
        ],
        "notes": "",
    }
    write_json(out, skeleton)
    print_json({
        "ok": True,
        "written": str(out),
        "source_ids": [s["source_id"] for s in sources],
        "note": "This is an empty skeleton, not an answer. Fill it only after reading the papers.",
    })
    return 0


def _normalize_query_file(raw: Any) -> list[dict[str, Any]]:
    if isinstance(raw, dict):
        if "queries" in raw:
            raw = raw["queries"]
        else:
            raise LKGError("Query file must be a JSON list or an object with a 'queries' list")
    if not isinstance(raw, list):
        raise LKGError("Queries must be a list")
    out = []
    used = set()
    for i, row in enumerate(raw, 1):
        if not isinstance(row, dict):
            raise LKGError(f"Query #{i} must be an object")
        qid = str(row.get("query_id") or row.get("id") or f"Q{i}")
        if qid in used:
            raise LKGError(f"Duplicate query_id {qid!r} in the query file")
        used.add(qid)
        op = str(row.get("operation") or row.get("op") or "").casefold()
        if op not in QUERY_OPERATIONS:
            raise LKGError(
                f"Query {qid}: unknown operation {op!r}. Allowed: {', '.join(sorted(QUERY_OPERATIONS))}"
            )
        params = row.get("params") or row.get("parameters") or {}
        if not isinstance(params, dict):
            raise LKGError(f"Query {qid}: params must be an object")
        out.append({
            "query_id": qid,
            "question": row.get("question") or row.get("purpose"),
            "operation": op,
            "params": params,
            "purpose": row.get("purpose"),
            "notes": row.get("notes") or row.get("note"),
        })
    return out


def _load_queries(path: str | None, graph: dict[str, Any]) -> list[dict[str, Any]]:
    if path is None:
        return list(graph.get("queries") or [])
    p = Path(path)
    if p.is_dir():
        analysis = load_analysis(p)
        return _normalize_query_file(analysis.get("queries") or [])
    obj = read_json(p)
    # An annotations file has a "queries" key alongside papers.
    if isinstance(obj, dict) and "queries" in obj:
        return _normalize_query_file(obj["queries"])
    return _normalize_query_file(obj)


def cmd_build(args: argparse.Namespace) -> int:
    report_path = Path(args.report) if args.report else None
    try:
        sources, paragraphs, case_profile = load_normalized(args.normalized)
        idx = EvidenceIndex(sources, paragraphs)
        analysis = load_analysis(args.annotations)
        previous = read_json(args.previous_graph) if args.previous_graph else None
        graph, report = build_graph(
            analysis, idx,
            source_case_id=str(case_profile.get("case_id") or graph_case_id(analysis)),
            previous_graph=previous,
            allow_empty=args.allow_empty,
        )
    except BuildError as exc:
        if report_path is not None:
            try:
                write_json(report_path, exc.report)
            except OSError:
                pass
        eprint(f"build: {exc}")
        if exc.report:
            print_json({
                "ok": False,
                "errors": exc.report.get("errors"),
                "warnings": exc.report.get("warnings"),
                "build_report": str(report_path) if report_path else None,
            })
        return 2
    except LKGError as exc:
        eprint(f"build: {exc}")
        return 1

    out = Path(args.out)
    write_json(out, graph)
    if report_path is not None:
        write_json(report_path, report)
    if args.export_dir:
        write_graph_exports(graph, args.export_dir)
    summary = {
        "ok": True,
        "case_id": graph["case_id"],
        "counts": graph["stats"],
        "warnings": report["warnings"],
        "alignment_candidates": report["alignment_candidate_count"],
        "paths": {
            "graph": str(out),
            "report": str(report_path) if report_path else None,
            "nodes_jsonl": str(Path(args.export_dir) / "nodes.jsonl") if args.export_dir else None,
            "edges_jsonl": str(Path(args.export_dir) / "edges.jsonl") if args.export_dir else None,
        },
    }
    print_json(summary)
    return 0


def cmd_query(args: argparse.Namespace) -> int:
    try:
        graph = read_json(args.graph)
        queries = _load_queries(args.queries, graph)
        if not queries:
            raise LKGError("No queries supplied. Define at least 3 actual queries in annotations/queries.")
        results = run_queries(graph, queries)
    except LKGError as exc:
        eprint(f"query: {exc}")
        return 1
    out = Path(args.out)
    write_json(out, results)
    print_json({
        "ok": True,
        "case_id": results["case_id"],
        "execution": results["execution"],
        "warnings": results["warnings"],
        "results": [
            {"query_id": r.get("query_id"), "status": r.get("status"), "answer": r.get("answer")}
            for r in results["results"]
        ],
        "query_results": str(out),
    })
    return 0


def cmd_validate(args: argparse.Namespace) -> int:
    try:
        sources, paragraphs, _ = load_normalized(args.normalized)
        idx = EvidenceIndex(sources, paragraphs)
        graph = read_json(args.graph)
        report: dict[str, Any] = {"graph": validate_graph_document(graph, idx)}
        if args.result:
            result = read_json(args.result)
            report["result"] = validate_result_document(result, idx)
        report["ok"] = all(v.get("ok") for v in report.values() if isinstance(v, dict) and "ok" in v)
        report["validated_at"] = now_iso()
    except LKGError as exc:
        eprint(f"validate: {exc}")
        return 1
    if args.report:
        write_json(args.report, report)
    print_json(report)
    return 0 if report["ok"] else 2


def cmd_finalize(args: argparse.Namespace) -> int:
    try:
        graph = read_json(args.graph)
        query_results = read_json(args.query_results) if args.query_results else None
        case_profile = _load_case_profile(args.normalized)
        extra = read_json(args.extra) if args.extra else {}
        if not isinstance(extra, dict):
            raise LKGError("result_extra.json must be a JSON object")
        result, report = finalize_result(
            graph, query_results, case_profile,
            extra=extra,
            graph_path=args.graph,
            query_path=args.query_results,
            output_dir=Path(args.out).parent,
        )
    except LKGError as exc:
        eprint(f"finalize: {exc}")
        return 1
    out = Path(args.out)
    write_json(out, result)
    if args.report:
        write_json(args.report, report)
    print_json({
        "ok": True,
        "case_id": result["case_id"],
        "status": result["status"],
        "status_zh": result["status_zh"],
        "status_reason": result["status_reason"],
        "query_count": len(result.get("queries") or []),
        "required_fields": result.get("required_fields"),
        "unresolved_fields": result.get("unresolved_fields"),
        "result": str(out),
        "report": str(args.report) if args.report else None,
    })
    return 0


def cmd_contract(args: argparse.Namespace) -> int:
    profile = _load_case_profile(args.normalized)
    print_json({
        "case_id": profile.get("case_id"),
        "output_contract": profile.get("output_contract"),
        "required_fields": profile.get("required_fields"),
        "required_fields_mode": profile.get("required_fields_mode"),
        "note": "Read the raw contract and task.md yourself. The detected fields are a checklist, not a substitute for the contract.",
    })
    return 0


def graph_case_id(analysis: dict[str, Any]) -> str:
    return str(analysis.get("case_id") or "unknown-case")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="lkg",
        description="Evidence-bound Literature Knowledge Graph toolkit (stdlib only).",
    )
    parser.add_argument("--version", action="version", version=f"lkg {util.TOOL_VERSION}")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("bootstrap", help="Normalize /input into sources and paragraph-indexed reading views.")
    p.add_argument("--input", default=_default_input(), help="Input directory (default: /input or LKG_INPUT).")
    p.add_argument("--work", default=_default_work(), help="Work directory (default: /app/work or LKG_WORK).")
    p.add_argument("--case", default=None, help="Optional case.json path (relative to --input or absolute).")
    p.add_argument("--source-map", default=None, help="Optional JSON mapping {file/source-id/doi: manifest source_id}.")
    p.set_defaults(func=cmd_bootstrap)

    p = sub.add_parser("scaffold", help="Write an empty annotations skeleton (never pre-filled answers).")
    p.add_argument("--normalized", required=True, help="<work>/normalized directory.")
    p.add_argument("--out", required=True, help="Output annotations JSON path, or directory with --split.")
    p.add_argument("--force", action="store_true", help="Overwrite an existing skeleton.")
    p.add_argument("--split", action="store_true", help="Write one file per source plus global.json (recommended for agents).")
    p.set_defaults(func=cmd_scaffold)

    p = sub.add_parser("build", help="Validate annotations, merge alignments, and build graph.json.")
    p.add_argument("--annotations", required=True, help="Annotations JSON file (or directory of JSON parts).")
    p.add_argument("--normalized", required=True, help="<work>/normalized directory.")
    p.add_argument("--out", required=True, help="Output graph.json path.")
    p.add_argument("--report", default=None, help="Output build_report.json path (recommended).")
    p.add_argument("--export-dir", default=None, help="Also write nodes.jsonl and edges.jsonl here.")
    p.add_argument("--previous-graph", default=None, help="Optional previous graph.json for stable node IDs.")
    p.add_argument("--allow-empty", action="store_true",
                   help="Build an empty graph instead of failing when no entities were annotated (for missing/unreadable material).")
    p.set_defaults(func=cmd_build)

    p = sub.add_parser("query", help="Execute defined queries against graph.json.")
    p.add_argument("--graph", required=True, help="graph.json path.")
    p.add_argument("--queries", default=None, help="Annotations/queries JSON (omit to use graph.queries).")
    p.add_argument("--out", required=True, help="Output query_results.json path.")
    p.set_defaults(func=cmd_query)

    p = sub.add_parser("validate", help="Independently validate graph.json and optionally result.json.")
    p.add_argument("--graph", required=True, help="graph.json path.")
    p.add_argument("--normalized", required=True, help="<work>/normalized directory.")
    p.add_argument("--result", default=None, help="Optional result.json path.")
    p.add_argument("--report", default=None, help="Optional validation report JSON path.")
    p.set_defaults(func=cmd_validate)

    p = sub.add_parser("finalize", help="Compose result.json from graph, queries, contract and optional extra fields.")
    p.add_argument("--graph", required=True, help="graph.json path.")
    p.add_argument("--query-results", default=None, help="query_results.json path.")
    p.add_argument("--normalized", required=True, help="<work>/normalized directory.")
    p.add_argument("--extra", default=None, help="Optional result_extra.json with contract fields and assessment.")
    p.add_argument("--out", required=True, help="Output result.json path.")
    p.add_argument("--report", default=None, help="Optional finalize_report.json path.")
    p.set_defaults(func=cmd_finalize)

    p = sub.add_parser("contract", help="Print the detected output contract/field checklist.")
    p.add_argument("--normalized", required=True, help="<work>/normalized directory.")
    p.set_defaults(func=cmd_contract)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except LKGError as exc:
        eprint(f"{args.command}: {exc}")
        return 1
    except BrokenPipeError:
        return 0


if __name__ == "__main__":
    sys.exit(main())
