"""One-shot read-only multi-session `notedrop inbox --all-sessions` tests."""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from notedrop import cli, fs
from notedrop.store import Store


def _tree_snapshot(root: Path) -> dict[str, tuple[str, str | None]]:
    if not root.exists():
        return {}
    snap: dict[str, tuple[str, str | None]] = {}
    for entry in sorted(root.rglob("*")):
        rel = entry.relative_to(root).as_posix()
        if entry.is_symlink():
            snap[rel] = ("symlink", os.readlink(entry))
        elif entry.is_dir():
            snap[rel] = ("dir", None)
        else:
            snap[rel] = ("file", hashlib.sha256(entry.read_bytes()).hexdigest())
    return snap


class InboxAllSessionsTest(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.home = self.root / "mail"
        self.state = self.root / "state"
        self.store = Store(self.home, self.state)
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("NOTEDROP_")}
        self.env["NOTEDROP_HOME"] = str(self.home)
        self.env["NOTEDROP_STATE_HOME"] = str(self.state)

    def run_cli(self, *args: str, extra_env: dict[str, str] | None = None) -> tuple[int, str, str]:
        env = dict(self.env)
        if extra_env:
            env.update(extra_env)
        stdout, stderr = io.StringIO(), io.StringIO()
        with (
            mock.patch.dict(os.environ, env, clear=True),
            contextlib.redirect_stdout(stdout),
            contextlib.redirect_stderr(stderr),
        ):
            code = cli.main(list(args))
        return code, stdout.getvalue(), stderr.getvalue()

    def _write_raw_message(self, session: str, record: dict) -> None:
        msg_dir = self.store.session_path(session) / "messages"
        (msg_dir / f"{record['id']}.json").write_bytes(fs.json_bytes(record))

    def test_empty_or_missing_home_exits_0_and_creates_nothing(self) -> None:
        code, out, err = self.run_cli("--as", "bob", "inbox", "--all-sessions", "--json")
        self.assertEqual((code, out.strip(), err), (0, "[]", ""))
        self.assertFalse(self.home.exists())
        self.assertFalse(self.state.exists())

        code, out, err = self.run_cli("--as", "bob", "inbox", "--all-sessions")
        self.assertEqual((code, out, err), (0, "", ""))

    def test_flag_validation_and_conflicts_exit_2(self) -> None:
        s1 = self.store.new("one", "First")
        cases = (
            ("--session", s1, "--as", "bob", "inbox", "--all-sessions"),
            ("--as", "bob", "inbox", "--all-sessions", "--session", s1),
            ("--session", s1, "--as", "bob", "inbox", "--include-broadcasts"),
            ("--as", "bob", "inbox", "--include-broadcasts"),
            ("--as", "bob", "inbox", "--all-sessions", "--direct-only", "--include-broadcasts"),
            ("inbox", "--all-sessions"),
            ("--as", "all", "inbox", "--all-sessions"),
            ("--as", "BAD", "inbox", "--all-sessions"),
            ("--as", "bob", "inbox", "--all-sessions", "--tail", "-1"),
            ("--as", "bob", "inbox", "--all-sessions", "--kind", "bogus"),
            ("--as", "bob", "inbox", "--all-sessions", "--from", "all"),
            ("--as", "bob", "inbox", "--all-sessions", "--thread", "not-hex"),
            ("--as", "bob", "inbox", "--all-sessions", "--meta", "badformat"),
            ("--as", "bob", "inbox", "--all-sessions", "--since", "not-a-time"),
        )
        for argv in cases:
            with self.subTest(argv=argv):
                code, out, err = self.run_cli(*argv)
                self.assertEqual(
                    code, 2, f"Expected exit 2 for {argv}, got {code}: {out!r} {err!r}"
                )
                self.assertEqual(out, "")
                self.assertTrue(err.strip())

    def test_ignores_notedrop_session_env_var(self) -> None:
        s1 = self.store.new("alpha", "First")
        s2 = self.store.new("beta", "Second")
        m1 = self.store.send(s1, "alice", "bob", "In alpha")
        m2 = self.store.send(s2, "carol", "bob", "In beta")

        for env_session in (s1, "20260101-1200-missing-deadbeef", "not-even-valid"):
            with self.subTest(env_session=env_session):
                code, out, err = self.run_cli(
                    "--as",
                    "bob",
                    "inbox",
                    "--all-sessions",
                    "--json",
                    extra_env={"NOTEDROP_SESSION": env_session},
                )
                self.assertEqual((code, err), (0, ""))
                rows = json.loads(out)
                self.assertEqual([r["id"] for r in rows], [m1["id"], m2["id"]])

    def test_fail_closed_direct_only_default_and_include_broadcasts_across_versions(self) -> None:
        s1 = self.store.new("direct-default", "Direct vs broadcast")
        s2 = self.store.new("legacy-mix", "v1 and v2 records")

        d_v3 = self.store.send(s1, "alice", "bob", "Direct v3")
        g_v3 = self.store.send(s1, "alice", ["bob", "carol"], "Group v3")
        b_v3 = self.store.send(s1, "alice", "all", "Broadcast v3")
        self.store.send(s1, "bob", "all", "Own broadcast excluded")
        self.store.send(s1, "alice", "carol", "Not for bob")

        v1_direct = {
            "v": 1,
            "id": "1" * 32,
            "session": s2,
            "ts": 1_700_000_000_001,
            "from": "alice",
            "to": "bob",
            "thread": "1" * 32,
            "in_reply_to": None,
            "body": "Direct v1",
        }
        v1_broadcast = {
            "v": 1,
            "id": "2" * 32,
            "session": s2,
            "ts": 1_700_000_000_002,
            "from": "alice",
            "to": "all",
            "thread": "2" * 32,
            "in_reply_to": None,
            "body": "Broadcast v1",
        }
        v2_broadcast = {
            "v": 2,
            "id": "3" * 32,
            "session": s2,
            "ts": 1_700_000_000_003,
            "from": "carol",
            "to": ["all"],
            "thread": "3" * 32,
            "in_reply_to": None,
            "kind": "note",
            "subject": "Legacy broadcast",
            "refs": [],
            "body": "Broadcast v2",
        }
        for rec in (v1_direct, v1_broadcast, v2_broadcast):
            self._write_raw_message(s2, rec)

        # Default --all-sessions excludes all broadcasts (v1, v2, v3).
        code, out, err = self.run_cli("--as", "bob", "inbox", "--all-sessions", "--json")
        self.assertEqual((code, err), (0, ""))
        default_ids = [m["id"] for m in json.loads(out)]
        self.assertEqual(default_ids, [v1_direct["id"], d_v3["id"], g_v3["id"]])

        # Explicit --direct-only matches the default.
        code, out_direct, err = self.run_cli(
            "--as", "bob", "inbox", "--all-sessions", "--direct-only", "--json"
        )
        self.assertEqual((code, err), (0, ""))
        self.assertEqual([m["id"] for m in json.loads(out_direct)], default_ids)

        # --include-broadcasts includes broadcasts from others (not bob's own).
        code, out_bc, err = self.run_cli(
            "--as", "bob", "inbox", "--all-sessions", "--include-broadcasts", "--json"
        )
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(
            [m["id"] for m in json.loads(out_bc)],
            [
                v1_direct["id"],
                v1_broadcast["id"],
                v2_broadcast["id"],
                d_v3["id"],
                g_v3["id"],
                b_v3["id"],
            ],
        )

    def test_global_ordering_tail_and_all_filters(self) -> None:
        s1 = self.store.new("aaa-first", "First")
        s2 = self.store.new("zzz-second", "Second")
        first_s, second_s = sorted((s1, s2))

        # Identical ts and id across two sessions must tie-break deterministically by session name.
        shared_id = "a" * 32
        r_second = {
            "v": 3,
            "id": shared_id,
            "session": second_s,
            "ts": 1_767_268_800_100,
            "from": "alice",
            "to": ["bob"],
            "thread": shared_id,
            "in_reply_to": None,
            "kind": "question",
            "subject": "Second session tie",
            "refs": [],
            "meta": {"phase": "review", "tier": "p0"},
            "body": "Tie body 2",
        }
        r_first = {
            "v": 3,
            "id": shared_id,
            "session": first_s,
            "ts": 1_767_268_800_100,
            "from": "alice",
            "to": ["bob"],
            "thread": shared_id,
            "in_reply_to": None,
            "kind": "question",
            "subject": "First session tie",
            "refs": [],
            "meta": {"phase": "review", "tier": "p0"},
            "body": "Tie body 1",
        }
        r_later = {
            "v": 3,
            "id": "b" * 32,
            "session": first_s,
            "ts": 1_767_268_800_200,
            "from": "carol",
            "to": ["bob"],
            "thread": "b" * 32,
            "in_reply_to": None,
            "kind": "handoff",
            "subject": "Later handoff",
            "refs": [],
            "meta": {"phase": "review", "tier": "p1"},
            "body": "Later body",
        }
        r_reply = {
            "v": 3,
            "id": "c" * 32,
            "session": first_s,
            "ts": 1_767_268_800_300,
            "from": "carol",
            "to": ["bob"],
            "thread": "b" * 32,
            "in_reply_to": "b" * 32,
            "kind": "note",
            "subject": "Reply in thread b",
            "refs": [],
            "meta": {"phase": "done"},
            "body": "Reply body",
        }
        self._write_raw_message(second_s, r_second)
        self._write_raw_message(first_s, r_first)
        self._write_raw_message(first_s, r_later)
        self._write_raw_message(first_s, r_reply)

        code, out, err = self.run_cli("--as", "bob", "inbox", "--all-sessions", "--json")
        self.assertEqual((code, err), (0, ""))
        ordered = json.loads(out)
        self.assertEqual(
            [(m["ts"], m["id"], m["session"]) for m in ordered],
            [
                (1_767_268_800_100, shared_id, first_s),
                (1_767_268_800_100, shared_id, second_s),
                (1_767_268_800_200, "b" * 32, first_s),
                (1_767_268_800_300, "c" * 32, first_s),
            ],
        )

        # --tail applies globally after merge and sort.
        code, out, err = self.run_cli(
            "--as", "bob", "inbox", "--all-sessions", "--tail", "2", "--json"
        )
        self.assertEqual((code, err), (0, ""))
        self.assertEqual([m["id"] for m in json.loads(out)], ["b" * 32, "c" * 32])

        code, out, err = self.run_cli(
            "--as", "bob", "inbox", "--all-sessions", "--tail", "0", "--json"
        )
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(json.loads(out), [])

        # --kind, --from, --meta (AND), --since, --thread.
        code, out, err = self.run_cli(
            "--as",
            "bob",
            "inbox",
            "--all-sessions",
            "--kind",
            "question,handoff",
            "--from",
            "alice",
            "--meta",
            "phase=review",
            "--meta",
            "tier=p0",
            "--since",
            "2026-01-01T12:00:00.100Z",
            "--json",
        )
        self.assertEqual((code, err), (0, ""))
        self.assertEqual([m["session"] for m in json.loads(out)], [first_s, second_s])

        code, out, err = self.run_cli(
            "--as", "bob", "inbox", "--all-sessions", "--thread", "b" * 32, "--json"
        )
        self.assertEqual((code, err), (0, ""))
        self.assertEqual([m["id"] for m in json.loads(out)], ["b" * 32, "c" * 32])

        # Passing a reply's message ID to --thread fails closed with exit 2 and names the thread.
        code, out, err = self.run_cli(
            "--as", "bob", "inbox", "--all-sessions", "--thread", "c" * 32, "--json"
        )
        self.assertEqual(code, 2)
        self.assertEqual(out, "")
        self.assertIn("b" * 32, err)

        # Unknown 32-hex thread ID is allowed (may still be syncing) and returns [].
        code, out, err = self.run_cli(
            "--as", "bob", "inbox", "--all-sessions", "--thread", "f" * 32, "--json"
        )
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(json.loads(out), [])

    def test_summary_and_text_output_include_session_without_changing_single_session(self) -> None:
        s1 = self.store.new("sess-one", "First")
        s2 = self.store.new("sess-two", "Second")
        m1 = self.store.send(s1, "alice", "bob", "Body one", subject="Subj one")
        m2 = self.store.send(s2, "carol", "bob", "Body two", subject="Subj two")

        # --summary --json includes "session" and omits "body".
        code, out, err = self.run_cli(
            "--as", "bob", "inbox", "--all-sessions", "--summary", "--json"
        )
        self.assertEqual((code, err), (0, ""))
        rows = json.loads(out)
        self.assertEqual([(r["session"], r["id"]) for r in rows], [(s1, m1["id"]), (s2, m2["id"])])
        for row in rows:
            self.assertNotIn("body", row)

        # --summary text shows session name on each line.
        code, summary_text, err = self.run_cli(
            "--as", "bob", "inbox", "--all-sessions", "--summary"
        )
        self.assertEqual((code, err), (0, ""))
        lines = summary_text.strip().splitlines()
        self.assertEqual(len(lines), 2)
        self.assertTrue(lines[0].startswith(f"{s1}  {m1['id']}  "))
        self.assertTrue(lines[1].startswith(f"{s2}  {m2['id']}  "))

        # Full text output shows `session <name>` line.
        code, full_text, err = self.run_cli("--as", "bob", "inbox", "--all-sessions")
        self.assertEqual((code, err), (0, ""))
        self.assertIn(f"session {s1}\n", full_text)
        self.assertIn(f"session {s2}\n", full_text)
        self.assertIn("Body one", full_text)
        self.assertIn("Body two", full_text)

        # Single-session text output stays unchanged (no session line / prefix).
        code, single_text, err = self.run_cli("--session", s1, "--as", "bob", "inbox")
        self.assertEqual((code, err), (0, ""))
        self.assertNotIn(f"session {s1}", single_text)

        code, single_summary, err = self.run_cli(
            "--session", s1, "--as", "bob", "inbox", "--summary"
        )
        self.assertEqual((code, err), (0, ""))
        self.assertTrue(single_summary.startswith(f"{m1['id']}  "))

    def test_corrupt_sessions_late_metadata_and_bad_receipts_survive_with_exit_3(self) -> None:
        healthy = self.store.new("healthy", "Healthy session")
        m_healthy = self.store.send(healthy, "alice", "bob", "Healthy message")

        late = self.store.new("late-sync", "Arriving session")
        m_late = self.store.send(late, "alice", "bob", "Late message")
        late_meta_path = self.store.session_path(late) / "session.json"
        saved_meta = late_meta_path.read_bytes()
        late_meta_path.unlink()

        corrupt_meta = self.store.new("corrupt-meta", "Broken metadata")
        (self.store.session_path(corrupt_meta) / "session.json").write_text(
            "{not valid json", encoding="utf-8"
        )

        no_messages = self.store.new("no-msgs", "Missing messages dir")
        shutil.rmtree(self.store.session_path(no_messages) / "messages")

        partial = self.store.new("partial-msg", "One bad message file")
        m_partial = self.store.send(partial, "alice", "bob", "Good sibling message")
        (self.store.session_path(partial) / "messages" / "broken.json").write_text(
            "not json", encoding="utf-8"
        )

        # Non-session directories and hidden files under sessions/ are ignored quietly.
        (self.home / "sessions" / "notes").mkdir()
        (self.home / "sessions" / ".DS_Store").write_text("x", encoding="utf-8")

        # Symlinked session directory is reported as warning and skipped.
        ext_dir = self.root / "external"
        ext_dir.mkdir()
        sym_sess = "20260101-1200-symlinked-12345678"
        (self.home / "sessions" / sym_sess).symlink_to(ext_dir, target_is_directory=True)

        # Broken receipt directory on one session warns and skips only that session.
        bad_rcpt_sess = self.store.new("bad-receipt-dir", "Symlinked receipts")
        self.store.send(bad_rcpt_sess, "alice", "bob", "Hidden by broken receipt dir")
        rcpt_parent = self.state / self.store.root_id / bad_rcpt_sess
        rcpt_parent.mkdir(parents=True)
        (rcpt_parent / "bob").symlink_to(ext_dir, target_is_directory=True)

        # Non-empty invalid receipt file warns and keeps message unread.
        bad_rcpt_file_sess = self.store.new("bad-receipt-file", "Corrupt receipt")
        m_bad_rcpt = self.store.send(bad_rcpt_file_sess, "alice", "bob", "Still unread")
        rcpt_dir = self.state / self.store.root_id / bad_rcpt_file_sess / "bob"
        rcpt_dir.mkdir(parents=True)
        (rcpt_dir / m_bad_rcpt["id"]).write_bytes(b"corrupt")

        state_before = _tree_snapshot(self.state)

        code, out, err = self.run_cli("--as", "bob", "inbox", "--all-sessions", "--json")
        self.assertEqual(code, 3)
        self.assertEqual(_tree_snapshot(self.state), state_before)
        got_ids = [m["id"] for m in json.loads(out)]
        self.assertEqual(got_ids, [m_healthy["id"], m_partial["id"], m_bad_rcpt["id"]])
        for bad_name in (
            late,
            corrupt_meta,
            no_messages,
            partial,
            sym_sess,
            bad_rcpt_sess,
            bad_rcpt_file_sess,
        ):
            self.assertIn(bad_name, err)

        # --all skips receipt reads, so bad_rcpt_sess message IS returned with --all!
        code, out_all, _err_all = self.run_cli(
            "--as", "bob", "inbox", "--all-sessions", "--all", "--json"
        )
        self.assertEqual(code, 3)
        self.assertIn(bad_rcpt_sess, [m["session"] for m in json.loads(out_all)])

        # Once late session's session.json arrives, it recovers cleanly.
        late_meta_path.write_bytes(saved_meta)
        code, out_recovered, _err = self.run_cli("--as", "bob", "inbox", "--all-sessions", "--json")
        self.assertEqual(code, 3)
        self.assertIn(m_late["id"], [m["id"] for m in json.loads(out_recovered)])

    def test_all_reads_receipt_independent_and_never_acks_or_touches_claims(self) -> None:
        s1 = self.store.new("read-one", "First")
        s2 = self.store.new("read-two", "Second")
        m1 = self.store.send(s1, "alice", "bob", "Acked msg")
        m2 = self.store.send(s2, "alice", "bob", "Unread msg")

        state_before_ack = _tree_snapshot(self.state)
        code, out, err = self.run_cli("--as", "bob", "inbox", "--all-sessions", "--json")
        self.assertEqual((code, err), (0, ""))
        self.assertEqual([m["id"] for m in json.loads(out)], [m1["id"], m2["id"]])
        self.assertEqual(_tree_snapshot(self.state), state_before_ack)

        self.store.ack(s1, "bob", [m1["id"]])
        state_after_ack = _tree_snapshot(self.state)

        code, out_unread, err = self.run_cli("--as", "bob", "inbox", "--all-sessions", "--json")
        self.assertEqual((code, err), (0, ""))
        self.assertEqual([m["id"] for m in json.loads(out_unread)], [m2["id"]])

        code, out_all, err = self.run_cli(
            "--as", "bob", "inbox", "--all-sessions", "--all", "--json"
        )
        self.assertEqual((code, err), (0, ""))
        self.assertEqual([m["id"] for m in json.loads(out_all)], [m1["id"], m2["id"]])
        self.assertEqual(_tree_snapshot(self.state), state_after_ack)
        self.assertEqual(list(self.state.rglob(".claims")), [])


if __name__ == "__main__":
    unittest.main()
