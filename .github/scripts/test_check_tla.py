"""Unit tests for the stdlib-only TLA+ / TLC runner `.github/scripts/check_tla.py`."""

from __future__ import annotations

import ast
import contextlib
import io
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from check_tla import (
    SUCCESS_MARKER,
    SpecPair,
    TlaCheckError,
    discover_specs,
    main,
    resolve_jar,
    run_spec,
)

REPO = Path(__file__).resolve().parents[2]
SCRIPT = Path(__file__).resolve().with_name("check_tla.py")
SPECS_DIR = REPO / "specs"
EXPECTED_SPECS = (
    "MessagePublication",
    "QuorumWait",
    "ReadReceiptLifecycle",
    "ReviewGateContract",
    "SessionAndAttach",
    "WaitAndSettle",
)


class CheckTlaTest(unittest.TestCase):
    def test_script_is_standard_library_only(self) -> None:
        tree = ast.parse(SCRIPT.read_text(encoding="utf-8"))
        modules = {
            alias.name.split(".")[0]
            for node in ast.walk(tree)
            if isinstance(node, ast.Import)
            for alias in node.names
        } | {
            (node.module or "").split(".")[0]
            for node in ast.walk(tree)
            if isinstance(node, ast.ImportFrom) and node.level == 0
        }
        self.assertLessEqual(modules, set(sys.stdlib_module_names))

    def test_discovers_all_six_repo_specs_with_matching_module_headers(self) -> None:
        pairs = discover_specs(SPECS_DIR)
        self.assertEqual([pair.tla.stem for pair in pairs], list(EXPECTED_SPECS))
        for pair in pairs:
            first_line = pair.tla.read_text(encoding="utf-8").splitlines()[0]
            self.assertEqual(first_line, f"---- MODULE {pair.tla.stem} ----")
            self.assertTrue(pair.cfg.is_file())

    def test_fails_closed_on_missing_or_empty_directory(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with self.assertRaises(TlaCheckError):
                discover_specs(root / "nonexistent")
            with self.assertRaises(TlaCheckError):
                discover_specs(root)

    def test_fails_closed_on_missing_or_orphan_cfg(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "OnlyTla.tla").write_text("---- MODULE OnlyTla ----\n====\n", encoding="utf-8")
            with self.assertRaises(TlaCheckError) as ctx:
                discover_specs(root)
            self.assertIn("OnlyTla.tla", str(ctx.exception))

            (root / "OnlyTla.cfg").write_text("INIT Init\n", encoding="utf-8")
            (root / "Orphan.cfg").write_text("INIT Init\n", encoding="utf-8")
            with self.assertRaises(TlaCheckError) as ctx2:
                discover_specs(root)
            self.assertIn("Orphan.cfg", str(ctx2.exception))

    def test_resolve_jar_prefers_explicit_and_fails_if_env_missing(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            jar = root / "tla2tools.jar"
            jar.write_bytes(b"jar")
            self.assertEqual(resolve_jar(jar), jar)
            self.assertEqual(resolve_jar(env_var=str(jar), candidates=()), jar)
            self.assertEqual(resolve_jar(env_var="", candidates=(jar,)), jar)
            with self.assertRaises(TlaCheckError):
                resolve_jar(env_var=str(root / "missing.jar"), candidates=(jar,))
            with self.assertRaises(TlaCheckError):
                resolve_jar(env_var="", candidates=(root / "absent.jar",))

    def test_run_spec_requires_both_zero_exit_and_success_marker(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            spec = SpecPair(tla=root / "Demo.tla", cfg=root / "Demo.cfg")
            spec.tla.write_text("---- MODULE Demo ----\n====\n", encoding="utf-8")
            spec.cfg.write_text("INIT Init\n", encoding="utf-8")
            jar = root / "tla2tools.jar"
            jar.write_bytes(b"jar")

            # Exit 0 WITH success marker passes, parses stats, avoids v1.8-only flags,
            # and runs inside an isolated temp cwd containing copied spec files.
            seen_cmd: list[str] = []

            def ok_runner(
                cmd: list[str], timeout: int, cwd: Path
            ) -> subprocess.CompletedProcess[str]:
                seen_cmd.extend(cmd)
                self.assertNotEqual(cwd.resolve(), root.resolve())
                self.assertTrue((cwd / "Demo.tla").is_file())
                self.assertTrue((cwd / "Demo.cfg").is_file())
                stdout = (
                    f"{SUCCESS_MARKER}\n"
                    "1234 states generated, 567 distinct states found, 0 states left on queue.\n"
                    "The depth of the complete state graph search is 9.\n"
                )
                return subprocess.CompletedProcess(cmd, 0, stdout=stdout, stderr="")

            ok_res = run_spec(spec, jar=jar, java="/usr/bin/java", runner=ok_runner)
            self.assertTrue(ok_res.passed)
            self.assertNotIn("-noGenerateSpecTE", seen_cmd)
            self.assertEqual(ok_res.states_generated, 1234)
            self.assertEqual(ok_res.distinct_states, 567)
            self.assertEqual(ok_res.depth, 9)

            # Exit 0 WITHOUT success marker fails closed.
            def missing_marker_runner(
                cmd: list[str], timeout: int, cwd: Path
            ) -> subprocess.CompletedProcess[str]:
                return subprocess.CompletedProcess(cmd, 0, stdout="unexpected output", stderr="")

            self.assertNotIn("-coverage", seen_cmd)
            seen_cmd.clear()
            run_spec(spec, jar=jar, java="/usr/bin/java", runner=ok_runner, coverage=True)
            self.assertEqual(seen_cmd[seen_cmd.index("-coverage") + 1], "1")

            bad_marker = run_spec(spec, jar=jar, java="/usr/bin/java", runner=missing_marker_runner)
            self.assertFalse(bad_marker.passed)
            self.assertIn("success marker", bad_marker.error or "")

            # Non-zero exit fails even if marker somehow appeared.
            def violation_runner(
                cmd: list[str], timeout: int, cwd: Path
            ) -> subprocess.CompletedProcess[str]:
                return subprocess.CompletedProcess(
                    cmd, 12, stdout="Error: Invariant Foo is violated.", stderr=""
                )

            viol = run_spec(spec, jar=jar, java="/usr/bin/java", runner=violation_runner)
            self.assertFalse(viol.passed)
            self.assertEqual(viol.returncode, 12)

            # Timeout fails cleanly.
            def timeout_runner(
                cmd: list[str], timeout: int, cwd: Path
            ) -> subprocess.CompletedProcess[str]:
                raise subprocess.TimeoutExpired(cmd=cmd, timeout=timeout)

            timed_out = run_spec(
                spec, jar=jar, java="/usr/bin/java", timeout=5, runner=timeout_runner
            )
            self.assertFalse(timed_out.passed)
            self.assertEqual(timed_out.returncode, 124)
            self.assertIn("timed out", timed_out.error or "")

    def test_main_rejects_nonpositive_timeout(self) -> None:
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            code = main(["--timeout", "0", str(SPECS_DIR)])
        self.assertEqual(code, 2)
        self.assertIn("positive integer", stderr.getvalue())


if __name__ == "__main__":
    unittest.main()
