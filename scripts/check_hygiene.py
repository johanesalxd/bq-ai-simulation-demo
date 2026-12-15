#!/usr/bin/env python3
"""Generic public-repo hygiene & leak scanner (loads optional external denylist via env)."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SKIP_DIRS = {
    ".git",
    ".venv",
    "__pycache__",
    ".pytest_cache",
    ".ruff_cache",
    ".opus_evals",
    "data",
}
ALLOWED_DOT_DIRS = {".github"}
TRACKED_FORBIDDEN_NAMES = {".env", "agent-config.json", "uv.lock"}

# Generic structural checks (never embed private identifiers inside public source)
BUILTIN_PATTERNS = [
    ("private_key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    ("google_api_key", re.compile(r"AIza[0-9A-Za-z\-_]{35}")),
    ("corp_email", re.compile(r"[A-Za-z0-9._%+-]+@google\.com\b", re.IGNORECASE)),
    ("internal_shortlink", re.compile(r"\b(?:go/|cl/\d{6,}|b/\d{6,})")),
    ("airlock_url", re.compile(r"uplink\.goog", re.IGNORECASE)),
    ("retired_gemini_25", re.compile(r"gemini-2\.5-(?:pro|flash)", re.IGNORECASE)),
]


def _load_external_denylist() -> list[tuple[str, re.Pattern[str]]]:
    path_str = os.environ.get("BQSIM_DENYLIST_FILE", "")
    if not path_str:
        return []
    p = Path(path_str)
    if not p.is_file():
        raise FileNotFoundError(f"BQSIM_DENYLIST_FILE not found: {p}")
    out: list[tuple[str, re.Pattern[str]]] = []
    for idx, raw in enumerate(p.read_text(encoding="utf-8").splitlines(), 1):
        line = raw.strip()
        if line and not line.startswith("#"):
            out.append((f"denylist:{idx}", re.compile(line, re.IGNORECASE)))
    return out


def _check_git_tracked(root: Path) -> list[str]:
    if not (root / ".git").exists():
        return []
    proc = subprocess.run(
        ["git", "-C", str(root), "ls-files", "-z"],
        check=False,
        capture_output=True,
    )
    if proc.returncode != 0:
        return [f"git ls-files failed (rc={proc.returncode})"]
    findings: list[str] = []
    for raw_path in proc.stdout.decode("utf-8", errors="replace").split("\0"):
        if raw_path and Path(raw_path).name in TRACKED_FORBIDDEN_NAMES:
            findings.append(f"{raw_path}: sensitive/local file must not be tracked in git")
    return findings


def scan_repo(root: Path) -> list[str]:
    patterns = BUILTIN_PATTERNS + _load_external_denylist()
    findings: list[str] = _check_git_tracked(root)
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        rel_parts = path.relative_to(root).parts
        if any(
            part in SKIP_DIRS or (part.startswith(".") and part not in ALLOWED_DOT_DIRS)
            for part in rel_parts[:-1]
        ):
            continue
        if path.name in (
            "check_hygiene.py",
            "test_hygiene.py",
            "uv.lock",
            "agent-config.json",
            ".env",
        ):
            continue
        if path.suffix in (".png", ".jpg", ".webp", ".pdf", ".parquet"):
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        rel = path.relative_to(root)
        # Notebooks must stay output-free in git
        if path.suffix == ".ipynb":
            nb = json.loads(text)
            for idx, cell in enumerate(nb.get("cells", [])):
                if cell.get("outputs") or cell.get("execution_count") is not None:
                    findings.append(f"{rel}: cell {idx} has non-empty outputs or execution_count")
        for label, pat in patterns:
            for match in pat.finditer(text):
                # Allow doc/policy denylist references in config.py & tests
                if label == "retired_gemini_25" and (
                    rel.as_posix() == "bqsim/config.py"
                    or rel.parts[0] == "tests"
                    or rel.name == "README.md"
                ):
                    continue
                findings.append(f"{rel}: matched {label} ({match.group(0)!r})")
    return findings


def main() -> int:
    findings = scan_repo(REPO_ROOT)
    if findings:
        for f in findings:
            print(f"FAIL: {f}", file=sys.stderr)
        return 1
    print("OK: hygiene & zero-leak check passed (0 findings)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
