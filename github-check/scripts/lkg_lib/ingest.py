"""Input discovery and normalization for the LKG toolkit.

The evaluation package may describe its two papers in several equivalent JSON
shapes (a combined paragraph index, per-paper files, or JATS XML).  This module
normalizes those shapes into:

    <work>/normalized/sources.json
    <work>/normalized/paragraphs.jsonl
    <work>/normalized/case_profile.json
    <work>/read/<source>.txt          (one paragraph per line, prefixed by ID)

Crucially, metadata is never inherited from a wrapper object: a root DOI/title
belongs to the paper it describes, not to a second paper stored next to it.
"""
from __future__ import annotations

import json
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Mapping

from .util import (
    LKGError,
    first_present,
    normalize_doi,
    normalize_label,
    normalize_ws,
    read_json,
    read_text,
    sanitize_filename,
    sha256_file,
    sha256_text,
    now_iso,
    unique_preserve,
    write_json,
    write_jsonl,
    write_text,
)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

CASE_ID_KEYS = ["case_id", "caseId", "caseID", "id", "challenge_id", "challengeId"]
CONTRACT_KEYS = [
    "output_contract",
    "outputContract",
    "output_schema",
    "outputSchema",
    "output_contract_fields",
    "result_contract",
    "result_schema",
    "required_output_fields",
    "expected_output",
    "expected_outputs",
    "artifact_contracts",
    "artifact_schema",
]
TASK_TEXT_KEYS = ["task", "task_md", "task_text", "instruction", "prompt"]

META_KEYS = {
    "$schema", "title", "description", "type", "required", "properties", "fields",
    "field", "name", "items", "additionalProperties", "format", "version", "artifact",
    "artifacts", "file", "files", "path", "paths", "notes", "example", "examples",
    "enum", "default", "minimum", "maximum", "oneOf", "anyOf", "allOf", "definitions",
    "$defs", "required_files", "outputs", "deliverables", "hidden", "kind", "role",
    "status", "schema", "content_type", "mime_type", "encoding",
    "required_outputs", "output_contracts", "artifact_contracts", "required",
}
_FIELD_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.-]{0,79}$")
_FILE_SUFFIXES = (".json", ".jsonl", ".md", ".txt", ".csv", ".yaml", ".yml")
_ARTIFACT_CONTAINER_KEYS = {
    "outputs", "artifacts", "deliverables", "required_outputs", "output_contracts",
    "artifact_contracts", "files",
}

PARAGRAPH_ID_KEYS = [
    "paragraph_id", "paragraphId", "paragraphID", "pid", "para_id", "paraId",
    "jats_id", "xml_id", "xml:id", "id", "key",
]
PARAGRAPH_TEXT_KEYS = [
    "text", "content", "paragraph", "sentence", "value", "body", "plain_text",
    "paragraph_text", "raw_text",
]
PARAGRAPH_SECTION_KEYS = ["section", "section_title", "sectionTitle", "heading", "chapter"]
SOURCE_ID_KEYS = [
    "source_id", "sourceId", "paper_id", "paperId", "document_id", "documentId",
    "doc_id", "docId", "article_id", "articleId",
]
WRAPPER_KEYS = [
    "sources", "papers", "documents", "articles", "corpus", "materials", "items",
    "records", "documents_list", "paper_list",
]

DEFAULT_CONTRACT_META = META_KEYS


# ---------------------------------------------------------------------------
# Case metadata and contract
# ---------------------------------------------------------------------------

def find_nested_key(obj: Any, keys: list[str], *, max_depth: int = 3) -> tuple[Any, str | None]:
    """Breadth-first search for the first key from ``keys``."""
    queue: list[tuple[Any, str, int]] = [(obj, "", 0)]
    while queue:
        node, path, depth = queue.pop(0)
        if isinstance(node, dict):
            for key in keys:
                if key in node and node[key] not in (None, "", [], {}):
                    return node[key], (path + "." + key).lstrip(".")
            if depth < max_depth:
                for key, value in node.items():
                    if isinstance(value, (dict, list)):
                        queue.append((value, (path + "." + key).lstrip("."), depth + 1))
        elif isinstance(node, list):
            if depth < max_depth:
                for i, value in enumerate(node[:10]):
                    if isinstance(value, (dict, list)):
                        queue.append((value, f"{path}[{i}]", depth + 1))
    return None, None


def _is_meta_key(key: str) -> bool:
    return key in DEFAULT_CONTRACT_META or key.startswith("$")


def _add_field_name(out: list[str], seen: set[str], value: Any) -> None:
    if not isinstance(value, str):
        return
    value = value.strip()
    if value.casefold().endswith(_FILE_SUFFIXES):
        return
    if _FIELD_RE.match(value) and value not in seen:
        seen.add(value)
        out.append(value)


def extract_contract_field_names(contract: Any) -> tuple[list[str], str]:
    """Extract likely top-level result fields from an output contract.

    Returns ``(names, mode)`` where mode is ``explicit`` (a fields/properties
    listing was found), ``inferred`` (a plain field mapping was found), or
    ``none``.  This is a helper for validation, not a substitute for reading
    the contract: the complete raw contract is always preserved in
    ``case_profile.json`` and copied into the result.
    """
    names: list[str] = []
    seen: set[str] = set()
    explicit_seen = False

    def add_many(value: Any) -> None:
        if isinstance(value, dict):
            for key in value:
                _add_field_name(names, seen, key)
        elif isinstance(value, list):
            for item in value:
                if isinstance(item, str):
                    _add_field_name(names, seen, item)
                elif isinstance(item, dict):
                    for key in ("name", "key", "field", "id"):
                        if key in item:
                            _add_field_name(names, seen, item[key])
                            break
        elif isinstance(value, str):
            _add_field_name(names, seen, value)

    def visit(obj: Any, *, root: bool = False) -> None:
        nonlocal explicit_seen
        if isinstance(obj, dict):
            # A mapping such as {"result.json": {...fields...}}.
            file_like = [k for k in obj if isinstance(k, str) and k.lower().endswith(_FILE_SUFFIXES)]
            if file_like:
                for key in file_like:
                    if isinstance(obj[key], (dict, list)):
                        visit(obj[key], root=True)
            # Explicit schema shapes.
            found_explicit = False
            for key in ("fields", "required_fields", "properties", "required"):
                if key in obj and obj[key] not in (None, "", [], {}):
                    if key == "required" and not (
                        isinstance(obj[key], list) and all(isinstance(x, str) for x in obj[key])
                    ):
                        continue
                    add_many(obj[key])
                    found_explicit = True
            if found_explicit:
                explicit_seen = True
            if root:
                for key, value in obj.items():
                    # Artifact containers: {"outputs": {"result.json": {...model fields...}}}
                    # or {"artifact_contracts": [{"path": "result.json", "required": [...]}]}.
                    # Handle these before the metadata-key skip, because
                    # required_outputs/artifact_contracts are themselves meta keys.
                    if key in _ARTIFACT_CONTAINER_KEYS:
                        if isinstance(value, dict):
                            visit(value, root=True)
                        elif isinstance(value, list):
                            for item in value:
                                if isinstance(item, dict):
                                    visit(item, root=False)
                                elif isinstance(item, str):
                                    # Required artifact filenames are not result fields.
                                    pass
                        continue
                    if _is_meta_key(key) or key.lower().endswith(_FILE_SUFFIXES):
                        continue
                    # Nested schema groups: {"graph": {"fields": [...]}} etc.
                    if isinstance(value, dict) and (
                        any(k in value for k in ("fields", "required_fields", "properties"))
                        or "type" in value and "properties" in value
                    ):
                        if "type" not in value or "properties" in value:
                            if any(k in value for k in ("fields", "required_fields", "properties")):
                                before = len(names)
                                visit(value, root=False)
                                if len(names) > before:
                                    continue
                    if isinstance(value, list) and value and all(
                        isinstance(x, str) and _FIELD_RE.match(x) for x in value
                    ):
                        add_many(value)
                    elif isinstance(value, (str, int, float, bool)) or value is None:
                        _add_field_name(names, seen, key)
            # Recurse into explicit schema sub-objects.
            for key in ("properties", "fields"):
                if key in obj and isinstance(obj[key], dict):
                    for sub in obj[key].values():
                        if isinstance(sub, dict) and any(k in sub for k in ("properties", "fields")):
                            visit(sub, root=False)
        elif isinstance(obj, list):
            if obj and all(isinstance(item, str) for item in obj):
                # Only a list of identifier-like strings is treated as a field
                # list. A list of prose requirements is not a schema.
                if all(_FIELD_RE.match(item.strip()) for item in obj):
                    add_many(obj)
            else:
                for item in obj:
                    if not isinstance(item, dict):
                        continue
                    for key in ("name", "key", "field", "id"):
                        if key in item and isinstance(item[key], str):
                            _add_field_name(names, seen, item[key])
                            break
                    else:
                        if root:
                            visit(item, root=False)
        elif isinstance(obj, str):
            _add_field_name(names, seen, obj)

    if isinstance(contract, dict):
        # If the contract itself is a JSON schema, properties/fields are explicit.
        if any(k in contract for k in ("properties", "fields", "required_fields")) or isinstance(
            contract.get("required"), list
        ):
            visit(contract, root=False)
            for key in ("properties", "fields", "required_fields", "required"):
                if key in contract and (key != "required" or isinstance(contract.get("required"), list)):
                    explicit_seen = True
        elif any(k.lower().endswith(_FILE_SUFFIXES) for k in contract) and all(
            isinstance(v, (dict, list)) for v in contract.values()
        ):
            visit(contract, root=True)
        else:
            visit(contract, root=True)
    elif isinstance(contract, list):
        visit(contract, root=True)
    else:
        visit(contract, root=True)

    # Fallback for wrappers such as {"schema": {"properties": {...}}} where
    # the field list sits one level below an otherwise opaque metadata key.
    if not names and isinstance(contract, dict):
        for value in contract.values():
            if isinstance(value, dict) and (
                any(k in value for k in ("properties", "fields", "required_fields"))
                or isinstance(value.get("required"), list)
            ):
                visit(value, root=False)
                if names:
                    break

    if names:
        mode = "explicit" if explicit_seen else "inferred"
    else:
        mode = "none"
    return names, mode


