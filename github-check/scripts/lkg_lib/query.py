"""Executable, read-only queries over an LKG graph."""
from __future__ import annotations

import time
from collections import Counter, defaultdict, deque
from typing import Any, Iterable, Mapping

from .schema import (
    RELATION_TYPES,
    normalize_entity_type,
    normalize_relation_type,
    normalize_scope,
)
from .util import (
    LKGError,
    compact_label,
    normalize_for_quote,
    normalize_label,
    sha256_text,
    now_iso,
    unique_preserve,
)

NOT_FOUND_LIMIT = (
    "No matching explicit evidence was found in this graph. This is NOT proof that the "
    "relation is absent from the papers: it may be unreported, outside the annotation scope, "
    "or expressed only indirectly. Check the paper text and the uncertainties/limitations ledger."
)


def _normalize_relation_filter(value: Any) -> list[str] | None:
    if value in (None, "", []):
        return None
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, (list, tuple)):
        return None
    out = []
    for item in value:
        if not isinstance(item, str):
            continue
        rel = normalize_relation_type(item)
        if rel:
            out.append(rel)
    return out or None


def _dedupe_evidence(edges: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    seen = set()
    out = []
    for edge in edges:
        for ev in edge.get("evidence") or []:
            eid = ev.get("evidence_id")
            if eid and eid in seen:
                continue
            if eid:
                seen.add(eid)
            out.append(ev)
    return out


class QueryEngine:
    def __init__(self, graph: Mapping[str, Any]):
        self.graph = graph
        self.nodes: dict[str, dict[str, Any]] = {n["id"]: n for n in graph.get("nodes") or [] if "id" in n}
        self.edges: list[dict[str, Any]] = list(graph.get("edges") or [])
        self.sources: dict[str, dict[str, Any]] = {
            str(s["source_id"]): s for s in graph.get("sources") or [] if s.get("source_id") is not None
        }
        self._label_index: dict[str, set[str]] = defaultdict(set)
        self._compact_index: dict[str, set[str]] = defaultdict(set)
        for nid, node in self.nodes.items():
            for label in [node.get("label", ""), *(node.get("aliases") or [])]:
                norm = normalize_label(label)
                if norm:
                    self._label_index[norm].add(nid)
                comp = compact_label(label)
                if comp:
                    self._compact_index[comp].add(nid)
        self._edge_by_id = {e["id"]: e for e in self.edges if e.get("id")}
        self._edges_by_node: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for e in self.edges:
            if e.get("subject") in self.nodes:
                self._edges_by_node[e["subject"]].append(e)
            if e.get("object") in self.nodes and e["object"] != e.get("subject"):
                self._edges_by_node[e["object"]].append(e)
        self._invalid_edges = [e for e in self.edges if e.get("subject") not in self.nodes or e.get("object") not in self.nodes]

    # -- node lookup ------------------------------------------------------
    def resolve_node(self, ref: Any) -> tuple[list[str], str]:
        """Return (candidate IDs, match method)."""
        if ref in (None, ""):
            return [], "missing"
        if isinstance(ref, dict):
            if ref.get("id") in self.nodes:
                return [str(ref["id"])], "node_id"
            if "source_id" in ref and "local_id" in ref:
                ref = f"{ref['source_id']}:{ref['local_id']}"
            else:
                ref = ref.get("label") or ref.get("name") or ref.get("id")
        ref_s = str(ref)
        if ref_s in self.nodes:
            return [ref_s], "node_id"
        norm = normalize_label(ref_s)
        candidates = sorted(self._label_index.get(norm, set()))
        if candidates:
            return candidates, "label_or_alias"
        comp = compact_label(ref_s)
        candidates = sorted(self._compact_index.get(comp, set()))
        if candidates:
            return candidates, "compact_label_or_alias"
        return [], "not_found"

    def _resolved_or_problem(self, ref: Any, role: str) -> tuple[str | None, dict[str, Any] | None]:
        candidates, how = self.resolve_node(ref)
        if len(candidates) == 1:
            return candidates[0], None
        if not candidates:
            return None, {
                "status": "not_found",
                "answer": f"No node matches {role} {ref!r}. Use the exact node label or node id from graph.json.",
                "node_matches": [],
                "limitations": [NOT_FOUND_LIMIT],
            }
        if len(candidates) > 1:
            return None, {
                "status": "ambiguous",
                "answer": (
                    f"{role} {ref!r} matches {len(candidates)} nodes. Use an explicit node id: "
                    + ", ".join(candidates[:10])
                ),
                "node_matches": candidates,
                "limitations": [
                    "The same label can denote different objects. No merge was inferred by the query engine; "
                    "choose the intended node id or add an evidence-backed alignment."
                ],
            }
        return None, None

    def _node_brief(self, nid: str) -> dict[str, Any]:
        n = self.nodes.get(nid, {})
        return {
            "id": n.get("id"),
            "label": n.get("label"),
            "type": n.get("type"),
            "scope": n.get("scope"),
            "source_ids": n.get("source_ids"),
            "merged": n.get("merged"),
        }

    def _node_full(self, nid: str) -> dict[str, Any] | None:
        return self.nodes.get(nid)

    def _subgraph(self, node_ids: Iterable[str], edges: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
        ids = unique_preserve([nid for nid in node_ids if nid in self.nodes])
        edge_objs = []
        seen = set()
        for e in edges:
            eid = e.get("id")
            if eid in seen:
                continue
            seen.add(eid)
            edge_objs.append(dict(e))
        return {"nodes": [self._node_full(nid) for nid in ids], "edges": edge_objs}

    def _edge_line(self, e: Mapping[str, Any]) -> str:
        cond = e.get("conditions")
        cond_s = ""
        if cond not in (None, "", {}, []):
            cond_s = f" [condition: {cond}]"
        return (
            f"{e.get('subject_label')} --{e.get('type')}--> {e.get('object_label')} "
            f"(paper={e.get('source_id')}; status={e.get('status')}; attribution={e.get('attribution')}){cond_s}"
        )

    def _check_source_filter(self, params: Mapping[str, Any]) -> tuple[str | None, str | None]:
        sid = params.get("source_id") or params.get("paper_id")
        if sid in (None, ""):
            return None, None
        sid = str(sid)
        if sid not in self.sources:
            return None, f"Unknown source_id {sid!r}; known sources: {', '.join(sorted(self.sources))}"
        return sid, None

    def _edge_matches_relation(self, edge: Mapping[str, Any], rel_filter: list[str] | None) -> bool:
        return not rel_filter or edge.get("type") in rel_filter

    def _incident_edges(
        self,
        nid: str,
        *,
        direction: str = "both",
        rel_filter: list[str] | None = None,
        source_id: str | None = None,
        attribution: list[str] | None = None,
        status: list[str] | None = None,
    ) -> list[tuple[dict[str, Any], str]]:
        """Return (edge, other_node) pairs respecting edge direction semantics."""
        out: list[tuple[dict[str, Any], str]] = []
        seen_edge = set()
        for e in self._edges_by_node.get(nid, []):
            if e.get("id") in seen_edge:
                continue
            if not self._edge_matches_relation(e, rel_filter):
                continue
            if source_id and e.get("source_id") != source_id:
                continue
            if attribution and e.get("attribution") not in attribution:
                continue
            if status and e.get("status") not in status:
                continue
            symmetric = e.get("direction") == "symmetric"
            subj, obj = e.get("subject"), e.get("object")
            other = None
            if direction == "out":
                if subj == nid:
                    other = obj
                elif symmetric and obj == nid:
                    other = subj
            elif direction == "in":
                if obj == nid:
                    other = subj
                elif symmetric and subj == nid:
                    other = obj
            else:  # both
                other = obj if subj == nid else subj
            if other and other in self.nodes:
                out.append((e, other))
                seen_edge.add(e.get("id"))
        return out

    # -- query implementations -------------------------------------------
    def op_find_nodes(self, params: Mapping[str, Any]) -> dict[str, Any]:
        text = params.get("text", params.get("query", params.get("label", "")))
        type_filter = params.get("type")
        scope_filter = params.get("scope")
        source_id, err = self._check_source_filter(params)
        if err:
            return {"status": "error", "answer": err}
        type_norm = None
        if type_filter not in (None, ""):
            type_norm, _ = normalize_entity_type(type_filter)
            if type_norm is None:
                return {"status": "error", "answer": f"Unknown entity type {type_filter!r}"}
        scope_norm = None
        if scope_filter not in (None, ""):
            scope_norm = normalize_scope(scope_filter)
            if scope_norm is None:
                return {"status": "error", "answer": f"Unknown scope {scope_filter!r}; use concept or instance"}
        qtokens = normalize_label(text).split()
        qcompact = compact_label(text)
        matches = []
        for nid, node in self.nodes.items():
            if type_norm and node.get("type") != type_norm:
                continue
            if scope_norm and node.get("scope") != scope_norm:
                continue
            if source_id and source_id not in (node.get("source_ids") or []):
                continue
            if text not in (None, ""):
                hay = " ".join([node.get("label", ""), *(node.get("aliases") or []), nid])
                hnorm = normalize_label(hay)
                hcomp = compact_label(hay)
                ok = all(tok in hnorm for tok in qtokens) or (qcompact and qcompact in hcomp)
                if not ok:
                    continue
            matches.append(node)
        limit = params.get("limit")
        try:
            limit_int = max(1, min(int(limit), 200)) if limit not in (None, "") else 50
        except (TypeError, ValueError):
            limit_int = 50
        limited = matches[:limit_int]
        if not matches:
            return {
                "status": "not_found",
                "answer": "No node matches the given name/filter.",
                "nodes": [],
                "node_matches": [],
                "limitations": [
                    "Name search uses labels/aliases (and compact punctuation variants). "
                    "Try a shorter substring or inspect graph.json nodes directly."
                ],
            }
        return {
            "status": "answered",
            "answer": f"{len(matches)} node(s) matched; showing {len(limited)}.",
            "nodes": limited,
            "node_matches": [n["id"] for n in matches],
            "note": "Substring matching can return more than one object; use an explicit node id for exact follow-up.",
        }

    def op_node_evidence(self, params: Mapping[str, Any]) -> dict[str, Any]:
        ref = params.get("node", params.get("node_id", params.get("id")))
        nid, problem = self._resolved_or_problem(ref, "node")
        if problem:
            return problem
        node = self.nodes[nid]
        return {
            "status": "answered",
            "answer": f"{len(node.get('evidence') or [])} evidence item(s) for node {node.get('label')!r}.",
            "node": node,
            "evidence": node.get("evidence") or [],
        }

    def op_get_edges(self, params: Mapping[str, Any]) -> dict[str, Any]:
        source_id, err = self._check_source_filter(params)
        if err:
            return {"status": "error", "answer": err}
        rel_filter = _normalize_relation_filter(params.get("relation", params.get("types", params.get("type"))))
        attribution_raw = params.get("attribution") or params.get("attributions")
        attribution = None
        if attribution_raw not in (None, "", []):
            attribution = [str(x) for x in (attribution_raw if isinstance(attribution_raw, list) else [attribution_raw])]
        status_raw = params.get("status") or params.get("statuses")
        status_filter = None
        if status_raw not in (None, "", []):
            status_filter = [str(x) for x in (status_raw if isinstance(status_raw, list) else [status_raw])]
        subject_ref = params.get("subject")
        object_ref = params.get("object")
        node_ref = params.get("node")
        direction = str(params.get("direction") or "both").casefold()
        if direction not in ("both", "out", "in"):
            return {"status": "error", "answer": "direction must be one of both/out/in"}
        subject_id = object_id = None
        if subject_ref not in (None, ""):
            subject_id, problem = self._resolved_or_problem(subject_ref, "subject")
            if problem:
                return problem
        if object_ref not in (None, ""):
            object_id, problem = self._resolved_or_problem(object_ref, "object")
            if problem:
                return problem
        node_id = None
        if node_ref not in (None, ""):
            node_id, problem = self._resolved_or_problem(node_ref, "node")
            if problem:
                return problem
        matched = []
        for e in self.edges:
            if source_id and e.get("source_id") != source_id:
                continue
            if not self._edge_matches_relation(e, rel_filter):
                continue
            if attribution and e.get("attribution") not in attribution:
                continue
            if status_filter and e.get("status") not in status_filter:
                continue
            if subject_id is not None and e.get("subject") != subject_id:
                continue
            if object_id is not None and e.get("object") != object_id:
                continue
            if node_id is not None:
                symmetric = e.get("direction") == "symmetric"
                if direction == "out":
                    ok = e.get("subject") == node_id or (symmetric and e.get("object") == node_id)
                elif direction == "in":
                    ok = e.get("object") == node_id or (symmetric and e.get("subject") == node_id)
                else:
                    ok = node_id in (e.get("subject"), e.get("object"))
                if not ok:
                    continue
            matched.append(e)
        if not matched:
            return {
                "status": "not_found",
                "answer": "No graph edge matches the requested endpoint/relation/filters.",
                "edges": [],
                "nodes": [],
                "limitations": [NOT_FOUND_LIMIT],
            }
        lines = [self._edge_line(e) for e in matched[:8]]
        more = f" (+{len(matched) - 8} more)" if len(matched) > 8 else ""
        node_ids = []
        for e in matched:
            node_ids.extend([e["subject"], e["object"]])
        return {
            "status": "answered",
            "answer": f"{len(matched)} edge(s) found: " + "; ".join(lines) + more,
            "edges": matched,
            "nodes": [self._node_full(n) for n in unique_preserve(node_ids)],
            "evidence": _dedupe_evidence(matched),
        }

    def op_neighbors(self, params: Mapping[str, Any]) -> dict[str, Any]:
        ref = params.get("node", params.get("node_id", params.get("id")))
        nid, problem = self._resolved_or_problem(ref, "node")
        if problem:
            return problem
        source_id, err = self._check_source_filter(params)
        if err:
            return {"status": "error", "answer": err}
        depth = params.get("depth", 1)
        try:
            depth = max(1, min(int(depth), 3))
        except (TypeError, ValueError):
            return {"status": "error", "answer": "depth must be an integer from 1 to 3"}
        direction = str(params.get("direction") or "both").casefold()
        if direction not in ("both", "out", "in"):
            return {"status": "error", "answer": "direction must be one of both/out/in"}
        rel_filter = _normalize_relation_filter(params.get("relation_types", params.get("relation")))
        cross_source = bool(params.get("cross_source", False)) if depth > 1 else bool(params.get("cross_source", False))
        visited_nodes = {nid}
        visited_edges: dict[str, dict[str, Any]] = {}
        # state = (node, pinned_source, depth); when cross_source=False each
        # walk stays inside one paper, even if the seed node is a merged concept.
        queue = deque([(nid, source_id, 0)])
        seen_states = {(nid, source_id, 0)}
        while queue:
            cur, pinned, d = queue.popleft()
            if d >= depth:
                continue
            for e, other in self._incident_edges(
                cur, direction=direction, rel_filter=rel_filter, source_id=source_id
            ):
                if not cross_source:
                    if pinned and e.get("source_id") != pinned:
                        continue
                    new_pinned = pinned or e.get("source_id")
                else:
                    new_pinned = None
                if source_id and e.get("source_id") != source_id:
                    continue
                visited_nodes.add(other)
                visited_edges[e["id"]] = e
                state = (other, new_pinned, d + 1)
                if state not in seen_states and d + 1 < depth:
                    seen_states.add(state)
                    queue.append(state)
        if not visited_edges:
            return {
                "status": "not_found",
                "answer": f"Node {self.nodes[nid].get('label')!r} has no matching neighbors under these filters.",
                "nodes": [self._node_full(n) for n in sorted(visited_nodes)],
                "edges": [],
                "limitations": [NOT_FOUND_LIMIT],
            }
        return {
            "status": "answered",
            "answer": (
                f"Neighborhood depth {depth} around {self.nodes[nid].get('label')!r}: "
                f"{len(visited_nodes)} node(s), {len(visited_edges)} edge(s)."
                + ("" if cross_source else " Paths are source-consistent by default.")
            ),
            "properties": {"depth": depth, "cross_source": cross_source, "source_id": source_id},
            "nodes": [self._node_full(n) for n in sorted(visited_nodes)],
            "edges": list(visited_edges.values()),
            "evidence": _dedupe_evidence(visited_edges.values()),
            "limitations": ([] if cross_source else [
                "Cross-source traversal is disabled by default. Edges returned from multiple papers remain separate paper-local claims."
            ]),
        }

    def _find_paths(
        self,
        start: str,
        goal: str,
        *,
        max_hops: int,
        rel_filter: list[str] | None,
        source_id: str | None,
        cross_source: bool,
        max_paths: int = 25,
    ) -> list[dict[str, Any]]:
        paths: list[dict[str, Any]] = []
        if start == goal:
            return []
        stack: list[tuple[str, str | None, list[str], list[str], list[str]]] = [
            (start, None, [start], [], [])  # node, pinned source, node path, edge path, source path
        ]
        while stack and len(paths) < max_paths:
            cur, pinned, node_path, edge_path, source_path = stack.pop()
            if len(edge_path) >= max_hops:
                continue
            for e, other in self._incident_edges(cur, direction="out", rel_filter=rel_filter, source_id=source_id):
                esid = e.get("source_id")
                if not cross_source:
                    if pinned and esid != pinned:
                        continue
                    new_pinned = pinned or esid
                else:
                    new_pinned = None
                if other in node_path:
                    continue
                new_nodes = node_path + [other]
                new_edges = edge_path + [e["id"]]
                new_sources = source_path + [esid]
                if other == goal:
                    paths.append({
                        "nodes": new_nodes,
                        "edges": new_edges,
                        "hops": len(new_edges),
                        "source_ids": unique_preserve(new_sources),
                        "cross_source": len(set(new_sources)) > 1,
                    })
                    if len(paths) >= max_paths:
                        break
                else:
                    stack.append((other, new_pinned, new_nodes, new_edges, new_sources))
        paths.sort(key=lambda p: (p["hops"], p["edges"]))
        return paths

    def _expand_paths(self, paths: list[dict[str, Any]]) -> dict[str, Any]:
        node_ids = []
        edge_objs = []
        for p in paths:
            node_ids.extend(p["nodes"])
            for eid in p["edges"]:
                if eid in self._edge_by_id:
                    edge_objs.append(self._edge_by_id[eid])
        return self._subgraph(node_ids, edge_objs)

    def op_paths(self, params: Mapping[str, Any]) -> dict[str, Any]:
        start_ref = params.get("from", params.get("start", params.get("subject")))
        goal_ref = params.get("to", params.get("end", params.get("object")))
        start, problem = self._resolved_or_problem(start_ref, "from")
        if problem:
            return problem
        goal, problem = self._resolved_or_problem(goal_ref, "to")
        if problem:
            return problem
        max_hops = params.get("max_hops", 3)
        try:
            max_hops = max(1, min(int(max_hops), 5))
        except (TypeError, ValueError):
            return {"status": "error", "answer": "max_hops must be an integer from 1 to 5"}
        source_id, err = self._check_source_filter(params)
        if err:
            return {"status": "error", "answer": err}
        rel_filter = _normalize_relation_filter(params.get("relation_types", params.get("relation")))
        cross_source = bool(params.get("cross_source", False))
        paths = self._find_paths(
            start, goal, max_hops=max_hops, rel_filter=rel_filter, source_id=source_id,
            cross_source=cross_source,
        )
        if not paths:
            return {
                "status": "not_found",
                "answer": (
                    f"No path from {self.nodes[start].get('label')!r} to {self.nodes[goal].get('label')!r} "
                    f"within {max_hops} hop(s) using the requested constraints."
                ),
                "nodes": [self._node_full(start), self._node_full(goal)],
                "edges": [],
                "paths": [],
                "limitations": [
                    NOT_FOUND_LIMIT,
                    (
                        "Cross-source path traversal is disabled by default; a relation between two papers "
                        "through a merged concept is not a cross-paper assertion."
                        if not cross_source else "Cross-source paths are synthesis-level graph paths, not direct paper claims."
                    ),
                ],
                "properties": {"cross_source": cross_source, "source_id": source_id},
            }
        sub = self._expand_paths(paths)
        return {
            "status": "answered",
            "answer": f"{len(paths)} path(s) found (max_hops={max_hops}, cross_source={cross_source}).",
            "nodes": sub["nodes"],
            "edges": sub["edges"],
            "paths": paths,
            "evidence": _dedupe_evidence(sub["edges"]),
            "properties": {"cross_source": cross_source, "source_id": source_id},
            "limitations": ([] if cross_source else [
                "Paths are source-consistent: every edge in a returned path belongs to the same paper."
            ]),
        }

    def op_relation_check(self, params: Mapping[str, Any]) -> dict[str, Any]:
        start_ref = params.get("from", params.get("subject", params.get("a")))
        goal_ref = params.get("to", params.get("object", params.get("b")))
        start, problem = self._resolved_or_problem(start_ref, "from")
        if problem:
            return problem
        goal, problem = self._resolved_or_problem(goal_ref, "to")
        if problem:
            return problem
        source_id, err = self._check_source_filter(params)
        if err:
            return {"status": "error", "answer": err}
        rel_filter = _normalize_relation_filter(params.get("relation", params.get("types", params.get("type"))))
        max_hops = params.get("max_hops", 1)
        try:
            max_hops = max(1, min(int(max_hops), 5))
        except (TypeError, ValueError):
            return {"status": "error", "answer": "max_hops must be an integer from 1 to 5"}
        cross_source = bool(params.get("cross_source", False))
        direct = []
        for e in self.edges:
            if source_id and e.get("source_id") != source_id:
                continue
            if not self._edge_matches_relation(e, rel_filter):
                continue
            symmetric = e.get("direction") == "symmetric"
            if e.get("subject") == start and e.get("object") == goal:
                direct.append(e)
            elif symmetric and e.get("subject") == goal and e.get("object") == start:
                direct.append(e)
        indirect_paths: list[dict[str, Any]] = []
        if max_hops > 1:
            paths = self._find_paths(
                start, goal, max_hops=max_hops, rel_filter=rel_filter, source_id=source_id,
                cross_source=cross_source,
            )
            indirect_paths = [p for p in paths if p["hops"] > 1]
        if not direct and not indirect_paths:
            return {
                "status": "not_found",
                "answer": (
                    f"No direct edge and no qualifying path explain {self.nodes[start].get('label')!r} -> "
                    f"{self.nodes[goal].get('label')!r} under the requested constraints."
                ),
                "direct_edges": [],
                "indirect_paths": [],
                "nodes": [self._node_full(start), self._node_full(goal)],
                "edges": [],
                "limitations": [NOT_FOUND_LIMIT],
                "properties": {"cross_source": cross_source, "source_id": source_id},
            }
        sub_edges = list(direct)
        for p in indirect_paths:
            for eid in p["edges"]:
                if eid in self._edge_by_id:
                    sub_edges.append(self._edge_by_id[eid])
        sub = self._subgraph(
            [start, goal] + [x for p in indirect_paths for x in p["nodes"]],
            sub_edges,
        )
        if direct:
            parts = [self._edge_line(e) for e in direct[:5]]
            if indirect_paths:
                answer = (
                    f"Direct explicit edge(s) exist: " + "; ".join(parts)
                    + f". Additionally, {len(indirect_paths)} indirect path(s) of >1 hop exist; "
                    "do not present an indirect path as a direct claim."
                )
            else:
                answer = "Direct explicit edge(s) exist: " + "; ".join(parts)
            status = "answered"
        else:
            answer = (
                f"No direct edge. {len(indirect_paths)} indirect path(s) of >1 hop exist; "
                "these are graph paths, not an explicit assertion."
            )
            status = "answered"
        return {
            "status": status,
            "answer": answer,
            "direct_edges": direct,
            "indirect_paths": indirect_paths,
            "nodes": sub["nodes"],
            "edges": sub["edges"],
            "evidence": _dedupe_evidence(sub["edges"]),
            "properties": {"cross_source": cross_source, "source_id": source_id},
            "limitations": (
                [] if direct else [
                    "No direct edge was found; indirect paths must not be reported as a direct scientific relationship."
                ]
            ),
        }

    def op_source_summary(self, params: Mapping[str, Any]) -> dict[str, Any]:
        sid = params.get("source_id") or params.get("paper_id")
        if sid in (None, ""):
            return {"status": "error", "answer": "source_summary requires params.source_id"}
        sid = str(sid)
        if sid not in self.sources:
            return {"status": "not_found", "answer": f"Unknown source_id {sid!r}", "limitations": []}
        source = self.sources[sid]
        source_nodes = [n for n in self.nodes.values() if sid in (n.get("source_ids") or [])]
        source_edges = [e for e in self.edges if e.get("source_id") == sid]
        source_excluded = [e for e in self.graph.get("excluded_relations") or [] if e.get("source_id") == sid]
        return {
            "status": "answered",
            "answer": (
                f"Source {sid}: {source.get('paragraph_count')} paragraph(s), "
                f"{len(source_nodes)} node(s) touching this source, {len(source_edges)} edge(s), "
                f"{len(source_excluded)} excluded relation(s)."
            ),
            "source": source,
            "nodes": [self._node_brief(n["id"]) for n in source_nodes],
            "edges": source_edges,
            "excluded_relations": source_excluded,
            "evidence": _dedupe_evidence(source_edges),
        }

    def op_relation_types(self, params: Mapping[str, Any]) -> dict[str, Any]:
        defined = self.graph.get("relation_types")
        if not isinstance(defined, dict):
            defined = RELATION_TYPES
        used = sorted({e.get("type") for e in self.edges if e.get("type")} |
                      {e.get("type") for e in self.graph.get("excluded_relations") or [] if e.get("type")})
        return {
            "status": "answered",
            "answer": f"{len(defined)} relation type(s) defined; {len(used)} used in this graph.",
            "relation_types": defined,
            "used_in_graph": used,
        }

    def op_stats(self, params: Mapping[str, Any]) -> dict[str, Any]:
        return {
            "status": "answered",
            "answer": (
                f"Graph: {len(self.nodes)} node(s), {len(self.edges)} edge(s), "
                f"{len(self.sources)} source(s)."
            ),
            "stats": self.graph.get("stats"),
            "policy": self.graph.get("policy"),
        }

    def op_unsupported(self, params: Mapping[str, Any]) -> dict[str, Any]:
        reason = params.get("reason") or params.get("description") or (
            "This question is not answerable from the inspected materials or the current graph."
        )
        return {
            "status": "not_found",
            "answer": reason,
            "unsupported": True,
            "limitations": [NOT_FOUND_LIMIT],
        }

    def execute(self, spec: Mapping[str, Any]) -> dict[str, Any]:
        op = str(spec.get("operation") or "").casefold()
        params = spec.get("params") if isinstance(spec.get("params"), dict) else {}
        started = time.perf_counter()
        result: dict[str, Any]
        try:
            if op == "find_nodes":
                result = self.op_find_nodes(params)
            elif op == "node_evidence":
                result = self.op_node_evidence(params)
            elif op == "get_edges":
                result = self.op_get_edges(params)
            elif op == "neighbors":
                result = self.op_neighbors(params)
            elif op == "paths":
                result = self.op_paths(params)
            elif op == "relation_check":
                result = self.op_relation_check(params)
            elif op == "source_summary":
                result = self.op_source_summary(params)
            elif op == "relation_types":
                result = self.op_relation_types(params)
            elif op == "stats":
                result = self.op_stats(params)
            elif op == "unsupported":
                result = self.op_unsupported(params)
            else:
                result = {
                    "status": "error",
                    "answer": f"Unknown operation {spec.get('operation')!r}. Allowed: "
                              "find_nodes, node_evidence, get_edges, neighbors, paths, relation_check, "
                              "source_summary, relation_types, stats, unsupported.",
                }
        except Exception as exc:  # keep one bad query from killing the whole bundle
            result = {
                "status": "error",
                "answer": f"Query execution failed: {type(exc).__name__}: {exc}",
            }
        result = {
            "query_id": spec.get("query_id"),
            "question": spec.get("question") or spec.get("purpose"),
            "operation": spec.get("operation"),
            "params": params,
            **result,
        }
        result.setdefault("limitations", [])
        result["elapsed_ms"] = round((time.perf_counter() - started) * 1000, 2)
        return result


def run_queries(graph: Mapping[str, Any], queries: list[Mapping[str, Any]]) -> dict[str, Any]:
    engine = QueryEngine(graph)
    results = [engine.execute(q) for q in queries]
    counts = Counter(r.get("status") for r in results)
    warnings = []
    if len(results) < 3:
        warnings.append("Fewer than 3 queries were executed; the task requires at least 3 actual queries.")
    if counts.get("error"):
        warnings.append(f"{counts['error']} query/queries ended with an execution error.")
    if counts.get("ambiguous"):
        warnings.append(f"{counts['ambiguous']} query/queries matched multiple nodes; use explicit node ids.")
    graph_hash = sha256_text(
        __import__("json").dumps(graph, ensure_ascii=False, sort_keys=True, default=str)
    )
    return {
        "schema_version": "lkg-query-results/1.0",
        "generated_at": now_iso(),
        "case_id": graph.get("case_id"),
        "graph_sha256": graph_hash,
        "execution": {
            "query_count": len(results),
            "status_counts": dict(counts),
            "default_path_policy": "source-consistent unless params.cross_source=true",
        },
        "results": results,
        "warnings": warnings,
    }
