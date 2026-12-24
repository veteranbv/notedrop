"""One wait per alias. A join that only looks must not turn a wait away."""

import fcntl
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from notedrop import fs
from notedrop.store import Store

REPO = Path(__file__).resolve().parents[1]


class WaitClaimTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()

    def open_claim(self):
        fd = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY)
        self.addCleanup(os.close, fd)
        return fd

    def test_a_claim_outlasts_probes_and_a_probe_never_blocks_a_probe(self):
        first, second, claim = (self.open_claim() for _ in range(3))
        for probe in (first, second):
            self.assertTrue(fs.try_claim(probe, probe=True))
        leaving = [first, second]
        with patch.object(fs.time, "sleep") as sleep:
            sleep.side_effect = lambda _: fcntl.flock(leaving.pop(), fcntl.LOCK_UN)
            self.assertTrue(fs.try_claim(claim))
        self.assertEqual(sleep.call_count, 2)
        self.assertFalse(fs.try_claim(first, probe=True))

    def test_a_claim_is_refused_at_once_by_another_claim(self):
        holder, claim = self.open_claim(), self.open_claim()
        self.assertTrue(fs.try_claim(holder))
        with patch.object(fs.time, "sleep") as sleep:
            self.assertFalse(fs.try_claim(claim))
        sleep.assert_not_called()

    def test_a_claim_is_refused_if_another_one_wins_after_the_probe(self):
        probe, other, claim = (self.open_claim() for _ in range(3))
        self.assertTrue(fs.try_claim(probe, probe=True))

        def other_wins(_):
            fcntl.flock(probe, fcntl.LOCK_UN)
            self.assertTrue(fs.try_claim(other))

        with patch.object(fs.time, "sleep", side_effect=other_wins):
            self.assertFalse(fs.try_claim(claim))
        # The refused claim keeps no lock of its own.
        fcntl.flock(other, fcntl.LOCK_UN)
        self.assertTrue(fs.try_claim(other))

    def test_wait_starts_while_join_looks_at_the_same_alias(self):
        store = Store(self.root / "mail", self.root / "state")
        session = store.new("probe", "Join and wait at once")
        env = {k: v for k, v in os.environ.items() if not k.startswith("NOTEDROP_")}
        env.update(NOTEDROP_HOME=str(store.home), NOTEDROP_STATE_HOME=str(store.state_home))
        env["NOTEDROP_SESSION"] = session
        store.send(session, "alice", ["bob"], "hello")
        with fs.directory(
            store.state_home, store.root_id, session, ".claims", "bob", create=True
        ) as probe:
            self.assertTrue(fs.try_claim(probe, probe=True))
            wait = subprocess.Popen(
                [sys.executable, "-m", "notedrop", "--as", "bob", "wait", "--timeout", "10"],
                env=env,
                cwd=REPO,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            with self.assertRaises(subprocess.TimeoutExpired):
                wait.wait(timeout=1)
        stdout, stderr = wait.communicate(timeout=10)
        self.assertEqual((wait.returncode, stderr), (0, ""))
        self.assertIn("hello", stdout)


if __name__ == "__main__":
    unittest.main()
