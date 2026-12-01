import contextlib
import fnmatch
import io
import os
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
            command + ["skill"],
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


if __name__ == "__main__":
    unittest.main()