# ---------------------------------------------------------------------------
# Manifest
# ---------------------------------------------------------------------------

def _normalize_authors(value: Any) -> Any:
    if value is None:
        return None
    if isinstance(value, list):
        return [normalize_ws(v) if isinstance(v, str) else v for v in value]
    if isinstance(value, dict):
        return value
    return normalize_ws(value)


def _normalize_manifest_entry(entry: Mapping[str, Any], hint: str | None = None) -> dict[str, Any]:
    id_keys = ["source_id", "sourceId", "paper_id", "paperId", "document_id", "documentId",
               "doc_id", "docId", "article_id", "articleId", "id", "doi", "DOI"]
    sid = first_present(entry, id_keys)
    if sid is None and hint:
        sid = hint
    if isinstance(sid, (dict, list)):
        sid = None
    files_raw = first_present(entry, ["files", "file", "paths", "path", "text_files", "xml_file"])
    files = []
    for item in (files_raw if isinstance(files_raw, list) else [files_raw] if files_raw else []):
        if isinstance(item, str):
            files.append(item)
    role = first_present(entry, ["role", "paper_role", "paperRole", "designation", "kind", "label"])
    hashes: dict[str, Any] = {}
    for key in ("sha256", "source_hash", "sourceHash", "hash", "sha1", "md5"):
        if entry.get(key):
            hashes[key] = entry[key]
    if isinstance(entry.get("hashes"), dict):
        hashes.update(entry["hashes"])
    return {
        "source_id": str(sid) if sid is not None else None,
        "doi": entry.get("doi") or entry.get("DOI"),
        "title": entry.get("title"),
        "authors": _normalize_authors(entry.get("authors") or entry.get("author")),
        "license": first_present(entry, ["license", "licence", "rights", "license_url"]),
        "license_url": first_present(entry, ["license_url", "licenseUrl"]),
        "url": first_present(entry, ["url", "source_url", "sourceUrl", "landing_page", "link"]),
        "role": str(role).lower() if isinstance(role, str) else role,
        "files": files,
        "hashes": hashes,
        "publisher": entry.get("publisher"),
        "year": entry.get("year") or entry.get("publication_year"),
        "source_path": None,
    }


def _extract_manifest_entries(manifest: Any) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    if isinstance(manifest, list):
        for item in manifest:
            if isinstance(item, dict):
                entries.append(_normalize_manifest_entry(item))
        return entries
    if not isinstance(manifest, dict):
        return entries
    for key in WRAPPER_KEYS:
        value = manifest.get(key)
        if isinstance(value, list):
            for item in value:
                if isinstance(item, dict):
                    entries.append(_normalize_manifest_entry(item))
        elif isinstance(value, dict):
            # A source-id keyed mapping.
            if value and all(isinstance(v, dict) for v in value.values()):
                for hint, item in value.items():
                    entries.append(_normalize_manifest_entry(item, hint))
    if not entries:
        # A single source object at the top level.
        if any(k in manifest for k in ["source_id", "paper_id", "document_id", "doi", "title"]):
            if not any(k in manifest for k in ["paragraphs", "body", "sections"]):
                entries.append(_normalize_manifest_entry(manifest))
    # Keep source-id order but drop entries without any usable metadata.
    out = []
    seen = set()
    for i, entry in enumerate(entries):
        signature = json.dumps(
            {k: entry.get(k) for k in ("source_id", "doi", "title", "files")},
            ensure_ascii=False, sort_keys=True, default=str,
        )
        if signature in seen:
            continue
        seen.add(signature)
        if entry["source_id"] is None:
            entry["source_id"] = f"manifest:{i + 1}"
        out.append(entry)
    return out


def _looks_like_manifest(manifest: Any) -> bool:
    if isinstance(manifest, list):
        return any(isinstance(x, dict) and any(k in x for k in ("doi", "title", "license", "sha256")) for x in manifest)
    if isinstance(manifest, dict):
        # A single paper container with a DOI and paragraphs is NOT a manifest.
        if any(k in manifest for k in ("paragraphs", "sections", "body")):
            return False
        if any(k in manifest for k in ["sources", "papers", "documents", "articles", "corpus", "materials"]):
            return True
        # A bare top-level list/object of manifest rows is accepted only if it
        # has no paragraph payload.
        return any(k in manifest for k in ["source_id", "items", "license", "sha256"]) and not any(
            isinstance(manifest.get(k), str) for k in ("text", "full_text")
        )


