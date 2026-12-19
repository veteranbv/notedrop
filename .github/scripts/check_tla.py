"""Run TLC model checking against every TLA+ specification in a directory.

Standard-library only. Fails closed if the directory is missing or empty, if
any `.tla` spec lacks a matching `.cfg` (or vice versa), if `tla2tools.jar` or
`java` cannot be resolved, if TLC does not exit 0 with its explicit success
marker, or (when `--coverage` is enabled) if coverage output is missing,
incomplete, empty, or reports dead actions under `--fail-on-dead-actions`.
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Final

SUCCESS_MARKER: Final = "Model checking completed. No error has been found."
COVERAGE_HEADER_PREFIX: Final = "The coverage statistics at "
COVERAGE_END_MARKER: Final = "End of statistics."
DEFAULT_TIMEOUT: Final = 120
DEFAULT_JAR_LOCATIONS: Final = (
    Path("/usr/local/share/tlaplus/tla2tools.jar"),
    Path("/opt/homebrew/share/tlaplus/tla2tools.jar"),
)
_COUNT_RE: Final = r"\d+(?:,\d+)*"
_STATES_RE: Final = re.compile(
    rf"(?P<generated>{_COUNT_RE})\s+states generated,\s+"
    rf"(?P<distinct>{_COUNT_RE})\s+distinct states found"
)
_DEPTH_RE: Final = re.compile(
    rf"The depth of the complete state graph search is\s+(?P<depth>{_COUNT_RE})"
)
_COVERAGE_ACTION_RE: Final = re.compile(
    r"^<(?P<name>\S+)\s+line\s+(?P<line>\d+),\s+col\s+\d+\s+to\s+line\s+\d+,\s+col\s+\d+\s+"
    r"of\s+module\s+(?P<module>[^\s>(]+)(?:\s+\([^)]*\))?>:\s*"
    rf"(?P<distinct>{_COUNT_RE}):(?P<total>{_COUNT_RE})\s*$"
)

CommandRunner = Callable[[list[str], int, Path], subprocess.CompletedProcess[str]]


class TlaCheckError(Exception):
    """Configuration or discovery failure while preparing TLC runs."""


@dataclass(frozen=True)
class SpecPair:
    tla: Path
    cfg: Path


@dataclass(frozen=True)
class ActionCoverage:
    name: str
    module: str
    line: int
    distinct: int
    total: int


@dataclass(frozen=True)
class SpecResult:
    name: str
    passed: bool
    returncode: int
    states_generated: int | None
    distinct_states: int | None
    depth: int | None
    elapsed_s: float
    output: str
    error: str | None = None
    actions: tuple[ActionCoverage, ...] | None = None
    dead_actions: tuple[str, ...] | None = None


def discover_specs(specs_dir: Path) -> list[SpecPair]:
    """Return sorted `.tla`/`.cfg` pairs, failing closed on empty or unpaired files."""
    if not specs_dir.is_dir():
        raise TlaCheckError(f"TLA+ specs directory does not exist: {specs_dir}")
    tla_files = sorted(specs_dir.glob("*.tla"))
    cfg_files = sorted(specs_dir.glob("*.cfg"))
    if not tla_files:
        raise TlaCheckError(f"No .tla specifications found in {specs_dir}")
    tla_stems = {path.stem: path for path in tla_files}
    cfg_stems = {path.stem: path for path in cfg_files}
    missing_cfgs = sorted(set(tla_stems) - set(cfg_stems))
    if missing_cfgs:
        raise TlaCheckError(
            "Missing .cfg file(s) for TLA+ spec(s): " + ", ".join(f"{s}.tla" for s in missing_cfgs)
        )
    orphan_cfgs = sorted(set(cfg_stems) - set(tla_stems))
    if orphan_cfgs:
        raise TlaCheckError(
            "Orphan .cfg file(s) without matching .tla spec: "
            + ", ".join(f"{s}.cfg" for s in orphan_cfgs)
        )
    return [SpecPair(tla=tla_stems[stem], cfg=cfg_stems[stem]) for stem in sorted(tla_stems)]


def resolve_jar(
    explicit: Path | None = None,
    *,
    env_var: str | None = None,
    candidates: Sequence[Path] = DEFAULT_JAR_LOCATIONS,
) -> Path:
    """Resolve `tla2tools.jar` from CLI arg, `TLA2TOOLS_JAR`, or known install paths."""
    if explicit is not None:
        if not explicit.is_file():
            raise TlaCheckError(f"tla2tools.jar not found at {explicit}")
        return explicit
    raw_env = os.environ.get("TLA2TOOLS_JAR") if env_var is None else env_var
    if raw_env:
        env_path = Path(raw_env)
        if not env_path.is_file():
            raise TlaCheckError(f"TLA2TOOLS_JAR does not exist: {env_path}")
        return env_path
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    searched = ", ".join(str(path) for path in candidates)
    raise TlaCheckError(
        f"tla2tools.jar not found; set TLA2TOOLS_JAR or install at one of: {searched}"
    )


def resolve_java() -> str:
    java = shutil.which("java")
    if not java:
        raise TlaCheckError("java executable not found on PATH")
    return java


def _default_runner(cmd: list[str], timeout: int, cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        cmd,
        cwd=cwd,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def _parse_count(raw: str) -> int:
    return int(raw.replace(",", ""))


def _parse_stats(output: str) -> tuple[int | None, int | None, int | None]:
    states_match = None
    for match in _STATES_RE.finditer(output):
        states_match = match
    depth_match = _DEPTH_RE.search(output)
    generated = _parse_count(states_match.group("generated")) if states_match else None
    distinct = _parse_count(states_match.group("distinct")) if states_match else None
    depth = _parse_count(depth_match.group("depth")) if depth_match else None
    return generated, distinct, depth


def parse_coverage(
    output: str,
) -> tuple[bool, tuple[ActionCoverage, ...], tuple[str, ...]]:
    """Extract action coverage rows from the final TLC coverage statistics block.

    Compatible with both TLC v1.7.4 (2.19) and newer TLC 2026.x output formats.
    Returns `(complete, actions, dead_actions)` where `complete` is True only
    when both `The coverage statistics at ...` and `End of statistics.` appear
    for the final block, and `dead_actions` lists action names with zero total
    executions (`total == 0`). Stuttering actions (`distinct == 0, total > 0`)
    are not dead.
    """
    lines = output.splitlines()
    start_idx: int | None = None
    for idx, line in enumerate(lines):
        if line.startswith(COVERAGE_HEADER_PREFIX):
            start_idx = idx + 1
    if start_idx is None:
        return False, (), ()

    actions: list[ActionCoverage] = []
    end_found = False
    for line in lines[start_idx:]:
        if line.strip() == COVERAGE_END_MARKER:
            end_found = True
            break
        match = _COVERAGE_ACTION_RE.match(line)
        if match is None:
            continue
        actions.append(
            ActionCoverage(
                name=match.group("name"),
                module=match.group("module"),
                line=int(match.group("line")),
                distinct=_parse_count(match.group("distinct")),
                total=_parse_count(match.group("total")),
            )
        )

    dead_actions = tuple(action.name for action in actions if action.total == 0)
    return end_found, tuple(actions), dead_actions


def run_spec(
    spec: SpecPair,
    *,
    jar: Path,
    java: str,
    timeout: int = DEFAULT_TIMEOUT,
    coverage: bool = False,
    fail_on_dead_actions: bool = False,
    runner: CommandRunner = _default_runner,
) -> SpecResult:
    """Model-check one TLA+ specification and require both exit 0 and success marker."""
    if fail_on_dead_actions and not coverage:
        raise TlaCheckError("--fail-on-dead-actions requires --coverage")
    start = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="notedrop-tlc-") as tmp_root:
        workdir = Path(tmp_root)
        metadir = workdir / "meta"
        metadir.mkdir()
        # Copy all .tla/.cfg files from the spec directory into an isolated
        # workdir so TLC v1.7.4 and v1.8.0+ run identically without ever
        # leaving trace/SpecTE files inside the repository.
        spec_dir = spec.tla.parent
        for src in (*spec_dir.glob("*.tla"), *spec_dir.glob("*.cfg")):
            if src.is_file():
                shutil.copy2(src, workdir / src.name)
        cmd = [
            java,
            "-XX:+UseParallelGC",
            "-cp",
            str(jar.resolve()),
            "tlc2.TLC",
            "-cleanup",
            "-metadir",
            str(metadir),
            "-workers",
            "auto",
            *(["-coverage", "1"] if coverage else []),
            "-config",
            spec.cfg.name,
            spec.tla.name,
        ]
        try:
            completed = runner(cmd, timeout, workdir)
        except subprocess.TimeoutExpired as exc:
            elapsed = time.monotonic() - start
            return SpecResult(
                name=spec.tla.stem,
                passed=False,
                returncode=124,
                states_generated=None,
                distinct_states=None,
                depth=None,
                elapsed_s=elapsed,
                output="",
                error=f"TLC timed out after {exc.timeout}s",
            )
    elapsed = time.monotonic() - start
    combined = "\n".join(part for part in (completed.stdout, completed.stderr) if part)
    generated, distinct, depth = _parse_stats(combined)
    marker_present = SUCCESS_MARKER in combined
    passed = completed.returncode == 0 and marker_present
    error: str | None = None
    if not passed:
        if completed.returncode != 0:
            error = f"TLC exited with code {completed.returncode}"
        else:
            error = "TLC exited 0 without expected success marker"

    actions: tuple[ActionCoverage, ...] | None = None
    dead_actions: tuple[str, ...] | None = None
    if coverage:
        coverage_source = combined[combined.rfind(SUCCESS_MARKER) :] if passed else combined
        cov_complete, parsed_actions, parsed_dead = parse_coverage(coverage_source)
        if cov_complete:
            actions = parsed_actions
            dead_actions = parsed_dead
        if passed:
            if not cov_complete:
                passed = False
                error = "Missing or incomplete TLC coverage statistics output"
            elif not parsed_actions:
                passed = False
                error = "TLC coverage statistics reported zero actions"
            elif fail_on_dead_actions and parsed_dead:
                passed = False
                dead_summary = ", ".join(
                    f"{action.name} ({action.module}:{action.line})"
                    for action in parsed_actions
                    if action.total == 0
                )
                error = f"Dead actions never fired (0 executions): {dead_summary}"

    return SpecResult(
        name=spec.tla.stem,
        passed=passed,
        returncode=completed.returncode,
        states_generated=generated,
        distinct_states=distinct,
        depth=depth,
        elapsed_s=elapsed,
        output=combined,
        error=error,
        actions=actions,
        dead_actions=dead_actions,
    )


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("specs_dir", nargs="?", default="specs", type=Path)
    parser.add_argument("--jar", type=Path, default=None, help="Path to tla2tools.jar")
    parser.add_argument(
        "--timeout",
        type=int,
        default=DEFAULT_TIMEOUT,
        help=f"Per-spec timeout in seconds (default: {DEFAULT_TIMEOUT})",
    )
    parser.add_argument(
        "--coverage",
        action="store_true",
        help="Print TLC coverage at one-minute intervals and completion",
    )
    parser.add_argument(
        "--fail-on-dead-actions",
        action="store_true",
        help="Fail closed when --coverage reports any action with zero executions",
    )
    args = parser.parse_args(argv)
    if args.timeout <= 0:
        print("timeout must be a positive integer", file=sys.stderr)
        return 2
    if args.fail_on_dead_actions and not args.coverage:
        print("--fail-on-dead-actions requires --coverage", file=sys.stderr)
        return 2
    try:
        specs = discover_specs(args.specs_dir)
        jar = resolve_jar(args.jar)
        java = resolve_java()
    except TlaCheckError as exc:
        print(f"TLA+ check error: {exc}", file=sys.stderr)
        return 2

    failures: list[SpecResult] = []
    for spec in specs:
        result = run_spec(
            spec,
            jar=jar,
            java=java,
            timeout=args.timeout,
            coverage=args.coverage,
            fail_on_dead_actions=args.fail_on_dead_actions,
        )
        if args.coverage and result.passed:
            print(result.output)
        stats_parts: list[str] = []
        if result.states_generated is not None:
            stats_parts.append(
                f"states={result.states_generated} distinct={result.distinct_states} "
                f"depth={result.depth}"
            )
        else:
            stats_parts.append("states=unknown")
        if result.actions is not None and result.dead_actions is not None:
            stats_parts.append(f"actions={len(result.actions)} dead={len(result.dead_actions)}")
        stats = ", ".join(stats_parts)
        status = "PASS" if result.passed else "FAIL"
        print(f"[{status}] {result.name} ({stats}, {result.elapsed_s:.2f}s)")
        if not result.passed:
            failures.append(result)
            print(f"  reason: {result.error}", file=sys.stderr)
            if result.output:
                print(result.output, file=sys.stderr)

    if failures:
        print(
            f"TLC model checking failed: {len(failures)}/{len(specs)} spec(s) failed",
            file=sys.stderr,
        )
        return 1
    print(f"TLC model checking OK: {len(specs)} spec(s) verified with 0 errors")
    return 0


if __name__ == "__main__":
    sys.exit(main())
