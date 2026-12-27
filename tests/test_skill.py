import contextlib
import fnmatch
import io
import os
import shlex
import subprocess
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path
from unittest import mock

from notedrop import cli

REPO = Path(__file__).resolve().parents[1]
SOURCE = REPO / "notedrop" / cli.SKILL_RESOURCE


class SkillCommandTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def run_skill(self, command, env):
        return subprocess.run(
            [*command, "skill"],
            env=env,
            cwd=self.root,
            capture_output=True,
            timeout=15,
        )

    def test_prints_packaged_skill_byte_for_byte_without_configuration(self):
        env = {k: v for k, v in os.environ.items() if not k.startswith("NOTEDROP_")}
        # A state home inside the data root is a configuration error for every
        # mailbox command; `skill` must not read configuration at all.
        env.update(
            NOTEDROP_HOME=str(self.root / "missing"),
            NOTEDROP_STATE_HOME=str(self.root / "missing" / "state"),
            PYTHONPATH=str(REPO),
        )
        for command in (
            [sys.executable, "-m", "notedrop"],
            [str(REPO / "bin" / "notedrop")],
        ):
            with self.subTest(command=command[-1]):
                result = self.run_skill(command, env)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout, SOURCE.read_bytes())
                self.assertEqual(result.stderr, b"")
        self.assertFalse((self.root / "missing").exists())

    def test_skill_names_notedrop(self):
        text = SOURCE.read_text(encoding="utf-8")
        self.assertTrue(text.startswith("---\nname: notedrop\n"))

    def test_missing_packaged_skill_exits_2_with_message(self):
        stdout, stderr = io.StringIO(), io.StringIO()
        with (
            mock.patch.object(cli, "SKILL_RESOURCE", "absent-SKILL.md"),
            contextlib.redirect_stdout(stdout),
            contextlib.redirect_stderr(stderr),
        ):
            code = cli.main(["skill"])
        self.assertEqual(code, 2)
        self.assertEqual(stdout.getvalue(), "")
        self.assertIn("packaged agent skill absent-SKILL.md is missing", stderr.getvalue())
        self.assertIn("reinstall notedrop", stderr.getvalue())

    def test_package_data_includes_skill(self):
        with (REPO / "pyproject.toml").open("rb") as handle:
            config = tomllib.load(handle)
        patterns = config["tool"]["setuptools"]["package-data"]["notedrop"]
        self.assertTrue(
            any(fnmatch.fnmatch(cli.SKILL_RESOURCE, pattern) for pattern in patterns),
            f"{cli.SKILL_RESOURCE} is not in notedrop package data: {patterns}",
        )
        self.assertTrue(SOURCE.is_file())

    def test_skill_teaches_remote_bot_opt_in_and_join_bakes_shared_home(self):
        text = SOURCE.read_text(encoding="utf-8")
        remote_heading = "## Remote and webhook-triggered bots"
        safety_heading = "## Safety & protocol invariants"
        self.assertIn(remote_heading, text)
        self.assertIn(safety_heading, text)
        self.assertLess(text.index(remote_heading), text.index(safety_heading))
        for expected in (
            "AGENTS.md",
            "~/.notedrop",
            "--home <shared-root>",
            "send <bot>",
            "--kind",
            "contrib/notedrop-ring",
            "remote-agents.md",
        ):
            self.assertIn(expected, text)

        # Prove the join behavior taught by SKILL.md: passing --home on new/join
        # bakes that shared root into every generated peer command.
        shared_home = self.root / "shared-mailbox"
        state_home = self.root / "state"
        env = {k: v for k, v in os.environ.items() if not k.startswith("NOTEDROP_")}
        env.update(NOTEDROP_STATE_HOME=str(state_home), PYTHONPATH=str(REPO))
        created = subprocess.run(
            [
                sys.executable,
                "-m",
                "notedrop",
                "--home",
                str(shared_home),
                "new",
                "remote-check",
                "Check shared root propagation",
            ],
            env=env,
            cwd=self.root,
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertEqual(created.returncode, 0, created.stderr)
        session_name = created.stdout.strip()
        joined = subprocess.run(
            [
                sys.executable,
                "-m",
                "notedrop",
                "--home",
                str(shared_home),
                "--as",
                "peer",
                "join",
                session_name,
            ],
            env=env,
            cwd=self.root,
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertEqual(joined.returncode, 0, joined.stderr)
        expected_home_flag = shlex.join(["--home", str(shared_home.resolve())])
        self.assertIn(expected_home_flag, joined.stdout)
        self.assertIn(f"{expected_home_flag} --session {session_name} --as peer", joined.stdout)


if __name__ == "__main__":
    unittest.main()