def _contains_paragraph_payload(obj: Any, *, depth: int = 0) -> bool:
    """Detect whether a JSON tree contains actual paper paragraphs.

    A material file that wraps two papers under ``sources`` must never be
    mistaken for a metadata-only manifest: doing so would cause the whole file
    to be skipped during paragraph extraction.
    """
    if depth > 4:
        return False
    if isinstance(obj, dict):
        if any(k in obj for k in ("paragraphs", "body", "sections")):
            # Metadata-only objects do not have these keys; a manifest uses
            # "files"/"sources" instead.
            return True
        if _looks_like_paragraph(obj):
            return True
        return any(_contains_paragraph_payload(v, depth=depth + 1) for v in obj.values())
    if isinstance(obj, list):
        return any(_contains_paragraph_payload(v, depth=depth + 1) for v in obj[:20])
    return False
    return False


# ---------------------------------------------------------------------------
# Paragraph extraction from JSON
# ---------------------------------------------------------------------------

def _paragraph_id_of(item: Mapping[str, Any]) -> str | None:
    for key in PARAGRAPH_ID_KEYS:
        value = item.get(key)
        if value not in (None, ""):
            return str(value)
    return None


def _paragraph_text_of(item: Any) -> str | None:
    if isinstance(item, str):
        return item
    if not isinstance(item, dict):
        return None
    for key in PARAGRAPH_TEXT_KEYS:
        value = item.get(key)
        if isinstance(value, str) and value.strip():
            return value
        if isinstance(value, dict) and "text" in value and isinstance(value["text"], str):
            return value["text"]
        if isinstance(value, list):
            pieces = []
            for part in value:
                if isinstance(part, str):
                    pieces.append(part)
                elif isinstance(part, dict) and isinstance(part.get("text"), str):
                    pieces.append(part["text"])
            if pieces:
                return " ".join(pieces)
    return None


def _looks_like_paragraph(item: Any) -> bool:
    return isinstance(item, dict) and bool(_paragraph_text_of(item)) and bool(_paragraph_id_of(item))


def _looks_like_source_container(obj: Mapping[str, Any]) -> bool:
    if not isinstance(obj, dict):
        return False
    # Paragraph records themselves are never containers.
    if _looks_like_paragraph(obj) and not any(k in obj for k in ("paragraphs", "sections", "body")):
        return False
    meta = any(k in obj for k in SOURCE_ID_KEYS + ["doi", "DOI", "title", "authors", "license", "role", "paper_role"])
    if any(k in obj for k in ("paragraphs", "sections")):
        # "sections" must contain at least one section-ish item.
        return True if "paragraphs" in obj else isinstance(obj.get("sections"), (list, dict))
    if meta and any(k in obj for k in ("body", "content", "text", "full_text", "text_blocks", "blocks")):
        return True
    return False


def _derive_source_id_from_json(item: Mapping[str, Any], hint: str | None, file_stem: str) -> str | None:
    for key in SOURCE_ID_KEYS:
        value = item.get(key)
        if value not in (None, ""):
            return str(value)
    if hint:
        return str(hint)
    # A bare DOI is a stable identity, but is only used as a fallback.
    if item.get("doi") or item.get("DOI"):
        return f"doi:{normalize_doi(item.get('doi') or item.get('DOI'))}"
    return None


def _extract_section_records(
    value: Any,
    *,
    hint: str | None,
    section: str | None,
    fallback_id_prefix: str,
    inherited_kind: str | None = None,
    depth: int = 0,
) -> list[dict[str, Any]]:
    """Recursively extract paragraph records from a sections/body structure."""
    out: list[dict[str, Any]] = []
    if value is None or depth > 8:
        return out
    if isinstance(value, str):
        # Only split long strings (full text) into derived paragraphs.
        if len(value.strip()) >= 80:
            pieces = [p.strip() for p in re.split(r"\n\s*\n|\r\n\s*\r\n", value) if p.strip()]
            if len(pieces) == 1:
                pieces = [p.strip() for p in value.splitlines() if p.strip()]
            if not pieces:
                pieces = [value.strip()]
            for i, piece in enumerate(pieces, 1):
                out.append({
                    "cell": None,
                    "paragraph_id": f"{fallback_id_prefix}:p{i}",
                    "text": piece,
                    "section": section,
                    "kind": inherited_kind or "body",
                    "derived_id": True,
                })
        return out
    if isinstance(value, list):
        for i, item in enumerate(value):
            out.extend(_extract_section_records(
                item, hint=hint, section=section, fallback_id_prefix=f"{fallback_id_prefix}:list{i + 1}",
                inherited_kind=inherited_kind, depth=depth + 1,
            ))
        return out
    if not isinstance(value, dict):
        return out

    # A single paragraph record.
    text = _paragraph_text_of(value)
    if text is not None and not any(k in value for k in ("paragraphs", "sections")) and (
        _paragraph_id_of(value) is not None or not any(k in value for k in ("title", "title_group"))
    ):
        # Avoid treating a wrapper's "title" string as a paragraph.
        section_val = first_present(value, PARAGRAPH_SECTION_KEYS) or section
        pid = _paragraph_id_of(value)
        derived = bool(value.get("derived_id")) or pid is None or str(pid).startswith("derived:")
        return [{
            "cell": None,
            "paragraph_id": pid if pid else f"{fallback_id_prefix}:p1",
            "text": text,
            "section": str(section_val) if section_val else None,
            "kind": inherited_kind or first_present(value, ["kind", "type", "block_type"]) or "body",
            "derived_id": derived,
        }]

    # A section wrapper.
    section_title = first_present(value, ["title", "section_title", "heading", "name"])
    local_section = str(section_title) if section_title and isinstance(section_title, str) else section
    kind = first_present(value, ["kind", "type", "block_type"]) or inherited_kind
    for key in ("paragraphs", "body", "content", "text_blocks", "blocks", "sentences", "sections", "text", "full_text"):
        if key in value:
            out.extend(_extract_section_records(
                value[key], hint=hint, section=local_section,
                fallback_id_prefix=f"{fallback_id_prefix}:{key}", inherited_kind=kind, depth=depth + 1,
            ))
    return out


def _extract_paragraphs_from_container(obj: Mapping[str, Any], *, source_hint: str | None, file_stem: str) -> list[dict[str, Any]]:
    prefix = f"derived:{source_hint or file_stem}"
    # The container's title is the article title, not a section title.  Nested
    # section objects keep their own "title" because only this shallow copy is
    # stripped.
    container = dict(obj)
    container.pop("title", None)
    container.pop("article_title", None)
    records = _extract_section_records(container, hint=source_hint, section=None, fallback_id_prefix=prefix)
    # Deduplicate paragraphs that were reached from both a section wrapper and a
    # direct "paragraphs" key.
    seen = set()
    out = []
    for rec in records:
        key = (rec.get("paragraph_id"), normalize_ws(rec.get("text", "")))
        if key in seen:
            continue
        seen.add(key)
        out.append(rec)
    return out


