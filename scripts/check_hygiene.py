#!/usr/bin/env python3
"""Public repository hygiene, control-plane, notebook, and denylist scanner."""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from collections.abc import Iterable
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
MAX_AGENTS_LINES = 80
ALLOW_PUBLIC_KEY_MARKER = "# hygiene:allow-public-key"
DEFAULT_DENYLIST_PATH = os.path.expanduser("~/.config/git-hygiene/public_denylist.regex")
ZERO_SHA_RE = re.compile(r"^0+$")
HUNK_HEADER_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
GIT_DIFF_SAFE_FLAGS = (
    "--text",
    "--no-textconv",
    "--no-ext-diff",
    "--src-prefix=a/",
    "--dst-prefix=b/",
)

SKIP_DIRS = frozenset({
    ".git",
    ".venv",
    "__pycache__",
    ".pytest_cache",
    ".ruff_cache",
    ".opus_evals",
    "data",
})
ALLOWED_DOT_DIRS = frozenset({".github"})
FORBIDDEN_DIR_SEGMENTS = frozenset({"temp", "scratch", "internal", ".opus_evals"})
FORBIDDEN_SUFFIXES = (".tmp", ".pem", ".key", ".p12", ".pfx")
FORBIDDEN_NAMES = frozenset({"uv.lock", "agent-config.json", ".envrc", "id_rsa"})
RETIRED_MODEL_ALLOWED_FILES = frozenset({"bqsim/config.py", "README.md", "AGENTS.md"})

# Generic structural checks (never embed private identifiers inside public source).
BUILTIN_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("private_key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    ("google_api_key", re.compile(r"AIza[0-9A-Za-z\-_]{35}")),
    (
        "github_token",
        re.compile(r"\bgh[pousr]_[A-Za-z0-9]{36}\b|\bgithub_pat_[A-Za-z0-9_]{20,}\b"),
    ),
    ("service_account_key_json", re.compile(r'"private_key"\s*:\s*"-----BEGIN')),
    ("corp_email", re.compile(r"[A-Za-z0-9._%+-]+@google\.com\b", re.IGNORECASE)),
    ("corp_google_domain", re.compile(r"\.corp\.google\.com\b", re.IGNORECASE)),
    (
        "internal_shortlink",
        re.compile(
            r"(?:(?<=//)|(?<![\w./-]))(?:go/[A-Za-z0-9][A-Za-z0-9_-]+|cl/\d{6,}|b/\d{6,})\b",
            re.IGNORECASE,
        ),
    ),
    ("airlock_url", re.compile(r"\buplink\.goog\b", re.IGNORECASE)),
    ("retired_gemini_25", re.compile(r"gemini-2\.5-(?:pro|flash)", re.IGNORECASE)),
)


def _run_git(repo_root: Path, args: list[str], binary: bool = False) -> bytes | str:
    proc = subprocess.run(
        ["git", "-c", "core.quotePath=false", "-C", str(repo_root), *args],
        capture_output=True,
        check=True,
    )
    return proc.stdout if binary else proc.stdout.decode("utf-8", errors="replace")


def _is_binary_bytes(data: bytes) -> bool:
    return b"\x00" in data[:8192]


def is_forbidden_path(rel_path: str) -> str | None:
    """Return a violation label if rel_path is forbidden in git, else None."""
    parts = [seg.lower() for seg in Path(rel_path).parts]
    if not parts:
        return None
    if len(parts) >= 2 and parts[0] == "data" and parts[1] == "generated":
        return "forbidden-dir:data/generated"
    if any(seg in FORBIDDEN_DIR_SEGMENTS for seg in parts[:-1]):
        return "forbidden-dir-segment"
    name = parts[-1]
    if name in FORBIDDEN_NAMES:
        return f"forbidden-file:{name}"
    if name.endswith(FORBIDDEN_SUFFIXES):
        return f"forbidden-suffix:{Path(name).suffix}"
    if (
        name == ".env"
        or name.endswith(".env")
        or (name.startswith(".env.") and name != ".env.example")
    ):
        return "forbidden-env-file"
    return None


def _resolve_denylist_path(explicit_path: str | None) -> tuple[str, bool]:
    """Return (path, is_explicit) for external denylist lookup."""
    if explicit_path:
        return explicit_path, True
    for env_var in ("BQSIM_DENYLIST_FILE", "PUBLIC_HYGIENE_DENYLIST_FILE"):
        val = os.environ.get(env_var, "").strip()
        if val:
            return val, True
    return DEFAULT_DENYLIST_PATH, False


