"""Validation of annotations and source-bound evidence.

The Agent writes semantic annotations (entities, relations, alignments,
queries).  This module checks every structural rule that can be checked without
guessing semantics: controlled vocabularies, endpoint existence, local IDs,
evidence paragraph IDs and verbatim quotes.

Semantic truth (does the evidence really support this edge?) remains the
Agent's responsibility and is surfaced for human review by the graph export.
"""
from __future__ import annotations

import json
import re
from collections import defaultdict
from pathlib import Path
from typing import Any, Iterable, Mapping

from .util import (
    ANALYSIS_SCHEMA,
    LKGError,
    BuildError,
    normalize_for_quote,
    normalize_label,
    normalize_ws,
    read_json,
    read_jsonl,
    sha256_text,
    unique_preserve,
    now_iso,
)

ENTITY_TYPES = {
    "researcher": "A person/author/cited researcher.",
    "material": "A material, sample, substance, cell line, reagent, or device.",
    "method": "A method, assay, algorithm, technique, tool, or procedure.",
    "task": "A task, benchmark, question, or evaluation setup.",
    "metric": "A metric, measurement, or evaluation criterion.",
    "conclusion": "A study-specific finding or claim.",
    "dataset": "A dataset or data resource.",
    "model": "A model (computational, statistical, or animal/experimental model).",
    "organism": "An organism or species.",
    "gene_protein": "A gene, protein, or other molecular entity.",
    "disease": "A disease or disorder.",
    "other": "Another scientific object; describe it in notes.",
}
ENTITY_TYPE_ALIASES = {
    "author": "researcher", "person": "researcher", "people": "researcher", "researchers": "researcher",
    "sample": "material", "substance": "material", "materials": "material", "reagent": "material",
    "technique": "method", "assay": "method", "algorithm": "method", "tool": "method", "methods": "method",
    "benchmark": "task", "tasks": "task",
    "measure": "metric", "measurement": "metric", "metrics": "metric", "evaluation_metric": "metric",
    "finding": "conclusion", "claim": "conclusion", "result_conclusion": "conclusion", "conclusions": "conclusion",
    "data": "dataset", "datasets": "dataset",
    "architecture": "model", "models": "model",
    "species": "organism", "organisms": "organism",
    "gene": "gene_protein", "protein": "gene_protein", "gene/protein": "gene_protein", "genes": "gene_protein",
    "diseases": "disease",
}
SCOPES = {"concept", "instance"}
SCOPE_ALIASES = {"type": "concept", "class": "concept", "generic": "concept",
                 "specific": "instance", "individual": "instance", "particular": "instance"}

# Symmetric relations are still represented with an explicit subject and
# object.  "symmetric" means the relation can be traversed in either direction
# during path queries.
RELATION_TYPES: dict[str, dict[str, Any]] = {
    "USES": {"symmetric": False, "description": "The subject uses the object (method, material, dataset, tool, model, or task)."},
    "MEASURES": {"symmetric": False, "description": "The subject measures, evaluates, or reports the object as a metric."},
    "EVALUATES": {"symmetric": False, "description": "The subject evaluates or benchmarks the object."},
    "COMPARES_WITH": {"symmetric": True, "description": "The source explicitly compares the subject with the object."},
    "OUTPERFORMS": {"symmetric": False, "description": "The subject performs better than the object under the stated condition."},
    "IMPROVES": {"symmetric": False, "description": "The subject improves the object or a stated outcome."},
    "REDUCES": {"symmetric": False, "description": "The subject reduces the object or a measured outcome."},
    "INCREASES": {"symmetric": False, "description": "The subject increases the object or a measured outcome."},
    "INHIBITS": {"symmetric": False, "description": "The subject inhibits the object."},
    "ACTIVATES": {"symmetric": False, "description": "The subject activates the object."},
    "TARGETS": {"symmetric": False, "description": "The subject targets the object."},
    "TREATS": {"symmetric": False, "description": "The subject treats the object."},
    "PREDICTS": {"symmetric": False, "description": "The subject predicts the object."},
    "APPLIES_TO": {"symmetric": False, "description": "The subject method, model, or finding applies to the object task, material, population, or condition."},
    "ASSOCIATED_WITH": {"symmetric": True, "description": "An explicitly reported association; not causation unless the source says so."},
    "SUPPORTS": {"symmetric": False, "description": "A finding/claim supports a conclusion."},
    "CONTRADICTS": {"symmetric": True, "description": "The source explicitly states a contradiction or conflicting result."},
    "INSTANCE_OF": {"symmetric": False, "description": "A paper-local instance is an instance of a concept/class."},
    "PART_OF": {"symmetric": False, "description": "The subject is a part of the object."},
    "PRODUCES": {"symmetric": False, "description": "The subject produces the object (e.g., a process produces a product)."},
    "CHARACTERIZES": {"symmetric": False, "description": "The subject characterizes or assesses the object."},
    "REPORTS": {"symmetric": False, "description": "The subject reports the object (e.g., a study reports a metric or finding)."},
    "HAS_CONDITION": {"symmetric": False, "description": "The subject is associated with the object as an explicit experimental condition."},
}

ATTRIBUTIONS = {
    "this_paper": "The authors of this paper assert the relation as their own claim/finding.",
    "cited": "The authors attribute the relation to another work or other researchers.",
    "background": "The relation is presented as background or a general statement, not a result of this study.",
    "hypothesis": "The relation is stated as a hypothesis, speculation, or proposed explanation.",
    "unknown": "The source does not make the attribution clear.",
}
ATTRIBUTION_ALIASES = {
    "author": "this_paper", "authors": "this_paper", "own": "this_paper", "this": "this_paper",
    "direct": "this_paper", "current": "this_paper", "this_paper": "this_paper",
    "reported": "cited", "previous": "cited", "prior": "cited", "other": "cited", "cited": "cited",
    "background": "background",
    "speculative": "hypothesis", "hypothesis": "hypothesis",
    "unclear": "unknown", "unknown": "unknown",
}
STRENGTHS = {
    "explicit": "The sentence/paragraph explicitly states the relation (the only strength admitted as an edge).",
    "indirect": "The relation is inferred from text rather than stated; kept out of the graph edges.",
    "cooccurrence": "The two entities merely occur in the same/neighbouring text; kept out of the graph edges.",
}
STRENGTH_ALIASES = {"direct": "explicit", "explicit": "explicit", "stated": "explicit",
                    "inferred": "indirect", "indirect": "indirect",
                    "co-occurrence": "cooccurrence", "cooccurrence": "cooccurrence",
                    "co_occurrence": "cooccurrence"}
