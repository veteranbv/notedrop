#!/usr/bin/env python3
# Vendored from veteranbv/agent-config@1c0c67b
# (skills/state-machine-audit/scripts/check_spec_drift.py).
"""Check TLA+ specifications for broken source anchors and git commit drift.

Reads optional header annotations inside each .tla file:
    \\* @sync-commit: <git-sha-or-ref>
    \\* @covers: <repo-relative-path>

Also extracts inline path:line anchors from TLA+ comments (for example
``\\* tools/sync.py:142``) when a repository path with a directory separator is
present. Compares each covered file against git history since the sync commit
(or the last commit that modified the .tla file when @sync-commit is absent).

Exit codes:
    0  All checked specs are in sync (or only unanchored without --strict).
    2  At least one spec is stale, has broken anchors, or is unanchored (--strict).
    1  Invalid arguments or git runtime error.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

SYNC_COMMIT_RE = re.compile(r"^\s*\\\*\s*@sync-commit:\s*(.*?)\s*$")
COVERS_RE = re.compile(r"^\s*\\\*\s*@covers:\s*([^\s#:]+)(?::\S+)?\s*$")
_PATH_SEG = r"(?:[A-Za-z0-9_.-]|\[[A-Za-z0-9_.-]+\]|\[\[[A-Za-z0-9_.-]+\]\])+"
_CODE_EXT = r"(?:py|sh|ts|tsx|js|jsx|mjs|cjs|yml|yaml|rs|go|rb|c|h|cpp|java|toml|json|sql)"
# Inline file:line or file:start-end anchors inside TLA+ line comments.
INLINE_ANCHOR_RE = re.compile(
    rf"(?<![\w./\]-])({_PATH_SEG}(?:/{_PATH_SEG})*\.{_CODE_EXT}):(\d+)(?:-(\d+))?"
)
# Also capture bare repo-relative paths containing a slash inside comments.
COMMENT_PATH_RE = re.compile(
    rf"(?<![\w./\]-])({_PATH_SEG}(?:/{_PATH_SEG})+\.{_CODE_EXT})(?!\.\w|:\d|[\w/\[-])"
)
IGNORED_DIRS = frozenset({".git", ".tmp", "node_modules", ".venv", "venv", "__pycache__", "states"})
GIT_TIMEOUT_SECONDS = 15


def _run_git(repo: Path, args: list[str]) -> tuple[int, str, str]:
    git = shutil.which("git")
    if not git:
        return 1, "", "git executable not found on PATH"
    proc = subprocess.run(  # noqa: S603
        [git, "--literal-pathspecs", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        timeout=GIT_TIMEOUT_SECONDS,
        check=False,
    )
    return proc.returncode, proc.stdout, proc.stderr


def _is_git_repo(repo: Path) -> bool:
    rc, out, _ = _run_git(repo, ["rev-parse", "--show-toplevel"])
    if rc != 0 or not out.strip():
        return False
    return Path(out.strip()).resolve() == repo.resolve()


def _is_safe_rel(rel: str) -> str | None:
    """Return normalized repo-relative POSIX path if free of traversal, else None."""
    if not rel or rel.startswith("/") or "\x00" in rel:
        return None
    candidate = Path(rel)
    if ".." in candidate.parts or not candidate.parts:
        return None
    return candidate.as_posix()


def _safe_repo_file(repo: Path, rel: str) -> Path | None:
    """Resolve rel inside repo without crossing symlinks or escaping repo root."""
    norm = _is_safe_rel(rel)
    if norm is None:
        return None
    candidate = Path(norm)
    repo_resolved = repo.resolve()
    full = repo_resolved / candidate
    cur = repo_resolved
    for part in candidate.parts:
        cur = cur / part
        if cur.is_symlink():
            return None
    try:
        full.relative_to(repo_resolved)
    except ValueError:
        return None
    return full if full.is_file() else None


def _build_basename_index(repo: Path) -> dict[str, list[str]]:
    index: dict[str, list[str]] = {}
    rc, out, _ = _run_git(repo, ["ls-files", "-z"])
    if rc == 0:
        for rel in out.split("\0"):
            if not rel:
                continue
            name = os.path.basename(rel)
            index.setdefault(name, []).append(rel)
        return index
    for dirpath, dirnames, filenames in os.walk(repo):
        dirnames[:] = [d for d in sorted(dirnames) if d not in IGNORED_DIRS]
        for fname in filenames:
            rel = str(Path(dirpath, fname).relative_to(repo))
            index.setdefault(fname, []).append(rel)
    return index


def _comment_text(line: str) -> str | None:
    stripped = line.lstrip()
    if stripped.startswith(r"\*"):
        return stripped[2:]
    idx = line.find(r"\*")
    if idx != -1:
        return line[idx + 2 :]
    return None


def _anchor_ref_label(raw_ref: str, start_line: int, end_line: int | None) -> str:
    if end_line is not None:
        return f"{raw_ref}:{start_line}-{end_line}"
    return f"{raw_ref}:{start_line}"


def _validate_line_range(start_line: int, end_line: int | None, total_lines: int) -> str | None:
    if end_line is not None and end_line < start_line:
        return f"invalid line range {start_line}-{end_line} (end precedes start)"
    if start_line < 1 or start_line > total_lines:
        return f"line {start_line} exceeds file length {total_lines}"
    if end_line is not None and (end_line < 1 or end_line > total_lines):
        return f"end line {end_line} exceeds file length {total_lines}"
    return None


def parse_spec_references(
    spec_path: Path,
) -> tuple[
    tuple[int, str] | None,
    list[str],
    list[tuple[int, str, int, int | None]],
    list[str],
]:
    """Return ((sync_line, sync_ref) | None, explicit_covers, inline_anchors, bare_paths)."""
    sync_annotation: tuple[int, str] | None = None
    covers: list[str] = []
    anchors: list[tuple[int, str, int, int | None]] = []
    bare_paths: list[str] = []
    text = spec_path.read_text(encoding="utf-8", errors="replace")
    for lineno, line in enumerate(text.splitlines(), 1):
        m_sync = SYNC_COMMIT_RE.match(line)
        if m_sync and sync_annotation is None:
            sync_annotation = (lineno, m_sync.group(1))
            continue
        m_cov = COVERS_RE.match(line)
        if m_cov:
            covers.append(m_cov.group(1))
            continue
        comment = _comment_text(line)
        if comment is None:
            continue
        for m_anc in INLINE_ANCHOR_RE.finditer(comment):
            end_str = m_anc.group(3)
            anchors.append(
                (
                    lineno,
                    m_anc.group(1),
                    int(m_anc.group(2)),
                    int(end_str) if end_str is not None else None,
                )
            )
        for m_path in COMMENT_PATH_RE.finditer(comment):
            bare_paths.append(m_path.group(1))
    return sync_annotation, covers, anchors, bare_paths


def _resolve_pr_merge_base(repo: Path, pr_base: str) -> tuple[str | None, str | None]:
    """Validate pr_base and compute its merge-base with HEAD.

    Returns (merge_base_sha, error_message).
    """
    if not pr_base or pr_base.startswith("-") or re.search(r"[\s\x00]", pr_base):
        return None, f"Invalid --pr-base ref: {pr_base!r}"
    rc, out, _ = _run_git(repo, ["rev-parse", "--verify", "-q", f"{pr_base}^{{commit}}"])
    pr_base_sha = out.strip()
    if rc != 0 or not re.fullmatch(r"[0-9a-fA-F]{40}", pr_base_sha):
        return None, f"--pr-base commit not found in git history: {pr_base}"
    rc_mb, out_mb, err_mb = _run_git(repo, ["merge-base", pr_base_sha, "HEAD"])
    merge_base = out_mb.strip()
    if rc_mb != 0 or not re.fullmatch(r"[0-9a-fA-F]{40}", merge_base):
        return (
            None,
            f"git merge-base failed between {pr_base_sha[:12]} and HEAD: "
            f"{err_mb.strip() or f'exit {rc_mb}'}",
        )
    return merge_base, None


def check_spec(
    repo: Path,
    spec_path: Path,
    basename_index: dict[str, list[str]],
    line_count_cache: dict[str, int],
    pr_base: str | None = None,
) -> dict[str, Any]:
    repo_resolved = repo.resolve()
    spec_resolved = spec_path.resolve()
    spec_rel: str | None = None
    try:
        spec_rel = spec_resolved.relative_to(repo_resolved).as_posix()
        spec_label = spec_rel
    except ValueError:
        spec_label = str(spec_resolved)

    if not _is_git_repo(repo_resolved):
        return {
            "spec": spec_label,
            "status": "error",
            "error": f"Not a git repository: {repo_resolved}",
        }
    if not spec_resolved.is_file():
        return {
            "spec": spec_label,
            "status": "error",
            "error": f"Spec file not found: {spec_path}",
        }

    pr_merge_base: str | None = None
    if pr_base is not None:
        pr_merge_base, pr_base_err = _resolve_pr_merge_base(repo_resolved, pr_base)
        if pr_base_err is not None or pr_merge_base is None:
            return {
                "spec": spec_label,
                "status": "error",
                "error": pr_base_err or f"Invalid --pr-base ref: {pr_base!r}",
            }
        if spec_rel is None:
            return {
                "spec": spec_label,
                "status": "error",
                "error": "--pr-base requires the spec file to reside inside the repository.",
            }

    sync_annotation, explicit_covers, anchors, bare_paths = parse_spec_references(spec_resolved)
    sync_commit: str | None = None
    sync_source = "explicit"
    if sync_annotation is None:
        if spec_rel is None:
            return {
                "spec": spec_label,
                "status": "error",
                "error": (
                    "External spec outside repository requires an explicit @sync-commit annotation."
                ),
            }
        rc, out, err = _run_git(repo_resolved, ["log", "-n", "1", "--format=%H", "--", spec_rel])
        if rc != 0:
            return {
                "spec": spec_label,
                "status": "error",
                "error": f"git log failed for {spec_rel}: {err.strip() or f'exit {rc}'}",
            }
        if out.strip():
            sync_commit = out.strip()
            sync_source = "git_last_modified"
        else:
            sync_source = "none"
    else:
        sync_line, raw_sync = sync_annotation
        invalid_reason: str | None = None
        if not raw_sync or raw_sync.startswith("-") or re.search(r"[\s\x00]", raw_sync):
            invalid_reason = "invalid @sync-commit annotation"
        else:
            rc, out, _ = _run_git(
                repo_resolved, ["rev-parse", "--verify", "-q", f"{raw_sync}^{{commit}}"]
            )
            resolved_sha = out.strip()
            if rc != 0 or not re.fullmatch(r"[0-9a-fA-F]{40}", resolved_sha):
                invalid_reason = "explicit @sync-commit not found in git history"
            else:
                sync_commit = resolved_sha
        if invalid_reason is not None:
            return {
                "spec": spec_label,
                "status": "broken_anchors",
                "sync_commit": raw_sync or None,
                "sync_commit_source": sync_source,
                "covered_files": sorted(set(explicit_covers)),
                "broken_anchors": [
                    {
                        "spec_line": sync_line,
                        "ref": raw_sync,
                        "reason": invalid_reason,
                    }
                ],
                "ambiguous_anchors": [],
                "stale_commits": [],
                "diff_changed_files": [],
            }

    covered: set[str] = set()
    broken: list[dict[str, Any]] = []
    ambiguous: list[dict[str, Any]] = []

    def _line_count(rel: str, full: Path) -> int:
        if rel not in line_count_cache:
            line_count_cache[rel] = len(
                full.read_text(encoding="utf-8", errors="replace").splitlines()
            )
        return line_count_cache[rel]

    for rel in explicit_covers:
        norm = _is_safe_rel(rel)
        full = _safe_repo_file(repo_resolved, rel)
        if norm is None or full is None:
            broken.append({"spec_line": 0, "ref": rel, "reason": "covered file missing or unsafe"})
        else:
            covered.add(norm)

    seen_bare: set[str] = set()
    for rel in bare_paths:
        norm = _is_safe_rel(rel)
        if norm is None or norm in seen_bare:
            continue
        seen_bare.add(norm)
        if _safe_repo_file(repo_resolved, norm) is not None:
            covered.add(norm)
        elif sync_commit:
            rc_old, _, _ = _run_git(repo_resolved, ["cat-file", "-e", f"{sync_commit}:{norm}"])
            if rc_old == 0:
                covered.add(norm)
                broken.append(
                    {
                        "spec_line": 0,
                        "ref": norm,
                        "reason": "referenced file deleted or renamed since sync commit",
                    }
                )

    for spec_line, raw_ref, start_line, end_line in anchors:
        ref_label = _anchor_ref_label(raw_ref, start_line, end_line)
        if "/" in raw_ref:
            norm = _is_safe_rel(raw_ref)
            full = _safe_repo_file(repo_resolved, raw_ref)
            if norm is None or full is None:
                broken.append(
                    {
                        "spec_line": spec_line,
                        "ref": ref_label,
                        "reason": "file missing or outside repo",
                    }
                )
                continue
            covered.add(norm)
            total_lines = _line_count(norm, full)
            range_err = _validate_line_range(start_line, end_line, total_lines)
            if range_err is not None:
                broken.append(
                    {
                        "spec_line": spec_line,
                        "ref": ref_label,
                        "reason": range_err,
                    }
                )
        else:
            matches = basename_index.get(raw_ref, [])
            if len(matches) == 1:
                rel = matches[0]
                full = _safe_repo_file(repo_resolved, rel)
                if full is None:
                    covered.add(rel)
                    broken.append(
                        {
                            "spec_line": spec_line,
                            "ref": ref_label,
                            "resolved": rel,
                            "reason": "file missing or unsafe",
                        }
                    )
                    continue
                covered.add(rel)
                total_lines = _line_count(rel, full)
                range_err = _validate_line_range(start_line, end_line, total_lines)
                if range_err is not None:
                    broken.append(
                        {
                            "spec_line": spec_line,
                            "ref": ref_label,
                            "resolved": rel,
                            "reason": range_err,
                        }
                    )
            elif len(matches) > 1:
                ambiguous.append(
                    {
                        "spec_line": spec_line,
                        "ref": ref_label,
                        "candidates": sorted(matches)[:5],
                    }
                )
            else:
                broken.append(
                    {
                        "spec_line": spec_line,
                        "ref": ref_label,
                        "reason": "basename does not match any tracked file",
                    }
                )

    stale_commits: list[dict[str, str]] = []
    diff_changed_files: list[str] = []
    pr_spec_updated: bool | None = None
    if pr_merge_base is not None:
        if spec_rel is None:
            return {
                "spec": spec_label,
                "status": "error",
                "error": "--pr-base requires the spec file to reside inside the repository.",
            }
        rc_spec_diff, out_spec_diff, err_spec_diff = _run_git(
            repo_resolved,
            ["diff", "-z", "--name-only", pr_merge_base, "HEAD", "--", spec_rel],
        )
        if rc_spec_diff != 0:
            return {
                "spec": spec_label,
                "status": "error",
                "error": (
                    f"git diff failed for spec {spec_rel}: "
                    f"{err_spec_diff.strip() or f'exit {rc_spec_diff}'}"
                ),
            }
        pr_spec_updated = any(p for p in out_spec_diff.split("\0") if p)
        if covered:
            sorted_covered = sorted(covered)
            rc_diff, out_diff, err_diff = _run_git(
                repo_resolved,
                [
                    "diff",
                    "-z",
                    "--name-only",
                    pr_merge_base,
                    "HEAD",
                    "--",
                    *sorted_covered,
                ],
            )
            if rc_diff != 0:
                return {
                    "spec": spec_label,
                    "status": "error",
                    "error": (
                        f"git diff failed for PR base {pr_merge_base[:12]}: "
                        f"{err_diff.strip() or f'exit {rc_diff}'}"
                    ),
                }
            changed_covered = [p for p in out_diff.split("\0") if p]
            if changed_covered and not pr_spec_updated:
                diff_changed_files = changed_covered
                rc_log, out_log, err_log = _run_git(
                    repo_resolved,
                    [
                        "log",
                        "--format=%H\t%s",
                        f"{pr_merge_base}..HEAD",
                        "--",
                        *sorted_covered,
                    ],
                )
                if rc_log != 0:
                    return {
                        "spec": spec_label,
                        "status": "error",
                        "error": (
                            f"git log failed for PR base {pr_merge_base[:12]}: "
                            f"{err_log.strip() or f'exit {rc_log}'}"
                        ),
                    }
                for row in out_log.splitlines():
                    if "\t" in row:
                        sha, subject = row.split("\t", 1)
                        stale_commits.append({"sha": sha[:12], "subject": subject})
    elif sync_commit and covered:
        sorted_covered = sorted(covered)
        rc, out, _ = _run_git(
            repo_resolved,
            [
                "log",
                "--format=%H\t%s",
                f"{sync_commit}..HEAD",
                "--",
                *sorted_covered,
            ],
        )
        if rc == 0:
            for row in out.splitlines():
                if "\t" in row:
                    sha, subject = row.split("\t", 1)
                    stale_commits.append({"sha": sha[:12], "subject": subject})
        rc_diff, out_diff, _ = _run_git(
            repo_resolved,
            ["diff", "--name-only", sync_commit, "HEAD", "--", *sorted_covered],
        )
        if rc_diff == 0:
            diff_changed_files = [p.strip() for p in out_diff.splitlines() if p.strip()]
        if rc != 0 and rc_diff != 0:
            return {
                "spec": spec_label,
                "status": "error",
                "error": f"git log and diff failed for sync commit {sync_commit[:12]}",
            }

    if covered and not sync_commit and not broken:
        broken.append(
            {
                "spec_line": 0,
                "ref": spec_label,
                "reason": "no @sync-commit baseline and spec has no git commit history",
            }
        )

    if broken:
        status = "broken_anchors"
    elif not covered:
        status = "unanchored"
    elif stale_commits or diff_changed_files:
        status = "stale"
    else:
        status = "in_sync"

    result: dict[str, Any] = {
        "spec": spec_label,
        "status": status,
        "sync_commit": sync_commit[:12] if sync_commit else None,
        "sync_commit_source": sync_source,
        "covered_files": sorted(covered),
        "anchor_count": len(anchors),
        "broken_anchors": broken,
        "ambiguous_anchors": ambiguous,
        "stale_commits": stale_commits,
        "diff_changed_files": diff_changed_files,
    }
    if pr_merge_base is not None:
        result["pr_base"] = pr_merge_base[:12]
        result["pr_spec_updated"] = bool(pr_spec_updated)
    return result


def discover_specs(repo: Path) -> list[Path]:
    found: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(repo):
        dirnames[:] = [d for d in sorted(dirnames) if d not in IGNORED_DIRS]
        for fname in sorted(filenames):
            if fname.endswith(".tla"):
                found.append(Path(dirpath) / fname)
    return found


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Check TLA+ specs for broken source anchors and git commit drift."
    )
    parser.add_argument("--repo", type=Path, required=True, help="Git repository root.")
    parser.add_argument(
        "--spec",
        type=Path,
        action="append",
        default=None,
        help="Specific .tla file to check (repeatable; defaults to all .tla files in repo).",
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        help="Treat unanchored specs as findings (exit code 2).",
    )
    parser.add_argument(
        "--pr-base",
        type=str,
        default=None,
        help=(
            "PR base git ref or commit SHA. Check staleness against the PR diff "
            "(merge-base..HEAD) and treat specs updated in the PR as in sync "
            "provided all anchors pass."
        ),
    )
    parser.add_argument(
        "--format",
        choices=("json", "text"),
        default="json",
        help="Output format (default: json).",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    repo = args.repo.resolve()
    if not repo.is_dir():
        print(
            json.dumps({"error": f"Repo directory not found: {args.repo}"}),
            file=sys.stderr,
        )
        return 1
    if not _is_git_repo(repo):
        print(json.dumps({"error": f"Not a git repository: {args.repo}"}), file=sys.stderr)
        return 1
    if args.pr_base is not None:
        _, pr_base_err = _resolve_pr_merge_base(repo, args.pr_base)
        if pr_base_err is not None:
            print(json.dumps({"error": pr_base_err}), file=sys.stderr)
            return 1

    specs = args.spec if args.spec else discover_specs(repo)
    basename_index = _build_basename_index(repo)
    line_count_cache: dict[str, int] = {}
    results = [
        check_spec(
            repo,
            s if s.is_absolute() or (s.is_file() and not (repo / s).is_file()) else repo / s,
            basename_index,
            line_count_cache,
            pr_base=args.pr_base,
        )
        for s in specs
    ]

    counts: dict[str, int] = {}
    for row in results:
        st = row["status"]
        counts[st] = counts.get(st, 0) + 1

    payload = {
        "repo": repo.name,
        "total_specs": len(results),
        "counts": counts,
        "specs": results,
    }
    if args.format == "json":
        print(json.dumps(payload, indent=2))
    else:
        print(f"repo: {repo.name} ({len(results)} specs) {counts}")
        for row in results:
            extra = ""
            if row.get("stale_commits"):
                extra = f" stale={len(row['stale_commits'])}"
            if row.get("broken_anchors"):
                extra += f" broken={len(row['broken_anchors'])}"
            if row.get("pr_spec_updated"):
                extra += " pr_spec_updated=true"
            print(f"  [{row['status']}] {row['spec']}{extra}")

    has_error = any(r["status"] == "error" for r in results)
    if has_error:
        return 1
    failing = {"stale", "broken_anchors"}
    if args.strict:
        failing.add("unanchored")
    if any(r["status"] in failing for r in results):
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
