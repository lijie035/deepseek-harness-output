#!/usr/bin/env python3
"""Package self-check for the weekly-skill submission.

Checks the Skill resource limits and hygiene rules, without network access:
- at most 50 UTF-8 text files;
- at most 500 KB per file and 2 MB total;
- no symlinks, binaries, or forbidden document/image formats;
- valid SKILL.md frontmatter;
- all JSON documents parse;
- obvious credential/API-key patterns do not occur.
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MAX_FILES = 50
MAX_FILE_BYTES = 500 * 1024
MAX_TOTAL_BYTES = 2 * 1024 * 1024
IGNORED_DIR_NAMES = {"__pycache__", ".pytest_cache", ".git", ".mypy_cache", ".ruff_cache"}
IGNORED_SUFFIXES = {".pyc", ".pyo"}
FORBIDDEN_SUFFIXES = {
    ".pdf", ".docx", ".pptx", ".xlsx", ".doc", ".ppt", ".xls", ".png", ".jpg", ".jpeg",
    ".gif", ".bmp", ".webp", ".tif", ".tiff", ".zip", ".tgz", ".gz", ".tar", ".7z",
    ".db", ".sqlite", ".sqlite3", ".bin", ".exe", ".dll", ".so", ".dylib",
}
SECRET_PATTERNS = [
    ("playground_api_token", re.compile(r"asp_[A-Za-z0-9]{16,}")),
    ("bearer_token", re.compile(r"Bearer\s+[A-Za-z0-9._~+/=-]{20,}")),
    ("openai_style_key", re.compile(r"sk-[A-Za-z0-9]{20,}")),
    ("github_pat", re.compile(r"ghp_[A-Za-z0-9]{20,}")),
    ("aws_access_key", re.compile(r"AKIA[0-9A-Z]{16}")),
    ("private_key_block", re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----")),
]


def iter_files() -> tuple[list[Path], list[Path]]:
    included: list[Path] = []
    ignored: list[Path] = []
    for p in sorted(ROOT.rglob("*")):
        if p.is_dir():
            continue
        rel_parts = p.relative_to(ROOT).parts
        if any(part in IGNORED_DIR_NAMES for part in rel_parts) or p.suffix.lower() in IGNORED_SUFFIXES:
            ignored.append(p)
        else:
            included.append(p)
    return included, ignored


def check_frontmatter(skill_text: str) -> list[str]:
    errors: list[str] = []
    if not skill_text.startswith("---"):
        return ["SKILL.md must start with YAML frontmatter"]
    parts = skill_text.split("---", 2)
    if len(parts) < 3:
        return ["SKILL.md frontmatter is not closed"]
    fm = parts[1]
    for required in ("name", "description"):
        m = re.search(rf"(?m)^{required}:\s*(.+)$", fm)
        if not m:
            errors.append(f"SKILL.md frontmatter is missing '{required}'")
        elif not m.group(1).strip().strip('"').strip("'"):
            errors.append(f"SKILL.md frontmatter '{required}' is empty")
    name_match = re.search(r"(?m)^name:\s*(.+)$", fm)
    if name_match and name_match.group(1).strip().strip('"').strip("'") != "weekly-skill":
        errors.append("SKILL.md name should be 'weekly-skill' (the installation directory name)")
    if not re.search(r"(?im)knowledge graph|知识图谱|entity|alias|provenance", fm):
        errors.append("SKILL.md description should state what the skill does and when it triggers")
    return errors


def main() -> int:
    errors: list[str] = []
    warnings: list[str] = []
    files, ignored = iter_files()

    total = 0
    per_file = []
    for p in files:
        rel = p.relative_to(ROOT).as_posix()
        if p.is_symlink():
            errors.append(f"symlink not allowed: {rel}")
        size = p.stat().st_size
        total += size
        per_file.append((rel, size))
        if size > MAX_FILE_BYTES:
            errors.append(f"file exceeds 500 KB: {rel} ({size} bytes)")
        suffix = p.suffix.lower()
        if suffix in FORBIDDEN_SUFFIXES:
            errors.append(f"forbidden binary/document suffix: {rel}")
        try:
            raw = p.read_bytes()
        except OSError as exc:
            errors.append(f"cannot read {rel}: {exc}")
            continue
        if b"\x00" in raw:
            errors.append(f"binary NUL byte in text resource: {rel}")
            continue
        try:
            text = raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            errors.append(f"not valid UTF-8 text: {rel}")
            continue
        if p.suffix.lower() == ".json":
            try:
                json.loads(text)
            except json.JSONDecodeError as exc:
                errors.append(f"invalid JSON {rel}: {exc}")
        for label, pattern in SECRET_PATTERNS:
            m = pattern.search(text)
            if m:
                # Never print the matched secret; report only its file and kind.
                errors.append(f"possible credential/API-key material ({label}) in {rel}")

    if len(files) > MAX_FILES:
        errors.append(f"too many UTF-8 files: {len(files)} > {MAX_FILES}")
    if total > MAX_TOTAL_BYTES:
        errors.append(f"total size exceeds 2 MB: {total} bytes")
    if ignored:
        warnings.append(
            f"{len(ignored)} cache/compiled file(s) exist (ignored for limits; remove them from a clean package): "
            + ", ".join(str(p.relative_to(ROOT)) for p in ignored[:8])
        )

    skill = ROOT / "SKILL.md"
    if not skill.exists():
        errors.append("SKILL.md is missing")
    else:
        errors.extend(check_frontmatter(skill.read_text(encoding="utf-8")))

    for required in ("SUBMISSION.md", "README.md", "references/protocol.md", "tests/test_pipeline.py"):
        if not (ROOT / required).exists():
            errors.append(f"required file missing: {required}")
    if (ROOT / "SUBMISSION.md").exists():
        submission = (ROOT / "SUBMISSION.md").read_text(encoding="utf-8")
        for heading in ("好任务", "好作品", "好效果"):
            if heading not in submission:
                errors.append(f"SUBMISSION.md is missing section: {heading}")

    summary = {
        "ok": not errors,
        "root": str(ROOT),
        "files": len(files),
        "total_bytes": total,
        "max_file_bytes": max((s for _, s in per_file), default=0),
        "limits": {"files": MAX_FILES, "file_bytes": MAX_FILE_BYTES, "total_bytes": MAX_TOTAL_BYTES},
        "largest": sorted(per_file, key=lambda x: -x[1])[:5],
        "errors": errors,
        "warnings": warnings,
        "optional_github_link_present": (ROOT / "GITHUB_URL.txt").exists(),
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0 if not errors else 1


if __name__ == "__main__":
    sys.exit(main())