def load_denylist(
    denylist_path: str | None,
    require_denylist: bool,
) -> tuple[list[tuple[str, re.Pattern[str]]], list[re.Pattern[str]], list[str]]:
    """Load external deny/allow regexes. Returns (deny, allow, errors)."""
    resolved, is_explicit = _resolve_denylist_path(denylist_path)
    path = Path(resolved)
    try:
        is_file = path.is_file()
    except OSError as exc:
        if require_denylist or is_explicit:
            return [], [], [f"denylist: cannot access {resolved}: {exc}"]
        return [], [], []
    if not is_file:
        if require_denylist or is_explicit:
            return [], [], [f"denylist: file missing: {resolved}"]
        return [], [], []

    try:
        raw_lines = path.read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        if require_denylist or is_explicit:
            return [], [], [f"denylist: cannot read {resolved}: {exc}"]
        return [], [], []

    deny_patterns: list[tuple[str, re.Pattern[str]]] = []
    allow_patterns: list[re.Pattern[str]] = []
    for idx, raw in enumerate(raw_lines, 1):
        line = raw.strip()
        if not line:
            continue
        if line.startswith("#"):
            m = re.match(r"^#\s*allow\s*:\s*(.+)$", line, re.IGNORECASE)
            if m:
                try:
                    allow_patterns.append(re.compile(m.group(1), re.IGNORECASE))
                except re.error as exc:
                    return [], [], [f"denylist: invalid allow regex at {resolved}:{idx}: {exc}"]
            continue
        try:
            deny_patterns.append((f"denylist:line-{idx}", re.compile(line, re.IGNORECASE)))
        except re.error as exc:
            return [], [], [f"denylist: invalid deny regex at {resolved}:{idx}: {exc}"]

    if (require_denylist or is_explicit) and not deny_patterns:
        return [], [], [f"denylist: zero active patterns in {resolved}"]
    return deny_patterns, allow_patterns, []


def _allow_retired_model(rel_path: str) -> bool:
    norm = Path(rel_path).as_posix()
    return norm in RETIRED_MODEL_ALLOWED_FILES or norm.startswith("tests/")


def _is_self_script(rel_path: str) -> bool:
    return Path(rel_path).as_posix() == "scripts/check_hygiene.py"


def _scan_lines(
    source_label: str,
    rel_path: str,
    lines: Iterable[tuple[int, str]],
    deny_patterns: list[tuple[str, re.Pattern[str]]],
    allow_patterns: list[re.Pattern[str]],
) -> list[str]:
    """Scan numbered lines without echoing matched secret/denylist values."""
    findings: list[str] = []
    skip_builtins = _is_self_script(rel_path)
    allow_retired = _allow_retired_model(rel_path)
    for line_no, line in lines:
        if not skip_builtins:
            for label, rx in BUILTIN_PATTERNS:
                if label == "google_api_key" and ALLOW_PUBLIC_KEY_MARKER in line:
                    continue
                if label == "retired_gemini_25" and allow_retired:
                    continue
                if rx.search(line):
                    findings.append(f"{source_label}:{line_no}: matched {label}")
        if deny_patterns:
            allow_spans = [
                (m.start(), m.end())
                for allow_rx in allow_patterns
                for m in allow_rx.finditer(line)
            ]
            for label, rx in deny_patterns:
                for m in rx.finditer(line):
                    if any(
                        a_start <= m.start() and m.end() <= a_end
                        for a_start, a_end in allow_spans
                    ):
                        continue
                    findings.append(f"{source_label}:{line_no}: matched {label}")
                    break
    return findings


def _check_notebook_clean(source_label: str, text: str) -> list[str]:
    try:
        nb = json.loads(text)
    except json.JSONDecodeError as exc:
        return [f"{source_label}: invalid notebook JSON ({exc.msg})"]
    if not isinstance(nb, dict):
        return [f"{source_label}: invalid notebook JSON (top-level must be object)"]
    cells = nb.get("cells", [])
    if not isinstance(cells, list):
        return [f"{source_label}: invalid notebook JSON (cells must be list)"]
    findings: list[str] = []
    for idx, cell in enumerate(cells):
        if not isinstance(cell, dict):
            findings.append(f"{source_label}: cell {idx} is not an object")
            continue
        if cell.get("outputs") or cell.get("execution_count") is not None:
            findings.append(f"{source_label}: cell {idx} has non-empty outputs or execution_count")
    return findings