HEDGES = {"none", "hedged", "speculative", "counterfactual"}
HEDGE_ALIASES = {"no": "none", "none": "none", "not_hedged": "none", "may": "hedged", "possibly": "hedged",
                 "hedged": "hedged", "speculative": "speculative", "hypothesis": "hypothesis",
                 "counterfactual": "counterfactual"}
CONFIDENCES = {"high", "medium", "low"}
UNCERTAINTY_TYPES = {
    "not_reported": "The inspected material does not report the item; state the search boundary.",
    "cannot_determine": "The material is ambiguous or insufficient; do not turn it into a fact.",
    "ambiguous": "More than one interpretation or referent is possible.",
    "conflict": "Sources or passages conflict.",
    "unresolved_identity": "It is unclear whether two names denote the same object.",
    "no_direct_evidence": "Only cooccurrence/association/indirect support exists.",
    "input_missing": "A required input file or material is missing.",
    "parse_failure": "Input could not be parsed or inspected.",
    "other": "Another limitation; explain it.",
}
CONFLICT_STATUS = {"unresolved", "resolved", "scope_difference", "not_a_conflict"}
QUERY_OPERATIONS = {
    "find_nodes", "node_evidence", "get_edges", "neighbors", "paths",
    "relation_check", "source_summary", "relation_types", "stats", "unsupported",
}
ALIGNMENT_BASIS = {
    "exact_name", "shared_alias", "abbreviation_definition", "alias_definition",
    "shared_identifier", "explicit_identity_in_text", "manual_review",
    "same_name_different_object", "different_scope", "different_identifiers",
    "context_conflict", "insufficient_evidence", "ambiguous_alias",
    "possible_identity", "other",
}
MERGE_BASIS = {
    "exact_name", "shared_alias", "abbreviation_definition", "alias_definition",
    "shared_identifier", "explicit_identity_in_text", "manual_review", "other",
}
NON_MERGE_BASIS = {
    "same_name_different_object", "different_scope", "different_identifiers",
    "context_conflict", "insufficient_evidence", "ambiguous_alias",
    "possible_identity", "other",
}
_EVIDENCE_ID_RE = re.compile(r"^ev:[0-9a-f]{12}$")


def normalize_relation_type(value: Any) -> str:
    s = normalize_ws(value or "").upper().replace(" ", "_").replace("-", "_")
    s = re.sub(r"[^A-Z0-9_]", "", s)
    return s


def normalize_entity_type(value: Any) -> tuple[str | None, str | None]:
    raw = normalize_ws(value or "").casefold().replace(" ", "_")
    if not raw:
        return None, None
    mapped = ENTITY_TYPE_ALIASES.get(raw, raw)
    if mapped in ENTITY_TYPES:
        return mapped, raw
    return None, raw


def normalize_scope(value: Any) -> str | None:
    s = normalize_ws(value or "").casefold().replace(" ", "_")
    return SCOPE_ALIASES.get(s, s if s in SCOPES else None)


def normalize_attribution(value: Any) -> str | None:
    s = normalize_ws(value or "").casefold().replace(" ", "_").replace("-", "_")
    return ATTRIBUTION_ALIASES.get(s, s if s in ATTRIBUTIONS else None)


def normalize_strength(value: Any) -> str | None:
    s = normalize_ws(value or "").casefold().replace(" ", "_")
    return STRENGTH_ALIASES.get(s, s if s in STRENGTHS else None)


def normalize_hedge(value: Any) -> str | None:
    s = normalize_ws(value or "").casefold().replace(" ", "_")
    return HEDGE_ALIASES.get(s, s if s in HEDGES else None)


# ---------------------------------------------------------------------------
# Evidence index
# ---------------------------------------------------------------------------

class EvidenceIndex:
    def __init__(self, sources: list[dict[str, Any]], paragraphs: list[dict[str, Any]]):
        self.sources = {str(s["source_id"]): s for s in sources}
        self.paragraphs: dict[tuple[str, str], dict[str, Any]] = {}
        self.by_source: dict[str, dict[str, dict[str, Any]]] = {}
        for p in paragraphs:
            key = (str(p["source_id"]), str(p["paragraph_id"]))
            self.paragraphs[key] = p
            self.by_source.setdefault(key[0], {})[key[1]] = p

    def validate(self, ev: Any, *, context_source: str | None = None, where: str = "evidence") -> dict[str, Any]:
        if not isinstance(ev, Mapping):
            raise LKGError(f"{where}: evidence must be an object with paragraph_id and quote")
        sid = ev.get("source_id") if ev.get("source_id") not in (None, "") else context_source
        if sid in (None, ""):
            raise LKGError(f"{where}: source_id is required")
        sid = str(sid)
        if context_source is not None and str(ev.get("source_id")) not in (str(context_source), "None") and str(
            ev.get("source_id")
        ) != str(context_source):
            raise LKGError(
                f"{where}: source_id '{ev.get('source_id')}' does not match the enclosing paper '{context_source}'"
            )
        if sid not in self.sources:
            raise LKGError(f"{where}: unknown source_id '{sid}'. Known: {', '.join(sorted(self.sources))}")
        pid = ev.get("paragraph_id", ev.get("pid"))
        if pid in (None, ""):
            raise LKGError(f"{where}: paragraph_id is required (use the organization JATS paragraph ID)")
        pid = str(pid)
        para = self.paragraphs.get((sid, pid))
        if para is None:
            raise LKGError(
                f"{where}: paragraph_id '{pid}' not found in source '{sid}'. "
                "Use the exact IDs printed in the reading view."
            )
        quote = ev.get("quote")
        if not isinstance(quote, str) or not quote.strip():
            raise LKGError(f"{where} ({sid}/{pid}): quote is required and must be a non-empty string")
        nquote = normalize_for_quote(quote)
        ntext = normalize_for_quote(para.get("text", ""))
        if not nquote:
            raise LKGError(f"{where} ({sid}/{pid}): quote is empty after normalization")
        if len(nquote) > 1000:
            raise LKGError(
                f"{where} ({sid}/{pid}): quote is {len(nquote)} characters; use a short excerpt (<= 600 recommended, 1000 max)"
            )
        if nquote not in ntext:
            preview = nquote[:160] + ("..." if len(nquote) > 160 else "")
            raise LKGError(
                f"{where} ({sid}/{pid}): quote is not a verbatim substring of the paragraph. "
                f"Quote starts: {preview!r}. Copy an exact span from the reading view."
            )
        surface = ev.get("surface")
        if surface not in (None, ""):
            if normalize_for_quote(surface) not in nquote:
                raise LKGError(
                    f"{where} ({sid}/{pid}): surface '{surface}' does not occur in the supplied quote. "
                    "Use an exact surface string that occurs in the quote."
                )
        out: dict[str, Any] = {
            "source_id": sid,
            "paragraph_id": pid,
            "quote": nquote,
        }
        if surface not in (None, ""):
            out["surface"] = normalize_ws(surface)
        if para.get("section"):
            out["section"] = para["section"]
        if para.get("kind"):
            out["kind"] = para["kind"]
        official = bool(para.get("official_paragraph_id", not para.get("derived_id")))
        out["locator_type"] = "jats_paragraph_id" if official else "derived_paragraph_id"
        out["locator"] = (
            f"JATS paragraph {pid}" if official
            else f"derived paragraph {pid} (NOT a JATS/PDF locator)"
        )
        if ev.get("note") not in (None, ""):
            out["note"] = str(ev["note"])
        out["evidence_id"] = "ev:" + sha256_text(
            f"{sid}\u241f{pid}\u241f{nquote}\u241f{normalize_ws(surface or '')}"
        )[:12]
        return out


