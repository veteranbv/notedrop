"""A session that does not exist is named, with the folder that was searched."""

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
MISSING = "20261223-1200-typo-deadbeef"


class MissingSessionTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name).resolve()
        self.home, self.state = root / "mail", root / "state"
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("NOTEDROP_")}
        self.env.update(NOTEDROP_HOME=str(self.home), NOTEDROP_STATE_HOME=str(self.state))
        self.real = self.run_cli("new", "real", "A session that exists").stdout.strip()

    def run_cli(self, *args):
        return subprocess.run(
            [sys.executable, "-m", "notedrop", *args],
            env=self.env,
            cwd=REPO,
            capture_output=True,
            text=True,
            timeout=15,
        )

    def test_every_session_command_names_the_session_and_where_it_looked(self):
        searched = str(self.home / "sessions")
        for command in (
            ("--as", "bob", "inbox"),
            ("--as", "bob", "send", "alice", "hello"),
            ("--as", "bob", "ack", "--all"),
            ("--as", "bob", "wait", "--timeout", "0.2"),
            ("status",),
            ("doctor",),
            ("export",),
            ("tail",),
        ):
            with self.subTest(command=command):
                result = self.run_cli("--session", MISSING, *command)
                self.assertEqual((result.returncode, result.stdout), (2, ""))
                self.assertIn(f"Session '{MISSING}' not found in {searched}", result.stderr)
                self.assertIn("notedrop ls", result.stderr)
                self.assertNotIn("Errno", result.stderr)
        joined = self.run_cli("--as", "bob", "join", MISSING)
        self.assertEqual(joined.returncode, 2)
        self.assertIn(f"Session '{MISSING}' not found in {searched}", joined.stderr)

    def test_wait_on_a_missing_session_leaves_no_claim_directory(self):
        self.assertEqual(
            self.run_cli(
                "--session", MISSING, "--as", "bob", "wait", "--timeout", "0.2"
            ).returncode,
            2,
        )
        self.assertEqual([p.name for p in self.state.rglob(MISSING)], [])

    def test_neighbouring_cases_are_unchanged(self):
        malformed = self.run_cli("--session", "nope", "status")
        self.assertEqual(malformed.returncode, 2)
        self.assertIn("Invalid session name", malformed.stderr)
        self.assertEqual(self.run_cli("--session", self.real, "status").returncode, 0)
        self.assertEqual(self.run_cli("--session", self.real, "doctor").returncode, 0)
        self.assertEqual(self.run_cli("doctor").returncode, 0)


if __name__ == "__main__":
    unittest.main()