def _walk_source_containers(
    obj: Any,
    *,
    path: Path,
    hint: str | None = None,
    depth: int = 0,
) -> list[dict[str, Any]]:
    """Find source containers in JSON without inheriting wrapper metadata."""
    results: list[dict[str, Any]] = []
    if depth > 6 or obj is None:
        return results
    if isinstance(obj, list):
        for item in obj:
            results.extend(_walk_source_containers(item, path=path, hint=hint, depth=depth + 1))
        return results
    if not isinstance(obj, dict):
        return results

    # A combined paragraph index can carry a source_id on some/all paragraph
    # rows while the wrapper's title/DOI belongs only to the first paper.
    # Split those rows before treating the wrapper as one paper container.
    paras_value = obj.get("paragraphs")
    rows: list[dict[str, Any]] = []
    if isinstance(paras_value, list):
        rows = [dict(r) for r in paras_value if isinstance(r, dict)]
    elif isinstance(paras_value, dict):
        for key, val in paras_value.items():
            if isinstance(val, dict):
                row = dict(val)
                row.setdefault("paragraph_id", key)
                rows.append(row)
            elif isinstance(val, str):
                rows.append({"paragraph_id": key, "text": val})
    if rows and any(first_present(r, SOURCE_ID_KEYS) is not None for r in rows if _paragraph_text_of(r)):
        container_explicit = hint or first_present(obj, SOURCE_ID_KEYS)
        container_sid = _derive_source_id_from_json(obj, hint, path.stem)
        groups: dict[str, list[dict[str, Any]]] = {}
        for row in rows:
            pid = _paragraph_id_of(row)
            text = _paragraph_text_of(row)
            if pid is None or text is None:
                continue
            row_sid = first_present(row, SOURCE_ID_KEYS)
            if row_sid is None:
                # A row without its own source id is only attributable when
                # the wrapper explicitly names one paper.  Otherwise skip it
                # rather than borrowing the first paper's metadata.
                if container_explicit is None:
                    continue
                row_sid = container_explicit
            groups.setdefault(str(row_sid), []).append({
                "paragraph_id": pid,
                "text": text,
                "section": first_present(row, PARAGRAPH_SECTION_KEYS),
                "kind": row.get("kind") or row.get("block_type") or "body",
                "derived_id": _paragraph_id_of(row) is None,
            })
        if groups:
            for sid, paragraphs in groups.items():
                own_meta = _container_meta(obj) if container_sid is not None and container_sid == sid else {}
                results.append({
                    "source_id_hint": sid,
                    "file": path,
                    "own_meta": own_meta,
                    "role_hint": _role_from_name(path),
                    "paragraphs": paragraphs,
                    "origin": "json_aggregate_rows",
                })
            return results

    if _looks_like_source_container(obj):
        source_id = _derive_source_id_from_json(obj, hint, path.stem)
        paragraphs = _extract_paragraphs_from_container(obj, source_hint=source_id, file_stem=path.stem)
        if paragraphs:
            results.append({
                "source_id_hint": source_id,
                "file": path,
                "own_meta": _container_meta(obj),
                "role_hint": _role_from_name(path),
                "paragraphs": paragraphs,
                "origin": "json_container",
            })
        return results

    for key in WRAPPER_KEYS:
        value = obj.get(key)
        if value is None:
            continue
        if isinstance(value, dict):
            # A source-id keyed mapping or a nested wrapper.
            for sub_key, sub_value in value.items():
                if isinstance(sub_value, dict):
                    results.extend(_walk_source_containers(
                        sub_value, path=path, hint=str(sub_key), depth=depth + 1,
                    ))
                elif isinstance(sub_value, list):
                    for item in sub_value:
                        if isinstance(item, dict):
                            results.extend(_walk_source_containers(
                                item, path=path, hint=str(sub_key), depth=depth + 1,
                            ))
        elif isinstance(value, list):
            for item in value:
                results.extend(_walk_source_containers(item, path=path, hint=None, depth=depth + 1))

    # Generic fallback for a source-id-keyed object that is not wrapped in one
    # of the names above (for example {"paper_a": {...}, "paper_b": {...}}).
    known = set(WRAPPER_KEYS)
    for key, value in obj.items():
        if key in known:
            continue
        if isinstance(value, dict) and _looks_like_source_container(value):
            results.extend(_walk_source_containers(value, path=path, hint=str(key), depth=depth + 1))
        elif isinstance(value, list) and value and all(isinstance(x, dict) for x in value):
            if any(_looks_like_source_container(x) for x in value):
                for item in value:
                    if isinstance(item, dict) and _looks_like_source_container(item):
                        results.extend(_walk_source_containers(item, path=path, hint=None, depth=depth + 1))
    return results


def _container_meta(obj: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "source_id": _derive_source_id_from_json(obj, None, ""),
        "doi": obj.get("doi") or obj.get("DOI"),
        "title": obj.get("title") or obj.get("article_title"),
        "authors": _normalize_authors(obj.get("authors") or obj.get("author")),
        "license": first_present(obj, ["license", "licence", "rights", "license_url", "licenseUrl"]),
        "role": first_present(obj, ["role", "paper_role", "paperRole", "designation"]),
        "url": first_present(obj, ["url", "source_url", "sourceUrl", "landing_page"]),
        "year": obj.get("year") or obj.get("publication_year"),
    }


def _role_from_name(path: Path) -> str | None:
    s = path.stem.casefold()
    if re.search(r"(^|[_\-. ])(primary|first|paper1|paper_1|article1|article_1)([_\-. ]|$)", s) or "primary" in s:
        return "primary"
    if re.search(r"(^|[_\-. ])(secondary|second|paper2|paper_2|article2|article_2)([_\-. ]|$)", s) or "secondary" in s:
        return "secondary"
    return None


def _collect_flat_paragraphs(obj: Any, path: Path, *, depth: int = 0) -> list[dict[str, Any]]:
    """Find flat paragraph arrays that carry a source_id on every row."""
    found: list[dict[str, Any]] = []
    if depth > 8:
        return found
    if isinstance(obj, list):
        if obj and any(isinstance(x, dict) for x in obj[:10]):
            rows = [x for x in obj if isinstance(x, dict)]
            if rows and all(
                any(k in r for k in PARAGRAPH_ID_KEYS) and bool(_paragraph_text_of(r)) and
                any(k in r for k in SOURCE_ID_KEYS)
                for r in rows[:10]
            ):
                # Group by the row-level source id.
                groups: dict[str, list[dict[str, Any]]] = {}
                for i, row in enumerate(rows, 1):
                    sid = first_present(row, SOURCE_ID_KEYS)
                    if sid is None:
                        continue
                    groups.setdefault(str(sid), []).append({
                        "paragraph_id": _paragraph_id_of(row) or f"derived:flat:{i}",
                        "text": _paragraph_text_of(row) or "",
                        "section": first_present(row, PARAGRAPH_SECTION_KEYS),
                        "kind": row.get("kind") or row.get("block_type") or "body",
                        "derived_id": _paragraph_id_of(row) is None,
                    })
                for sid, paragraphs in groups.items():
                    found.append({
                        "source_id_hint": sid,
                        "file": path,
                        "own_meta": {
                            "source_id": sid,
                            "doi": first_present(rows[0], ["doi", "DOI"]),
                            "title": None,
                            "authors": None,
                            "license": first_present(rows[0], ["license", "licence"]),
                            "role": None,
                        },
                        "role_hint": _role_from_name(path),
                        "paragraphs": paragraphs,
                        "origin": "flat_paragraph_rows",
                    })
                return found
        for item in obj:
            found.extend(_collect_flat_paragraphs(item, path, depth=depth + 1))
        return found
    if isinstance(obj, dict):
        for value in obj.values():
            if isinstance(value, (dict, list)):
                found.extend(_collect_flat_paragraphs(value, path, depth=depth + 1))
    return found


_PARAGRAPH_KEY_RE = re.compile(r"^(?:p|para|par|paragraph|sec|s|block|text)[-_]?\d+", re.IGNORECASE)


