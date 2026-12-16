"""Fail on unpinned action `uses:` references or untrusted privileged triggers.

External actions must name a full lowercase 40-character commit SHA, and
`docker://` references must pin a `@sha256:<64-hex>` digest. Both workflow
files (`.github/workflows/*.{yml,yaml}`) and local composite actions
(`.github/actions/**/action.{yml,yaml}`) are scanned. Only explicitly listed
workflows may run on `pull_request_target`, and `workflow_run` is disallowed.
The check reads lines, not parsed YAML, so it is repository hygiene rather
than a security boundary.
"""

from __future__ import annotations

import argparse
import re
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Final

FULL_SHA_REF: Final = re.compile(r"^[0-9a-f]{40}$")
DOCKER_DIGEST_REF: Final = re.compile(r"^sha256:[0-9a-f]{64}$")
USES_KEY: Final = re.compile(r"(?:^|[-{,])\s*(?:uses|'uses'|\"uses\")\s*:\s*(.+)$")
LOCAL_USES_PREFIXES: Final = ("./", "../")
DOCKER_USES_PREFIX: Final = "docker://"
TRUSTED_GATE_WORKFLOW: Final = "review-gate-trusted.yml"
TRUSTED_PRT_WORKFLOWS: Final = frozenset({TRUSTED_GATE_WORKFLOW, "dependabot-auto-merge.yml"})
GATED_EVENT: Final = "pull_request_target"
DISALLOWED_EVENT: Final = "workflow_run"
TOP_LEVEL_ON: Final = re.compile(r"^(?:on|'on'|\"on\")\s*:(.*)$")
GATED_EVENT_NAME: Final = re.compile(r"(?<![\w-])(pull_request_target|workflow_run)(?![\w-])")
COMMENT: Final = re.compile(r"(?:^|\s)#")


@dataclass(frozen=True)
class Violation:
    path: Path
    line: int
    value: str
    reason: str


def workflow_files(workflows_dir: Path) -> list[Path]:
    return sorted([*workflows_dir.glob("*.yml"), *workflows_dir.glob("*.yaml")])


def action_files(actions_dir: Path | None) -> list[Path]:
    if actions_dir is None or not actions_dir.is_dir():
        return []
    return sorted([*actions_dir.rglob("action.yml"), *actions_dir.rglob("action.yaml")])


def _uses_value(line: str) -> str | None:
    if line.lstrip().startswith("#"):
        return None
    match = USES_KEY.search(line)
    if match is None:
        return None
    value = match.group(1).split("#", 1)[0].strip().rstrip(",}").strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
        value = value[1:-1].strip()
    return value


def gated_events(text: str) -> list[tuple[int, str]]:
    """(line, event) pairs inside the top-level `on:` key naming gated events."""
    found: list[tuple[int, str]] = []
    in_on = False
    for number, line in enumerate(text.splitlines(), start=1):
        body = COMMENT.split(line, maxsplit=1)[0].rstrip()
        if not body.strip():
            continue
        if not body[0].isspace():
            match = TOP_LEVEL_ON.match(body)
            in_on = match is not None
            if match is None:
                continue
            body = match.group(1)
        elif not in_on:
            continue
        for event_match in GATED_EVENT_NAME.finditer(body):
            found.append((number, event_match.group(1)))
    return found


def gated_event_lines(text: str) -> list[int]:
    """Lines of the top-level `on:` key, inline or nested, that name gated events."""
    return [line for line, _ in gated_events(text)]


def _scan_uses(path: Path, text: str) -> list[Violation]:
    violations: list[Violation] = []
    for line_number, line in enumerate(text.splitlines(), start=1):
        value = _uses_value(line)
        if value is None or not value:
            continue
        if value.startswith(LOCAL_USES_PREFIXES):
            continue
        if value.startswith(DOCKER_USES_PREFIX):
            if "@" not in value:
                violations.append(
                    Violation(
                        path, line_number, value, "docker:// ref is missing @sha256:<64-hex> digest"
                    )
                )
            elif not DOCKER_DIGEST_REF.fullmatch(value.rsplit("@", 1)[1]):
                violations.append(
                    Violation(
                        path,
                        line_number,
                        value,
                        "docker:// ref is not pinned to a lowercase sha256 digest",
                    )
                )
            continue
        if "@" not in value:
            violations.append(Violation(path, line_number, value, "missing @<commit-sha> ref"))
            continue
        if not FULL_SHA_REF.fullmatch(value.rsplit("@", 1)[1]):
            violations.append(
                Violation(
                    path, line_number, value, "ref is not a lowercase 40-character commit SHA"
                )
            )
    return violations


def _resolve_actions_dir(workflows_dir: Path, actions_dir: Path | None) -> Path | None:
    if actions_dir is not None:
        return actions_dir
    if workflows_dir.name == "workflows":
        candidate = workflows_dir.parent / "actions"
        if candidate.is_dir():
            return candidate
    return None


def scan_workflows(workflows_dir: Path, *, actions_dir: Path | None = None) -> list[Violation]:
    violations: list[Violation] = []
    allowed_prt = ", ".join(sorted(TRUSTED_PRT_WORKFLOWS))
    for workflow_path in workflow_files(workflows_dir):
        text = workflow_path.read_text(encoding="utf-8")
        for line, event in gated_events(text):
            if event == DISALLOWED_EVENT:
                violations.append(
                    Violation(
                        workflow_path,
                        line,
                        event,
                        f"{DISALLOWED_EVENT} is disallowed in repository workflows",
                    )
                )
            elif workflow_path.name not in TRUSTED_PRT_WORKFLOWS:
                violations.append(
                    Violation(
                        workflow_path,
                        line,
                        event,
                        f"only {allowed_prt} may run on it",
                    )
                )
        violations.extend(_scan_uses(workflow_path, text))
    resolved_actions = _resolve_actions_dir(workflows_dir, actions_dir)
    for action_path in action_files(resolved_actions):
        violations.extend(_scan_uses(action_path, action_path.read_text(encoding="utf-8")))
    return violations


def format_violations(violations: Sequence[Violation]) -> str:
    allowed_prt = ", ".join(sorted(TRUSTED_PRT_WORKFLOWS))
    lines = ["GitHub Actions workflow policy violations found:"]
    lines.extend(f"- {item.path}:{item.line}: {item.value} ({item.reason})" for item in violations)
    lines.extend(
        (
            "",
            "Use a full lowercase 40-character commit SHA for external actions, "
            "and a @sha256:<64-hex> digest for docker:// references.",
            f"Only {allowed_prt} may be triggered by {GATED_EVENT}; "
            f"{DISALLOWED_EVENT} is disallowed.",
        )
    )
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("workflows_dir", nargs="?", default=".github/workflows", type=Path)
    args = parser.parse_args(argv)
    if not args.workflows_dir.is_dir() or not workflow_files(args.workflows_dir):
        print(f"workflow directory is missing or empty: {args.workflows_dir}", file=sys.stderr)
        return 2
    violations = scan_workflows(args.workflows_dir)
    if violations:
        print(format_violations(violations), file=sys.stderr)
        return 1
    wf_count = len(workflow_files(args.workflows_dir))
    act_count = len(action_files(_resolve_actions_dir(args.workflows_dir, None)))
    print(
        f"workflow action pinning and trigger policy OK: "
        f"{wf_count} workflow file(s), {act_count} action file(s)"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
