"""Shared helpers for the Literature Knowledge Graph (LKG) toolkit.

Only the Python standard library is used.  Paths are handled with pathlib so the
same scripts run on Linux (the evaluation image) and Windows (the author's
development machine).
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import unicodedata
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Iterator, Mapping

TOOL_VERSION = "1.0.0"
GRAPH_SCHEMA = "lkg-graph/1.0"
ANALYSIS_SCHEMA = "lkg-analysis/1.0"
RESULT_SCHEMA = "lkg-result/1.0"

_WS_RE = re.compile(r"\s+")
_ZERO_WIDTH = dict.fromkeys(map(ord, "\u200b\u200c\u200d\ufeff\u00ad"), None)
_NORM_PUNCT_RE = re.compile(r"[^\w\u4e00-\u9fff]+", flags=re.UNICODE)


class LKGError(Exception):
    """A user-facing error with an actionable message."""


class BuildError(LKGError):
    """Validation failed; ``report`` carries all collected diagnostics."""

    def __init__(self, message: str, report: dict[str, Any] | None = None):
        super().__init__(message)
        self.report = report or {}


def now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def sha256_file(path: str | Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def read_text(path: str | Path) -> str:
    path = Path(path)
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise LKGError(f"Cannot read {path}: {exc}") from exc
    for encoding in ("utf-8-sig", "utf-8"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    # Latin-1 never fails; keep an explicit warning in the caller's report.
    return raw.decode("latin-1", errors="replace")


def read_json(path: str | Path) -> Any:
    path = Path(path)
    text = read_text(path)
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        raise LKGError(
            f"Cannot parse JSON {path} at line {exc.lineno}, column {exc.colno}: {exc.msg}. "
            "Fix comments/trailing commas before retrying."
        ) from exc


def write_text(path: str | Path, text: str) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(text)
    os.replace(tmp, path)


def write_json(path: str | Path, data: Any, *, indent: int = 2) -> None:
    text = json.dumps(data, ensure_ascii=False, indent=indent, sort_keys=False)
    write_text(path, text + "\n")


def write_jsonl(path: str | Path, rows: Iterable[Mapping[str, Any]]) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
        for row in rows:
            fh.write(json.dumps(row, ensure_ascii=False, sort_keys=False) + "\n")
    os.replace(tmp, path)


def read_jsonl(path: str | Path) -> list[dict[str, Any]]:
    path = Path(path)
    if not path.exists():
        return []
    rows: list[dict[str, Any]] = []
    for i, line in enumerate(read_text(path).splitlines(), 1):
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError as exc:
            raise LKGError(f"Cannot parse JSONL {path} line {i}: {exc}") from exc
        if isinstance(obj, dict):
            rows.append(obj)
    return rows


def normalize_ws(value: Any) -> str:
    """Collapse all whitespace runs to one space and strip."""
    return _WS_RE.sub(" ", str(value)).strip()


def normalize_for_quote(value: Any) -> str:
    """Normalize Unicode width/zero-width chars and whitespace for matching.

    Case and punctuation are preserved: a quote is still checked verbatim apart
    from harmless whitespace/Unicode-width differences.
    """
    s = unicodedata.normalize("NFKC", str(value)).translate(_ZERO_WIDTH)
    s = s.replace("\u00a0", " ").replace("\u2007", " ").replace("\u202f", " ")
    return normalize_ws(s)


def normalize_label(value: Any) -> str:
    """Normalize a scientific name/alias for lookup and candidate generation."""
    s = normalize_for_quote(value).casefold()
    s = _NORM_PUNCT_RE.sub(" ", s)
    return normalize_ws(s)


def compact_label(value: Any) -> str:
    return re.sub(r"[\W_]+", "", normalize_for_quote(value).casefold(), flags=re.UNICODE)


def normalize_doi(value: Any) -> str:
    s = normalize_for_quote(value or "").casefold()
    s = re.sub(r"^https?://(dx\.)?doi\.org/", "", s)
    s = re.sub(r"^doi:\s*", "", s)
    return s.strip().rstrip(".")


def is_doi_like(value: Any) -> bool:
    return bool(re.match(r"^10\.\d{4,9}/\S+$", normalize_doi(value)))


def sanitize_filename(value: str, *, max_len: int = 60) -> str:
    s = re.sub(r"[^A-Za-z0-9._-]+", "_", str(value)).strip("._-")
    if not s:
        s = "source"
    if len(s) > max_len:
        digest = sha256_text(s)[:8]
        s = s[: max_len - 9] + "_" + digest
    return s


def first_present(mapping: Mapping[str, Any] | None, keys: Iterable[str]) -> Any:
    if not isinstance(mapping, Mapping):
        return None
    for key in keys:
        if key in mapping and mapping[key] not in (None, "", [], {}):
            return mapping[key]
    return None


def as_list(value: Any) -> list[Any]:
    if value is None:
        return []
    if isinstance(value, list):
        return value
    if isinstance(value, tuple):
        return list(value)
    return [value]


def unique_preserve(values: Iterable[Any]) -> list[Any]:
    seen: set[str] = set()
    out: list[Any] = []
    for value in values:
        key = json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)
        if key not in seen:
            seen.add(key)
            out.append(value)
    return out


def iter_dicts(obj: Any, *, max_depth: int = 8) -> Iterator[dict[str, Any]]:
    """Depth-first walk of dicts inside a JSON value."""
    stack: list[tuple[Any, int]] = [(obj, 0)]
    while stack:
        node, depth = stack.pop()
        if isinstance(node, dict):
            yield node
            if depth < max_depth:
                stack.extend((v, depth + 1) for v in node.values())
        elif isinstance(node, list) and depth < max_depth:
            stack.extend((v, depth + 1) for v in node)


def stringify_evidence_line(source_id: str, paragraph_id: str, quote: str) -> str:
    return f"{source_id} | {paragraph_id} | {quote}"


def print_json(data: Any) -> None:
    print(json.dumps(data, ensure_ascii=False, indent=2))


def eprint(*args: Any) -> None:
    print(*args, file=sys.stderr)