def load_normalized(normalized_dir: str | Path) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, Any]]:
    normalized_dir = Path(normalized_dir)
    sources_path = normalized_dir / "sources.json"
    paragraphs_path = normalized_dir / "paragraphs.jsonl"
    case_path = normalized_dir / "case_profile.json"
    if not sources_path.exists() or not paragraphs_path.exists():
        raise LKGError(
            f"Normalized input not found under {normalized_dir}. Run 'lkg.py bootstrap --input ... --work ...' first."
        )
    sources = read_json(sources_path)
    paragraphs = read_jsonl(paragraphs_path)
    case_profile = read_json(case_path) if case_path.exists() else {}
    if not isinstance(sources, list):
        raise LKGError("normalized/sources.json must contain a JSON list")
    return sources, paragraphs, case_profile


# ---------------------------------------------------------------------------
# Analysis loading and validation
# ---------------------------------------------------------------------------

def load_analysis(path: str | Path) -> dict[str, Any]:
    """Load one combined analysis file or a directory of partial files."""
    path = Path(path)
    if not path.exists():
        raise LKGError(f"Annotations path not found: {path}")
    if path.is_file():
        obj = read_json(path)
        if not isinstance(obj, dict):
            raise LKGError("The annotation file must contain a JSON object")
        obj.setdefault("_loaded_files", [str(path)])
        return obj
    if not path.is_dir():
        raise LKGError(f"Annotations path must be a file or directory: {path}")
    files = sorted(p for p in path.glob("*.json") if not p.name.startswith("_"))
    if not files:
        raise LKGError(f"No *.json annotation files found in {path}")
    merged: dict[str, Any] = {
        "schema_version": ANALYSIS_SCHEMA,
        "papers": [],
        "alignments": [],
        "queries": [],
        "uncertainties": [],
        "conflicts": [],
        "change_log": [],
    }
    for file in files:
        part = read_json(file)
        if not isinstance(part, dict):
            raise LKGError(f"Annotation part {file} must be a JSON object")
        for key in ("papers", "alignments", "queries", "uncertainties", "conflicts", "change_log"):
            value = part.get(key)
            if isinstance(value, list):
                merged[key].extend(value)
        # A per-paper part may omit "papers" and carry source_id + entities/relations.
        if "papers" not in part and ("entities" in part or "relations" in part) and part.get("source_id"):
            merged["papers"].append({
                "source_id": part.get("source_id"),
                "entities": part.get("entities") or [],
                "relations": part.get("relations") or [],
                "notes": part.get("notes"),
            })
        for key in ("case_id", "schema_version", "notes", "assessment"):
            if key in part and key not in merged:
                merged[key] = part[key]
        relation_defs = part.get("relation_types") or part.get("relation_type_definitions")
        if isinstance(relation_defs, dict):
            merged.setdefault("relation_types", {}).update(relation_defs)
    merged["_loaded_files"] = [str(p) for p in files]
    return merged


def _as_id_map(value: Any) -> list[dict[str, Any]]:
    if isinstance(value, list):
        return [v for v in value if isinstance(v, dict)]
    if isinstance(value, dict):
        out = []
        for key, item in value.items():
            if isinstance(item, dict):
                row = dict(item)
                row.setdefault("local_id", key)
                out.append(row)
        return out
    return []


def _clean_identifiers(value: Any) -> dict[str, str]:
    if value in (None, ""):
        return {}
    if not isinstance(value, dict):
        return {}
    out: dict[str, str] = {}
    for key, val in value.items():
        if isinstance(val, list):
            vals = [str(v) for v in val if v not in (None, "")]
            if vals:
                out[str(key)] = " | ".join(vals)
        elif val not in (None, ""):
            out[str(key)] = str(val)
    return out


def _identifier_key(key: str) -> str:
    return normalize_label(key).replace(" ", "_")


def _identifier_value(value: str) -> str:
    return normalize_for_quote(value).casefold()


