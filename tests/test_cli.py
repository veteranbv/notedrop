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

from notedrop.store import BODY_LIMIT, REF_LIMIT_COUNT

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
        self.assertFalse(list((self.root / "state").glob(f"*/{self.session}/bob")))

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
            other = self.run_cli("--as", "bob", "wait", "--timeout", "0.1", code=2)
            self.assertIn("active local wait", other.stderr)
            join = self.run_cli("join", self.session, "--peers", "bob,carol", "--json")
            self.assertIn("active local wait", join.stderr)
            self.assertNotIn("carol", join.stderr)
            self.run_cli("--as", "carol", "wait", "--timeout", "0.05", code=4)
            proc.send_signal(signal.SIGTERM)
            stdout, stderr = proc.communicate(timeout=5)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()
        self.assertEqual(proc.returncode, 143)
        self.assertEqual(stdout, "")
        self.assertEqual(stderr, "")

        self.run_cli("--as", "bob", "wait", "--timeout", "0.05", code=4)
        self.assertEqual(self.run_cli("--as", "bob", "join", self.session).stderr, "")

    def test_join_warns_on_history_and_local_receipts(self):
        self.run_cli("--as", "alice", "send", "bob", "ready")
        self.run_cli("--as", "bob", "ack", "--all")
        result = self.run_cli("join", self.session, "--peers", "alice,bob,carol", "--json")
        self.assertEqual(len(json.loads(result.stdout)), 3)
        self.assertIn("alice already in use (session messages)", result.stderr)
        self.assertIn("bob already in use (session messages, local receipts)", result.stderr)
        self.assertNotIn("carol", result.stderr)

    def test_terminal_signals_during_publication_and_cli_shutdown(self):
        for sig, code in (("SIGINT", 130), ("SIGTERM", 143)):
            harness = f"""
import atexit, os, signal
from notedrop import cli
# A shell starts background jobs with SIGINT ignored, and notedrop respects that.
signal.signal(signal.SIGINT, signal.default_int_handler)
def again():
    os.kill(os.getpid(), signal.SIGINT)
    os.kill(os.getpid(), signal.SIGTERM)
atexit.register(again)
original = os.open
def interrupt(path, flags, *args, **kwargs):
    fd = original(path, flags, *args, **kwargs)
    if str(path).endswith(".tmp"):
        os.close(fd)
        try:
            os.kill(os.getpid(), signal.{sig})
        finally:
            again()
    return fd
os.open = interrupt
raise SystemExit(cli.main())
"""
            result = subprocess.run(
                [sys.executable, "-c", harness, "--as", "alice", "send", "bob", "hi"],
                env=self.env,
                cwd=REPO,
                capture_output=True,
                text=True,
                timeout=5,
            )
            self.assertEqual(result.returncode, code, result.stderr)
            self.assertNotIn("Traceback", result.stderr)
            self.assertFalse(list((self.root / "mail").rglob("*.tmp")))

    def test_wait_commits_output_and_respects_inherited_ignore(self):
        self.run_cli("--as", "alice", "send", "bob", "ready")
        for inherited in (True, False):
            script = f"""
import os, signal
from notedrop import cli
if {inherited}:
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    run = cli.run
    def check(args):
        assert signal.getsignal(signal.SIGTERM) == signal.SIG_IGN
        os.kill(os.getpid(), signal.SIGTERM)
        return run(args)
    cli.run = check
def late(warnings):
    os.kill(os.getpid(), signal.SIGINT)
    os.kill(os.getpid(), signal.SIGTERM)
cli.emit_warnings = late
raise SystemExit(cli.main())
"""
            result = subprocess.run(
                [sys.executable, "-c", script, "--as", "bob", "wait", "--json"],
                env=self.env,
                cwd=REPO,
                capture_output=True,
                text=True,
                timeout=5,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(json.loads(result.stdout)[0]["body"], "ready")

    def test_partial_ack_reports_completed_ids_on_stderr(self):
        for body in ("first", "second"):
            self.run_cli("--as", "alice", "send", "bob", body)
        messages = json.loads(self.run_cli("--as", "bob", "inbox", "--json").stdout)
        script = """
from notedrop import cli, store
touch = store.touch_exclusive
def fail_second(fd, name):
    touch(fd, name)
    store.touch_exclusive = fail
def fail(fd, name):
    raise OSError("disk error")
store.touch_exclusive = fail_second
raise SystemExit(cli.main())
"""
        result = subprocess.run(
            [sys.executable, "-c", script, "--as", "bob", "ack", "--all", "--json"],
            env=self.env,
            cwd=REPO,
            capture_output=True,
            text=True,
            timeout=5,
        )
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertEqual(result.stdout, "")
        self.assertIn(messages[0]["id"], result.stderr)
        self.assertNotIn(messages[1]["id"], result.stderr)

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
                json.dumps({"v": 4, "id": "b" * 32}), encoding="utf-8"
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

    def test_flexible_global_flags_conflicts_and_double_dash(self):
        bare_env = {k: v for k, v in self.env.items() if not k.startswith("NOTEDROP_")}
        bare_env["NOTEDROP_STATE_HOME"] = self.env["NOTEDROP_STATE_HOME"]
        mail_home = str(self.root / "mail")

        # Global options before, after, and mixed with subcommand.
        sent = json.loads(
            self.run_cli(
                "send",
                "bob",
                "Post-flags body",
                "--home",
                mail_home,
                "--session",
                self.session,
                "--as",
                "alice",
                "--json",
                env=bare_env,
            ).stdout
        )
        inbox = json.loads(
            self.run_cli(
                "--home",
                mail_home,
                "inbox",
                "--session",
                self.session,
                "--as",
                "bob",
                "--json",
                env=bare_env,
            ).stdout
        )
        self.assertEqual([m["id"] for m in inbox], [sent["id"]])

        # Identical repeats succeed (pre+pre, post+post, pre+post).
        self.run_cli(
            "--home",
            mail_home,
            "--home",
            mail_home,
            "--as",
            "bob",
            "inbox",
            "--as",
            "bob",
            "--session",
            self.session,
            "--session",
            self.session,
            env=bare_env,
        )

        # Conflicting values exit 2 across pre/post combinations and empty values.
        for bad_args in (
            ("--as", "alice", "--as", "bob", "whoami"),
            ("whoami", "--as", "alice", "--as", "bob"),
            ("--as", "alice", "whoami", "--as", "bob"),
            ("--home", mail_home, "whoami", "--home", str(self.root / "other")),
            ("--session", self.session, "whoami", "--session", "20260101-1200-other-12345678"),
            ("--as", "", "inbox", "--as", "alice"),
            ("--as", "alice", "inbox", "--as", ""),
            ("--as", "", "inbox"),
        ):
            with self.subTest(bad_args=bad_args):
                res = self.run_cli(*bad_args, env=bare_env, code=2)
                self.assertIn("notedrop:", res.stderr)

        # '--' ends option parsing so '--as alice' is passed literally as the body.
        literal = json.loads(
            self.run_cli("--as", "carol", "send", "bob", "--json", "--", "--as alice").stdout
        )
        self.assertEqual(literal["from"], "carol")
        self.assertEqual(literal["body"], "--as alice")

        reply_literal = json.loads(
            self.run_cli(
                "reply",
                literal["id"],
                "--as",
                "bob",
                "--json",
                "--",
                "--session fake",
            ).stdout
        )
        self.assertEqual(reply_literal["from"], "bob")
        self.assertEqual(reply_literal["body"], "--session fake")

    def test_brief_cli_json_markdown_scoping_max_bytes_and_warnings(self):
        injected_body = "Intro\n# Injected Heading\x1b[31m\rAfter"
        q1 = json.loads(
            self.run_cli(
                "--as",
                "alice",
                "send",
                "bob",
                injected_body,
                "--kind",
                "question",
                "--subject",
                "Thread A",
                "--json",
            ).stdout
        )
        long_utf8 = "日本語テスト🚀" * 100
        d1 = json.loads(
            self.run_cli(
                "--as",
                "alice",
                "send",
                "all",
                long_utf8,
                "--kind",
                "decision",
                "--subject",
                "Thread B",
                "--json",
            ).stdout
        )

        # Without --as: unread is omitted in JSON and Markdown.
        no_alias_json = json.loads(self.run_cli("brief", "--json").stdout)
        self.assertIsNone(no_alias_json["unread"])
        self.assertIsNone(no_alias_json["unread_count"])
        no_alias_md = self.run_cli("brief").stdout
        self.assertNotIn("## Unread", no_alias_md)
        self.assertIn("    # Injected Heading\\x1b[31m\\rAfter", no_alias_md)
        self.assertNotRegex(no_alias_md, r"(?m)^# Injected Heading")
        self.assertNotIn("\x1b", no_alias_md)
        self.assertNotIn("\r", no_alias_md)

        # With --as: includes unread without acknowledging or creating state_home.
        with_alias_json = json.loads(self.run_cli("--as", "bob", "brief", "--json").stdout)
        self.assertEqual(with_alias_json["unread_count"], 2)
        self.assertEqual([m["id"] for m in with_alias_json["unread"]], [q1["id"], d1["id"]])
        self.assertIn("## Unread", self.run_cli("--as", "bob", "brief").stdout)
        self.assertFalse((self.root / "state").exists())

        # --thread and --since scoping.
        scoped_thread = json.loads(
            self.run_cli("--as", "bob", "brief", "--thread", q1["thread"], "--json").stdout
        )
        self.assertEqual(scoped_thread["message_count"], 1)
        self.assertEqual([m["id"] for m in scoped_thread["unread"]], [q1["id"]])
        scoped_since = json.loads(self.run_cli("brief", "--since", "1h", "--json").stdout)
        self.assertEqual([m["id"] for m in scoped_since["recent_highlights"]], [d1["id"]])

        # Tight --max-bytes 512 keeps valid JSON <= 512 and valid Markdown <= 512.
        tight_json_res = self.run_cli("--as", "bob", "brief", "--max-bytes", "512", "--json")
        self.assertLessEqual(len(tight_json_res.stdout.encode("utf-8")), 512)
        tight_json = json.loads(tight_json_res.stdout)
        self.assertTrue(tight_json["truncated"])

        tight_md_res = self.run_cli("--as", "bob", "brief", "--max-bytes", "512")
        self.assertLessEqual(len(tight_md_res.stdout.encode("utf-8")), 512)
        self.assertNotRegex(tight_md_res.stdout, r"(?m)^# Injected Heading")
        self.assertNotIn("\x1b", tight_md_res.stdout)
        self.assertNotIn("\r", tight_md_res.stdout)

        # Too-small --max-bytes exits 2.
        self.run_cli("brief", "--max-bytes", "100", code=2)

        # Incomplete scan exits 3 with warning on stderr.
        (self.root / "mail" / "sessions" / self.session / "messages" / "bad.json").write_text(
            "{", encoding="utf-8"
        )
        warn_json = self.run_cli("--as", "bob", "brief", "--json", code=3)
        self.assertEqual(json.loads(warn_json.stdout)["message_count"], 2)
        self.assertIn("warning", warn_json.stderr)
        warn_md = self.run_cli("--as", "bob", "brief", code=3)
        self.assertIn("notedrop brief:", warn_md.stdout)
        self.assertIn("warning", warn_md.stderr)

    def test_send_and_reply_attach_and_body_file_cli(self):
        att1 = self.root / "one.txt"
        att2 = self.root / "two.bin"
        att1.write_bytes(b"first attachment\n")
        att2.write_bytes(b"\x00\x01\x02second")

        sent = json.loads(
            self.run_cli(
                "--as",
                "alice",
                "send",
                "bob",
                "See files",
                "--attach",
                str(att1),
                "--attach",
                str(att2),
                "--key",
                "cli-attach-1",
                "--json",
            ).stdout
        )
        self.assertEqual(len(sent["refs"]), 2)
        self.assertEqual(self.run_cli("fetch", sent["refs"][0]).stdout, "first attachment\n")

        # Idempotent retry with identical files succeeds.
        retry = json.loads(
            self.run_cli(
                "--as",
                "alice",
                "send",
                "bob",
                "See files",
                "--attach",
                str(att1),
                "--attach",
                str(att2),
                "--key",
                "cli-attach-1",
                "--json",
            ).stdout
        )
        self.assertEqual(retry, sent)

        # Reply with repeatable --attach and deduplicated content-addressed ref.
        body_file = self.root / "reply-body.txt"
        body_file.write_text("Line 1 🚀\nLine 2 café\n", encoding="utf-8")
        replied = json.loads(
            self.run_cli(
                "--as",
                "bob",
                "reply",
                sent["id"],
                "--body-file",
                str(body_file),
                "--attach",
                str(att1),
                "--json",
            ).stdout
        )
        self.assertEqual(replied["body"], "Line 1 🚀\nLine 2 café\n")
        self.assertEqual(replied["refs"], [sent["refs"][0]])
        artifacts_dir = self.root / "mail" / "sessions" / self.session / "artifacts"
        before_artifacts = {p.name for p in artifacts_dir.iterdir()}
        self.assertEqual(len(before_artifacts), 2)

        # Key conflict with modified file exits 2 and leaves zero orphan artifacts.
        modified = self.root / "modified.txt"
        modified.write_bytes(b"modified content")
        self.run_cli(
            "--as",
            "alice",
            "send",
            "bob",
            "See files",
            "--attach",
            str(modified),
            "--attach",
            str(att2),
            "--key",
            "cli-attach-1",
            code=2,
        )
        self.assertEqual({p.name for p in artifacts_dir.iterdir()}, before_artifacts)

        # Failing 2nd attachment leaves zero orphan artifacts.
        fresh = self.root / "fresh.txt"
        fresh.write_bytes(b"never published")
        self.run_cli(
            "--as",
            "alice",
            "send",
            "bob",
            "Partial attach",
            "--attach",
            str(fresh),
            "--attach",
            str(self.root / "missing.txt"),
            code=2,
        )
        self.assertEqual({p.name for p in artifacts_dir.iterdir()}, before_artifacts)

        # REF_LIMIT_COUNT overflow rejects before writing any artifact.
        ref_args = []
        for idx in range(REF_LIMIT_COUNT):
            ref_args.extend(["--ref", f"file/{idx}@1"])
        self.run_cli(
            "--as",
            "alice",
            "send",
            "bob",
            "Too many refs",
            *ref_args,
            "--attach",
            str(fresh),
            code=2,
        )
        self.assertEqual({p.name for p in artifacts_dir.iterdir()}, before_artifacts)

        # FIFO rejected cleanly for both --attach and --body-file without blocking.
        fifo = self.root / "input.fifo"
        os.mkfifo(fifo)
        self.run_cli("--as", "alice", "send", "bob", "fifo", "--attach", str(fifo), code=2)
        self.run_cli("--as", "alice", "send", "bob", "--body-file", str(fifo), code=2)

        # --body-file validation: multiline send, mutual exclusivity, >64 KiB, invalid UTF-8.
        send_body_file = self.root / "send-body.txt"
        send_body_file.write_text("First\nSecond\n", encoding="utf-8")
        from_file = json.loads(
            self.run_cli(
                "--as", "alice", "send", "bob", "--body-file", str(send_body_file), "--json"
            ).stdout
        )
        self.assertEqual(from_file["body"], "First\nSecond\n")

        self.run_cli(
            "--as", "alice", "send", "bob", "positional", "--body-file", str(send_body_file), code=2
        )
        self.run_cli(
            "--as",
            "alice",
            "send",
            "bob",
            "--stdin",
            "--body-file",
            str(send_body_file),
            data="stdin",
            code=2,
        )
        self.run_cli(
            "--as",
            "alice",
            "reply",
            sent["id"],
            "positional",
            "--body-file",
            str(send_body_file),
            code=2,
        )

        oversized = self.root / "oversized.txt"
        oversized.write_bytes(b"x" * (BODY_LIMIT + 1))
        self.run_cli("--as", "alice", "send", "bob", "--body-file", str(oversized), code=2)

        bad_utf8 = self.root / "bad-utf8.txt"
        bad_utf8.write_bytes(b"\xff\xfe\xfd")
        self.run_cli("--as", "alice", "send", "bob", "--body-file", str(bad_utf8), code=2)

    def test_send_key_warns_to_stderr_and_exits_0_with_malformed_json(self):
        (self.root / "mail" / "sessions" / self.session / "messages" / "corrupt.json").write_text(
            "{", encoding="utf-8"
        )
        first = self.run_cli(
            "--as", "alice", "send", "bob", "Keyed payload", "--key", "k1", "--json", code=0
        )
        self.assertIn("warning", first.stderr)
        self.assertIn("corrupt.json", first.stderr)

        retry = self.run_cli(
            "--as", "alice", "send", "bob", "Keyed payload", "--key", "k1", "--json", code=0
        )
        self.assertEqual(json.loads(retry.stdout), json.loads(first.stdout))
        self.assertIn("warning", retry.stderr)
        self.assertIn("corrupt.json", retry.stderr)

    def test_ls_json_tail_sort_and_malformed_session_warnings(self):
        sessions_dir = self.root / "mail" / "sessions"
        # Create sessions with same-minute names whose alphabetical order opposes created order.
        zeta_name = "20260101-1200-zeta-11111111"
        alpha_name = "20260101-1200-alpha-22222222"
        broken_name = "20260101-1200-broken-33333333"

        for name, created, goal in (
            (zeta_name, 1_700_000_000_000, "Older zeta"),
            (alpha_name, 1_700_000_005_000, "Newer alpha"),
        ):
            sdir = sessions_dir / name
            (sdir / "messages").mkdir(parents=True)
            (sdir / "session.json").write_text(
                json.dumps({"v": 1, "name": name, "created": created, "goal": goal}),
                encoding="utf-8",
            )

        broken_dir = sessions_dir / broken_name
        broken_dir.mkdir(parents=True)
        (broken_dir / "session.json").write_text("{", encoding="utf-8")

        all_ls = self.run_cli("ls", "--json", code=3)
        names = [item["name"] for item in json.loads(all_ls.stdout)]
        self.assertEqual(names, [zeta_name, alpha_name, self.session])
        self.assertIn(broken_name, all_ls.stderr)

        # Malformed warnings are collected across all sessions before --tail slices.
        tailed = self.run_cli("ls", "--tail", "1", "--json", code=3)
        self.assertEqual([item["name"] for item in json.loads(tailed.stdout)], [self.session])
        self.assertIn(broken_name, tailed.stderr)

        zero_tail = self.run_cli("ls", "--tail", "0", "--json", code=3)
        self.assertEqual(json.loads(zero_tail.stdout), [])
        self.assertIn(broken_name, zero_tail.stderr)

        self.run_cli("ls", "--tail", "-1", code=2)

    def test_inbox_since_tail_and_search_tail_cli(self):
        m1 = json.loads(self.run_cli("--as", "alice", "send", "bob", "topic one", "--json").stdout)
        m2 = json.loads(self.run_cli("--as", "alice", "send", "bob", "topic two", "--json").stdout)
        m3 = json.loads(
            self.run_cli("--as", "alice", "send", "bob", "topic three", "--json").stdout
        )
        self.run_cli("--as", "bob", "ack", m3["id"])

        unread_tail = json.loads(
            self.run_cli("--as", "bob", "inbox", "--tail", "1", "--json").stdout
        )
        self.assertEqual([m["id"] for m in unread_tail], [m2["id"]])

        since_recent = json.loads(
            self.run_cli("--as", "bob", "inbox", "--since", "1h", "--json").stdout
        )
        self.assertEqual([m["id"] for m in since_recent], [m1["id"], m2["id"]])
        since_future = json.loads(
            self.run_cli("--as", "bob", "inbox", "--since", "2099-01-01T00:00:00Z", "--json").stdout
        )
        self.assertEqual(since_future, [])
        self.run_cli("--as", "bob", "inbox", "--tail", "-1", code=2)

        searched = json.loads(self.run_cli("search", "topic", "--tail", "2", "--json").stdout)
        self.assertEqual([m["id"] for m in searched], [m2["id"], m3["id"]])
        self.run_cli("search", "topic", "--tail", "-1", code=2)

    def test_join_roles_focus_listen_peers_json_and_validation(self):
        single = json.loads(
            self.run_cli(
                "--as",
                "alice",
                "join",
                self.session,
                "--role",
                "Implementer",
                "--focus",
                "Write tests",
                "--listen",
                "--json",
            ).stdout
        )
        self.assertIsInstance(single, dict)
        self.assertEqual(single["alias"], "alice")
        self.assertIn("Role: Implementer", single["prompt"])
        self.assertIn("Focus: Write tests", single["prompt"])
        self.assertIn("Then arm quiet background listening", single["prompt"])

        # --peers ignores NOTEDROP_ALIAS from environment and emits list in JSON / '---' in text.
        env_with_alias = dict(self.env, NOTEDROP_ALIAS="ignored-peer")
        peers_json = json.loads(
            self.run_cli(
                "join",
                self.session,
                "--peers",
                "alice,bob",
                "--role",
                "Reviewer",
                "--focus",
                "Audit diff",
                "--listen",
                "--json",
                env=env_with_alias,
            ).stdout
        )
        self.assertIsInstance(peers_json, list)
        self.assertEqual([entry["alias"] for entry in peers_json], ["alice", "bob"])

        peers_text = self.run_cli(
            "join", self.session, "--peers", "alice,bob", env=env_with_alias
        ).stdout
        self.assertIn("\n---\n\n", peers_text)
        self.assertNotIn("ignored-peer", peers_text)

        # Reject CLI --as + --peers, 'all', duplicates, and invalid role/focus.
        self.run_cli("--as", "carol", "join", self.session, "--peers", "alice,bob", code=2)
        self.run_cli("join", self.session, "--peers", "alice,bob", "--as", "carol", code=2)
        self.run_cli("join", self.session, "--peers", "alice,all", code=2)
        self.run_cli("join", self.session, "--peers", "alice,alice", code=2)
        self.run_cli("--as", "alice", "join", self.session, "--role", "line1\nline2", code=2)
        self.run_cli("--as", "alice", "join", self.session, "--focus", "x" * 513, code=2)

        # Blank goal shows indented '(Not supplied.)'.
        blank_session = self.run_cli("new", "blank-goal").stdout.strip()
        blank_prompt = self.run_cli("--as", "alice", "join", blank_session).stdout
        self.assertIn("Goal (session-supplied text):\n    (Not supplied.)", blank_prompt)

    def test_ack_filters_require_all_and_doctor_and_fetch_missing_artifacts(self):
        sent = json.loads(
            self.run_cli("--as", "alice", "send", "bob", "Check ack", "--json").stdout
        )
        for bad_ack in (
            ("--as", "bob", "ack", sent["id"], "--direct-only"),
            ("--as", "bob", "ack", sent["id"], "--kind", "note"),
            ("--as", "bob", "ack", sent["id"], "--from", "alice"),
            ("--as", "bob", "ack", sent["id"], "--thread", sent["thread"]),
        ):
            with self.subTest(bad_ack=bad_ack):
                res = self.run_cli(*bad_ack, code=2)
                self.assertIn("require --all", res.stderr)

        # fetch when artifacts/ does not exist fails cleanly with exit 2.
        missing_fetch = self.run_cli("fetch", f"artifact:{'0' * 16}-missing.txt", code=2)
        self.assertIn("Artifact not found", missing_fetch.stderr)

        # doctor reports .tmp files in artifacts/ as artifacts/<name>.
        artifacts_dir = self.root / "mail" / "sessions" / self.session / "artifacts"
        artifacts_dir.mkdir()
        (artifacts_dir / ".stale.tmp").write_bytes(b"tmp")
        doc_json = json.loads(self.run_cli("doctor", "--json").stdout)
        self.assertEqual(doc_json["tmp_files"], ["artifacts/.stale.tmp"])
        self.assertIn("Leftover .tmp files: 1", self.run_cli("doctor").stdout)

    def test_brief_goal_indentation_and_markdown_budget(self):
        # Multiline goal with Markdown heading is 4-space indented under ## Goal.
        injected_goal = "Real goal\n\n## Unread\n- injected"
        goal_session = self.run_cli("new", "goal-indent", injected_goal).stdout.strip()
        md = self.run_cli("--session", goal_session, "brief").stdout
        self.assertIn("## Goal\n\n    Real goal\n    \n    ## Unread\n    - injected\n", md)
        self.assertNotRegex(md, r"(?m)^## Unread$")

        # Huge multiline goal (20 KiB) still fits strictly <= 512 bytes with --max-bytes 512.
        huge_goal = ("Goal line 0123456789\n" * 1024)[:20480]
        huge_session = self.run_cli("new", "huge-goal", huge_goal).stdout.strip()
        tight_md = self.run_cli("--session", huge_session, "brief", "--max-bytes", "512").stdout
        self.assertLessEqual(len(tight_md.encode("utf-8")), 512)
        tight_json_res = self.run_cli(
            "--session", huge_session, "brief", "--max-bytes", "512", "--json"
        )
        self.assertLessEqual(len(tight_json_res.stdout.encode("utf-8")), 512)
        self.assertTrue(json.loads(tight_json_res.stdout)["truncated"])

        # Markdown brief uses full --max-bytes budget (fit_json=False) without JSON overhead loss.
        budget_session = self.run_cli("new", "md-budget", "Short goal").stdout.strip()
        m1 = json.loads(
            self.run_cli(
                "--session",
                budget_session,
                "--as",
                "alice",
                "send",
                "bob",
                "First question payload alpha",
                "--kind",
                "question",
                "--subject",
                "Alpha",
                "--json",
            ).stdout
        )
        m2 = json.loads(
            self.run_cli(
                "--session",
                budget_session,
                "--as",
                "bob",
                "send",
                "alice",
                "Second decision payload beta",
                "--kind",
                "decision",
                "--subject",
                "Beta",
                "--json",
            ).stdout
        )
        full_json_bytes = len(
            self.run_cli(
                "--session", budget_session, "--as", "bob", "brief", "--json"
            ).stdout.encode("utf-8")
        )
        full_md_bytes = len(
            self.run_cli("--session", budget_session, "--as", "bob", "brief").stdout.encode("utf-8")
        )
        self.assertGreater(full_json_bytes, full_md_bytes)
        budget = max(512, full_md_bytes + 20)
        self.assertLess(budget, full_json_bytes)

        md_budget = self.run_cli(
            "--session", budget_session, "--as", "bob", "brief", "--max-bytes", str(budget)
        ).stdout
        self.assertLessEqual(len(md_budget.encode("utf-8")), budget)
        self.assertNotIn("Note: output truncated", md_budget)
        self.assertIn(m1["id"], md_budget)
        self.assertIn(m2["id"], md_budget)
        self.assertIn("First question payload alpha", md_budget)
        self.assertIn("Second decision payload beta", md_budget)

        json_budget = json.loads(
            self.run_cli(
                "--session",
                budget_session,
                "--as",
                "bob",
                "brief",
                "--max-bytes",
                str(budget),
                "--json",
            ).stdout
        )
        self.assertTrue(json_budget["truncated"])

    def test_export_markdown_escapes_controls_bare_cr_and_markdown_metadata(self):
        body = "line1\r\nline2\r# Fake Heading\x1b[31m\x9b32m\u202e\U000e0041\ufe0f"
        subject = "![px](https://example.test/p.png) `code` <b>bold</b>\x1b[31m\ufe0f"
        ref = "[link](https://example.test) ``tick``\u202e"
        self.run_cli(
            "--as",
            "alice",
            "send",
            "bob",
            "--stdin",
            "--subject",
            subject,
            "--ref",
            ref,
            data=body,
        )
        # Inspect raw bytes (text=False) so universal newlines cannot hide bare CR.
        raw_res = subprocess.run(
            [sys.executable, "-m", "notedrop", "export"],
            env=self.env,
            cwd=REPO,
            capture_output=True,
            timeout=15,
        )
        self.assertEqual(raw_res.returncode, 0, raw_res.stderr)
        raw = raw_res.stdout
        self.assertNotIn(b"\r", raw)
        text = raw.decode("utf-8")
        for forbidden in ("\x1b", "\x9b", "\u202e", "\U000e0041", "\ufe0f"):
            self.assertNotIn(forbidden, text)
        self.assertNotRegex(text, r"(?m)^# Fake Heading")
        self.assertIn("\n\n      line1\n      line2\\r# Fake Heading\\x1b[31m", text)
        # Subject and ref are fenced in dynamically sized inline code spans.
        self.assertIn("- Subject: ``![px](https://example.test/p.png) `code`", text)
        self.assertIn("- Refs: ```[link](https://example.test) ``tick``", text)
        self.assertFalse((self.root / "state").exists())

    def test_markdown_bodies_are_code_blocks_inside_their_list_item(self):
        # A body follows a "- " item, whose content starts in column 3. A code block needs four
        # more spaces than that. With four in all, CommonMark renders the body as Markdown.
        body = "# Not a heading\n\n<b>not bold</b>\n" + "x" * 2000
        self.run_cli("--as", "alice", "send", "bob", "--kind", "question", "--stdin", data=body)
        shown = r"(?m)^- .*\n\n {6}# Not a heading\n {6}\n {6}<b>not bold</b>\n {6}x+"
        self.assertRegex(self.run_cli("export").stdout, shown + "$")
        self.assertRegex(self.run_cli("brief").stdout, shown + "$")
        self.assertRegex(
            self.run_cli("--as", "bob", "brief", "--max-bytes", "2500").stdout,
            shown + r"\.\.\.\n {6}\[body truncated\]$",
        )

    def test_parse_since_bounds_durations_and_iso_timestamps(self):
        for bad_since in (
            "1000000d",
            "9" * 19 + "d",
            "9" * 5000 + "d",
            "0001-01-01T00:00:00+05:00",
            "1969-12-31T23:59:59Z",
            "9999-12-31T23:59:59.999-05:00",
        ):
            with self.subTest(since=bad_since[:32]):
                res = self.run_cli("brief", "--since", bad_since, code=2)
                self.assertIn("notedrop:", res.stderr)
                self.assertNotIn("Traceback", res.stderr)
                self.run_cli("export", "--since", bad_since, code=2)

        # Boundary timestamps (epoch 0 and end of year 9999) succeed cleanly.
        self.run_cli("brief", "--since", "1970-01-01T00:00:00Z", code=0)
        self.run_cli("brief", "--since", "9999-12-31T23:59:59.999Z", code=0)

    def test_fetch_rejects_empty_output_path(self):
        sample = self.root / "secret.bin"
        sample.write_bytes(b"SECRET_BINARY_PAYLOAD")
        ref = self.run_cli("attach", str(sample)).stdout.strip()
        for extra in ((), ("--force",)):
            with self.subTest(extra=extra):
                res = self.run_cli("fetch", ref, "-o", "", *extra, code=2)
                self.assertEqual(res.stdout, "")
                self.assertIn("Output path must be non-empty", res.stderr)

    def test_main_sigterm_non_main_thread_and_reentrant_safety(self):
        import io
        import threading
        from contextlib import redirect_stdout

        import notedrop.cli as cli

        # Running main() from a non-main thread succeeds without signal ValueError.
        results = []

        def worker():
            buf = io.StringIO()
            with redirect_stdout(buf):
                results.append(cli.main(["--as", "alice", "whoami"]))

        thread = threading.Thread(target=worker)
        thread.start()
        thread.join(timeout=10)
        self.assertFalse(thread.is_alive())
        self.assertEqual(results, [0])

        # Re-entrant SIGTERM during unwind exits 143 with no traceback.
        harness = (
            "import os, signal, notedrop.cli as cli\n"
            "def boom(args):\n"
            "    os.kill(os.getpid(), signal.SIGTERM)\n"
            "cli.run = boom\n"
            "orig_sig = signal.signal\n"
            "fired = [False]\n"
            "def hook(sig, h):\n"
            "    if h is signal.SIG_DFL and not fired[0]:\n"
            "        fired[0] = True\n"
            "        os.kill(os.getpid(), signal.SIGTERM)\n"
            "    return orig_sig(sig, h)\n"
            "signal.signal = hook\n"
            "raise SystemExit(cli.main(['skill']))\n"
        )
        res = subprocess.run(
            [sys.executable, "-c", harness],
            env=self.env,
            cwd=REPO,
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(res.returncode, 143, res.stderr)
        self.assertEqual(res.stderr, "")

        # SIGTERM arriving during Error handling exits 143 cleanly with no traceback.
        err_harness = (
            "import os, signal, notedrop.cli as cli\n"
            "from notedrop.fs import Error\n"
            "def fail_run(args):\n"
            "    raise Error('boom')\n"
            "cli.run = fail_run\n"
            "orig_safe = cli.safe_inline\n"
            "def sig_during_err(val):\n"
            "    os.kill(os.getpid(), signal.SIGTERM)\n"
            "    return orig_safe(val)\n"
            "cli.safe_inline = sig_during_err\n"
            "raise SystemExit(cli.main(['skill']))\n"
        )
        res_err = subprocess.run(
            [sys.executable, "-c", err_harness],
            env=self.env,
            cwd=REPO,
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertIn(res_err.returncode, (2, 143), res_err.stderr)
        self.assertNotIn("Traceback", res_err.stderr)

    def test_escaping_inline_controls_variation_selectors_and_json_stealth(self):
        import notedrop.cli as cli

        # safe_text and safe_inline escape Variation Selectors while keeping ordinary UTF-8.
        sample = "ok\ufe00\ufe0f\U000e0100\U000e01ef\n\t\r\x1b🚀café"
        escaped_text = cli.safe_text(sample)
        for ch in ("\ufe00", "\ufe0f", "\U000e0100", "\U000e01ef", "\r", "\x1b"):
            self.assertNotIn(ch, escaped_text)
        self.assertIn("\n", escaped_text)
        self.assertIn("\t", escaped_text)
        self.assertIn("🚀café", escaped_text)

        escaped_inline = cli.safe_inline(sample)
        for ch in ("\n", "\t", "\r", "\x1b", "\ufe00", "\ufe0f", "\U000e0100", "\U000e01ef"):
            self.assertNotIn(ch, escaped_inline)
        self.assertIn("\\n", escaped_inline)
        self.assertIn("\\t", escaped_inline)
        self.assertIn("🚀café", escaped_inline)

        # JSON outputs preserve UTF-8 (including whoami --json) while escaping stealth chars.
        utf_home = self.root / "café-mail"
        who_env = dict(self.env, NOTEDROP_HOME=str(utf_home))
        who_raw = self.run_cli("whoami", "--json", env=who_env).stdout
        self.assertIn("café-mail", who_raw)
        self.assertEqual(json.loads(who_raw)["home"]["value"], str(utf_home.resolve()))

        stealth_body = (
            "a\x7f\x80\x9b\x9d\u00ad\u061c\u200b\u200e\u200f\u2028\u2029\u202e"
            "\u2060\u2064\u2066\ufe0f\ufeff\U000e0041\U000e0100café"
        )
        sent_raw = self.run_cli(
            "--as", "alice", "send", "bob", "--stdin", "--json", data=stealth_body
        ).stdout
        self.assertIn("café", sent_raw)
        for ch in (
            "\x7f",
            "\x80",
            "\x9b",
            "\x9d",
            "\u00ad",
            "\u061c",
            "\u200b",
            "\u200e",
            "\u200f",
            "\u2028",
            "\u2029",
            "\u202e",
            "\u2060",
            "\u2064",
            "\u2066",
            "\ufe0f",
            "\ufeff",
            "\U000e0041",
            "\U000e0100",
        ):
            self.assertNotIn(ch, sent_raw)
        self.assertEqual(json.loads(sent_raw)["body"], stealth_body)

        for cmd in (
            ("--as", "bob", "inbox", "--json"),
            ("export", "--format", "jsonl"),
            ("tail", "-n", "1", "--json"),
            ("--as", "bob", "brief", "--json"),
        ):
            with self.subTest(cmd=cmd):
                raw_out = self.run_cli(*cmd).stdout
                for ch in (
                    "\x9b",
                    "\u00ad",
                    "\u061c",
                    "\u200b",
                    "\u200e",
                    "\u200f",
                    "\u202e",
                    "\u2060",
                    "\ufeff",
                    "\U000e0041",
                    "\ufe0f",
                    "\U000e0100",
                ):
                    self.assertNotIn(ch, raw_out)
                self.assertIn("café", raw_out)

        # brief --json --max-bytes 512 refits when stealth escaping expands past budget.
        stealth_sess = self.run_cli("new", "json-stealth-budget", "Short").stdout.strip()
        self.run_cli(
            "--session",
            stealth_sess,
            "--as",
            "alice",
            "send",
            "bob",
            "--stdin",
            data="x" + ("\x7f" * 100),
        )
        tight_stealth_res = self.run_cli(
            "--session", stealth_sess, "--as", "bob", "brief", "--max-bytes", "512", "--json"
        )
        self.assertLessEqual(len(tight_stealth_res.stdout.encode("utf-8")), 512)
        self.assertNotIn("\x7f", tight_stealth_res.stdout)
        tight_stealth = json.loads(tight_stealth_res.stdout)
        self.assertTrue(tight_stealth["truncated"])

        # Same budget guarantee when session goal itself expands via stealth escaping.
        goal_stealth_sess = self.run_cli(
            "new", "goal-stealth-budget", "g" + ("\x7f" * 100)
        ).stdout.strip()
        tight_goal_res = self.run_cli(
            "--session", goal_stealth_sess, "brief", "--max-bytes", "512", "--json"
        )
        self.assertLessEqual(len(tight_goal_res.stdout.encode("utf-8")), 512)
        self.assertNotIn("\x7f", tight_goal_res.stdout)
        self.assertTrue(json.loads(tight_goal_res.stdout)["truncated"])

    def test_inline_escaping_in_new_status_whoami_doctor_warnings_and_join(self):
        # Home path with ANSI escape and newline cannot inject raw controls or extra lines.
        tricky_home = self.root / "home\x1b[31m\nspoof"
        created = self.run_cli("--home", str(tricky_home), "new", "tricky", "Goal")
        tricky_session = created.stdout.strip()
        self.assertNotIn("\x1b", created.stderr)
        self.assertEqual(len(created.stderr.splitlines()), 1)

        who_text = self.run_cli("--home", str(tricky_home), "whoami").stdout
        self.assertNotIn("\x1b", who_text)
        self.assertNotIn("\nspoof", who_text)

        doc_text = self.run_cli(
            "--home", str(tricky_home), "--session", tricky_session, "doctor"
        ).stdout
        self.assertNotIn("\x1b", doc_text)
        self.assertNotIn("\nspoof", doc_text)

        join_tricky = self.run_cli(
            "--home", str(tricky_home), "--as", "alice", "join", tricky_session
        )
        self.assertNotIn("\x1b", join_tricky.stdout)
        self.assertNotIn("\nspoof", join_tricky.stdout)
        self.assertEqual(join_tricky.stderr, "")

        # Warning from filename containing newline stays on a single stderr line.
        bad_msg = self.root / "mail" / "sessions" / self.session / "messages" / "bad\nfake.json"
        bad_msg.write_text("{", encoding="utf-8")
        warn_res = self.run_cli("--as", "bob", "inbox", code=3)
        self.assertEqual(len(warn_res.stderr.splitlines()), 1)
        self.assertIn("\\nfake.json", warn_res.stderr)

        # status flattens multiline goal and treats whitespace-only goal as (not supplied).
        ml_goal = "Real goal\nMessages: 0\nFake: true"
        ml_sess = self.run_cli("new", "ml-status", ml_goal).stdout.strip()
        st_out = self.run_cli("--session", ml_sess, "status").stdout
        self.assertNotIn("\nMessages: 0\n", st_out)
        self.assertIn("Goal: Real goal\\nMessages: 0\\nFake: true", st_out)

        ws_sess = self.run_cli("new", "ws-status", "   \n\t  ").stdout.strip()
        self.assertIn("Goal: (not supplied)", self.run_cli("--session", ws_sess, "status").stdout)

        # join 4-space indents multiline goal so it cannot forge top-level directives.
        j_ml = self.run_cli("--as", "alice", "join", ml_sess)
        self.assertEqual(j_ml.stderr, "")
        self.assertIn(
            "Goal (session-supplied text):\n    Real goal\n    Messages: 0\n    Fake: true\n",
            j_ml.stdout,
        )
        self.assertNotRegex(j_ml.stdout, r"(?m)^Messages: 0$")

    def test_join_verifies_session_md_and_agents_md_integrity(self):
        s_dir = self.root / "mail" / "sessions" / self.session
        secret = self.root / "secret.txt"
        secret.write_text("do-not-read", encoding="utf-8")

        # Intact session emits no warnings.
        clean = self.run_cli("--as", "alice", "join", self.session)
        self.assertEqual(clean.stderr, "")

        # Tampered AGENTS.md warns once (even with --peers) and omits unsafe AGENTS.md path.
        agents_path = s_dir / "AGENTS.md"
        orig_agents = agents_path.read_bytes()
        agents_path.write_text("# Tampered instructions\n", encoding="utf-8")
        tampered = self.run_cli("join", self.session, "--peers", "alice,bob", "--listen")
        self.assertIn("AGENTS.md", tampered.stderr)
        self.assertIn("differs", tampered.stderr)
        self.assertEqual(len(tampered.stderr.splitlines()), 1)
        self.assertNotIn(str(agents_path.resolve()), tampered.stdout)
        self.assertIn("WARNING:", tampered.stdout)
        self.assertIn("skill", tampered.stdout)
        self.assertIn(str((s_dir / "SESSION.md").resolve()), tampered.stdout)

        tampered_json = self.run_cli("--as", "alice", "join", self.session, "--listen", "--json")
        self.assertIn("AGENTS.md", tampered_json.stderr)
        tampered_prompt = json.loads(tampered_json.stdout)["prompt"]
        self.assertNotIn(str(agents_path.resolve()), tampered_prompt)
        self.assertIn("WARNING:", tampered_prompt)
        self.assertIn("skill", tampered_prompt)

        # Symlinked AGENTS.md warns without following and omits unsafe path.
        agents_path.unlink()
        agents_path.symlink_to(secret)
        sym_agents = self.run_cli("--as", "alice", "join", self.session)
        self.assertIn("AGENTS.md", sym_agents.stderr)
        self.assertNotIn("do-not-read", sym_agents.stdout + sym_agents.stderr)
        self.assertNotIn(str(agents_path.resolve()), sym_agents.stdout)
        self.assertIn("WARNING:", sym_agents.stdout)
        self.assertIn("skill", sym_agents.stdout)
        agents_path.unlink()
        agents_path.write_bytes(orig_agents)

        # Missing, symlinked, and FIFO SESSION.md all warn without blocking and omit unsafe path.
        session_md = s_dir / "SESSION.md"
        orig_session = session_md.read_bytes()
        session_md.unlink()
        missing = self.run_cli("--as", "alice", "join", self.session)
        self.assertIn("SESSION.md", missing.stderr)
        self.assertNotIn(str(session_md.resolve()), missing.stdout)
        self.assertIn("WARNING:", missing.stdout)

        session_md.symlink_to(secret)
        sym_sess = self.run_cli("--as", "alice", "join", self.session, "--listen", "--json")
        self.assertIn("SESSION.md", sym_sess.stderr)
        sym_prompt = json.loads(sym_sess.stdout)["prompt"]
        self.assertNotIn(str(session_md.resolve()), sym_prompt)
        self.assertIn("WARNING:", sym_prompt)
        session_md.unlink()

        os.mkfifo(session_md)
        fifo_sess = self.run_cli("--as", "alice", "join", self.session)
        self.assertIn("SESSION.md", fifo_sess.stderr)
        self.assertNotIn(str(session_md.resolve()), fifo_sess.stdout)
        self.assertIn("WARNING:", fifo_sess.stdout)

        # Both compromised: neither unsafe path appears; directs to skill.
        agents_path.write_text("# Tampered\n", encoding="utf-8")
        both_bad = self.run_cli("--as", "alice", "join", self.session, "--listen")
        self.assertNotIn(str(session_md.resolve()), both_bad.stdout)
        self.assertNotIn(str(agents_path.resolve()), both_bad.stdout)
        self.assertIn("WARNING:", both_bad.stdout)
        self.assertIn("skill", both_bad.stdout)

        session_md.unlink()
        session_md.write_bytes(orig_session)
        agents_path.write_bytes(orig_agents)

        # Never creates state_home.
        self.assertFalse((self.root / "state").exists())

    def test_brief_framing_leading_ws_goal_shrink_order_and_safe_text_cache(self):
        from unittest.mock import patch

        import notedrop.cli as cli

        # Untrusted framing + fenced subject/refs in brief Markdown.
        self.run_cli(
            "--as",
            "alice",
            "send",
            "bob",
            "Check payload",
            "--kind",
            "question",
            "--subject",
            "![img](https://example.test/x.png) `sub`",
            "--ref",
            "[r](https://example.test)",
        )
        brief_md = self.run_cli("--as", "bob", "brief").stdout
        self.assertIn(cli._BRIEF_UNTRUSTED_NOTE, brief_md)
        self.assertIn("`` ![img](https://example.test/x.png) `sub` ``", brief_md)
        self.assertIn("`[r](https://example.test)`", brief_md)

        # Bug 16: leading-whitespace goal never prints both (not supplied) and [goal truncated].
        ws_goal_sess = self.run_cli("new", "ws-trunc", (" " * 400) + ("x" * 1000)).stdout.strip()
        ws_md = self.run_cli("--session", ws_goal_sess, "brief", "--max-bytes", "512").stdout
        self.assertLessEqual(len(ws_md.encode("utf-8")), 512)
        self.assertFalse("(not supplied)" in ws_md and "[goal truncated]" in ws_md)

        only_ws_sess = self.run_cli("new", "only-ws", "   \n  \t ").stdout.strip()
        only_ws_md = self.run_cli("--session", only_ws_sess, "brief").stdout
        self.assertIn("    (not supplied)\n", only_ws_md)
        self.assertNotIn("[goal truncated]", only_ws_md)

        # Shrink order: artifacts/peers/threads drop before unread messages.
        now_ms = int(time.time() * 1000)
        digest = {
            "session": self.session,
            "goal": "Short goal",
            "thread": None,
            "since_ms": None,
            "max_bytes": 950,
            "truncated": False,
            "message_count": 30,
            "thread_count": 15,
            "artifact_count": 15,
            "unread_count": 1,
            "peers": [{"alias": f"peer-{i}", "messages": 1, "last_ts": now_ms} for i in range(15)],
            "artifacts": [{"ref": f"artifact:{i:016x}-file.txt", "bytes": 100} for i in range(15)],
            "unread": [
                {
                    "id": f"{1:032x}",
                    "thread": f"{1:032x}",
                    "ts": now_ms,
                    "from": "alice",
                    "to": ["bob"],
                    "kind": "question",
                    "subject": "Urgent unread",
                    "refs": [],
                    "body": "Important unread message body",
                    "body_truncated": False,
                }
            ],
            "open_questions": [],
            "recent_highlights": [],
            "threads": [
                {
                    "thread": f"{i + 10:032x}",
                    "count": 1,
                    "open_questions": 0,
                    "last_ts": now_ms,
                    "last_from": "alice",
                    "participants": ["alice", "bob"],
                    "subject": f"Old thread {i}",
                }
                for i in range(15)
            ],
        }
        shrunk_md = cli.format_brief_markdown(digest)
        self.assertLessEqual(len(shrunk_md.encode("utf-8")), 950)
        self.assertIn("Important unread message body", shrunk_md)

        # SEC-23: safe_text() is cached per item during binary search shrinking.
        big_digest = dict(digest, max_bytes=1200)
        big_digest["recent_highlights"] = [
            {
                "id": f"{i + 100:032x}",
                "thread": f"{i + 100:032x}",
                "ts": now_ms + i,
                "from": "alice",
                "to": ["all"],
                "kind": "decision",
                "subject": f"Decision {i}",
                "refs": [],
                "body": f"Body line {i} " + ("z" * 180),
                "body_truncated": False,
            }
            for i in range(40)
        ]
        real_safe_text = cli.safe_text
        calls = 0

        def counting_safe_text(val):
            nonlocal calls
            calls += 1
            return real_safe_text(val)

        with patch.object(cli, "safe_text", side_effect=counting_safe_text):
            out_big = cli.format_brief_markdown(big_digest)
        self.assertLessEqual(len(out_big.encode("utf-8")), 1200)
        # 41 items + 1 goal prepared once (+ <=16 binary search single-item calls), far below O(N*logN).
        self.assertLess(calls, 80)

    def test_allow_abbrev_disabled_and_bin_launcher_python_version_exit_code(self):
        # Abbreviated flags are rejected uniformly.
        self.run_cli("--se", self.session, "whoami", code=2)
        self.run_cli("--as", "bob", "inbox", "--js", code=2)
        self.run_cli("--as", "bob", "wait", "--tim", "1", code=2)

        # bin/notedrop exits 2 (not 1) with stderr message when Python < 3.11.
        launcher_src = (REPO / "bin" / "notedrop").read_text(encoding="utf-8")
        check_code = (
            "import sys\n"
            "sys.version_info = (3, 10, 0, 'final', 0)\n"
            f"exec({launcher_src!r}, {{'__file__': {str(REPO / 'bin' / 'notedrop')!r}}})\n"
        )
        res = subprocess.run(
            [sys.executable, "-c", check_code],
            env=self.env,
            cwd=REPO,
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(res.returncode, 2)
        self.assertEqual(res.stdout, "")
        self.assertIn("Python 3.11+", res.stderr)

    def test_v3_meta_cli_send_reply_filter_render_export_brief_search_and_ack(self):
        from notedrop import __version__

        version_out = self.run_cli("--version").stdout.strip()
        self.assertEqual(version_out, f"notedrop {__version__}")

        # Send with repeatable --meta (including '=' in value and ANSI escape).
        sent = json.loads(
            self.run_cli(
                "--as",
                "alice",
                "send",
                "bob",
                "Review request",
                "--kind",
                "handoff",
                "--subject",
                "Meta test",
                "--meta",
                "phase=review",
                "--meta",
                "expr=a=b",
                "--meta",
                "raw=ok\x1b[31mred",
                "--json",
            ).stdout
        )
        self.assertEqual(sent["v"], 3)
        self.assertEqual(sent["meta"], {"expr": "a=b", "phase": "review", "raw": "ok\x1b[31mred"})

        # Duplicate meta key and missing '=' fail with exit 2.
        dup = self.run_cli(
            "--as", "alice", "send", "bob", "Dup", "--meta", "k=1", "--meta", "k=2", code=2
        )
        self.assertIn("Duplicate meta key", dup.stderr)
        missing_eq = self.run_cli(
            "--as", "alice", "send", "bob", "Bad", "--meta", "noequals", code=2
        )
        self.assertIn("KEY=VALUE", missing_eq.stderr)

        # Reply with --meta and a second unrelated message without matching meta.
        replied = json.loads(
            self.run_cli(
                "--as",
                "bob",
                "reply",
                sent["id"],
                "Looks good",
                "--kind",
                "decision",
                "--meta",
                "phase=done",
                "--meta",
                "code=`fence`",
                "--json",
            ).stdout
        )
        self.assertEqual(replied["v"], 3)
        self.assertEqual(replied["meta"], {"code": "`fence`", "phase": "done"})
        other = json.loads(
            self.run_cli(
                "--as", "alice", "send", "bob", "Plain note", "--meta", "phase=draft", "--json"
            ).stdout
        )

        # show and inbox render meta: with inline control escaping.
        shown = self.run_cli("show", sent["id"]).stdout
        self.assertIn("meta: expr=a=b, phase=review, raw=ok\\x1b[31mred", shown)
        self.assertNotIn("\x1b[31m", shown)

        # inbox --summary --json includes meta.
        summary_rows = json.loads(
            self.run_cli(
                "--as", "bob", "inbox", "--meta", "phase=review", "--summary", "--json"
            ).stdout
        )
        self.assertEqual([r["id"] for r in summary_rows], [sent["id"]])
        self.assertEqual(summary_rows[0]["meta"], sent["meta"])

        # AND semantics across inbox, tail, export, search, wait.
        self.assertEqual(
            json.loads(
                self.run_cli(
                    "--as",
                    "bob",
                    "inbox",
                    "--meta",
                    "phase=review",
                    "--meta",
                    "expr=a=b",
                    "--json",
                ).stdout
            ),
            [sent],
        )
        self.assertEqual(
            json.loads(
                self.run_cli(
                    "--as",
                    "bob",
                    "inbox",
                    "--meta",
                    "phase=review",
                    "--meta",
                    "expr=wrong",
                    "--json",
                ).stdout
            ),
            [],
        )
        tail_lines = self.run_cli("tail", "--meta", "phase=done", "--json").stdout.splitlines()
        self.assertEqual([json.loads(line)["id"] for line in tail_lines], [replied["id"]])

        # export --format markdown renders - Meta: with dynamic code spans and filters with --meta.
        md = self.run_cli("export", "--meta", "phase=done", "--format", "markdown").stdout
        self.assertIn("- Meta: `` code=`fence` ``, `phase=done`", md)
        self.assertNotIn(f"## {sent['id']}", md)
        self.assertNotIn(other["id"], md)

        # search matches meta key=value and filters by --meta.
        found = json.loads(
            self.run_cli("search", "expr=a=b", "--meta", "phase=review", "--json").stdout
        )
        self.assertEqual([m["id"] for m in found], [sent["id"]])

        # wait --meta matches immediately on unread matching message.
        waited = json.loads(
            self.run_cli(
                "--as",
                "bob",
                "wait",
                "--meta",
                "phase=review",
                "--timeout",
                "1",
                "--settle",
                "0",
                "--json",
            ).stdout
        )
        self.assertEqual([m["id"] for m in waited], [sent["id"]])

        # ack --meta requires --all; ack --all --meta acks only matching unread messages.
        bad_ack = self.run_cli("--as", "bob", "ack", sent["id"], "--meta", "phase=review", code=2)
        self.assertIn("require --all", bad_ack.stderr)
        acked = json.loads(
            self.run_cli("--as", "bob", "ack", "--all", "--meta", "phase=review", "--json").stdout
        )
        self.assertEqual(acked, [sent["id"]])
        remaining = json.loads(self.run_cli("--as", "bob", "inbox", "--json").stdout)
        self.assertEqual([m["id"] for m in remaining], [other["id"]])

        # brief renders meta in Markdown and JSON, and strictly enforces --max-bytes 512 with
        # large stealth-char meta values.
        brief_md = self.run_cli("--as", "bob", "brief").stdout
        self.assertIn("meta: `` code=`fence` ``, `phase=done`", brief_md)
        stealth_sess = self.run_cli("new", "brief-meta-budget", "Budget test").stdout.strip()
        meta_flags = []
        zwsp = "\u200b" * 30
        for i in range(16):
            meta_flags.extend(["--meta", f"k{i:02d}={zwsp}value{i}"])
        self.run_cli(
            "--session",
            stealth_sess,
            "--as",
            "alice",
            "send",
            "bob",
            "Body with stealth meta",
            "--kind",
            "question",
            *meta_flags,
        )
        tight_json = self.run_cli(
            "--session", stealth_sess, "--as", "bob", "brief", "--max-bytes", "512", "--json"
        ).stdout
        self.assertLessEqual(len(tight_json.encode("utf-8")), 512)
        self.assertTrue(json.loads(tight_json)["truncated"])
        tight_md = self.run_cli(
            "--session", stealth_sess, "--as", "bob", "brief", "--max-bytes", "512"
        ).stdout
        self.assertLessEqual(len(tight_md.encode("utf-8")), 512)

    def test_wait_expect_cli_quorum_timeout_and_partial_output(self):
        # Reject --expect + --from, 'all', and empty.
        combined = self.run_cli(
            "--as",
            "coord",
            "wait",
            "--expect",
            "alice",
            "--from",
            "bob",
            "--timeout",
            "0.1",
            code=2,
        )
        self.assertIn("Cannot combine --expect with --from", combined.stderr)
        self.run_cli("--as", "coord", "wait", "--expect", "all", "--timeout", "0.1", code=2)
        self.run_cli("--as", "coord", "wait", "--expect", "", "--timeout", "0.1", code=2)

        # Timeout with zero responses -> exit 4, stdout [], stderr lists all missing peers.
        none_res = self.run_cli(
            "--as",
            "coord",
            "wait",
            "--expect",
            "alice,bob",
            "--timeout",
            "0.08",
            "--interval",
            "0.05",
            "--settle",
            "0",
            "--json",
            code=4,
        )
        self.assertEqual(json.loads(none_res.stdout), [])
        self.assertIn("notedrop: timed out waiting for: alice, bob", none_res.stderr)
        self.assertNotIn("received from", none_res.stderr)

        # Partial response: alice and unrelated carol send; timeout exits 4 with alice's message.
        m_alice = json.loads(
            self.run_cli("--as", "alice", "send", "coord", "Alice report", "--json").stdout
        )
        self.run_cli("--as", "carol", "send", "coord", "Carol noise")

        partial_json = self.run_cli(
            "--as",
            "coord",
            "wait",
            "--expect",
            "alice",
            "--expect",
            "bob",
            "--timeout",
            "0.08",
            "--interval",
            "0.05",
            "--settle",
            "0",
            "--json",
            code=4,
        )
        self.assertEqual(json.loads(partial_json.stdout), [m_alice])
        self.assertIn(
            "notedrop: timed out waiting for: bob (received from: alice)", partial_json.stderr
        )

        # Partial timeout also works in --summary and default text modes.
        partial_sum = self.run_cli(
            "--as",
            "coord",
            "wait",
            "--expect",
            "alice,bob",
            "--timeout",
            "0.08",
            "--interval",
            "0.05",
            "--settle",
            "0",
            "--summary",
            code=4,
        )
        self.assertIn(m_alice["id"], partial_sum.stdout)
        self.assertIn("Alice report", partial_sum.stdout)
        partial_text = self.run_cli(
            "--as",
            "coord",
            "wait",
            "--expect",
            "alice,bob",
            "--timeout",
            "0.08",
            "--interval",
            "0.05",
            "--settle",
            "0",
            code=4,
        )
        self.assertIn("Alice report", partial_text.stdout)

        # Once bob also sends, wait --expect exits 0 with both messages and zero acks.
        m_bob = json.loads(
            self.run_cli("--as", "bob", "send", "coord", "Bob report", "--json").stdout
        )
        full = self.run_cli(
            "--as",
            "coord",
            "wait",
            "--expect",
            "alice,bob",
            "--timeout",
            "1",
            "--interval",
            "0.05",
            "--settle",
            "0",
            "--json",
            code=0,
        )
        self.assertEqual(json.loads(full.stdout), [m_alice, m_bob])
        self.assertEqual(full.stderr, "")
        self.assertFalse(list((self.root / "state").glob(f"*/{self.session}/coord")))

    def test_status_thread_cli_and_conflict_filenames_cli(self):
        att = self.root / "spec.txt"
        att.write_bytes(b"thread-spec-bytes")
        extra = self.root / "other.txt"
        extra.write_bytes(b"other-bytes")
        self.run_cli("attach", str(extra))

        m1 = json.loads(
            self.run_cli(
                "--as",
                "alice",
                "send",
                "bob",
                "Question in thread 1",
                "--kind",
                "question",
                "--subject",
                "Thread 1 Q",
                "--ref",
                "artifact:does-not-exist",
                "--attach",
                str(att),
                "--meta",
                "phase=triage",
                "--json",
            ).stdout
        )
        self.run_cli("--as", "carol", "send", "bob", "Separate thread 2", "--kind", "decision")

        status_text = self.run_cli("--as", "bob", "status", "--thread", m1["thread"]).stdout
        self.assertIn(f"Thread: {m1['thread']}", status_text)
        self.assertIn("Messages: 1  Threads: 1  Artifacts: 1  Unread: 1", status_text)
        self.assertIn("[phase=triage]", status_text)

        status_json = json.loads(
            self.run_cli("--as", "bob", "status", "--thread", m1["thread"], "--json").stdout
        )
        self.assertEqual(status_json["thread"], m1["thread"])
        self.assertEqual(status_json["artifact_count"], 1)
        self.assertEqual(status_json["open_questions"][0]["meta"], {"phase": "triage"})

        # Invalid artifact entry surfaces warning and exit 3 even with status --thread.
        artifacts_dir = self.root / "mail" / "sessions" / self.session / "artifacts"
        (artifacts_dir / "bad-entry.txt").write_bytes(b"bad")
        warn_status = self.run_cli("--as", "bob", "status", "--thread", m1["thread"], code=3)
        self.assertIn("bad-entry.txt", warn_status.stderr)
        (artifacts_dir / "bad-entry.txt").unlink()

        # SEC-19: conflict diagnostics surface repr-quoted filenames in inbox and doctor.
        messages_dir = self.root / "mail" / "sessions" / self.session / "messages"
        conflict_copy = dict(m1, body="Conflicting copy")
        (messages_dir / "sync-conflict.json").write_text(
            json.dumps(conflict_copy), encoding="utf-8"
        )
        inbox_res = self.run_cli("--as", "bob", "inbox", "--json", code=3)
        self.assertIn(f"'{m1['id']}.json'", inbox_res.stderr)
        self.assertIn("'sync-conflict.json'", inbox_res.stderr)
        doc_res = self.run_cli("doctor", "--json", code=3)
        issues = json.loads(doc_res.stdout)["issues"]
        self.assertTrue(
            any(f"'{m1['id']}.json'" in i and "'sync-conflict.json'" in i for i in issues)
        )


if __name__ == "__main__":
    unittest.main()
