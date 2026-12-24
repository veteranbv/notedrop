"""A reader that closes stdout early is not a failure and must not add noise."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]


class ClosedStdoutTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("NOTEDROP_")}
        self.env.update(NOTEDROP_HOME=str(root / "mail"), NOTEDROP_STATE_HOME=str(root / "state"))
        self.env["NOTEDROP_SESSION"] = self.run_cli("new", "pipe", "Closed stdout").stdout.strip()

    def run_cli(self, *args):
        result = subprocess.run(
            [sys.executable, "-m", "notedrop", *args],
            env=self.env,
            cwd=REPO,
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return result

    def run_closed(self, *args):
        """Run with a stdout pipe whose reader is already gone: the first write gets EPIPE."""
        read_fd, write_fd = os.pipe()
        os.close(read_fd)
        try:
            return subprocess.run(
                [sys.executable, "-m", "notedrop", *args],
                env=self.env,
                cwd=REPO,
                stdout=write_fd,
                stderr=subprocess.PIPE,
                text=True,
                timeout=15,
            )
        finally:
            os.close(write_fd)

    def assert_quiet(self, result, code=0):
        self.assertEqual((result.returncode, result.stderr), (code, ""))

    def test_completed_send_and_ack_still_exit_0(self):
        self.assert_quiet(
            self.run_closed("--as", "alice", "send", "bob", "stored anyway", "--json")
        )
        inbox = json.loads(self.run_cli("--as", "bob", "inbox", "--json").stdout)
        self.assertEqual([message["body"] for message in inbox], ["stored anyway"])

        self.assert_quiet(self.run_closed("--as", "bob", "ack", "--all"))
        self.assertEqual(json.loads(self.run_cli("--as", "bob", "inbox", "--json").stdout), [])

    def test_read_commands_stop_quietly(self):
        for index in range(40):
            self.run_cli("--as", "alice", "send", "bob", f"message {index} " + "x" * 4000)
        for command in (
            ("export", "--format", "jsonl"),
            ("export",),
            ("--as", "bob", "inbox", "--all"),
            ("tail", "-n", "80"),
            ("tail", "-n", "1"),
            ("tail", "-f", "-n", "1"),
        ):
            with self.subTest(command=command):
                self.assert_quiet(self.run_closed(*command))

    def test_wait_keeps_the_status_it_decided(self):
        # Unbuffered, the write fails while wait is printing and not at the flush in main().
        for unbuffered in ("", "1"):
            with self.subTest(unbuffered=unbuffered):
                self.env["PYTHONUNBUFFERED"] = unbuffered
                reader = f"bob{unbuffered}"
                wait = ("--as", reader, "wait", "--json", "--timeout")
                self.assert_quiet(self.run_closed(*wait, "0.2"), 4)
                self.run_cli("--as", "alice", "send", reader, "wake")
                self.assert_quiet(self.run_closed(*wait, "5"))


if __name__ == "__main__":
    unittest.main()