class AnalysisValidator:
    def __init__(self, idx: EvidenceIndex, *, source_case_id: str, base_case_id: str | None = None):
        self.idx = idx
        self.errors: list[str] = []
        self.warnings: list[str] = []
        self.relation_types: dict[str, dict[str, Any]] = {k: dict(v) for k, v in RELATION_TYPES.items()}
        self.entity_index: dict[tuple[str, str], dict[str, Any]] = {}
        self.source_case_id = source_case_id
        self.base_case_id = base_case_id

    def err(self, message: str) -> None:
        self.errors.append(message)

    def warn(self, message: str) -> None:
        self.warnings.append(message)

    # -- entities ---------------------------------------------------------
    def _parse_entity(self, raw: Any, sid: str, paper_label: str) -> dict[str, Any] | None:
        where = f"{paper_label}.entities"
        if not isinstance(raw, dict):
            self.err(f"{where}: each entity must be an object")
            return None
        local_id = raw.get("local_id", raw.get("id"))
        if local_id in (None, ""):
            self.err(f"{where}: an entity is missing local_id")
            return None
        local_id = str(local_id)
        where = f"{paper_label}.entities[{local_id}]"
        type_norm, type_original = normalize_entity_type(raw.get("type"))
        if type_norm is None:
            self.err(f"{where}: unknown entity type {raw.get('type')!r}. Allowed: {', '.join(sorted(ENTITY_TYPES))}")
            return None
        scope = normalize_scope(raw.get("scope"))
        if scope is None:
            if type_norm in ("method", "task", "metric"):
                scope = "concept"
            elif type_norm == "material":
                scope = "instance"
            else:
                scope = "instance"
            self.warn(
                f"{where}: scope missing; defaulted to '{scope}' for type '{type_norm}'. "
                "Set scope explicitly (concept vs instance) in the final annotation."
            )
        if type_norm == "conclusion" and scope != "instance":
            self.err(
                f"{where}: conclusion entities must use scope='instance'. "
                "Study-specific conclusions must not be merged across papers as concepts."
            )
            return None
        name = raw.get("name", raw.get("label", raw.get("canonical_name")))
        if not isinstance(name, str) or not name.strip():
            self.err(f"{where}: name (or label) is required")
            return None
        name = normalize_ws(name)
        aliases_raw = raw.get("aliases") or []
        if isinstance(aliases_raw, str):
            aliases_raw = [aliases_raw]
        aliases: list[str] = []
        if isinstance(aliases_raw, list):
            for alias in aliases_raw:
                if isinstance(alias, str) and alias.strip():
                    aliases.append(normalize_ws(alias))
                elif isinstance(alias, dict):
                    text = alias.get("text") or alias.get("name") or alias.get("surface")
                    if isinstance(text, str) and text.strip():
                        aliases.append(normalize_ws(text))
        aliases = unique_preserve(aliases)
        identifiers = _clean_identifiers(raw.get("identifiers"))
        attributes = raw.get("attributes", raw.get("properties"))
        if attributes is None:
            attributes = {}
        mentions_raw = raw.get("mentions")
        if mentions_raw is None:
            mentions_raw = raw.get("evidence")
        if not isinstance(mentions_raw, list) or not mentions_raw:
            self.err(f"{where}: at least one mention/evidence object is required")
            return None
        mentions = []
        for mi, mention in enumerate(mentions_raw, 1):
            if not isinstance(mention, dict):
                self.err(f"{where}.mentions[{mi}]: must be an object with paragraph_id and quote")
                continue
            try:
                evidence = self.idx.validate(mention, context_source=sid, where=f"{where}.mentions[{mi}]")
            except LKGError as exc:
                self.err(str(exc))
                continue
            # The first surface (if any) is also a label for lookup.
            mentions.append(evidence)
        if not mentions:
            self.err(f"{where}: no valid evidence mentions remain")
            return None
        # At least one quoted mention should expose the name or an alias.
        quote_join = " || ".join(normalize_for_quote(m.get("quote", "")) for m in mentions)
        labels = [name] + aliases
        if not any(normalize_for_quote(label) and normalize_for_quote(label) in quote_join for label in labels):
            self.warn(
                f"{where}: neither the name nor an alias appears verbatim in its quotes. "
                "Check that the entity is a real paper object rather than a common-sense completion."
            )
        # Surface forms may repeat; keep alias order stable.
        surfaces = [m.get("surface") for m in mentions if m.get("surface")]
        for s in surfaces:
            if s not in aliases and normalize_label(s) != normalize_label(name):
                aliases.append(s)
        aliases = unique_preserve([a for a in aliases if normalize_label(a) != normalize_label(name)])
        entity = {
            "local_id": local_id,
            "type": type_norm,
            "type_original": type_original if type_original and type_original != type_norm else type_norm,
            "scope": scope,
            "name": name,
            "aliases": aliases,
            "identifiers": identifiers,
            "attributes": attributes,
            "mentions": mentions,
            "uncertain": bool(raw.get("uncertain", False)),
            "notes": raw.get("notes") or raw.get("note"),
        }
        return entity

    # -- relations --------------------------------------------------------
    def _resolve_endpoint(self, paper: dict[str, Any], ref: Any) -> str | None:
        if ref in (None, ""):
            return None
        ref = str(ref)
        if ref in {e["local_id"] for e in paper["entities"]}:
            return ref
        # Convenience: accept a unique entity name/alias within the paper.
        norm = normalize_label(ref)
        matches = [
            e["local_id"] for e in paper["entities"]
            if norm in {normalize_label(e["name"])} | {normalize_label(a) for a in e.get("aliases", [])}
        ]
        matches = unique_preserve(matches)
        if len(matches) == 1:
            self.warn(
                f"{paper['source_id']}.relations: endpoint {ref!r} matched entity {matches[0]!r} by label; "
                "prefer explicit local_id references."
            )
            return matches[0]
        if len(matches) > 1:
            self.err(
                f"{paper['source_id']}.relations: endpoint {ref!r} is ambiguous between "
                f"{', '.join(matches)}; use a local_id."
            )
        else:
            self.err(
                f"{paper['source_id']}.relations: endpoint {ref!r} is not an entity local_id in this paper."
            )
        return None

    def _parse_relation(self, raw: Any, paper: dict[str, Any], label: str) -> dict[str, Any] | None:
        where = f"{paper['source_id']}.relations"
        if not isinstance(raw, dict):
            self.err(f"{where}: each relation must be an object")
            return None
        local_id = raw.get("local_id", raw.get("id"))
        if local_id in (None, ""):
            self.err(f"{where}: a relation is missing local_id")
            return None
        local_id = str(local_id)
        where = f"{where}[{local_id}]"
        rel_type = normalize_relation_type(raw.get("predicate") or raw.get("type") or raw.get("relation"))
        if not rel_type:
            self.err(f"{where}: predicate/type is required")
            return None
        if rel_type not in self.relation_types:
            self.err(
                f"{where}: unknown relation type {rel_type!r}. Use a core relation or declare it under "
                "'relation_types' with a description and symmetric flag."
            )
            return None
        subj_ref = raw.get("subject", raw.get("subject_id", raw.get("from")))
        obj_ref = raw.get("object", raw.get("object_id", raw.get("to")))
        subj = self._resolve_endpoint(paper, subj_ref)
        obj = self._resolve_endpoint(paper, obj_ref)
        if not subj or not obj:
            return None
        if subj == obj:
            self.err(f"{where}: self-relations (subject == object) are not admitted")
            return None
        attribution = normalize_attribution(raw.get("attribution"))
        if attribution is None:
            self.err(
                f"{where}: attribution is required and must be one of {', '.join(ATTRIBUTIONS)}. "
                "Do not silently turn a cited/hedged statement into the authors' own finding."
            )
            return None
        strength = normalize_strength(raw.get("strength"))
        if strength is None:
            self.err(
                f"{where}: strength is required and must be one of {', '.join(STRENGTHS)}"
            )
            return None
        hedge = normalize_hedge(raw.get("hedge") or "none")
        if hedge is None:
            self.err(f"{where}: hedge must be one of {', '.join(sorted(HEDGES))}")
            hedge = "none"
        confidence = raw.get("confidence")
        if confidence not in (None, ""):
            confidence = normalize_ws(confidence).casefold()
            if confidence not in CONFIDENCES:
                self.err(f"{where}: confidence must be high, medium, or low")
                confidence = None
        elif confidence == "":
            confidence = None
        conditions = raw.get("conditions")
        evidence_raw = raw.get("evidence")
        if evidence_raw is None:
            evidence_raw = raw.get("mentions") or raw.get("quotes")
        if not isinstance(evidence_raw, list) or not evidence_raw:
            self.err(f"{where}: at least one evidence object is required")
            return None
        evidence = []
        for ei, ev in enumerate(evidence_raw, 1):
            try:
                evidence.append(self.idx.validate(ev, context_source=paper["source_id"], where=f"{where}.evidence[{ei}]"))
            except LKGError as exc:
                self.err(str(exc))
        if not evidence:
            self.err(f"{where}: no valid evidence remains")
            return None
        attributed_to = raw.get("attributed_to") or raw.get("reported_by")
        if attribution == "cited" and not attributed_to:
            self.warn(f"{where}: attribution='cited' but attributed_to is not named; record the cited work if the text names it.")
        # A warning (not an error) when neither endpoint label appears in any quote.
        all_quotes = " || ".join(normalize_for_quote(e.get("quote", "")) for e in evidence)
        subj_e = next((e for e in paper["entities"] if e["local_id"] == subj), None)
        obj_e = next((e for e in paper["entities"] if e["local_id"] == obj), None)
        subj_terms = ([subj_e["name"]] + subj_e.get("aliases", [])) if subj_e else []
        obj_terms = ([obj_e["name"]] + obj_e.get("aliases", [])) if obj_e else []
        subj_visible = any(normalize_for_quote(t) and normalize_for_quote(t) in all_quotes for t in subj_terms)
        obj_visible = any(normalize_for_quote(t) and normalize_for_quote(t) in all_quotes for t in obj_terms)
        if not subj_visible and not obj_visible:
            self.warn(
                f"{where}: neither endpoint name/alias appears in the relation evidence; "
                "check that the quote supports this relation."
            )
        return {
            "local_id": local_id,
            "type": rel_type,
            "subject": subj,
            "object": obj,
            "attribution": attribution,
            "attributed_to": str(attributed_to) if attributed_to not in (None, "") else None,
            "strength": strength,
            "hedge": hedge,
            "confidence": confidence,
            "conditions": conditions,
            "evidence": evidence,
            "notes": raw.get("notes") or raw.get("note"),
            "_raw_evidence_count": len(evidence),
        }

    # -- papers -----------------------------------------------------------
    def parse_papers(self, analysis: Mapping[str, Any]) -> list[dict[str, Any]]:
        raw_papers = analysis.get("papers")
        if raw_papers is None:
            raw_papers = []
        if not isinstance(raw_papers, list):
            self.err("papers must be a list")
            raw_papers = []
        out = []
        for pi, raw_paper in enumerate(raw_papers):
            if not isinstance(raw_paper, dict):
                self.err(f"papers[{pi}]: each paper annotation must be an object")
                continue
            sid = raw_paper.get("source_id", raw_paper.get("paper_id"))
            if sid in (None, ""):
                self.err(f"papers[{pi}]: source_id is required")
                continue
            sid = str(sid)
            if sid not in self.idx.sources:
                self.err(
                    f"papers[{pi}]: source_id {sid!r} is not in normalized/sources.json. "
                    f"Known: {', '.join(sorted(self.idx.sources))}"
                )
                continue
            if any(p["source_id"] == sid for p in out):
                self.err(f"papers[{pi}]: duplicate paper annotation for source_id {sid!r}")
                continue
            paper = {"source_id": sid, "entities": [], "relations": [], "notes": raw_paper.get("notes")}
            label = f"papers[{sid}]"
            entities_raw = _as_id_map(raw_paper.get("entities") or [])
            seen_local: set[str] = set()
            for raw_entity in entities_raw:
                entity = self._parse_entity(raw_entity, sid, label)
                if entity is None:
                    continue
                if entity["local_id"] in seen_local:
                    self.err(f"{label}: duplicate entity local_id {entity['local_id']!r}")
                    continue
                seen_local.add(entity["local_id"])
                paper["entities"].append(entity)
                self.entity_index[(sid, entity["local_id"])] = entity
            relations_raw = _as_id_map(raw_paper.get("relations") or [])
            seen_rels: set[str] = set()
            for raw_rel in relations_raw:
                rel = self._parse_relation(raw_rel, paper, label)
                if rel is None:
                    continue
                if rel["local_id"] in seen_rels:
                    self.err(f"{label}: duplicate relation local_id {rel['local_id']!r}")
                    continue
                seen_rels.add(rel["local_id"])
                paper["relations"].append(rel)
            out.append(paper)
        return out

    # -- custom relation types -------------------------------------------
    def parse_relation_types(self, analysis: Mapping[str, Any]) -> int:
        defs = analysis.get("relation_types") or analysis.get("relation_type_definitions") or {}
        if not isinstance(defs, dict):
            self.err("relation_types must be an object mapping TYPE -> {description, symmetric}")
            return 0
        count = 0
        for raw_name, spec in defs.items():
            name = normalize_relation_type(raw_name)
            if not name:
                self.err(f"relation_types: invalid relation type name {raw_name!r}")
                continue
            if not isinstance(spec, dict):
                self.err(f"relation_types[{name}]: definition must be an object with description and symmetric")
                continue
            description = normalize_ws(spec.get("description") or "")
            if not description:
                self.err(f"relation_types[{name}]: description is required")
                continue
            symmetric = bool(spec.get("symmetric", False))
            if name in self.relation_types:
                if bool(self.relation_types[name].get("symmetric")) != symmetric:
                    self.warn(
                        f"relation_types[{name}]: custom symmetric flag differs from the built-in definition; "
                        "keeping the built-in flag."
                    )
                continue
            self.relation_types[name] = {"symmetric": symmetric, "description": description}
            count += 1
        return count

    # -- alignments -------------------------------------------------------
    def _member_refs(self, raw: Mapping[str, Any], where: str) -> list[dict[str, str]]:
        refs: list[dict[str, str]] = []
        members = raw.get("members")
        if members is None:
            left = raw.get("left")
            right = raw.get("right")
            members = [x for x in (left, right) if x is not None]
        if isinstance(members, dict):
            members = list(members.values())
        if not isinstance(members, list):
            self.err(f"{where}: members must be a list of {{source_id, local_id}}")
            return []
        for i, member in enumerate(members, 1):
            if not isinstance(member, dict):
                self.err(f"{where}.members[{i}]: must be an object {{source_id, local_id}}")
                continue
            sid = member.get("source_id")
            lid = member.get("local_id", member.get("id"))
            if sid in (None, "") or lid in (None, ""):
                self.err(f"{where}.members[{i}]: source_id and local_id are required")
                continue
            sid, lid = str(sid), str(lid)
            if (sid, lid) not in self.entity_index:
                self.err(f"{where}.members[{i}]: entity {sid}/{lid} does not exist in the annotated papers")
                continue
            refs.append({"source_id": sid, "local_id": lid})
        return refs

    def _alignment_evidence(self, raw: Mapping[str, Any], where: str) -> list[dict[str, Any]]:
        evidence_raw = raw.get("evidence") or []
        if not isinstance(evidence_raw, list):
            self.err(f"{where}.evidence: must be a list")
            return []
        out = []
        for i, ev in enumerate(evidence_raw, 1):
            try:
                out.append(self.idx.validate(ev, where=f"{where}.evidence[{i}]"))
            except LKGError as exc:
                self.err(str(exc))
        return out

    def parse_alignments(self, analysis: Mapping[str, Any]) -> list[dict[str, Any]]:
        raw_aligns = analysis.get("alignments") or []
        if not isinstance(raw_aligns, list):
            self.err("alignments must be a list")
            return []
        out: list[dict[str, Any]] = []
        used_ids: set[str] = set()
        group_ids: dict[str, str] = {}
        for i, raw in enumerate(raw_aligns, 1):
            where = f"alignments[{i}]"
            if not isinstance(raw, dict):
                self.err(f"{where}: each alignment must be an object")
                continue
            aid = raw.get("alignment_id") or raw.get("id")
            aid = str(aid) if aid not in (None, "") else f"A{i}"
            where = f"alignments[{aid}]"
            if aid in used_ids:
                self.err(f"{where}: duplicate alignment_id")
                continue
            used_ids.add(aid)
            decision_raw = normalize_ws(raw.get("decision") or "").casefold().replace(" ", "_")
            decision_map = {
                "merge": "merge", "merged": "merge", "same": "merge",
                "do_not_merge": "do_not_merge", "keep_separate": "do_not_merge",
                "separate": "do_not_merge", "not_same": "do_not_merge",
                "uncertain": "uncertain", "candidate": "uncertain",
            }
            decision = decision_map.get(decision_raw)
            if decision is None:
                self.err(f"{where}: decision must be merge, do_not_merge, or uncertain")
                continue
            refs = self._member_refs(raw, where)
            if len(refs) < 2:
                self.err(f"{where}: at least two distinct members are required")
                continue
            if len({(r["source_id"], r["local_id"]) for r in refs}) != len(refs):
                self.err(f"{where}: duplicate member in alignment")
                continue
            entities = [self.entity_index[(r["source_id"], r["local_id"])] for r in refs]
            types = {e["type"] for e in entities}
            scopes = {e["scope"] for e in entities}
            if decision == "merge":
                if len(types) != 1:
                    self.err(f"{where}: cannot merge different entity types ({', '.join(sorted(types))})")
                    continue
                if len(scopes) != 1:
                    self.err(
                        f"{where}: cannot merge concept and instance scopes; keep the generic concept separate "
                        "from a paper-local sample/model/condition instance."
                    )
                    continue
                # Identifier conflicts are hard contradictions, even for concepts.
                conflict = False
                id_values: dict[str, set[str]] = {}
                for e in entities:
                    for key, value in e.get("identifiers", {}).items():
                        id_values.setdefault(_identifier_key(key), set()).add(_identifier_value(value))
                for key, values in id_values.items():
                    if len(values) > 1:
                        self.err(
                            f"{where}: identifier '{key}' has conflicting values {sorted(values)}; refusing merge"
                        )
                        conflict = True
                    for e in entities:
                        for k, v in e.get("identifiers", {}).items():
                            if _identifier_key(k) == key and _identifier_value(v) not in values:
                                self.err(f"{where}: internal identifier inconsistency for '{key}'")
                                conflict = True
                if conflict:
                    continue
                basis_raw = normalize_ws(raw.get("basis") or raw.get("basis_type") or "").casefold().replace(" ", "_")
                basis = basis_raw if basis_raw in MERGE_BASIS else None
                if basis is None:
                    self.err(
                        f"{where}: merge basis must be one of {', '.join(sorted(MERGE_BASIS))}"
                    )
                    continue
                rationale = normalize_ws(raw.get("rationale") or raw.get("reason") or "")
                if not rationale:
                    self.err(f"{where}: rationale is required for a merge")
                    continue
                evidence = self._alignment_evidence(raw, where)
                cross_source = len({r["source_id"] for r in refs}) > 1
                instances = "instance" in scopes
                identifiers_by_entity = [e.get("identifiers", {}) for e in entities]
                def shared_identifier() -> bool:
                    sets = []
                    for ident in identifiers_by_entity:
                        sets.append({(_identifier_key(k), _identifier_value(v)) for k, v in ident.items()})
                    if not sets:
                        return False
                    return bool(set.intersection(*sets))
                labels_by_entity = []
                for e in entities:
                    labels = {normalize_label(e["name"])} | {normalize_label(a) for a in e.get("aliases", [])}
                    labels_by_entity.append({x for x in labels if x})
                shared_label = bool(set.intersection(*labels_by_entity)) if labels_by_entity else False
                if basis == "exact_name" and not shared_label:
                    self.err(f"{where}: basis='exact_name' but no normalized name/alias is shared")
                    continue
                if basis == "shared_identifier" and not shared_identifier():
                    self.err(f"{where}: basis='shared_identifier' but members share no identical identifier key/value")
                    continue
                if basis == "shared_alias" and not shared_label:
                    self.err(f"{where}: basis='shared_alias' but no normalized name/alias is shared")
                    continue
                if basis in ("abbreviation_definition", "alias_definition", "explicit_identity_in_text") and not evidence:
                    self.err(f"{where}: basis='{basis}' requires a verbatim identity evidence quote")
                    continue
                if basis in ("manual_review", "other") and not evidence:
                    self.err(f"{where}: basis='{basis}' requires an identity/context evidence quote")
                    continue
                if instances and basis not in ("shared_identifier",) and not evidence:
                    self.err(
                        f"{where}: merging instance entities requires explicit identity evidence "
                        "(generic label similarity is not enough)"
                    )
                    continue
                if cross_source and instances:
                    if basis not in ("shared_identifier", "explicit_identity_in_text"):
                        self.err(
                            f"{where}: cross-paper instance merges need basis 'shared_identifier' or "
                            "'explicit_identity_in_text'. Generic labels are not sufficient for samples, "
                            "models, datasets, conditions, or study-specific conclusions."
                        )
                        continue
                    if basis == "shared_identifier" and not shared_identifier():
                        self.err(f"{where}: cross-paper instance merge lacks a shared persistent identifier")
                        continue
                    if basis == "explicit_identity_in_text" and not evidence:
                        self.err(f"{where}: cross-paper instance merge lacks explicit identity evidence")
                        continue
                gid = raw.get("group_id") or raw.get("canonical_id")
                if gid not in (None, ""):
                    gid = str(gid)
                    if gid in group_ids and group_ids[gid] != aid:
                        self.err(f"{where}: group_id '{gid}' is already used by alignment {group_ids[gid]}")
                        continue
                    group_ids[gid] = aid
                preferred = raw.get("preferred_label")
                if preferred not in (None, ""):
                    preferred = normalize_ws(preferred)
                    all_labels = {normalize_label(x) for e in entities for x in [e["name"], *e.get("aliases", [])]}
                    if normalize_label(preferred) not in all_labels:
                        self.warn(
                            f"{where}: preferred_label {preferred!r} is not among member labels/aliases; "
                            "builder will ignore it and choose an existing label."
                        )
                        preferred = None
                out.append({
                    "alignment_id": aid,
                    "decision": "merge",
                    "members": refs,
                    "basis": basis,
                    "rationale": rationale,
                    "evidence": evidence,
                    "confidence": normalize_ws(raw.get("confidence") or "").casefold() or None,
                    "group_id": str(gid) if gid not in (None, "") else None,
                    "preferred_label": preferred,
                    "notes": raw.get("notes") or raw.get("note"),
                })
            else:
                # Non-merge decisions are audit records; type/scope may differ by design.
                rationale = normalize_ws(raw.get("rationale") or raw.get("reason") or "")
                if not rationale:
                    self.err(f"{where}: rationale is required even for a {decision} decision")
                    continue
                evidence = self._alignment_evidence(raw, where)
                basis_raw = normalize_ws(raw.get("basis") or raw.get("basis_type") or "").casefold().replace(" ", "_")
                if basis_raw and basis_raw not in NON_MERGE_BASIS and basis_raw not in ALIGNMENT_BASIS:
                    self.warn(f"{where}: unrecognized non-merge basis {raw.get('basis')!r}; keeping the rationale")
                out.append({
                    "alignment_id": aid,
                    "decision": decision,
                    "members": refs,
                    "basis": basis_raw or None,
                    "rationale": rationale,
                    "evidence": evidence,
                    "confidence": normalize_ws(raw.get("confidence") or "").casefold() or None,
                    "group_id": None,
                    "preferred_label": None,
                    "notes": raw.get("notes") or raw.get("note"),
                })
        # The same pair cannot be both merged and kept apart / marked uncertain.
        pair_decisions: dict[frozenset, set[str]] = defaultdict(set)
        for al in out:
            refs = [(str(m["source_id"]), str(m["local_id"])) for m in al["members"]]
            for i in range(len(refs)):
                for j in range(i + 1, len(refs)):
                    pair_decisions[frozenset((refs[i], refs[j]))].add(al["decision"])
        for pair, decisions in pair_decisions.items():
            if len(decisions) > 1:
                a, b = sorted(pair)
                self.err(
                    f"Conflicting alignment decisions for {a[0]}/{a[1]} and {b[0]}/{b[1]}: "
                    f"{', '.join(sorted(decisions))}. Keep exactly one decision per pair/group."
                )
        return out

    # -- uncertainties / conflicts ---------------------------------------
    def parse_uncertainties(self, analysis: Mapping[str, Any]) -> list[dict[str, Any]]:
        raw_list = analysis.get("uncertainties") or []
        if not isinstance(raw_list, list):
            self.err("uncertainties must be a list")
            return []
        out = []
        for i, raw in enumerate(raw_list, 1):
            where = f"uncertainties[{i}]"
            if not isinstance(raw, dict):
                self.err(f"{where}: each uncertainty must be an object")
                continue
            utype = normalize_ws(raw.get("type") or "").casefold().replace(" ", "_")
            if utype not in UNCERTAINTY_TYPES:
                self.err(f"{where}: type must be one of {', '.join(sorted(UNCERTAINTY_TYPES))}")
                continue
            description = normalize_ws(raw.get("description") or raw.get("text") or "")
            if not description:
                self.err(f"{where}: description is required")
                continue
            evidence = self._alignment_evidence(raw, where)
            out.append({
                "id": str(raw.get("id") or raw.get("uncertainty_id") or f"U{i}"),
                "type": utype,
                "description": description,
                "impact": normalize_ws(raw.get("impact") or "") or None,
                "source_id": raw.get("source_id"),
                "evidence": evidence,
                "searched": raw.get("searched"),
                "notes": raw.get("notes") or raw.get("note"),
            })
        return out

    def parse_conflicts(self, analysis: Mapping[str, Any]) -> list[dict[str, Any]]:
        raw_list = analysis.get("conflicts") or []
        if not isinstance(raw_list, list):
            self.err("conflicts must be a list")
            return []
        out = []
        for i, raw in enumerate(raw_list, 1):
            where = f"conflicts[{i}]"
            if not isinstance(raw, dict):
                self.err(f"{where}: each conflict must be an object")
                continue
            description = normalize_ws(raw.get("description") or raw.get("text") or "")
            if not description:
                self.err(f"{where}: description is required")
                continue
            evidence = self._alignment_evidence(raw, where)
            if not evidence:
                self.err(f"{where}: conflicts must cite at least one evidence quote")
                continue
            if len(evidence) < 2:
                self.warn(f"{where}: only one evidence quote supplied for a conflict")
            status = normalize_ws(raw.get("status") or "unresolved").casefold().replace(" ", "_")
            if status not in CONFLICT_STATUS:
                self.warn(f"{where}: unknown status {raw.get('status')!r}; using 'unresolved'")
                status = "unresolved"
            out.append({
                "id": str(raw.get("id") or raw.get("conflict_id") or f"C{i}"),
                "description": description,
                "status": status,
                "resolution": normalize_ws(raw.get("resolution") or "") or None,
                "scope": raw.get("scope"),
                "evidence": evidence,
                "notes": raw.get("notes") or raw.get("note"),
            })
        return out

    # -- queries ----------------------------------------------------------
    def parse_queries(self, analysis: Mapping[str, Any]) -> list[dict[str, Any]]:
        raw_list = analysis.get("queries") or []
        if not isinstance(raw_list, list):
            self.err("queries must be a list")
            return []
        out = []
        used_ids: set[str] = set()
        for i, raw in enumerate(raw_list, 1):
            where = f"queries[{i}]"
            if not isinstance(raw, dict):
                self.err(f"{where}: each query must be an object")
                continue
            qid = raw.get("query_id") or raw.get("id") or f"Q{i}"
            qid = str(qid)
            if qid in used_ids:
                self.err(f"{where}: duplicate query_id {qid!r}")
                continue
            used_ids.add(qid)
            op = normalize_ws(raw.get("operation") or raw.get("op") or "").casefold()
            if not op:
                self.err(f"{where}: operation is required")
                continue
            if op not in QUERY_OPERATIONS:
                self.err(
                    f"{where}: unknown operation {op!r}. Allowed: {', '.join(sorted(QUERY_OPERATIONS))}"
                )
                continue
            params = raw.get("params") or raw.get("parameters") or {}
            if not isinstance(params, dict):
                self.err(f"{where}: params must be an object")
                continue
            out.append({
                "query_id": qid,
                "question": raw.get("question") or raw.get("purpose"),
                "operation": op,
                "params": params,
                "purpose": raw.get("purpose"),
                "notes": raw.get("notes") or raw.get("note"),
            })
        return out

    def validate(self, analysis: Mapping[str, Any]) -> dict[str, Any]:
        # case id
        ann_case = analysis.get("case_id")
        if ann_case not in (None, "") and str(ann_case) != str(self.source_case_id):
            self.warn(
                f"annotations.case_id {ann_case!r} differs from input case_id {self.source_case_id!r}; "
                "the input case_id will be used in all outputs."
            )
        self.parse_relation_types(analysis)
        papers = self.parse_papers(analysis)
        alignments = self.parse_alignments(analysis)
        uncertainties = self.parse_uncertainties(analysis)
        conflicts = self.parse_conflicts(analysis)
        queries = self.parse_queries(analysis)
        if len(queries) < 3:
            self.warn("Fewer than 3 queries are defined. The task requires at least 3 actually executed queries.")
        if not papers:
            self.warn("No paper annotations were parsed; the graph will contain no nodes.")
        # Empty sources with no annotations
        annotated_sources = {p["source_id"] for p in papers}
        for sid in self.idx.sources:
            if sid not in annotated_sources:
                self.warn(f"Source '{sid}' has paragraphs but no entity/relation annotation.")
        change_log = analysis.get("change_log") or []
        if not isinstance(change_log, list):
            self.warn("change_log must be a list; ignoring the non-list value")
            change_log = []
        return {
            "schema_version": ANALYSIS_SCHEMA,
            "case_id": str(self.source_case_id),
            "annotation_case_id": str(ann_case) if ann_case not in (None, "") else None,
            "papers": papers,
            "relation_types": self.relation_types,
            "custom_relation_type_count": sum(
                1 for k in self.relation_types if k not in RELATION_TYPES
            ),
            "alignments": alignments,
            "queries": queries,
            "uncertainties": uncertainties,
            "conflicts": conflicts,
            "change_log": change_log,
            "notes": analysis.get("notes"),
            "assessment": analysis.get("assessment") if isinstance(analysis.get("assessment"), dict) else None,
            "warnings": self.warnings,
            "errors": self.errors,
            "_loaded_files": analysis.get("_loaded_files", []),
        }


def validate_analysis(analysis: Mapping[str, Any], idx: EvidenceIndex, *, source_case_id: str) -> dict[str, Any]:
    return AnalysisValidator(idx, source_case_id=source_case_id).validate(analysis)