def check_control_plane_fs(repo_root: Path) -> list[str]:
    """Verify AGENTS.md, GEMINI.md, CLAUDE.md, and docs/llms.txt in working tree."""
    errors: list[str] = []
    agents = repo_root / "AGENTS.md"
    if not agents.is_file() or agents.is_symlink():
        errors.append("AGENTS.md: missing or is a symlink")
    else:
        lines = agents.read_text(encoding="utf-8", errors="replace").splitlines()
        if not any(line.strip() for line in lines):
            errors.append("AGENTS.md: must not be empty")
        elif len(lines) > MAX_AGENTS_LINES:
            errors.append(f"AGENTS.md: exceeds {MAX_AGENTS_LINES} lines ({len(lines)})")

    for link_name in ("GEMINI.md", "CLAUDE.md"):
        link_path = repo_root / link_name
        if not link_path.is_symlink():
            errors.append(f"{link_name}: must be a symlink to AGENTS.md")
        elif os.readlink(link_path) != "AGENTS.md":
            errors.append(f"{link_name}: symlink target must be AGENTS.md")

    llms_index = repo_root / "docs" / "llms.txt"
    if not llms_index.is_file() or llms_index.is_symlink():
        errors.append("docs/llms.txt: missing or is a symlink")
    elif not llms_index.read_text(encoding="utf-8", errors="replace").strip():
        errors.append("docs/llms.txt: must not be empty")
    return errors


def check_control_plane_ref(repo_root: Path, ref: str) -> list[str]:
    """Verify AGENTS.md, GEMINI.md, CLAUDE.md, and docs/llms.txt in git ref."""
    errors: list[str] = []
    out = _run_git(
        repo_root, ["ls-tree", ref, "AGENTS.md", "GEMINI.md", "CLAUDE.md", "docs/llms.txt"]
    )
    entries: dict[str, tuple[str, str]] = {}
    for line in out.splitlines():
        meta, path = line.split("\t", 1)
        mode, _obj_type, obj_sha = meta.split(" ", 2)
        entries[path] = (mode, obj_sha)

    if "AGENTS.md" not in entries or entries["AGENTS.md"][0] == "120000":
        errors.append(f"{ref}:AGENTS.md: missing or is a symlink")
    else:
        blob = _run_git(repo_root, ["cat-file", "-p", entries["AGENTS.md"][1]], binary=True)
        lines = blob.decode("utf-8", errors="replace").splitlines()
        if not any(line.strip() for line in lines):
            errors.append(f"{ref}:AGENTS.md: must not be empty")
        elif len(lines) > MAX_AGENTS_LINES:
            errors.append(f"{ref}:AGENTS.md: exceeds {MAX_AGENTS_LINES} lines ({len(lines)})")

    for link_name in ("GEMINI.md", "CLAUDE.md"):
        if link_name not in entries:
            errors.append(f"{ref}:{link_name}: missing")
            continue
        mode, obj_sha = entries[link_name]
        if mode != "120000":
            errors.append(f"{ref}:{link_name}: must be a git symlink (120000)")
            continue
        target = _run_git(repo_root, ["cat-file", "-p", obj_sha], binary=True).decode(
            "utf-8", errors="replace"
        )
        if target != "AGENTS.md":
            errors.append(f"{ref}:{link_name}: symlink target must be AGENTS.md")

    if "docs/llms.txt" not in entries or entries["docs/llms.txt"][0] == "120000":
        errors.append(f"{ref}:docs/llms.txt: missing or is a symlink")
    else:
        blob = _run_git(repo_root, ["cat-file", "-p", entries["docs/llms.txt"][1]], binary=True)
        if not blob.decode("utf-8", errors="replace").strip():
            errors.append(f"{ref}:docs/llms.txt: must not be empty")
    return errors


