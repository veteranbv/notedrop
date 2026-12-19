"""Run TLC model checking against every TLA+ specification in a directory.

Standard-library only. Fails closed if the directory is missing or empty, if
any `.tla` spec lacks a matching `.cfg` (or vice versa), if `tla2tools.jar` or
`java` cannot be resolved, or if TLC does not exit 0 with its explicit success
marker.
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
DEFAULT_TIMEOUT: Final = 120
DEFAULT_JAR_LOCATIONS: Final = (
    Path("/usr/local/share/tlaplus/tla2tools.jar"),
    Path("/opt/homebrew/share/tlaplus/tla2tools.jar"),
)
_STATES_RE: Final = re.compile(
    r"(?P<generated>\d+)\s+states generated,\s+(?P<distinct>\d+)\s+distinct states found"
)
_DEPTH_RE: Final = re.compile(r"The depth of the complete state graph search is\s+(?P<depth>\d+)")

CommandRunner = Callable[[list[str], int, Path], subprocess.CompletedProcess[str]]


class TlaCheckError(Exception):
    """Configuration or discovery failure while preparing TLC runs."""


@dataclass(frozen=True)
class SpecPair:
    tla: Path
    cfg: Path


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


def _parse_stats(output: str) -> tuple[int | None, int | None, int | None]:
    states_match = None
    for match in _STATES_RE.finditer(output):
        states_match = match
    depth_match = _DEPTH_RE.search(output)
    generated = int(states_match.group("generated")) if states_match else None
    distinct = int(states_match.group("distinct")) if states_match else None
    depth = int(depth_match.group("depth")) if depth_match else None
    return generated, distinct, depth


def run_spec(
    spec: SpecPair,
    *,
    jar: Path,
    java: str,
    timeout: int = DEFAULT_TIMEOUT,
    coverage: bool = False,
    runner: CommandRunner = _default_runner,
) -> SpecResult:
    """Model-check one TLA+ specification and require both exit 0 and success marker."""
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
    args = parser.parse_args(argv)
    if args.timeout <= 0:
        print("timeout must be a positive integer", file=sys.stderr)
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
        result = run_spec(spec, jar=jar, java=java, timeout=args.timeout, coverage=args.coverage)
        if args.coverage and result.passed:
            print(result.output)
        stats = (
            f"states={result.states_generated} distinct={result.distinct_states} "
            f"depth={result.depth}"
            if result.states_generated is not None
            else "states=unknown"
        )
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
