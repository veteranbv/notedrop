import json
import os
import shlex
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]


class CLITest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("NOTEDROP_")}
        self.env.update(
            NOTEDROP_HOME=str(self.root / "mail"), NOTEDROP_STATE_HOME=str(self.root / "state")
        )
        result = self.run_cli("new", "blog", "Compare implementations")
        self.session = result.stdout.strip()
        self.env["NOTEDROP_SESSION"] = self.session

    def run_cli(self, *args, data=None, code=0, env=None, cwd=REPO, launcher=None):
        command = [sys.executable, "-m", "notedrop"] if launcher is None else [str(launcher)]
        result = subprocess.run(
            command + list(args),
            env=env or self.env,
            cwd=cwd,
            input=data,
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertEqual(result.returncode, code, result.stderr)
        return result

    def test_round_trip_and_export(self):
        sent = json.loads(
            self.run_cli("--as", "alice", "send", "bob", "What worked?", "--json").stdout
        )
        inbox = json.loads(self.run_cli("--as", "bob", "inbox", "--json").stdout)
        self.assertEqual(inbox, [sent])
        response = json.loads(
            self.run_cli(
                "--as",
                "bob",
                "reply",
                sent["id"],
                "Evidence: src/client.py at commit 1234",
                "--json",
            ).stdout
        )
        self.assertEqual(response["in_reply_to"], sent["id"])
        self.run_cli("--as", "bob", "ack", sent["id"])
        self.assertEqual(json.loads(self.run_cli("--as", "bob", "inbox", "--json").stdout), [])
        self.assertEqual(
            json.loads(self.run_cli("--as", "bob", "inbox", "--all", "--json").stdout), [sent]
        )
        exported = self.run_cli("export").stdout
        self.assertIn("Local snapshot", exported)
        self.assertIn(sent["id"], exported)
        self.assertIn(response["body"], exported)
        records = [
            json.loads(line)
            for line in self.run_cli("export", "--format", "jsonl").stdout.splitlines()
        ]
        self.assertEqual({r["id"] for r in records}, {sent["id"], response["id"]})

    def test_configuration_precedence_and_no_global_state(self):
        env = dict(self.env, NOTEDROP_ALIAS="carol")
        result = json.loads(self.run_cli("--as", "alice", "whoami", "--json", env=env).stdout)
        self.assertEqual(result["alias"], {"value": "alice", "source": "option"})
        self.assertEqual(result["session"]["source"], "NOTEDROP_SESSION")
        result = json.loads(self.run_cli("whoami", "--json", env=env).stdout)
        self.assertEqual(result["alias"]["value"], "carol")
        new_session = self.run_cli("new", "other").stdout.strip()
        result = json.loads(self.run_cli("whoami", "--json").stdout)
        self.assertEqual(result["session"]["value"], self.session)
        self.assertNotEqual(new_session, self.session)
        self.assertFalse((self.root / "mail" / "active").exists())
        self.assertFalse((self.root / "state").exists())

    def test_show_reads_any_message_without_identity_or_receipts(self):
        body = "First line\nSecond line\x1b[2J"
        sent = json.loads(
            self.run_cli("--as", "alice", "send", "bob", "--stdin", "--json", data=body).stdout
        )
        messages = self.root / "mail" / "sessions" / self.session / "messages"
        original = messages / f"{sent['id']}.json"
        before = original.read_bytes()
        # Sync providers can rename copies; lookup must use the validated record ID.
        original.rename(messages / "provider-copy.json")
        self.assertEqual(json.loads(self.run_cli("show", sent["id"], "--json").stdout), sent)
        human = self.run_cli("--as", "observer", "show", sent["id"]).stdout
        self.assertNotIn("\x1b", human)
        self.assertIn("\\x1b", human)
        self.assertEqual((messages / "provider-copy.json").read_bytes(), before)
        self.assertFalse((self.root / "state").exists())
        self.assertEqual(json.loads(self.run_cli("--as", "bob", "inbox", "--json").stdout), [sent])

    def test_show_missing_invalid_and_conflicted_ids(self):
        self.run_cli("show", "../escape", code=2)
        missing = self.run_cli("show", "0" * 32, "--json", code=2)
        self.assertEqual(missing.stdout, "")
        self.assertIn("missing, invalid, or conflicted", missing.stderr)
        sent = json.loads(self.run_cli("--as", "alice", "send", "bob", "Original", "--json").stdout)
        messages = self.root / "mail" / "sessions" / self.session / "messages"
        (messages / "conflict.json").write_text(json.dumps(dict(sent, body="Different")))
        result = self.run_cli("show", sent["id"], "--json", code=2)
        self.assertEqual(result.stdout, "")
        self.assertIn("Conflicting contents", result.stderr)

    def test_thread_export_filters_both_directions_and_keeps_order(self):
        root = json.loads(self.run_cli("--as", "alice", "send", "bob", "Question", "--json").stdout)
        response = json.loads(
            self.run_cli("--as", "bob", "reply", root["id"], "Answer", "--json").stdout
        )
        self.run_cli("--as", "carol", "send", "all", "Unrelated")
        self.run_cli("--as", "bob", "ack", root["id"])
        records = [
            json.loads(line)
            for line in self.run_cli(
                "export", "--thread", root["thread"], "--format", "jsonl"
            ).stdout.splitlines()
        ]
        self.assertEqual(records, sorted([root, response], key=lambda m: (m["ts"], m["id"])))
        output = self.run_cli("export", "--thread", root["thread"]).stdout
        self.assertIn(f"Thread: {root['thread']}", output)
        self.assertIn(response["id"], output)
        self.assertNotIn("Unrelated", output)

    def test_thread_export_allows_missing_root_and_empty_results(self):
        thread = "0" * 32
        self.run_cli("export", "--thread", "not-an-id", code=2)
        self.assertEqual(self.run_cli("export", "--thread", thread, "--format", "jsonl").stdout, "")
        self.assertIn(f"Thread: {thread}", self.run_cli("export", "--thread", thread).stdout)
        sent = json.loads(
            self.run_cli(
                "--as", "alice", "send", "bob", "Root not synced", "--thread", thread, "--json"
            ).stdout
        )
        self.assertEqual(
            json.loads(self.run_cli("export", "--thread", thread, "--format", "jsonl").stdout),
            sent,
        )
        self.assertFalse((self.root / "state").exists())

    def test_focused_reads_preserve_scan_warnings(self):
        sent = json.loads(self.run_cli("--as", "alice", "send", "bob", "Good", "--json").stdout)
        (self.root / "mail" / "sessions" / self.session / "messages" / "bad.json").write_text("{")
        result = self.run_cli("show", sent["id"], "--json", code=3)
        self.assertEqual(json.loads(result.stdout), sent)
        self.assertIn("warning", result.stderr)
        result = self.run_cli("export", "--thread", sent["thread"], "--format", "jsonl", code=3)
        self.assertEqual(json.loads(result.stdout), sent)
        self.assertIn("warning", result.stderr)
        result = self.run_cli("export", "--thread", "0" * 32, code=3)
        self.assertIn("could not be read", result.stdout)

    def test_missing_configuration_and_invalid_input(self):
        self.run_cli("send", "bob", "No sender", code=2)
        env = dict(self.env)
        env.pop("NOTEDROP_SESSION")
        self.run_cli("--as", "alice", "inbox", env=env, code=2)
        self.run_cli("--as", "alice", "send", "bob", "body", "--stdin", data="extra", code=2)
        self.run_cli("--as", "alice", "send", "bob", code=2)
        self.run_cli("--as", "alice", "send", "bob", "--stdin", data="x" * 65537, code=2)
        self.run_cli("--as", "all", "inbox", code=2)
        self.run_cli("--session", "../escape", "--as", "alice", "inbox", code=2)
        self.run_cli("--as", "alice", "send", "bob", "text", "--from", "carol", code=2)
        self.run_cli("whoami", env=dict(self.env, NOTEDROP_HOME=""), code=2)

    def test_stdin_is_literal_and_preserves_newlines(self):
        body = "First line\n`touch never-created`\n$(echo not-executed)\nLast line\n"
        result = self.run_cli("--as", "alice", "send", "bob", "--stdin", "--json", data=body)
        self.assertEqual(json.loads(result.stdout)["body"], body)

    def test_partial_reads_have_structured_output_and_nonzero_status(self):
        self.run_cli("--as", "alice", "send", "bob", "Good")
        (self.root / "mail" / "sessions" / self.session / "messages" / "bad.json").write_text("{")
        result = self.run_cli("--as", "bob", "inbox", "--json", code=3)
        self.assertEqual(len(json.loads(result.stdout)), 1)
        self.assertIn("warning", result.stderr)
        self.assertIn("could not be read", self.run_cli("export", code=3).stdout)

    def test_join_is_copyable_and_writes_no_configuration(self):
        result = self.run_cli("--as", "alice", "join", self.session)
        lines = result.stdout.splitlines()
        command = next(
            line for line in lines if line.startswith("notedrop ") and line.endswith("inbox --json")
        )
        parsed = shlex.split(command)[1:]
        self.assertEqual(json.loads(self.run_cli(*parsed).stdout), [])
        self.assertNotIn("CLAUDE.md", result.stdout)
        self.assertFalse((self.root / "state").exists())

    def test_source_launcher_works_through_symlink_outside_checkout(self):
        executable = self.root / "notedrop"
        executable.symlink_to(REPO / "bin" / "notedrop")
        from notedrop import __version__

        self.assertIn(
            f"notedrop {__version__}",
            self.run_cli("--version", launcher=executable, cwd=self.root).stdout,
        )
        self.run_cli("--as", "bob", "inbox", "--json", launcher=executable, cwd=self.root)

    def test_empty_mailbox_is_success(self):
        self.assertEqual(self.run_cli("--as", "bob", "inbox").stdout, "")
        self.assertEqual(json.loads(self.run_cli("--as", "bob", "inbox", "--json").stdout), [])

    def test_human_output_escapes_terminal_controls(self):
        body = "Visible\x1b[2J\x00\rhidden"
        sent = self.run_cli("--as", "alice", "send", "bob", "--stdin", "--json", data=body)
        self.assertEqual(json.loads(sent.stdout)["body"], body)
        human = self.run_cli("--as", "bob", "inbox").stdout
        self.assertNotIn("\x1b", human)
        self.assertIn("\\x1b", human)

    def test_group_routing_metadata_and_reply_all_cli(self):
        sent = json.loads(
            self.run_cli(
                "--as",
                "alice",
                "send",
                "bob,carol",
                "Review retry logic",
                "--kind",
                "handoff",
                "--subject",
                "Retry patch",
                "--ref",
                "src/client.py@abc123",
                "--json",
            ).stdout
        )
        self.assertEqual(sent["to"], ["bob", "carol"])
        self.assertEqual(sent["kind"], "handoff")
        self.assertEqual(sent["subject"], "Retry patch")
        self.assertEqual(sent["refs"], ["src/client.py@abc123"])

        reply = json.loads(
            self.run_cli(
                "--as",
                "bob",
                "reply",
                sent["id"],
                "LGTM, handing off to carol",
                "--all",
                "--kind",
                "decision",
                "--json",
            ).stdout
        )
        self.assertEqual(reply["to"], ["alice", "carol"])
        self.assertEqual(reply["kind"], "decision")

        summary = json.loads(self.run_cli("--as", "carol", "inbox", "--summary", "--json").stdout)
        self.assertEqual(len(summary), 2)
        self.assertNotIn("body", summary[0])
        self.assertEqual(summary[0]["subject"], "Retry patch")
        self.assertIn("Retry patch", self.run_cli("--as", "carol", "inbox", "--summary").stdout)

    def test_wait_timeout_and_immediate_delivery_cli(self):
        timed = self.run_cli(
            "--as", "bob", "wait", "--timeout", "0.1", "--interval", "0.05", "--json", code=4
        )
        self.assertEqual(json.loads(timed.stdout), [])
        sent = json.loads(
            self.run_cli(
                "--as", "alice", "send", "bob", "Ready now", "--kind", "question", "--json"
            ).stdout
        )
        got = json.loads(
            self.run_cli(
                "--as",
                "bob",
                "wait",
                "--timeout",
                "1",
                "--interval",
                "0.05",
                "--kind",
                "question",
                "--json",
            ).stdout
        )
        self.assertEqual(got, [sent])
        self.assertFalse((self.root / "state").exists())

    def test_status_threads_tail_and_filtered_export_cli(self):
        q = json.loads(
            self.run_cli(
                "--as",
                "alice",
                "send",
                "bob",
                "Open question",
                "--kind",
                "question",
                "--subject",
                "Config design",
                "--json",
            ).stdout
        )
        d = json.loads(
            self.run_cli(
                "--as",
                "bob",
                "send",
                "all",
                "We chose option B",
                "--kind",
                "decision",
                "--subject",
                "Decision B",
                "--json",
            ).stdout
        )
        status = json.loads(self.run_cli("--as", "bob", "status", "--json").stdout)
        self.assertEqual(status["message_count"], 2)
        self.assertEqual(status["unread_count"], 1)
        self.assertEqual([item["id"] for item in status["open_questions"]], [q["id"]])
        self.assertIn("Config design", self.run_cli("status").stdout)

        threads = json.loads(self.run_cli("threads", "--json").stdout)
        self.assertEqual(len(threads), 2)
        self.assertIn("Decision B", self.run_cli("threads").stdout)

        tail_lines = self.run_cli("tail", "-n", "1", "--json").stdout.splitlines()
        self.assertEqual(len(tail_lines), 1)
        self.assertEqual(json.loads(tail_lines[0])["id"], d["id"])

        exported = [
            json.loads(line)
            for line in self.run_cli(
                "export", "--kind", "decision", "--since", "1h", "--tail", "5", "--format", "jsonl"
            ).stdout.splitlines()
        ]
        self.assertEqual([m["id"] for m in exported], [d["id"]])
        self.assertFalse((self.root / "state").exists())

    def test_attach_artifacts_and_fetch_cli(self):
        sample = self.root / "notes.txt"
        sample.write_text("artifact payload\n", encoding="utf-8")
        info = json.loads(self.run_cli("attach", str(sample), "--json").stdout)
        self.assertTrue(info["ref"].startswith("artifact:"))
        listed = json.loads(self.run_cli("artifacts", "--json").stdout)
        self.assertEqual(len(listed), 1)
        self.assertEqual(listed[0]["ref"], info["ref"])
        fetched = self.run_cli("fetch", info["ref"]).stdout
        self.assertEqual(fetched, "artifact payload\n")
        out_path = self.root / "fetched.txt"
        self.run_cli("fetch", info["ref"], "-o", str(out_path))
        self.assertEqual(out_path.read_text(encoding="utf-8"), "artifact payload\n")
        # Refuses overwrite without --force, succeeds with --force, and never follows symlinks.
        self.run_cli("fetch", info["ref"], "-o", str(out_path), code=2)
        self.run_cli("fetch", info["ref"], "-o", str(out_path), "--force")
        outside = self.root / "target.txt"
        outside.write_text("keep", encoding="utf-8")
        link_out = self.root / "link.txt"
        link_out.symlink_to(outside)
        self.run_cli("fetch", info["ref"], "-o", str(link_out), "--force", code=2)
        self.assertEqual(outside.read_text(encoding="utf-8"), "keep")

    def test_idempotent_key_search_tree_ack_all_and_doctor_cli(self):
        m1 = json.loads(
            self.run_cli(
                "--as",
                "alice",
                "send",
                "bob,carol",
                "Investigate 429 retry spike",
                "--kind",
                "question",
                "--subject",
                "Retry spike",
                "--key",
                "retry-spike-1",
                "--json",
            ).stdout
        )
        m1_retry = json.loads(
            self.run_cli(
                "--as",
                "alice",
                "send",
                "bob,carol",
                "Investigate 429 retry spike",
                "--kind",
                "question",
                "--subject",
                "Retry spike",
                "--key",
                "retry-spike-1",
                "--json",
            ).stdout
        )
        self.assertEqual(m1, m1_retry)
        self.run_cli(
            "--as", "alice", "send", "bob", "Different body", "--key", "retry-spike-1", code=2
        )

        r1 = json.loads(
            self.run_cli(
                "--as", "bob", "reply", m1["id"], "Branch A reply", "--all", "--json"
            ).stdout
        )
        self.run_cli("--as", "carol", "reply", r1["id"], "Sub-reply on A", "--all", "--json")

        tree_out = self.run_cli("tree", m1["thread"]).stdout
        self.assertIn("Retry spike", tree_out)
        self.assertIn("└─", tree_out)

        found = json.loads(self.run_cli("search", "429", "--json").stdout)
        self.assertEqual([m["id"] for m in found], [m1["id"]])

        acked = json.loads(
            self.run_cli("--as", "carol", "ack", "--all", "--thread", m1["thread"], "--json").stdout
        )
        self.assertEqual(set(acked), {m1["id"], r1["id"]})
        self.assertEqual(json.loads(self.run_cli("--as", "carol", "inbox", "--json").stdout), [])

        doc = json.loads(self.run_cli("--as", "carol", "doctor", "--json").stdout)
        self.assertTrue(doc["ok"])
        self.assertEqual(doc["unread_count"], 0)
        (self.root / "mail" / "sessions" / self.session / "messages" / "bad.json").write_text("{")
        bad_doc = json.loads(self.run_cli("doctor", "--json", code=3).stdout)
        self.assertFalse(bad_doc["ok"])

    def test_wait_handles_sigterm_cleanly(self):
        ready = self.root / "wait-ready"
        harness = (
            "import pathlib, sys, time, notedrop.cli, notedrop.store; "
            "ready = pathlib.Path(sys.argv[1]); "
            "real_sleep = time.sleep; "
            "notedrop.store.time.sleep = lambda s: (ready.write_text('1'), real_sleep(s))[1]; "
            "raise SystemExit(notedrop.cli.main("
            "['--as', 'bob', 'wait', '--timeout', '0', '--interval', '0.05']))"
        )
        proc = subprocess.Popen(
            [sys.executable, "-c", harness, str(ready)],
            env=self.env,
            cwd=REPO,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            deadline = time.monotonic() + 10.0
            while not ready.exists():
                self.assertIsNone(proc.poll(), "wait process exited before reaching wait loop")
                self.assertLess(time.monotonic(), deadline, "wait process did not become ready")
                time.sleep(0.01)
            proc.send_signal(signal.SIGTERM)
            stdout, stderr = proc.communicate(timeout=5)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()
        self.assertEqual(proc.returncode, 143)
        self.assertEqual(stdout, "")
        self.assertEqual(stderr, "")

    def test_fetch_force_rejects_fifo_without_blocking(self):
        sample = self.root / "payload.txt"
        sample.write_text("data\n", encoding="utf-8")
        ref = self.run_cli("attach", str(sample)).stdout.strip()
        fifo = self.root / "out.fifo"
        os.mkfifo(fifo)
        result = self.run_cli("fetch", ref, "-o", str(fifo), "--force", code=2)
        self.assertIn("not a regular file", result.stderr)

    def test_tail_does_not_miss_write_during_initial_scan(self):
        from argparse import Namespace
        from contextlib import redirect_stdout
        from io import StringIO
        from unittest.mock import patch

        from notedrop.cli import run_tail
        from notedrop.store import Store

        class Delivered(Exception):
            pass

        store = Store(self.root / "mail", self.root / "state")
        real_scan = store.scan
        injected = False
        output = StringIO()
        started = time.monotonic()
        real_sleep = time.sleep

        def racing_scan(session):
            nonlocal injected
            result = real_scan(session)
            if not injected:
                injected = True
                store.send(session, "alice", "bob", "Arrived during initial scan")
            return result

        def bounded_sleep(seconds):
            if "Arrived during initial scan" in output.getvalue():
                raise Delivered
            if time.monotonic() - started > 1.5:
                raise AssertionError(
                    "tail never printed the message published during the initial scan"
                )
            real_sleep(min(seconds, 0.01))

        args = Namespace(
            lines=20,
            interval=0.05,
            follow=True,
            kind=None,
            sender=None,
            thread=None,
            summary=False,
            json=True,
        )
        with (
            redirect_stdout(output),
            patch.object(store, "scan", side_effect=racing_scan),
            patch("notedrop.cli.time.sleep", side_effect=bounded_sleep),
            self.assertRaises(Delivered),
        ):
            run_tail(store, self.session, args)
        self.assertIn("Arrived during initial scan", output.getvalue())

    def test_tail_follow_reports_new_scan_warnings(self):
        self.run_cli("--as", "alice", "send", "bob", "Initial marker")
        proc = subprocess.Popen(
            [sys.executable, "-m", "notedrop", "tail", "-f", "--summary", "--interval", "0.05"],
            env=self.env,
            cwd=REPO,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            # Reading the flushed initial line guarantees main() installed SIGTERM and started.
            first_line = proc.stdout.readline()
            self.assertIn("Initial marker", first_line)
            bad = self.root / "mail" / "sessions" / self.session / "messages" / "late-bad.json"
            bad.write_text("{", encoding="utf-8")
            warning_line = proc.stderr.readline()
            proc.send_signal(signal.SIGTERM)
            _, rest_stderr = proc.communicate(timeout=5)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()
        self.assertEqual(proc.returncode, 143)
        self.assertIn("late-bad.json", warning_line + rest_stderr)

    def test_tree_renders_deep_reply_chain_without_recursion_error(self):
        from contextlib import redirect_stdout
        from io import StringIO

        from notedrop.cli import print_tree

        root_id = f"{0:032x}"
        chain = []
        for idx in range(1100):
            mid = f"{idx:032x}"
            chain.append(
                {
                    "v": 2,
                    "id": mid,
                    "session": self.session,
                    "ts": 1767268800000 + idx,
                    "from": "alice" if idx % 2 == 0 else "bob",
                    "to": ["bob" if idx % 2 == 0 else "alice"],
                    "thread": root_id,
                    "in_reply_to": None if idx == 0 else f"{idx - 1:032x}",
                    "kind": "note",
                    "subject": None,
                    "refs": [],
                    "body": f"reply {idx}",
                }
            )
        buf = StringIO()
        with redirect_stdout(buf):
            print_tree(chain)
        lines = buf.getvalue().splitlines()
        self.assertEqual(len(lines), 1100)
        self.assertIn("reply 1099", lines[-1])

    def test_exit_code_split_writes_and_wait_vs_reads(self):
        sent = json.loads(
            self.run_cli("--as", "alice", "send", "bob", "Valid message", "--json").stdout
        )
        messages_dir = self.root / "mail" / "sessions" / self.session / "messages"
        (messages_dir / "preexisting-corrupt.json").write_text("{", encoding="utf-8")

        # Write commands and wait delivery return 0 even with unrelated scan warnings on stderr.
        waited = self.run_cli("--as", "bob", "wait", "--timeout", "1", "--json", code=0)
        self.assertEqual(json.loads(waited.stdout), [sent])
        self.assertIn("warning", waited.stderr)

        replied = self.run_cli("--as", "bob", "reply", sent["id"], "Reply text", "--json", code=0)
        self.assertEqual(json.loads(replied.stdout)["in_reply_to"], sent["id"])
        self.assertIn("warning", replied.stderr)

        acked = self.run_cli("--as", "bob", "ack", sent["id"], code=0)
        self.assertIn("warning", acked.stderr)

        # Read and diagnostic commands continue returning 3 on incomplete scans.
        for cmd in (
            ("--as", "bob", "inbox", "--all", "--json"),
            ("show", sent["id"], "--json"),
            ("export", "--format", "jsonl"),
            ("status", "--json"),
            ("threads", "--json"),
            ("tree", sent["thread"]),
            ("search", "Valid", "--json"),
            ("doctor", "--json"),
        ):
            with self.subTest(cmd=cmd):
                res = self.run_cli(*cmd, code=3)
                self.assertIn("warning" if cmd[0] != "doctor" else "", res.stderr)

        # Wait waking solely on a newly arriving unreadable file exits 3 (synchronized readiness).
        ready = self.root / "wait-unreadable-ready"
        harness = (
            "import pathlib, sys, time, notedrop.cli, notedrop.store; "
            "ready = pathlib.Path(sys.argv[1]); "
            "real_sleep = time.sleep; "
            "notedrop.store.time.sleep = lambda s: (ready.write_text('1'), real_sleep(s))[1]; "
            "raise SystemExit(notedrop.cli.main("
            "['--as', 'bob', 'wait', '--timeout', '5', '--interval', '0.05', "
            "'--settle', '0.05', '--json']))"
        )
        proc = subprocess.Popen(
            [sys.executable, "-c", harness, str(ready)],
            env=self.env,
            cwd=REPO,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            deadline = time.monotonic() + 10.0
            while not ready.exists():
                self.assertIsNone(proc.poll(), "wait exited before reaching wait loop")
                self.assertLess(time.monotonic(), deadline, "wait did not become ready")
                time.sleep(0.01)
            (messages_dir / "late-future.json").write_text(
                json.dumps({"v": 3, "id": "b" * 32}), encoding="utf-8"
            )
            stdout, stderr = proc.communicate(timeout=5)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()
        self.assertEqual(proc.returncode, 3, stderr)
        self.assertEqual(json.loads(stdout), [])
        self.assertIn("upgrade notedrop", stderr)

    def test_new_stderr_hint_join_launcher_and_help_exit_codes(self):
        custom_home = self.root / "custom-mail"
        created = self.run_cli("--home", str(custom_home), "new", "onboarding-check", "Test")
        session_name = created.stdout.strip()
        self.assertRegex(session_name, r"^\d{8}-\d{4}-onboarding-check-[0-9a-f]{8}$")
        self.assertIn(f"join {session_name}", created.stderr)
        self.assertIn(str(custom_home.resolve()), created.stderr)

        # When invoked via bin/notedrop with no notedrop on PATH, join emits the resolved launcher.
        clean_env = dict(self.env, PATH=str(Path(sys.executable).parent))
        joined = self.run_cli(
            "--home",
            str(custom_home),
            "--as",
            "peer",
            "join",
            session_name,
            env=clean_env,
            launcher=REPO / "bin" / "notedrop",
        )
        from notedrop import __version__

        self.assertIn(str((REPO / "bin" / "notedrop").resolve()), joined.stdout)
        self.assertIn(f"This session expects notedrop >= {__version__}.", joined.stdout)

        top_help = self.run_cli("--help").stdout
        self.assertIn("Exit codes:", top_help)
        wait_help = self.run_cli("wait", "--help").stdout
        self.assertIn("Exit codes:", wait_help)


if __name__ == "__main__":
    unittest.main()