def _iter_diff_added_lines(
    diff_text: str,
    *,
    default_commit: str = "",
    track_commits: bool = False,
) -> list[tuple[str, str, int, str]]:
    """Parse unified diffs using hunk line counts so added lines starting with '++' are kept."""
    results: list[tuple[str, str, int, str]] = []
    cur_commit = default_commit
    cur_file = "<unknown>"
    in_hunk = False
    old_rem = 0
    new_rem = 0
    new_line = 0

    for line in diff_text.splitlines():
        if in_hunk:
            if line.startswith("+"):
                results.append((cur_commit, cur_file, new_line, line[1:]))
                new_line += 1
                new_rem -= 1
            elif line.startswith("-"):
                old_rem -= 1
            elif line.startswith(" "):
                old_rem -= 1
                new_rem -= 1
                new_line += 1
            elif line.startswith("\\"):
                pass
            else:
                in_hunk = False
            if in_hunk and old_rem <= 0 and new_rem <= 0:
                in_hunk = False
            if in_hunk or line.startswith(("+", "-", " ", "\\")):
                continue

        if track_commits and line.startswith("commit "):
            cur_commit = line.split(" ", 2)[1][:12]
        elif line.startswith("+++ "):
            target = line[4:].strip()
            cur_file = target[2:] if target.startswith("b/") else target
        else:
            m = HUNK_HEADER_RE.match(line)
            if m:
                old_rem = int(m.group(2)) if m.group(2) is not None else 1
                new_line = int(m.group(3))
                new_rem = int(m.group(4)) if m.group(4) is not None else 1
                in_hunk = old_rem > 0 or new_rem > 0
    return results


def _parse_unified_diff_added_lines(diff_text: str) -> list[tuple[str, int, str]]:
    return [
        (file_path, line_no, text)
        for _, file_path, line_no, text in _iter_diff_added_lines(diff_text)
    ]


def _read_git_blobs_batch(repo_root: Path, shas: list[str]) -> dict[str, bytes]:
    unique_shas = list(dict.fromkeys(shas))
    if not unique_shas:
        return {}
    proc = subprocess.run(
        ["git", "-C", str(repo_root), "cat-file", "--batch"],
        input=("".join(f"{sha}\n" for sha in unique_shas)).encode("utf-8"),
        capture_output=True,
        check=True,
    )
    out = proc.stdout
    blobs: dict[str, bytes] = {}
    pos = 0
    for _ in unique_shas:
        nl = out.find(b"\n", pos)
        if nl == -1:
            break
        header = out[pos:nl].decode("utf-8", errors="replace")
        pos = nl + 1
        parts = header.split(" ")
        if len(parts) < 3 or parts[1] == "missing":
            continue
        sha, _obj_type, size_str = parts[0], parts[1], parts[2]
        size = int(size_str)
        blobs[sha] = out[pos : pos + size]
        pos += size + 1
    return blobs


def _check_git_tracked(root: Path) -> list[str]:
    if not (root / ".git").exists():
        return []
    raw = _run_git(root, ["ls-files", "-z"], binary=True)
    findings: list[str] = []
    for raw_path in raw.decode("utf-8", errors="replace").split("\0"):
        if not raw_path:
            continue
        bad = is_forbidden_path(raw_path)
        if bad:
            findings.append(f"{raw_path}: sensitive/local file must not be tracked in git ({bad})")
    return findings


def scan_repo(
    root: Path,
    *,
    denylist_path: str | None = None,
    require_denylist: bool = False,
) -> list[str]:
    """Scan working tree, control-plane anchors, tracked files, and staged diffs."""
    deny_patterns, allow_patterns, load_errors = load_denylist(denylist_path, require_denylist)
    if load_errors:
        return load_errors

    findings: list[str] = []
    seen: set[str] = set()

    def add(item: str) -> None:
        if item not in seen:
            seen.add(item)
            findings.append(item)

    for item in check_control_plane_fs(root):
        add(item)
    for item in _check_git_tracked(root):
        add(item)

    for path in sorted(root.rglob("*")):
        if not path.is_file() or path.is_symlink():
            continue
        rel = path.relative_to(root)
        rel_parts = rel.parts
        if any(
            part in SKIP_DIRS or (part.startswith(".") and part not in ALLOWED_DOT_DIRS)
            for part in rel_parts[:-1]
        ):
            continue
        if is_forbidden_path(rel.as_posix()):
            continue
        if path.suffix in (".png", ".jpg", ".webp", ".pdf", ".parquet"):
            continue
        try:
            data = path.read_bytes()
        except OSError:
            continue
        if _is_binary_bytes(data):
            continue
        text = data.decode("utf-8", errors="replace")
        rel_str = rel.as_posix()
        if path.suffix == ".ipynb":
            for item in _check_notebook_clean(rel_str, text):
                add(item)
        for item in _scan_lines(
            rel_str, rel_str, enumerate(text.splitlines(), 1), deny_patterns, allow_patterns
        ):
            add(item)

    if (root / ".git").exists():
        staged_diff = _run_git(
            root, ["diff", "--cached", "--no-color", "-U0", *GIT_DIFF_SAFE_FLAGS]
        )
        by_file: dict[str, list[tuple[int, str]]] = {}
        for file_path, line_no, text in _parse_unified_diff_added_lines(staged_diff):
            by_file.setdefault(file_path, []).append((line_no, text))
        for file_path, lines in by_file.items():
            for item in _scan_lines(
                f"staged:{file_path}", file_path, lines, deny_patterns, allow_patterns
            ):
                add(item)

    return findings