def _extract_bare_paragraph_file(doc: Any, path: Path) -> dict[str, Any] | None:
    """Handle a per-paper file that is just a paragraph list/mapping.

    The source metadata is then resolved from the manifest's file list (or the
    file role), not from wrapper metadata that may belong to another paper.
    """
    paragraphs: list[dict[str, Any]] = []
    if isinstance(doc, list):
        if not doc or not all(
            isinstance(item, str) or _looks_like_paragraph(item) for item in doc[:50]
        ):
            return None
        if all(isinstance(item, str) for item in doc):
            rows = [
                {"paragraph_id": f"derived:{path.stem}:p{i}", "text": item, "derived_id": True}
                for i, item in enumerate(doc, 1)
                if item.strip()
            ]
        else:
            rows = doc
        paragraphs = _extract_section_records(
            rows, hint=None, section=None, fallback_id_prefix=f"derived:{path.stem}"
        )
    elif isinstance(doc, dict):
        if _looks_like_paragraph(doc):
            paragraphs = _extract_section_records(
                doc, hint=None, section=None, fallback_id_prefix=f"derived:{path.stem}"
            )
        elif doc and all(
            (_PARAGRAPH_KEY_RE.match(str(k)) and (
                isinstance(v, str) or (isinstance(v, dict) and bool(_paragraph_text_of(v)))
            )) for k, v in doc.items()
        ):
            rows = []
            for key, val in doc.items():
                row = dict(val) if isinstance(val, dict) else {"text": val}
                row.setdefault("paragraph_id", key)
                rows.append(row)
            paragraphs = _extract_section_records(
                rows, hint=None, section=None, fallback_id_prefix=f"derived:{path.stem}"
            )
        elif isinstance(doc.get("text", doc.get("full_text")), str) and len(
            doc.get("text", doc.get("full_text")) or ""
        ) >= 80:
            paragraphs = _extract_section_records(
                doc.get("text", doc.get("full_text")), hint=None, section=None,
                fallback_id_prefix=f"derived:{path.stem}",
            )
    if not paragraphs:
        return None
    return {
        "source_id_hint": None,
        "file": path,
        "own_meta": {},
        "role_hint": _role_from_name(path),
        "paragraphs": paragraphs,
        "origin": "bare_paragraph_file",
    }


# ---------------------------------------------------------------------------
# JATS XML extraction
# ---------------------------------------------------------------------------

def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def _xml_text(elem: ET.Element | None) -> str:
    if elem is None:
        return ""
    return normalize_ws(" ".join(elem.itertext()))


def _xml_find_first(root: ET.Element, local_name: str) -> ET.Element | None:
    for elem in root.iter():
        if _local(elem.tag) == local_name:
            return elem
    return None


def _xml_meta(root: ET.Element) -> dict[str, Any]:
    doi = None
    for elem in root.iter():
        if _local(elem.tag) == "article-id" and elem.attrib.get("pub-id-type", "").casefold() == "doi":
            doi = _xml_text(elem) or elem.attrib.get("id")
            break
    title_elem = _xml_find_first(root, "article-title")
    authors = []
    for contrib in root.iter():
        if _local(contrib.tag) == "contrib":
            surname = _xml_find_first(contrib, "surname")
            given = _xml_find_first(contrib, "given-names")
            name = normalize_ws(" ".join(x for x in (_xml_text(surname), _xml_text(given)) if x))
            if name:
                authors.append(name)
    license_text = None
    lic = _xml_find_first(root, "license")
    if lic is not None:
        license_text = _xml_text(lic) or lic.attrib.get("href") or lic.attrib.get(
            "{http://www.w3.org/1999/xlink}href"
        )
    return {
        "doi": doi,
        "title": _xml_text(title_elem) or None,
        "authors": authors or None,
        "license": license_text,
    }


def _extract_xml(path: Path) -> dict[str, Any] | None:
    try:
        tree = ET.parse(path)
    except (ET.ParseError, OSError):
        return None
    root = tree.getroot()

    def walk(elem: ET.Element, section: str | None, kind: str) -> Iterable[dict[str, Any]]:
        tag = _local(elem.tag)
        if tag in ("back", "ref-list", "fn-group"):
            return
        if tag == "sec":
            title = None
            for child in elem:
                if _local(child.tag) == "title":
                    title = _xml_text(child) or None
                    break
            if title:
                section = title
        if tag == "abstract":
            kind = "abstract"
        if tag == "p":
            ptext = _xml_text(elem)
            if not ptext:
                return
            pid = elem.attrib.get("id") or elem.attrib.get("{http://www.w3.org/XML/1998/namespace}id")
            yield {
                "paragraph_id": str(pid) if pid else f"derived:{path.stem}:p{hashlib_counter[0]}",
                "text": ptext,
                "section": section,
                "kind": kind,
                "derived_id": not bool(pid),
            }
            return
        for child in elem:
            yield from walk(child, section, kind)

    hashlib_counter = [0]
    paragraphs = []
    for rec in walk(root, None, "body"):
        hashlib_counter[0] += 1
        paragraphs.append(rec)
    if not paragraphs:
        return None
    meta = _xml_meta(root)
    return {
        "source_id_hint": f"doi:{normalize_doi(meta['doi'])}" if meta.get("doi") else None,
        "file": path,
        "own_meta": meta,
        "role_hint": _role_from_name(path),
        "paragraphs": paragraphs,
        "origin": "jats_xml",
    }


# ---------------------------------------------------------------------------
# Source mapping and normalization
# ---------------------------------------------------------------------------

def _manifest_match(
    record: Mapping[str, Any],
    entries: list[dict[str, Any]],
    *,
    file_rel: str,
    file_name: str,
    file_stem: str,
) -> tuple[dict[str, Any] | None, str | None]:
    hint = record.get("source_id_hint")
    meta = record.get("own_meta") or {}
    hint_s = str(hint) if hint not in (None, "") else None
    doi = normalize_doi(meta.get("doi") or "")
    title_norm = normalize_label(meta.get("title") or "")
    role = record.get("role_hint") or (str(meta.get("role")).lower() if meta.get("role") else None)

    # 1. explicit source id
    if hint_s:
        for entry in entries:
            if str(entry.get("source_id")) == hint_s:
                return entry, "source_id"
        for entry in entries:
            if entry.get("doi") and normalize_doi(entry["doi"]) == normalize_doi(hint_s):
                return entry, "doi_from_hint"
    # 2. DOI
    if doi:
        for entry in entries:
            if entry.get("doi") and normalize_doi(entry["doi"]) == doi:
                return entry, "doi"
    # 3. title
    if title_norm:
        for entry in entries:
            if entry.get("title") and normalize_label(entry["title"]) == title_norm:
                return entry, "title"
    # 4. file list
    for entry in entries:
        for f in entry.get("files") or []:
            if not isinstance(f, str):
                continue
            fname = Path(f).name.casefold()
            if fname in {file_name.casefold(), file_stem.casefold()} or file_rel.casefold().endswith(f.casefold()):
                return entry, "file"
    # 5. unique role (primary/secondary), only when exactly one manifest entry has that role
    if role:
        role_matches = [e for e in entries if e.get("role") and str(e["role"]).casefold() == str(role).casefold()]
        if len(role_matches) == 1:
            return role_matches[0], "role"
    return None, None


def _override_match(
    record: Mapping[str, Any], override: Mapping[str, Any], *, file_rel: str, file_name: str, file_stem: str
) -> tuple[dict[str, Any] | None, str | None]:
    meta = record.get("own_meta") or {}
    candidates: list[tuple[str, Any]] = []
    if record.get("source_id_hint") is not None:
        candidates.append(("source_id", record.get("source_id_hint")))
    if meta.get("doi"):
        candidates.append(("doi", meta.get("doi")))
    if meta.get("title"):
        candidates.append(("title", meta.get("title")))
    candidates.extend([
        ("file", file_rel),
        ("file_name", file_name),
        ("file_stem", file_stem),
    ])
    for _, key in candidates:
        if key is None:
            continue
        for map_key, map_value in override.items():
            if key == map_key or str(key).casefold() == str(map_key).casefold():
                if not isinstance(map_value, str):
                    raise LKGError("source-map values must be source-id strings")
                return {
                    "source_id": map_value,
                    "doi": None, "title": None, "authors": None, "license": None,
                    "license_url": None, "url": None, "role": None, "files": [],
                    "hashes": {}, "publisher": None, "year": None, "source_path": None,
                }, "override"
    return None, None


