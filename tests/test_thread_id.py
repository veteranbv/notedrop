"""A later message's own ID is not a thread ID. Say so instead of matching nothing."""

import json
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from notedrop.fs import Error
from notedrop.store import Store

ROOT = Path(__file__).resolve().parents[1]
UNKNOWN = "f" * 32


class ThreadIdTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home, self.state = Path(temp.name) / "home", Path(temp.name) / "state"
        self.store = Store(self.home, self.state)
        self.session = self.store.new("threads")
        self.root = self.store.send(self.session, "alice", "bob", "Please review.")["id"]
        self.ask = self.store.reply(self.session, "bob", self.root, "Which branch?")[0]["id"]

    def command(self, *args):
        prefix = [sys.executable, str(ROOT / "bin/notedrop"), "--home", str(self.home)]
        return [*prefix, "--session", self.session, "--as", "bob", *args]

    def run_cli(self, *args):
        return subprocess.run(
            self.command(*args),
            capture_output=True,
            text=True,
            timeout=20,
            env={"NOTEDROP_STATE_HOME": str(self.state), "PATH": "/usr/bin:/bin"},
        )

    def test_every_command_names_the_thread_to_use(self):
        for args in (
            ("wait", "--timeout", "5", "--thread", self.ask),
            ("tail", "--thread", self.ask),
            ("tail", "-f", "--thread", self.ask),
            ("tree", self.ask),
            ("inbox", "--thread", self.ask),
            ("inbox", "--all", "--thread", self.ask),
            ("ack", "--all", "--thread", self.ask),
            ("status", "--thread", self.ask),
            ("brief", "--thread", self.ask),
            ("export", "--thread", self.ask),
            ("search", "review", "--thread", self.ask),
            ("send", "alice", "One more thing.", "--thread", self.ask),
        ):
            with self.subTest(command=" ".join(args[:2])):
                started = time.monotonic()
                result = self.run_cli(*args)
                self.assertEqual((result.returncode, result.stdout), (2, ""), result.stderr)
                self.assertIn(f"use {self.root}", result.stderr)
                self.assertLess(time.monotonic() - started, 4)
        self.assertEqual(len(self.store.scan(self.session).messages), 2)
        self.assertEqual(len(self.store.inbox(self.session, "bob").messages), 1)

    def test_the_thread_id_still_works(self):
        self.store.reply(self.session, "alice", self.ask, "The fix branch.")
        waited = self.run_cli("wait", "--timeout", "5", "--thread", self.root, "--json")
        self.assertEqual(waited.returncode, 0, waited.stderr)
        self.assertEqual(json.loads(waited.stdout)[-1]["body"], "The fix branch.")
        self.assertEqual(self.run_cli("tree", self.root).returncode, 0)
        sent = self.run_cli("send", "alice", "One more thing.", "--thread", self.root)
        self.assertEqual(sent.returncode, 0, sent.stderr)

    def test_an_unsynced_thread_is_accepted(self):
        self.assertEqual(self.run_cli("tree", UNKNOWN).returncode, 0)
        self.assertEqual(self.run_cli("inbox", "--thread", UNKNOWN).returncode, 0)
        sent = self.run_cli("send", "alice", "Root not here yet.", "--thread", UNKNOWN)
        self.assertEqual(sent.returncode, 0, sent.stderr)

    def test_a_thread_split_by_an_older_version_stays_readable(self):
        # Versions up to 0.4.0 let `send --thread` start a thread at a reply's ID.
        path = self.store.session_path(self.session) / "messages"
        record = json.loads((path / f"{self.ask}.json").read_text())
        record.update(id="0" * 32, thread=self.ask, in_reply_to=None, body="Split off.")
        (path / f"{'0' * 32}.json").write_text(json.dumps(record))
        found = self.store.search(self.session, "Split", thread=self.ask).messages
        self.assertEqual([m["body"] for m in found], ["Split off."])
        self.store.send(self.session, "bob", "alice", "Continue.", thread=self.ask)

    def test_live_commands_stop_when_the_message_syncs_later(self):
        path = self.store.session_path(self.session) / "messages" / f"{self.ask}.json"
        record = path.read_bytes()
        for args in (("wait", "--timeout", "10"), ("tail", "-f")):
            with self.subTest(command=args[0]):
                path.unlink()
                live = subprocess.Popen(
                    self.command(*args, "--interval", "0.05", "--thread", self.ask),
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    env={"NOTEDROP_STATE_HOME": str(self.state), "PATH": "/usr/bin:/bin"},
                )
                self.addCleanup(live.stdout.close)
                self.addCleanup(live.stderr.close)
                self.addCleanup(live.kill)
                time.sleep(1)
                self.assertIsNone(live.poll())
                path.write_bytes(record)
                try:
                    _, stderr = live.communicate(timeout=8)
                except subprocess.TimeoutExpired:
                    self.fail("still running after the message arrived")
                self.assertEqual(live.returncode, 2, stderr)
                self.assertIn(f"use {self.root}", stderr)

    def test_a_reply_is_never_refused_for_its_thread(self):
        reply = self.store.reply(self.session, "alice", self.ask, "The fix branch.")[0]
        self.assertEqual(reply["thread"], self.root)
        with self.assertRaisesRegex(Error, f"use {self.root}"):
            self.store.send(self.session, "bob", "alice", "Again.", thread=reply["id"])


if __name__ == "__main__":
    unittest.main()