def _scan_commit_range_notebooks(
    repo_root: Path,
    rev_args: list[str],
) -> list[str]:
    """Check every .ipynb blob added or modified anywhere in rev_args for non-empty outputs."""
    raw_log = _run_git(
        repo_root,
        [
            "log",
            "-m",
            "--raw",
            "--no-abbrev",
            "--diff-filter=d",
            "--pretty=format:__COMMIT__%H",
            *rev_args,
        ],
    )
    nb_entries: list[tuple[str, str, str]] = []
    cur_commit = ""
    for line in raw_log.splitlines():
        if line.startswith("__COMMIT__"):
            cur_commit = line[len("__COMMIT__") :][:12]
            continue
        if not line.startswith(":") or "\t" not in line:
            continue
        meta, path_field = line[1:].split("\t", 1)
        parts = meta.split()
        if len(parts) < 5:
            continue
        new_mode, new_sha = parts[1], parts[3]
        # Renames/copies emit "old_path\tnew_path"
        rel_path = path_field.split("\t")[-1]
        if new_mode == "120000" or ZERO_SHA_RE.match(new_sha) or not rel_path.endswith(".ipynb"):
            continue
        nb_entries.append((cur_commit, rel_path, new_sha))

    blobs = _read_git_blobs_batch(repo_root, [sha for _, _, sha in nb_entries])
    findings: list[str] = []
    seen: set[tuple[str, str, str]] = set()
    for commit_sha, rel_path, blob_sha in nb_entries:
        key = (commit_sha, rel_path, blob_sha)
        if key in seen:
            continue
        seen.add(key)
        data = blobs.get(blob_sha, b"")
        text = data.decode("utf-8", errors="replace")
        findings.extend(_check_notebook_clean(f"commit:{commit_sha}:{rel_path}", text))
    return findings


