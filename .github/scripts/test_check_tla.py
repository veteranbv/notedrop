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
from unittest import mock

from check_tla import (
    SUCCESS_MARKER,
    ActionCoverage,
    SpecPair,
    TlaCheckError,
    discover_specs,
    main,
    parse_coverage,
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
    "WaitClaim",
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

    def test_discovers_all_repo_specs_with_matching_module_headers(self) -> None:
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

            def ok_cov_runner(
                cmd: list[str], timeout: int, cwd: Path
            ) -> subprocess.CompletedProcess[str]:
                seen_cmd.extend(cmd)
                stdout = (
                    f"{SUCCESS_MARKER}\n"
                    "The coverage statistics at 2026-12-19 13:56:12\n"
                    "<Init line 10, col 1 to line 10, col 4 of module Demo>: 1:1\n"
                    "<Step line 15, col 1 to line 15, col 4 of module Demo>: 2:3\n"
                    "End of statistics.\n"
                    "1234 states generated, 567 distinct states found, 0 states left on queue.\n"
                    "The depth of the complete state graph search is 9.\n"
                )
                return subprocess.CompletedProcess(cmd, 0, stdout=stdout, stderr="")

            cov_res = run_spec(
                spec, jar=jar, java="/usr/bin/java", runner=ok_cov_runner, coverage=True
            )
            self.assertTrue(cov_res.passed)
            self.assertEqual(seen_cmd[seen_cmd.index("-coverage") + 1], "1")
            self.assertEqual(len(cov_res.actions or ()), 2)
            self.assertEqual(cov_res.dead_actions, ())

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

            # Non-zero exit with coverage enabled preserves the TLC exit error.
            viol_cov = run_spec(
                spec,
                jar=jar,
                java="/usr/bin/java",
                runner=violation_runner,
                coverage=True,
                fail_on_dead_actions=True,
            )
            self.assertFalse(viol_cov.passed)
            self.assertEqual(viol_cov.returncode, 12)
            self.assertIn("exited with code 12", viol_cov.error or "")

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

            # fail_on_dead_actions without coverage fails closed.
            with self.assertRaises(TlaCheckError):
                run_spec(
                    spec,
                    jar=jar,
                    java="/usr/bin/java",
                    runner=ok_runner,
                    coverage=False,
                    fail_on_dead_actions=True,
                )

    def test_parse_coverage_v174_format(self) -> None:
        output = (
            "TLC2 Version 2.19 of 08 August 2024 (rev: 5a47802)\n"
            f"{SUCCESS_MARKER}\n"
            "The coverage statistics at 2026-12-19 13:56:12\n"
            "<Init line 113, col 1 to line 113, col 4 of module MessagePublication>: 4:4\n"
            "  line 114, col 8 to line 114, col 27 of module MessagePublication: 1\n"
            "<KeyPreScan line 129, col 1 to line 129, col 13 of module MessagePublication>: 15:29\n"
            "<Terminated line 295, col 1 to line 295, col 10 of module MessagePublication>: 0:402\n"
            "<TypeOK line 97, col 1 to line 97, col 6 of module MessagePublication>\n"
            "End of statistics.\n"
        )
        complete, actions, dead = parse_coverage(output)
        self.assertTrue(complete)
        self.assertEqual(dead, ())
        self.assertEqual(
            actions,
            (
                ActionCoverage("Init", "MessagePublication", 113, 4, 4),
                ActionCoverage("KeyPreScan", "MessagePublication", 129, 15, 29),
                ActionCoverage("Terminated", "MessagePublication", 295, 0, 402),
            ),
        )

    def test_parse_coverage_2026_format_and_inline_disjunct(self) -> None:
        output = (
            "TLC2 Version 2026.12.15.015602 (rev: 5e4bb0c)\n"
            f"{SUCCESS_MARKER}\n"
            "The coverage statistics at 2026-12-19 12:03:58 "
            "(see https://explain.tlapl.us/module-coverage-statistics for how to interpret).\n"
            "<pc line 36, col 5 to line 36, col 6 of module WaitAndSettle>: 75\n"
            "<Init line 88, col 1 to line 88, col 4 of module WaitAndSettle>: 8:8\n"
            "  |||||||line 69, col 77 to line 69, col 85 of module WaitAndSettle: 7476:8312\n"
            "<Next line 120, col 1 to line 120, col 4 of module WaitAndSettle (120 10 120 24)>: 1:2\n"
            "<Terminated line 378, col 1 to line 378, col 10 of module WaitAndSettle>: 0:3076\n"
            "<TypeOK line 71, col 1 to line 71, col 6 of module WaitAndSettle>\n"
            "End of statistics.\n"
        )
        complete, actions, dead = parse_coverage(output)
        self.assertTrue(complete)
        self.assertEqual(dead, ())
        self.assertEqual(
            actions,
            (
                ActionCoverage("Init", "WaitAndSettle", 88, 8, 8),
                ActionCoverage("Next", "WaitAndSettle", 120, 1, 2),
                ActionCoverage("Terminated", "WaitAndSettle", 378, 0, 3076),
            ),
        )

    def test_parse_coverage_comma_formatted_counts(self) -> None:
        output = (
            "TLC2 Version 2026.12.15.015602 (rev: 5e4bb0c)\n"
            f"{SUCCESS_MARKER}\n"
            "The coverage statistics at 2026-12-19 12:03:58\n"
            "<Init line 10, col 1 to line 10, col 4 of module LargeSpec>: 1,234:1,234\n"
            "<Publish line 25, col 1 to line 25, col 7 of module LargeSpec (25 1 25 40)>: "
            "12,345:1,234,567\n"
            "<Terminated line 90, col 1 to line 90, col 10 of module LargeSpec>: 0:45,678\n"
            "<Unused line 95, col 1 to line 95, col 6 of module LargeSpec>: 0:0\n"
            "<Malformed line 99, col 1 to line 99, col 9 of module LargeSpec>: 1,,2:3\n"
            "End of statistics.\n"
        )
        complete, actions, dead = parse_coverage(output)
        self.assertTrue(complete)
        self.assertEqual(dead, ("Unused",))
        self.assertEqual(
            actions,
            (
                ActionCoverage("Init", "LargeSpec", 10, 1234, 1234),
                ActionCoverage("Publish", "LargeSpec", 25, 12345, 1234567),
                ActionCoverage("Terminated", "LargeSpec", 90, 0, 45678),
                ActionCoverage("Unused", "LargeSpec", 95, 0, 0),
            ),
        )

    def test_run_spec_parses_comma_formatted_stats_and_coverage(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            spec = SpecPair(tla=root / "Large.tla", cfg=root / "Large.cfg")
            spec.tla.write_text("---- MODULE Large ----\n====\n", encoding="utf-8")
            spec.cfg.write_text("INIT Init\n", encoding="utf-8")
            jar = root / "tla2tools.jar"
            jar.write_bytes(b"jar")

            stdout = (
                f"{SUCCESS_MARKER}\n"
                "The coverage statistics at 2026-12-19 12:03:58\n"
                "<Init line 10, col 1 to line 10, col 4 of module Large>: 1,000:1,000\n"
                "<Step line 20, col 1 to line 20, col 4 of module Large (20 1 20 30)>: "
                "88,012:1,233,567\n"
                "<Terminated line 30, col 1 to line 30, col 10 of module Large>: 0:12,345\n"
                "End of statistics.\n"
                "1,234,567 states generated, 89,012 distinct states found, 0 states left on queue.\n"
                "The depth of the complete state graph search is 1,024.\n"
            )

            def comma_runner(
                cmd: list[str], timeout: int, cwd: Path
            ) -> subprocess.CompletedProcess[str]:
                return subprocess.CompletedProcess(cmd, 0, stdout=stdout, stderr="")

            result = run_spec(
                spec,
                jar=jar,
                java="/usr/bin/java",
                coverage=True,
                fail_on_dead_actions=True,
                runner=comma_runner,
            )
            self.assertTrue(result.passed)
            self.assertEqual(result.states_generated, 1234567)
            self.assertEqual(result.distinct_states, 89012)
            self.assertEqual(result.depth, 1024)
            self.assertEqual(result.dead_actions, ())
            self.assertEqual(
                result.actions,
                (
                    ActionCoverage("Init", "Large", 10, 1000, 1000),
                    ActionCoverage("Step", "Large", 20, 88012, 1233567),
                    ActionCoverage("Terminated", "Large", 30, 0, 12345),
                ),
            )

    def test_parse_coverage_selects_final_block_and_detects_truncation(self) -> None:
        multi_block = (
            "The coverage statistics at 2026-12-19 10:00:00\n"
            "<Init line 10, col 1 to line 10, col 4 of module Demo>: 1:1\n"
            "<LateStep line 20, col 1 to line 20, col 8 of module Demo>: 0:0\n"
            "End of statistics.\n"
            "The coverage statistics at 2026-12-19 10:01:00\n"
            "<Init line 10, col 1 to line 10, col 4 of module Demo>: 1:1\n"
            "<LateStep line 20, col 1 to line 20, col 8 of module Demo>: 3:5\n"
            "End of statistics.\n"
        )
        complete, actions, dead = parse_coverage(multi_block)
        self.assertTrue(complete)
        self.assertEqual(dead, ())
        self.assertEqual([a.name for a in actions], ["Init", "LateStep"])

        truncated_final = (
            "The coverage statistics at 2026-12-19 10:00:00\n"
            "<Init line 10, col 1 to line 10, col 4 of module Demo>: 1:1\n"
            "End of statistics.\n"
            "The coverage statistics at 2026-12-19 10:01:00\n"
            "<Init line 10, col 1 to line 10, col 4 of module Demo>: 1:1\n"
        )
        complete2, _, _ = parse_coverage(truncated_final)
        self.assertFalse(complete2)

    def test_run_spec_dead_action_stuttering_and_missing_coverage(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            spec = SpecPair(tla=root / "Demo.tla", cfg=root / "Demo.cfg")
            spec.tla.write_text("---- MODULE Demo ----\n====\n", encoding="utf-8")
            spec.cfg.write_text("INIT Init\n", encoding="utf-8")
            jar = root / "tla2tools.jar"
            jar.write_bytes(b"jar")

            def make_runner(stdout: str):
                def _runner(
                    cmd: list[str], timeout: int, cwd: Path
                ) -> subprocess.CompletedProcess[str]:
                    return subprocess.CompletedProcess(cmd, 0, stdout=stdout, stderr="")

                return _runner

            # Stuttering action (distinct == 0, total > 0) passes.
            stutter_out = (
                f"{SUCCESS_MARKER}\n"
                "The coverage statistics at 2026-12-19 12:00:00\n"
                "<Init line 10, col 1 to line 10, col 4 of module Demo>: 1:1\n"
                "<Terminated line 20, col 1 to line 20, col 10 of module Demo>: 0:6\n"
                "End of statistics.\n"
                "7 states generated, 1 distinct states found, 0 states left on queue.\n"
            )
            stutter_res = run_spec(
                spec,
                jar=jar,
                java="/usr/bin/java",
                coverage=True,
                fail_on_dead_actions=True,
                runner=make_runner(stutter_out),
            )
            self.assertTrue(stutter_res.passed)
            self.assertEqual(stutter_res.dead_actions, ())

            # Dead action (total == 0) reports dead_actions without flag, fails with flag.
            dead_out = (
                f"{SUCCESS_MARKER}\n"
                "The coverage statistics at 2026-12-19 12:00:00\n"
                "<Init line 10, col 1 to line 10, col 4 of module Demo>: 1:1\n"
                "<DeadStep line 18, col 1 to line 18, col 8 of module Demo>: 0:0\n"
                "End of statistics.\n"
                "1 states generated, 1 distinct states found, 0 states left on queue.\n"
            )
            warn_only = run_spec(
                spec,
                jar=jar,
                java="/usr/bin/java",
                coverage=True,
                fail_on_dead_actions=False,
                runner=make_runner(dead_out),
            )
            self.assertTrue(warn_only.passed)
            self.assertEqual(warn_only.dead_actions, ("DeadStep",))

            strict_dead = run_spec(
                spec,
                jar=jar,
                java="/usr/bin/java",
                coverage=True,
                fail_on_dead_actions=True,
                runner=make_runner(dead_out),
            )
            self.assertFalse(strict_dead.passed)
            self.assertEqual(strict_dead.dead_actions, ("DeadStep",))
            self.assertIn("DeadStep (Demo:18)", strict_dead.error or "")

            # Missing, truncated, empty, or pre-completion-only coverage blocks fail closed.
            bad_cases = [
                (
                    "missing",
                    f"{SUCCESS_MARKER}\n2 states generated, 1 distinct states found.\n",
                    "Missing or incomplete TLC coverage statistics output",
                ),
                (
                    "truncated",
                    f"{SUCCESS_MARKER}\n"
                    "The coverage statistics at 2026-12-19 12:00:00\n"
                    "<Init line 10, col 1 to line 10, col 4 of module Demo>: 1:1\n",
                    "Missing or incomplete TLC coverage statistics output",
                ),
                (
                    "empty_actions",
                    f"{SUCCESS_MARKER}\n"
                    "The coverage statistics at 2026-12-19 12:00:00\n"
                    "<x line 2, col 1 to line 2, col 1 of module Demo>: 1\n"
                    "<TypeOK line 5, col 1 to line 5, col 6 of module Demo>\n"
                    "End of statistics.\n",
                    "TLC coverage statistics reported zero actions",
                ),
                (
                    "pre_completion_only",
                    "The coverage statistics at 2026-12-19 11:59:00\n"
                    "<Init line 10, col 1 to line 10, col 4 of module Demo>: 1:1\n"
                    "End of statistics.\n"
                    f"{SUCCESS_MARKER}\n"
                    "2 states generated, 1 distinct states found.\n",
                    "Missing or incomplete TLC coverage statistics output",
                ),
            ]
            for label, bad_stdout, expected_err in bad_cases:
                with self.subTest(case=label):
                    res = run_spec(
                        spec,
                        jar=jar,
                        java="/usr/bin/java",
                        coverage=True,
                        fail_on_dead_actions=True,
                        runner=make_runner(bad_stdout),
                    )
                    self.assertFalse(res.passed)
                    self.assertIn(expected_err, res.error or "")

    def test_main_rejects_nonpositive_timeout(self) -> None:
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            code = main(["--timeout", "0", str(SPECS_DIR)])
        self.assertEqual(code, 2)
        self.assertIn("positive integer", stderr.getvalue())

    def test_main_rejects_fail_on_dead_actions_without_coverage(self) -> None:
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            code = main(["--fail-on-dead-actions", str(SPECS_DIR)])
        self.assertEqual(code, 2)
        self.assertIn("--fail-on-dead-actions requires --coverage", stderr.getvalue())

    def test_main_coverage_fail_on_dead_actions_cli(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            specs_dir = root / "specs"
            specs_dir.mkdir()
            (specs_dir / "Demo.tla").write_text("---- MODULE Demo ----\n====\n", encoding="utf-8")
            (specs_dir / "Demo.cfg").write_text("INIT Init\n", encoding="utf-8")
            jar = root / "tla2tools.jar"
            jar.write_bytes(b"jar")

            dead_stdout = (
                f"{SUCCESS_MARKER}\n"
                "The coverage statistics at 2026-12-19 12:00:00\n"
                "<Init line 10, col 1 to line 10, col 4 of module Demo>: 1:1\n"
                "<DeadStep line 18, col 1 to line 18, col 8 of module Demo>: 0:0\n"
                "End of statistics.\n"
                "1 states generated, 1 distinct states found, 0 states left on queue.\n"
                "The depth of the complete state graph search is 1.\n"
            )
            fake_dead = subprocess.CompletedProcess(["java"], 0, stdout=dead_stdout, stderr="")

            stdout = io.StringIO()
            stderr = io.StringIO()
            with (
                mock.patch("check_tla.resolve_java", return_value="/usr/bin/java"),
                mock.patch("check_tla.subprocess.run", return_value=fake_dead),
                contextlib.redirect_stdout(stdout),
                contextlib.redirect_stderr(stderr),
            ):
                code = main(
                    ["--jar", str(jar), "--coverage", "--fail-on-dead-actions", str(specs_dir)]
                )
            self.assertEqual(code, 1)
            self.assertIn("[FAIL] Demo", stdout.getvalue())
            self.assertIn("actions=2 dead=1", stdout.getvalue())
            self.assertIn("DeadStep (Demo:18)", stderr.getvalue())

            live_stdout = (
                f"{SUCCESS_MARKER}\n"
                "The coverage statistics at 2026-12-19 12:00:00 "
                "(see https://explain.tlapl.us/module-coverage-statistics).\n"
                "<x line 2, col 1 to line 2, col 1 of module Demo>: 2\n"
                "<Init line 10, col 1 to line 10, col 4 of module Demo>: 1:1\n"
                "<Terminated line 20, col 1 to line 20, col 10 of module Demo>: 0:4\n"
                "End of statistics.\n"
                "5 states generated, 1 distinct states found, 0 states left on queue.\n"
                "The depth of the complete state graph search is 1.\n"
            )
            fake_live = subprocess.CompletedProcess(["java"], 0, stdout=live_stdout, stderr="")

            stdout2 = io.StringIO()
            stderr2 = io.StringIO()
            with (
                mock.patch("check_tla.resolve_java", return_value="/usr/bin/java"),
                mock.patch("check_tla.subprocess.run", return_value=fake_live),
                contextlib.redirect_stdout(stdout2),
                contextlib.redirect_stderr(stderr2),
            ):
                code2 = main(
                    ["--jar", str(jar), "--coverage", "--fail-on-dead-actions", str(specs_dir)]
                )
            self.assertEqual(code2, 0)
            self.assertIn("[PASS] Demo", stdout2.getvalue())
            self.assertIn("actions=2 dead=0", stdout2.getvalue())
            self.assertEqual(stderr2.getvalue(), "")


if __name__ == "__main__":
    unittest.main()
