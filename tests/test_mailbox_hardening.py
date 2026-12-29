"""Exercise filesystem boundaries and relay recovery with synthetic local mail."""

import contextlib
import errno
import io
import json
import os
import runpy
import sqlite3
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from notedrop import cli, fs
from notedrop.store import Store

REPO = Path(__file__).resolve().parents[1]
RING = REPO / "contrib" / "notedrop-ring"


class MailboxTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.store = Store(self.root / "mail", self.root / "state")
        self.session = self.store.new("sample", "Synthetic mail")
        self.path = self.store.session_path(self.session)
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("NOTEDROP_")}
        self.env.update(
            NOTEDROP_HOME=str(self.store.home),
            NOTEDROP_STATE_HOME=str(self.store.state_home),
            NOTEDROP_SESSION=self.session,
            NOTEDROP_ALIAS="bob",
        )

    def test_fetch_protects_mail_and_state(self):
        msg = self.store.send(self.session, "alice", "bob", "Original")
        self.store.ack(self.session, "bob", [msg["id"]])
        source = self.root / "payload"
        source.write_bytes(b"original")
        original = self.store.attach(self.session, source)
        source.write_bytes(b"replacement")
        ref = self.store.attach(self.session, source)["ref"]
        link = self.root / "alias"
        link.symlink_to(self.path / "messages")
        other = Store(self.root / "second", self.store.state_home)
        other_path = other.session_path(other.new("second", "Different home"))
        state = self.store.state_home / self.store.root_id / self.session
        (state / ".claims").mkdir()
        targets = [
            self.path / "messages" / (msg["id"] + ".json"),
            self.path / "artifacts" / original["name"],
            self.path / "session.json",
            self.path / "messages" / "injected.json",
            self.path / "injected",
            self.path / "artifacts" / "injected",
            link / "injected.json",
            other_path / "messages" / "injected.json",
            state / "bob" / msg["id"],
            state / ".claims" / "injected",
        ]
        with (
            patch.dict(os.environ, self.env, clear=True),
            contextlib.redirect_stderr(io.StringIO()),
        ):
            for target in targets:
                before = target.read_bytes() if target.exists() else None
                for options in ([], ["--force"]):
                    with self.subTest(target=target, options=options):
                        self.assertEqual(cli.main(["fetch", ref, "-o", str(target), *options]), 2)
                        self.assertEqual(target.read_bytes() if target.exists() else None, before)

    def test_ack_retries_directory_sync(self):
        mid = self.store.send(self.session, "alice", "bob", "Original")["id"]
        receipts = self.store.state_home / self.store.root_id / self.session / "bob"
        receipts.mkdir(parents=True)
        with patch("os.fsync", side_effect=OSError(errno.EIO, "sync failed")) as sync:
            for _ in range(2):
                with self.assertRaisesRegex(OSError, "sync failed"):
                    self.store.ack(self.session, "bob", [mid])
                self.assertEqual((receipts / mid).read_bytes(), b"")
            self.assertEqual(sync.call_count, 2)
        with patch("os.fsync", wraps=os.fsync) as sync:
            self.assertEqual(self.store.ack(self.session, "bob", [mid]), [])
            sync.assert_called_once()

    def test_wait_times_out_under_shared_probe(self):
        with fs.directory(
            self.store.state_home, self.store.root_id, self.session, ".claims", "bob", create=True
        ) as probe:
            self.assertTrue(fs.try_claim(probe, probe=True))
            proc = subprocess.run(
                [sys.executable, "-m", "notedrop", "wait", "--timeout", "0.1", "--json"],
                cwd=REPO,
                env=self.env,
                capture_output=True,
                text=True,
                timeout=3,
                check=False,
            )
        self.assertEqual(proc.returncode, 4, proc.stderr)
        self.assertEqual(json.loads(proc.stdout), [])

    def test_fetch_allows_search_only_ancestor(self):
        source = self.root / "payload"
        source.write_bytes(b"ok-search-only")
        ref = self.store.attach(self.session, source)["ref"]
        ancestor = self.root / "search_only"
        dest_dir = ancestor / "out"
        dest_dir.mkdir(parents=True)
        os.chmod(ancestor, 0o100)
        self.addCleanup(os.chmod, ancestor, 0o700)
        target = dest_dir / "fetched.bin"
        with (
            patch.dict(os.environ, self.env, clear=True),
            contextlib.redirect_stderr(io.StringIO()),
        ):
            self.assertEqual(cli.main(["fetch", ref, "-o", str(target)]), 0)
        self.assertEqual(target.read_bytes(), b"ok-search-only")

    def test_wait_timeout_under_shared_probe_preserves_partial_quorum(self):
        self.store.send(self.session, "alice", "bob", "Already here")
        with fs.directory(
            self.store.state_home, self.store.root_id, self.session, ".claims", "bob", create=True
        ) as probe:
            self.assertTrue(fs.try_claim(probe, probe=True))
            proc = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "notedrop",
                    "wait",
                    "--expect",
                    "alice,carol",
                    "--timeout",
                    "0.1",
                    "--json",
                ],
                cwd=REPO,
                env=self.env,
                capture_output=True,
                text=True,
                timeout=3,
                check=False,
            )
        self.assertEqual(proc.returncode, 4, proc.stderr)
        msgs = json.loads(proc.stdout)
        self.assertEqual([m["from"] for m in msgs], ["alice"])
        self.assertIn("timed out waiting for: carol (received from: alice)", proc.stderr)

    def test_wait_wakes_on_first_scan_warning(self):
        fingerprint = Store.messages_fingerprint
        arrival = self.path / "messages" / "arrival.json"

        def race(store, session):
            baseline = fingerprint(store, session)
            if not arrival.exists():
                arrival.write_bytes(b"{")
            return baseline

        with (
            patch.dict(os.environ, self.env, clear=True),
            patch.object(Store, "messages_fingerprint", race),
            contextlib.redirect_stderr(io.StringIO()) as errors,
            contextlib.redirect_stdout(io.StringIO()) as output,
        ):
            code = cli.main(["wait", "--timeout", "0.5", "--settle", "0.01", "--json"])
        self.assertEqual(code, 3, errors.getvalue())
        self.assertIn("arrival.json", errors.getvalue())
        self.assertEqual(json.loads(output.getvalue()), [])


class RelayTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.store = Store(self.root / "mail", self.root / "state")
        self.store.home.mkdir()
        self.ledger = self.root / "relay" / "ledger.sqlite3"
        self.health = self.ledger.parent / "health.json"
        self.options = [
            "--notedrop-bin",
            str(REPO / "bin" / "notedrop"),
            "--home",
            str(self.store.home),
            "--as",
            "bob",
            "--ledger",
            str(self.ledger),
            "--health-file",
            str(self.health),
            "--scope",
            "shared-root",
            "--settle-seconds",
            "0",
            "--min-interval-seconds",
            "0",
        ]

    def ring(self, *args, code=0, hook=None):
        cmd = [sys.executable, str(RING), *self.options, *args]
        if "--once" in args:
            cmd.extend(["--", sys.executable, "-c", hook or "pass"])
        proc = subprocess.run(cmd, text=True, capture_output=True, timeout=15, check=False)
        self.assertEqual(proc.returncode, code, proc.stderr)
        return proc.stdout

    def test_rejects_symlink_ancestors_before_chmod(self):
        target = self.root / "target"
        child = target / "existing"
        child.mkdir(parents=True)
        child.chmod(0o755)
        link = self.root / "link"
        link.symlink_to(target)
        for flag in ("--ledger", "--health-file"):
            with self.subTest(flag=flag):
                self.ring("--enroll", flag, str(link / "existing" / "file"), code=2)
                self.assertEqual(stat.S_IMODE(child.stat().st_mode), 0o755)
                self.assertEqual(list(child.iterdir()), [])
                self.assertFalse(self.ledger.exists())

    def test_allows_search_only_ancestor_for_relay_state(self):
        ancestor = self.root / "search_only_home"
        state_dir = ancestor / "relay"
        state_dir.mkdir(parents=True)
        os.chmod(state_dir, 0o700)
        os.chmod(ancestor, 0o100)
        self.addCleanup(os.chmod, ancestor, 0o700)
        ledger = state_dir / "ledger.sqlite3"
        health = state_dir / "health.json"
        self.ring("--enroll", "--ledger", str(ledger), "--health-file", str(health))
        status = json.loads(
            self.ring("--status", "--ledger", str(ledger), "--health-file", str(health))
        )
        self.assertTrue(status["ok"])

    def test_crash_during_hook_preserves_attempt_and_budget(self):
        session = self.store.new("crash", "Crash recovery")
        self.ring("--enroll")
        self.store.send(session, "alice", "bob", "First")
        main = runpy.run_path(str(RING))["main"]
        with (
            patch.dict(main.__globals__, {"_invoke_hook": Mock(side_effect=InterruptedError)}),
            self.assertRaises(InterruptedError),
        ):
            main([*self.options, "--max-attempts", "1", "--once", "--", sys.executable])
        state = json.loads(self.ring("--status"))
        self.assertEqual((state["parked_count"], state["rings_last_hour"]), (1, 1))
        self.store.send(session, "alice", "bob", "Second")
        self.ring("--once", "--max-rings-per-hour", "1", code=1)
        self.assertTrue(json.loads(self.health.read_text())["budget_paused"])
        self.ring("--once", "--min-interval-seconds", "60", code=1)
        state = json.loads(self.ring("--status"))
        self.assertEqual((state["pending_count"], state["rings_last_hour"]), (1, 1))

    def test_missing_shared_home_is_unhealthy(self):
        self.ring("--enroll")
        self.store.home.rmdir()
        self.assertFalse(json.loads(self.ring("--status"))["ok"])
        self.ring("--once", code=1)
        health = json.loads(self.health.read_text())
        self.assertFalse(health["ok"])
        self.assertFalse(health["last_scan_ok"])
        self.assertGreater(health["warnings_count"], 0)
        self.store.home.mkdir()
        self.ring("--once")
        self.assertTrue(json.loads(self.ring("--status"))["ok"])

    def test_revokes_during_backoff_and_collection(self):
        first = self.store.new("first", "To remove")
        second = self.store.new("second", "Still enrolled")
        self.options.extend(["--scope", "enrolled-sessions", "--session", second])
        both = ["--session", first]
        self.ring("--enroll", *both)
        self.store.send(first, "alice", "bob", "Retry")
        self.ring("--once", *both, "--retry-base-seconds", "120", hook="raise SystemExit(1)")
        self.store.send(first, "alice", "bob", "Collect")
        self.ring("--once", *both, "--settle-seconds", "60", "--max-wait-seconds", "120")
        state = json.loads(self.ring("--status", *both))
        self.assertEqual((state["pending_count"], state["retrying_count"]), (1, 1))
        self.ring("--once", "--settle-seconds", "60", "--max-wait-seconds", "120")
        state = json.loads(self.ring("--status"))
        self.assertEqual(state["revoked_count"], 2)
        with contextlib.closing(sqlite3.connect(self.ledger)) as conn, conn:
            conn.execute("UPDATE batches SET next_retry_at = 0")
        self.ring("--once", *both)
        self.assertEqual(json.loads(self.ring("--status", *both))["rings_last_hour"], 1)

    def test_backoff_caps_jitter_and_large_attempts(self):
        module = runpy.run_path(str(RING))
        backoff = module["_compute_backoff"]
        with patch.object(module["_SYS_RNG"], "uniform", return_value=1.2):
            for attempts in (1, 1025, 100000):
                with self.subTest(attempts=attempts):
                    self.assertEqual(
                        backoff(attempts=attempts, retry_base=5.0, retry_max=5.0, no_jitter=False),
                        5.0,
                    )
        self.assertEqual(backoff(attempts=1025, retry_base=0.0, retry_max=5.0, no_jitter=True), 0.0)