def _clean_meta(meta: Mapping[str, Any] | None) -> dict[str, Any]:
    if not isinstance(meta, Mapping):
        return {}
    return {
        key: meta.get(key) for key in ("doi", "title", "authors", "license", "url", "role", "year")
        if meta.get(key) not in (None, "", [], {})
    }


def bootstrap(
    input_dir: str | Path,
    work_dir: str | Path,
    *,
    case_path: str | Path | None = None,
    source_map_path: str | Path | None = None,
) -> dict[str, Any]:
    input_dir = Path(input_dir)
    work_dir = Path(work_dir)
    if not input_dir.exists() or not input_dir.is_dir():
        raise LKGError(f"Input directory does not exist or is not a directory: {input_dir}")

    warnings: list[str] = []
    errors: list[str] = []

    files = sorted(p for p in input_dir.rglob("*") if p.is_file())
    json_files = [p for p in files if p.suffix.lower() == ".json"]
    xml_files = [p for p in files if p.suffix.lower() == ".xml"]
    rel = lambda p: p.relative_to(input_dir).as_posix()

    input_file_info = []
    for p in files:
        try:
            info = {"path": rel(p), "bytes": p.stat().st_size, "sha256": sha256_file(p)}
        except OSError:
            info = {"path": rel(p), "bytes": None, "sha256": None}
        input_file_info.append(info)

    json_docs: dict[Path, Any] = {}
    for p in json_files:
        try:
            json_docs[p] = read_json(p)
        except LKGError as exc:
            warnings.append(f"Could not parse JSON {rel(p)}: {exc}")

    # ---- manifest -------------------------------------------------------
    manifest_path = None
    manifest_candidates = [p for p in json_files if "manifest" in p.stem.casefold() and p in json_docs]
    if manifest_candidates:
        manifest_path = manifest_candidates[0]
        if len(manifest_candidates) > 1:
            warnings.append(
                "Multiple manifest files found; using "
                f"{rel(manifest_path)} and ignoring {', '.join(rel(p) for p in manifest_candidates[1:])}."
            )
    if manifest_path is None:
        for p in sorted(json_docs):
            if _looks_like_manifest(json_docs[p]) and not _contains_paragraph_payload(json_docs[p]):
                manifest_path = p
                warnings.append(f"No file named *manifest* found; inferred manifest from {rel(p)}.")
                break
    manifest_entries = _extract_manifest_entries(json_docs[manifest_path]) if manifest_path else []
    if manifest_path is None:
        warnings.append("No corpus manifest found. Source IDs will be derived from the material files.")

    # ---- case -----------------------------------------------------------
    case_file = None
    case_data: Any = {}
    if case_path:
        cp = Path(case_path)
        if not cp.is_absolute():
            cp = input_dir / cp
        if not cp.exists():
            raise LKGError(f"Case file not found: {cp}")
        case_file = cp
        case_data = read_json(cp)
    else:
        if (input_dir / "case.json").exists():
            case_file = input_dir / "case.json"
        else:
            named = [p for p in json_files if "case" in p.stem.casefold() and p in json_docs]
            if named:
                case_file = named[0]
            else:
                for p in json_files:
                    doc = json_docs.get(p)
                    if isinstance(doc, dict) and any(k in doc for k in ("case_id", "caseId", "caseID")):
                        case_file = p
                        break
        if case_file is not None:
            case_data = json_docs.get(case_file) or read_json(case_file)
    if case_file is None:
        warnings.append("No case.json found; case_id will be derived from the manifest or input directory.")
        case_data = {}
    if manifest_path is not None and case_file is not None and manifest_path == case_file and not any(
        "manifest" in p.stem.casefold() for p in json_files
    ):
        warnings.append(
            f"{rel(case_file)} looked like a manifest but is the case file; ignored it as a manifest source."
        )
        manifest_path = None
        manifest_entries = []
    if not isinstance(case_data, dict):
        warnings.append("case file is not a JSON object; using it only as a fallback case_id source.")
        case_data = {}

    case_id = first_present(case_data, CASE_ID_KEYS)
    case_id_source = "case.json" if case_id is not None else None
    if case_id is None:
        for entry in manifest_entries:
            pass
        for p, doc in json_docs.items():
            if isinstance(doc, dict):
                value = first_present(doc, ["case_id", "caseId", "caseID", "corpus_id", "corpusId"])
                if value is not None:
                    case_id = value
                    case_id_source = rel(p)
                    break
    if case_id is None:
        case_id = input_dir.name
        case_id_source = "input_directory_name"
    case_id = str(case_id)

    contract, contract_path = find_nested_key(case_data, CONTRACT_KEYS)
    if contract is None:
        warnings.append("No output_contract field found in case.json; read task.md for required fields.")
    required_fields, field_mode = extract_contract_field_names(contract) if contract is not None else ([], "none")

    task_candidates = []
    if (input_dir / "task.md").exists():
        task_candidates.append(input_dir / "task.md")
    if isinstance(case_data, dict):
        for key in ("task_md", "task_path", "task_file", "instruction_file"):
            val = case_data.get(key)
            if isinstance(val, str):
                p = (input_dir / val) if not Path(val).is_absolute() else Path(val)
                if p.exists():
                    task_candidates.append(p)
    if isinstance(case_data, dict) and isinstance(case_data.get("task"), str) and len(case_data["task"]) > 20:
        # Preserve inline task text in the profile; no separate file needed.
        pass
    task_file = task_candidates[0] if task_candidates else None
    task_text = ""
    if task_file is not None:
        try:
            task_text = read_text(task_file)
        except LKGError:
            task_text = ""
    elif isinstance(case_data, dict) and isinstance(case_data.get("task"), str):
        task_text = case_data["task"]

    # ---- source map -----------------------------------------------------
    override: dict[str, Any] = {}
    if source_map_path:
        smp = Path(source_map_path)
        if not smp.is_absolute():
            smp = input_dir / smp
        sm = read_json(smp)
        if not isinstance(sm, dict):
            raise LKGError("source map must be a JSON object of {matcher: source_id}")
        override = sm
        warnings.append(f"Applied manual source map from {smp.name}.")

    # ---- extract raw records -------------------------------------------
    raw_records: list[dict[str, Any]] = []
    for p in sorted(json_files):
        doc = json_docs.get(p)
        if doc is None:
            continue
        # Do not treat the case file or manifest as paper containers.
        if case_file is not None and p == case_file:
            continue
        if manifest_path is not None and p == manifest_path:
            continue
        containers = _walk_source_containers(doc, path=p)
        flat = _collect_flat_paragraphs(doc, p)
        raw_records.extend(containers)
        raw_records.extend(flat)
        if not containers and not flat:
            bare = _extract_bare_paragraph_file(doc, p)
            if bare is not None:
                raw_records.append(bare)
    for p in sorted(xml_files):
        rec = _extract_xml(p)
        if rec is not None:
            raw_records.append(rec)
        else:
            warnings.append(f"Could not extract paragraphs from XML {rel(p)} (malformed or no <p> elements).")

    # De-duplicate exact raw records reached by more than one traversal.
    deduped_raw: list[dict[str, Any]] = []
    seen_raw = set()
    for rec in raw_records:
        psec = tuple((x.get("paragraph_id"), normalize_ws(x.get("text", ""))) for x in rec.get("paragraphs", []))
        # Ignore ``origin`` here: the generic flat-row scan and the aggregate
        # container scan intentionally reach the same paragraphs twice.  Keep
        # the first (container-aware, section-preserving) record.
        sig = (rel(rec["file"]), rec.get("source_id_hint"), psec)
        if sig in seen_raw:
            continue
        seen_raw.add(sig)
        deduped_raw.append(rec)
    raw_records = deduped_raw
    if not raw_records:
        errors.append("No paper paragraphs were found in the input directory.")

    # ---- map each raw record to a final source ID -----------------------
    mapped: list[dict[str, Any]] = []
    for rec in raw_records:
        p = rec["file"]
        f_rel = rel(p)
        m_entry, method = _override_match(rec, override, file_rel=f_rel, file_name=p.name, file_stem=p.stem) if override else (None, None)
        if m_entry is None:
            m_entry, method = _manifest_match(rec, manifest_entries, file_rel=f_rel, file_name=p.name, file_stem=p.stem)
        key = None
        if m_entry is not None:
            key = m_entry.get("source_id")
        if not key:
            # Preserve a real source id from the file's own content.
            key = rec.get("source_id_hint") or f"file:{p.stem}"
            method = method or "own_id_or_filename"
            warnings.append(
                f"Source in {f_rel} has no manifest match; using source_id '{key}'. "
                "Check normalized/sources.json and use --source-map if this is wrong."
            )
        rec2 = dict(rec)
        rec2["final_source_id"] = str(key)
        rec2["mapping_method"] = method
        rec2["manifest_entry"] = m_entry
        mapped.append(rec2)

    # Second pass: unify sources with the same DOI when no manifest matched.
    doi_to_key: dict[str, str] = {}
    for rec in mapped:
        entry = rec.get("manifest_entry")
        doi = normalize_doi((entry or {}).get("doi") or (rec.get("own_meta") or {}).get("doi") or "")
        if doi:
            doi_to_key.setdefault(doi, rec["final_source_id"])
    for rec in mapped:
        entry = rec.get("manifest_entry")
        doi = normalize_doi((entry or {}).get("doi") or (rec.get("own_meta") or {}).get("doi") or "")
        if doi and doi_to_key.get(doi) and rec["final_source_id"] not in (doi_to_key[doi],):
            if rec.get("mapping_method") not in ("source_id", "override", "doi", "file", "role", "title"):
                rec["final_source_id"] = doi_to_key[doi]
                rec["mapping_method"] = "same_doi"
            elif entry is None:
                rec["final_source_id"] = doi_to_key[doi]
                rec["mapping_method"] = "same_doi"

    # ---- assemble per-source metadata and paragraphs --------------------
    by_source: dict[str, dict[str, Any]] = {}
    manifest_by_id = {str(e.get("source_id")): e for e in manifest_entries if e.get("source_id")}
    order_hint: dict[str, int] = {}
    for i, e in enumerate(manifest_entries):
        if e.get("source_id"):
            order_hint.setdefault(str(e["source_id"]), i)

    for rec in mapped:
        sid = rec["final_source_id"]
        entry = manifest_by_id.get(sid) or rec.get("manifest_entry")
        rec_meta = _clean_meta(entry)
        own = _clean_meta(rec.get("own_meta"))
        if not rec_meta.get("source_id"):
            rec_meta["source_id"] = sid
        # Fill only fields that belong to this mapped source's own record.
        for key in ("doi", "title", "authors", "license", "url", "year"):
            if not rec_meta.get(key) and own.get(key):
                rec_meta[key] = own[key]
        if not rec_meta.get("role"):
            if own.get("role"):
                rec_meta["role"] = own["role"]
            elif rec.get("role_hint"):
                rec_meta["role"] = rec["role_hint"]
        if entry is None:
            # Preserve manifest-equivalent fields for audit.
            rec_meta["source_id"] = sid
            rec_meta["files"] = []
            rec_meta["hashes"] = {}
        else:
            rec_meta["files"] = list(entry.get("files") or [])
            rec_meta["hashes"] = dict(entry.get("hashes") or {})
            for key in ("license_url", "publisher", "url"):
                if not rec_meta.get(key) and entry.get(key):
                    rec_meta[key] = entry[key]
        bucket = by_source.setdefault(sid, {
            "meta": rec_meta,
            "paragraphs": {},
            "files": [],
            "origins": [],
            "meta_candidates": [],
        })
        # If a later record has metadata for a field still missing, fill it.
        for key in ("doi", "title", "authors", "license", "url", "year", "role", "license_url", "publisher"):
            if not bucket["meta"].get(key) and rec_meta.get(key):
                bucket["meta"][key] = rec_meta[key]
        if rec_meta:
            bucket["meta_candidates"].append({
                "file": rel(rec["file"]),
                "origin": rec.get("origin"),
                "doi": rec_meta.get("doi"),
                "title": rec_meta.get("title"),
            })
        for f in [rel(rec["file"])]:
            if f not in bucket["files"]:
                bucket["files"].append(f)
        if rec.get("origin") not in bucket["origins"]:
            bucket["origins"].append(rec.get("origin"))

        # rank: per-paper material JSON first, aggregate index second, XML third.
        name = rec["file"].name.casefold()
        if "material" in name and name not in ("material.json",):
            priority = 0
        elif name == "material.json":
            priority = 1
        elif rec["file"].suffix.lower() == ".json":
            priority = 2
        else:
            priority = 3
        for para in rec["paragraphs"]:
            pid = str(para.get("paragraph_id"))
            candidate = {
                "source_id": sid,
                "paragraph_id": pid,
                "text": normalize_ws(para.get("text", "")),
                "section": normalize_ws(para.get("section")) if para.get("section") else None,
                "kind": para.get("kind") or "body",
                "official_paragraph_id": not bool(para.get("derived_id")),
                "derived_id": bool(para.get("derived_id")),
                "file": rel(rec["file"]),
                "priority": priority,
                "origin": rec.get("origin"),
            }
            existing = bucket["paragraphs"].get(pid)
            if existing is None:
                bucket["paragraphs"][pid] = candidate
            else:
                old_files = existing.setdefault("files", [existing.get("file")])
                if candidate["file"] not in old_files:
                    old_files.append(candidate["file"])
                if existing["text"] != candidate["text"]:
                    if candidate["priority"] < existing["priority"]:
                        # keep old file list for audit
                        candidate["files"] = old_files
                        candidate["competing_files"] = old_files
                        bucket["paragraphs"][pid] = candidate
                        warnings.append(
                            f"Paragraph {sid}/{pid} has differing text across sources; "
                            f"using {candidate['file']} (higher priority)."
                        )
                    else:
                        warnings.append(
                            f"Paragraph {sid}/{pid} has differing text in {candidate['file']}; "
                            f"keeping {existing['file']}."
                        )

    # Remove non-serializable temp data from meta candidates and ensure required fields.
    sources: list[dict[str, Any]] = []
    for sid, bucket in by_source.items():
        paras = sorted(bucket["paragraphs"].values(), key=lambda x: x["paragraph_id"])
        if not paras:
            continue
        meta = bucket["meta"]
        meta["source_id"] = sid
        meta.setdefault("doi", None)
        meta.setdefault("title", None)
        meta.setdefault("authors", None)
        meta.setdefault("license", None)
        meta.setdefault("role", None)
        meta["files"] = sorted(set(bucket["files"] + list(meta.get("files") or [])))
        meta["paragraph_count"] = len(paras)
        meta["derived_paragraph_ids"] = sum(1 for p in paras if p["derived_id"])
        meta["meta_candidates"] = bucket["meta_candidates"]
        meta["origins"] = bucket["origins"]
        sources.append({"meta": meta, "paragraphs": paras})

    def source_sort(s: dict[str, Any]) -> tuple[int, int, str]:
        sid = s["meta"]["source_id"]
        role = (s["meta"].get("role") or "").casefold()
        role_rank = 0 if role == "primary" else 1 if role == "secondary" else 2
        return (order_hint.get(sid, 10_000) if sid in order_hint else 10_000, role_rank, sid)

    sources.sort(key=source_sort)

    if not sources:
        errors.append("No usable paragraphs were extracted. None of the input JSON/XML shapes matched.")
    for entry in manifest_entries:
        msid = str(entry.get("source_id"))
        if msid not in by_source and (entry.get("title") or entry.get("doi")):
            warnings.append(
                f"Manifest source '{msid}' has no paragraphs mapped to it. "
                "Check the file/source mapping; use --source-map to correct it."
            )
    if any(s["meta"].get("derived_paragraph_ids") for s in sources):
        warnings.append(
            "Some paragraphs had no organization-provided paragraph ID; derived IDs were created "
            "and marked official_paragraph_id=false. Use original JATS IDs whenever available."
        )
    if any(not s["meta"].get("title") for s in sources):
        warnings.append("At least one source has no title metadata. Titles were not borrowed from another paper.")
    if any(not s["meta"].get("doi") for s in sources):
        warnings.append("At least one source has no DOI metadata. Do not fill it from the other paper.")
    # Identical DOIs across distinct source ids are a warning, not an automatic merge.
    seen_dois: dict[str, str] = {}
    for s in sources:
        doi = normalize_doi(s["meta"].get("doi") or "")
        if doi:
            if doi in seen_dois and seen_dois[doi] != s["meta"]["source_id"]:
                warnings.append(
                    f"Sources {seen_dois[doi]} and {s['meta']['source_id']} share DOI {doi}; "
                    "check whether they are two representations of the same paper."
                )
            seen_dois[doi] = s["meta"]["source_id"]

    # ---- write normalized outputs --------------------------------------
    norm_dir = work_dir / "normalized"
    norm_dir.mkdir(parents=True, exist_ok=True)
    paragraphs_out: list[dict[str, Any]] = []
    source_summaries: list[dict[str, Any]] = []
    for s in sources:
        meta = s["meta"]
        sid = meta["source_id"]
        for p in s["paragraphs"]:
            paragraphs_out.append(p)
        source_summaries.append({
            **meta,
            "reading_view": f"read/{sanitize_filename(sid)}.txt",
        })
    write_json(norm_dir / "sources.json", source_summaries)
    write_jsonl(norm_dir / "paragraphs.jsonl", paragraphs_out)

    # Reading views.
    read_dir = work_dir / "read"
    read_dir.mkdir(parents=True, exist_ok=True)
    for s in sources:
        sid = s["meta"]["source_id"]
        lines = []
        for p in s["paragraphs"]:
            lines.append(f"[{p['paragraph_id']}] {p['text']}")
        write_text(read_dir / f"{sanitize_filename(sid)}.txt", "\n".join(lines) + "\n")

    case_profile = {
        "schema_version": "lkg-case-profile/1.0",
        "generated_at": now_iso(),
        "case_id": case_id,
        "case_id_source": case_id_source,
        "case_file": rel(case_file) if case_file else None,
        "task_file": rel(task_file) if task_file else None,
        "task_sha256": sha256_text(task_text) if task_text else None,
        "task_excerpt": task_text[:2000] if task_text else None,
        "output_contract": contract,
        "output_contract_source_path": contract_path,
        "required_fields": required_fields,
        "required_fields_mode": field_mode,
        "expected_source_ids": unique_preserve([
            str(e["source_id"]) for e in manifest_entries
            if e.get("source_id") and (e.get("doi") or e.get("title"))
        ]),
    }
    write_json(norm_dir / "case_profile.json", case_profile)

    # Compact brief for the Agent.
    brief_lines = [
        "# Case brief (generated by lkg bootstrap)",
        "",
        f"- case_id: `{case_id}` (from {case_id_source})",
        f"- input directory: `{input_dir}`",
        f"- task file: `{case_profile['task_file']}`",
        f"- output contract: {'present' if contract is not None else 'not found in case.json'}",
        f"- required-field candidates ({field_mode}): {', '.join(required_fields) if required_fields else 'none detected'}",
        "",
        "Read `/input/task.md` and the original material files. Do not invent metadata.",
        "",
        "## Sources",
        "",
        "| source_id | role | DOI | paragraphs | official IDs | reading view |",
        "|---|---|---|---:|---:|---|",
    ]
    for s in source_summaries:
        title = s.get("title") or "UNKNOWN TITLE"
        doi = s.get("doi") or "UNKNOWN DOI"
        official = s["paragraph_count"] - s["derived_paragraph_ids"]
        brief_lines.append(
            f"| `{s['source_id']}` | {s.get('role') or '?'} | {doi} | {s['paragraph_count']} | "
            f"{official}/{s['paragraph_count']} | `{s['reading_view']}` |"
        )
    if warnings:
        brief_lines += ["", "## Warnings", ""] + [f"- {w}" for w in warnings]
    if errors:
        brief_lines += ["", "## Errors", ""] + [f"- {e}" for e in errors]
    brief_lines += [
        "",
        "## Next",
        "",
        "1. Author `/app/work/annotations.json` using the exact paragraph IDs and quotes from the reading views.",
        "2. Run `lkg.py build` to validate evidence and assemble the graph.",
        "3. Inspect build_report.json for validation warnings and cross-paper alignment candidates.",
        "4. Revise alignments/queries if needed, rebuild, then run `lkg.py query` and `lkg.py finalize`.",
        "",
    ]
    write_text(work_dir / "case_brief.md", "\n".join(brief_lines))

    report = {
        "schema_version": "lkg-bootstrap/1.0",
        "generated_at": now_iso(),
        "ok": not errors,
        "input_dir": str(input_dir),
        "work_dir": str(work_dir),
        "case_id": case_id,
        "case_id_source": case_id_source,
        "manifest_file": rel(manifest_path) if manifest_path else None,
        "task_file": rel(task_file) if task_file else None,
        "output_contract_present": contract is not None,
        "required_fields": required_fields,
        "required_fields_mode": field_mode,
        "sources": [
            {
                "source_id": s["source_id"],
                "title": s.get("title"),
                "doi": s.get("doi"),
                "authors": s.get("authors"),
                "license": s.get("license"),
                "role": s.get("role"),
                "paragraph_count": s["paragraph_count"],
                "official_paragraph_ids": s["paragraph_count"] - s["derived_paragraph_ids"],
                "derived_paragraph_ids": s["derived_paragraph_ids"],
                "files": s.get("files"),
                "origins": s.get("origins"),
                "reading_view": s["reading_view"],
            }
            for s in source_summaries
        ],
        "warnings": warnings,
        "errors": errors,
        "input_files": input_file_info,
        "paths": {
            "sources": "normalized/sources.json",
            "paragraphs": "normalized/paragraphs.jsonl",
            "case_profile": "normalized/case_profile.json",
            "case_brief": "case_brief.md",
            "reading_views": "read/",
        },
        "next": "Read case_brief.md and the case task, then author annotations.json.",
    }
    write_json(work_dir / "bootstrap_report.json", report)
    return report