def scan_ref_and_commits(
    repo_root: Path,
    ref: str,
    base_ref: str | None = None,
    *,
    remote_name: str | None = None,
    denylist_path: str | None = None,
    require_denylist: bool = False,
) -> list[str]:
    """Scan tree at ref, notebooks, and commit metadata + added diffs in base_ref..ref."""
    deny_patterns, allow_patterns, load_errors = load_denylist(denylist_path, require_denylist)
    if load_errors:
        return load_errors

    findings = check_control_plane_ref(repo_root, ref)
    tree_out = _run_git(repo_root, ["ls-tree", "-r", "-z", ref], binary=True)
    blob_entries: list[tuple[str, str]] = []
    for raw_entry in tree_out.split(b"\x00"):
        if not raw_entry:
            continue
        meta_b, path_b = raw_entry.split(b"\t", 1)
        meta = meta_b.decode("utf-8", errors="replace")
        rel_path = path_b.decode("utf-8", errors="replace")
        mode, obj_type, sha = meta.split(" ", 2)
        bad_path = is_forbidden_path(rel_path)
        if bad_path:
            findings.append(f"{ref}:{rel_path}: forbidden file ({bad_path})")
        if obj_type == "blob" and mode != "120000":
            blob_entries.append((rel_path, sha))

    blobs = _read_git_blobs_batch(repo_root, [sha for _, sha in blob_entries])
    for rel_path, sha in blob_entries:
        data = blobs.get(sha, b"")
        if _is_binary_bytes(data):
            continue
        text = data.decode("utf-8", errors="replace")
        if rel_path.endswith(".ipynb"):
            findings.extend(_check_notebook_clean(f"{ref}:{rel_path}", text))
        findings.extend(
            _scan_lines(
                f"{ref}:{rel_path}",
                rel_path,
                enumerate(text.splitlines(), 1),
                deny_patterns,
                allow_patterns,
            )
        )

    if base_ref and not ZERO_SHA_RE.match(base_ref):
        rev_args = [f"{base_ref}..{ref}"]
    elif remote_name:
        rev_args = [ref, "--not", f"--remotes={remote_name}"]
    else:
        rev_args = [ref, "--not", "--remotes"]

    changed_names = _run_git(
        repo_root,
        ["log", "-m", "--diff-filter=d", "--name-only", "--pretty=format:", "-z", *rev_args],
        binary=True,
    )
    seen_paths: set[str] = set()
    for raw_name in changed_names.split(b"\x00"):
        rel_path = raw_name.decode("utf-8", errors="replace").strip("\n")
        if not rel_path or rel_path in seen_paths:
            continue
        seen_paths.add(rel_path)
        bad_path = is_forbidden_path(rel_path)
        if bad_path:
            findings.append(f"commit-range:{rel_path}: forbidden file ({bad_path})")

    findings.extend(_scan_commit_range_notebooks(repo_root, rev_args))

    meta_raw = _run_git(
        repo_root,
        ["log", "--format=%H%x00%an <%ae>%x00%cn <%ce>%x00%B%x1e", *rev_args],
        binary=True,
    )
    for rec in meta_raw.split(b"\x1e"):
        rec = rec.strip(b"\n")
        if not rec:
            continue
        fields = [f.decode("utf-8", errors="replace") for f in rec.split(b"\x00")]
        if len(fields) < 4:
            continue
        sha12 = fields[0][:12]
        meta_lines: list[tuple[int, str]] = [(1, fields[1]), (2, fields[2])]
        for offset, msg_line in enumerate(fields[3].splitlines(), 3):
            meta_lines.append((offset, msg_line))
        findings.extend(
            _scan_lines(f"commit-meta:{sha12}", "", meta_lines, deny_patterns, allow_patterns)
        )

    patch_text = _run_git(
        repo_root,
        [
            "log",
            "-m",
            "-p",
            "--diff-filter=d",
            "--no-color",
            "-U0",
            *GIT_DIFF_SAFE_FLAGS,
            *rev_args,
        ],
    )
    commit_lines: dict[tuple[str, str], list[tuple[int, str]]] = {}
    for commit_sha, rel_path, line_no, text in _iter_diff_added_lines(
        patch_text, default_commit=ref, track_commits=True
    ):
        key = (f"commit:{commit_sha}:{rel_path}", rel_path)
        commit_lines.setdefault(key, []).append((line_no, text))

    for (source_label, rel_path), lines in commit_lines.items():
        findings.extend(_scan_lines(source_label, rel_path, lines, deny_patterns, allow_patterns))

    return findings


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Check public repository hygiene & anchors.")
    parser.add_argument("--check-ref", help="Git ref/SHA to validate (tree + commit range).")
    parser.add_argument("--base", help="Base ref/SHA for commit range checks.")
    parser.add_argument(
        "--remote",
        help="Remote name for zero-base push scans (limits --not --remotes=<remote>).",
    )
    parser.add_argument(
        "--denylist",
        default=None,
        help="Path to external regex denylist file (overrides BQSIM_DENYLIST_FILE).",
    )
    parser.add_argument(
        "--require-denylist",
        action="store_true",
        help="Fail closed if the external denylist file is missing or has zero active patterns.",
    )
    args = parser.parse_args(argv)
    if args.base and not args.check_ref:
        parser.error("--base requires --check-ref")
    if args.remote and not args.check_ref:
        parser.error("--remote requires --check-ref")

    try:
        if args.check_ref:
            findings = scan_ref_and_commits(
                REPO_ROOT,
                args.check_ref,
                args.base,
                remote_name=args.remote,
                denylist_path=args.denylist,
                require_denylist=args.require_denylist,
            )
        else:
            findings = scan_repo(
                REPO_ROOT,
                denylist_path=args.denylist,
                require_denylist=args.require_denylist,
            )
    except subprocess.CalledProcessError as exc:
        print(f"FAIL: git command failed (rc={exc.returncode}): {exc.cmd}", file=sys.stderr)
        return 1

    if findings:
        for finding in findings:
            print(f"FAIL: {finding}", file=sys.stderr)
        return 1

    mode_label = f"ref {args.check_ref}" if args.check_ref else "working tree"
    print(f"OK: hygiene & zero-leak check passed ({mode_label}, 0 findings)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
