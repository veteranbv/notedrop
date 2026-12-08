import errno
import json
import os
import random
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from notedrop.instructions import AGENT_GUIDE
from notedrop.store import BODY_LIMIT, REF_LIMIT_COUNT, Error, Store

REPO = Path(__file__).resolve().parents[1]


class MailboxTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.store = Store(self.root / "mail", self.root / "state")
        self.session = self.store.new("test-job", "Compare two approaches")
        self.path = self.store.session_path(self.session)
        self.messages = self.path / "messages"

    def send(self, body="Finding", sender="alice", to="bob", **kwargs):
        return self.store.send(self.session, sender, to, body, **kwargs)

    def ids(self, all_messages=False, reader="bob"):
        return {m["id"] for m in self.store.inbox(self.session, reader, all_messages).messages}

    def write_record(self, message, name=None):
        path = self.messages / (name or f"{message['id']}.json")
        path.write_text(json.dumps(message), encoding="utf-8")
        return path

    def test_session_layout_and_regular_files(self):
        self.assertRegex(self.session, r"^\d{8}-\d{4}-test-job-[0-9a-f]{8}$")
        self.assertEqual(self.store.metadata(self.session)["goal"], "Compare two approaches")
        self.assertFalse((self.path / "CLAUDE.md").exists())
        self.assertFalse((self.path / "CLAUDE.md").is_symlink())
        self.assertTrue((self.path / "AGENTS.md").is_file())
        self.assertEqual((self.path / "AGENTS.md").read_text(), AGENT_GUIDE)
        self.assertFalse((self.store.home / "INDEX.md").exists())
        self.assertIn("(Not supplied.", (self.path / "SESSION.md").read_text())

    def test_session_collision_retries_without_overwriting(self):
        with patch("notedrop.store.secrets.token_hex", return_value="00000000"):
            first = self.store.new("collision")
        suffixes = iter(["00000000", "11111111"])
        token_hex = secrets.token_hex
        with patch(
            "notedrop.store.secrets.token_hex",
            side_effect=lambda size: next(suffixes) if size == 4 else token_hex(size),
        ):
            second = self.store.new("collision")
        self.assertNotEqual(first, second)
        self.assertEqual(self.store.metadata(first)["name"], first)

    def test_invalid_paths_aliases_and_slugs(self):
        for slug in ("", "UPPER", "a b", "../outside", "-a", "a-", "a" * 41):
            with self.subTest(slug=slug), self.assertRaises(Error):
                self.store.new(slug)
        for value in ("../other", str(self.path), "missing", "a/b"):
            with self.subTest(session=value), self.assertRaises(Error):
                self.store.scan(value)
        for value in ("all", "Alice", "../alice", "", "x" * 65):
            with self.subTest(alias=value), self.assertRaises(Error):
                self.send(sender=value)
        with self.assertRaises(Error):
            self.send(to="../recipient")
        with self.assertRaises(Error):
            self.store.ack(self.session, "bob", ["../outside"])

    def test_store_and_state_must_be_separate(self):
        with self.assertRaises(Error):
            Store(self.store.home, self.store.home / "state")
        link = self.root / "linked-state"
        link.symlink_to(self.store.home, target_is_directory=True)
        with self.assertRaises(Error):
            Store(self.store.home, link)

    def test_send_creates_only_new_messages(self):
        before = {p: p.read_bytes() for p in self.path.iterdir() if p.is_file()}
        first = self.send("Same body")
        original = (self.messages / f"{first['id']}.json").read_bytes()
        second = self.send("Same body")
        self.assertNotEqual(first["id"], second["id"])
        self.assertEqual(first["from"], "alice")
        self.assertEqual(first["thread"], first["id"])
        self.assertEqual((self.messages / f"{first['id']}.json").read_bytes(), original)
        self.assertEqual({p: p.read_bytes() for p in before}, before)
        self.assertEqual(len(list(self.messages.iterdir())), 2)

    def test_message_collision_never_overwrites(self):
        first = self.send("Original")
        next_id = uuid.uuid4().hex
        with patch("notedrop.store.uuid7_hex", side_effect=[first["id"], next_id]):
            second = self.send("New")
        self.assertEqual(second["id"], next_id)
        self.assertEqual(
            json.loads((self.messages / f"{first['id']}.json").read_text())["body"], "Original"
        )

    def test_destination_symlink_never_followed_or_replaced(self):
        outside = self.root / "outside"
        outside.write_text("keep")
        chosen = uuid.uuid4().hex
        target = self.messages / f"{chosen}.json"
        target.symlink_to(outside)
        with patch("notedrop.store.uuid7_hex", return_value=chosen), self.assertRaises(Error):
            self.send()
        self.assertTrue(target.is_symlink())
        self.assertEqual(outside.read_text(), "keep")

    def test_failed_publication_never_exposes_partial_message(self):
        with patch("notedrop.fs.os.link", side_effect=OSError(errno.ENOTSUP, "no links")):
            with self.assertRaisesRegex(Error, "safely publish"):
                self.send()
        self.assertEqual(list(self.messages.iterdir()), [])
        with patch("notedrop.fs.os.fsync", side_effect=OSError("write failed")):
            with self.assertRaises(Error):
                self.send()
        self.assertEqual(list(self.messages.iterdir()), [])

    def test_visible_final_file_is_complete(self):
        real_link = os.link
        observed = []

        def observe(src, dst, **kwargs):
            self.assertFalse((self.messages / dst).exists())
            data = json.loads((self.messages / src).read_text())
            self.assertEqual(data["body"], "x" * BODY_LIMIT)
            real_link(src, dst, **kwargs)
            observed.append(json.loads((self.messages / dst).read_text()))

        with patch("notedrop.fs.os.link", side_effect=observe):
            message = self.send("x" * BODY_LIMIT)
        self.assertEqual(observed, [message])

    def test_uncertain_durability_reports_published_id(self):
        real_fsync = os.fsync
        calls = 0

        def fsync(fd):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise OSError("directory sync failed")
            real_fsync(fd)

        with patch("notedrop.fs.os.fsync", side_effect=fsync):
            with self.assertRaisesRegex(Error, "Published .*inspect it before retrying"):
                self.send()
        self.assertEqual(len(self.store.scan(self.session).messages), 1)

    def test_concurrent_process_sends_preserve_every_message(self):
        env = {k: v for k, v in os.environ.items() if not k.startswith("NOTEDROP_")}
        env["NOTEDROP_STATE_HOME"] = str(self.store.state_home)

        def run(i):
            return subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "notedrop",
                    "--home",
                    str(self.store.home),
                    "--session",
                    self.session,
                    "--as",
                    "alice",
                    "send",
                    "bob",
                    str(i),
                ],
                cwd=REPO,
                env=env,
                text=True,
                capture_output=True,
                timeout=20,
            )

        with ThreadPoolExecutor(max_workers=8) as pool:
            runs = list(pool.map(run, range(24)))
        for result in runs:
            self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len({r.stdout.strip() for r in runs}), 24)
        self.assertEqual(
            {m["body"] for m in self.store.scan(self.session).messages}, {str(i) for i in range(24)}
        )

    def test_read_does_not_acknowledge(self):
        message = self.send()
        self.assertEqual(self.ids(), {message["id"]})
        self.assertEqual(self.ids(), {message["id"]})
        self.assertFalse(self.store.state_home.exists())
        self.store.ack(self.session, "bob", [message["id"]])
        self.store.ack(self.session, "bob", [message["id"]])
        self.assertEqual(self.ids(), set())
        self.assertEqual(self.ids(True), {message["id"]})

    def test_delayed_older_timestamp_is_unread(self):
        recent = self.send("Recent")
        self.store.ack(self.session, "bob", [recent["id"]])
        with patch("notedrop.store.time.time_ns", return_value=1000):
            old = self.send("Arrived late")
        self.assertEqual(self.ids(), {old["id"]})

    def test_broadcast_and_receipt_isolation(self):
        message = self.send(to="all")
        own_broadcast = self.send(sender="bob", to="all")
        other = self.send(to="carol")
        self.assertEqual(self.ids(), {message["id"]})
        self.store.ack(self.session, "bob", [message["id"]])
        self.assertIn(message["id"], self.ids(reader="carol"))
        with self.assertRaises(Error):
            self.store.ack(self.session, "bob", [other["id"]])
        with self.assertRaises(Error):
            self.store.ack(self.session, "bob", [own_broadcast["id"]])
        another_reader = Store(self.store.home, self.root / "other-state")
        self.assertIn(
            message["id"], {m["id"] for m in another_reader.inbox(self.session, "bob").messages}
        )

    def test_concurrent_acknowledgements_do_not_lose_receipts(self):
        messages = [self.send(str(i))["id"] for i in range(16)]
        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(lambda mid: self.store.ack(self.session, "bob", [mid]), messages * 2))
        self.assertEqual(self.ids(), set())

    def test_receipts_are_namespaced_by_root_and_session(self):
        message = self.send()
        self.store.ack(self.session, "bob", [message["id"]])
        peer = Store(self.root / "other-mail", self.store.state_home)
        shutil.copytree(self.store.home, peer.home, symlinks=True)
        self.assertEqual(len(peer.inbox(self.session, "bob").messages), 1)
        another = self.store.new("another")
        copied = dict(message, session=another)
        (self.store.session_path(another) / "messages" / f"{message['id']}.json").write_text(
            json.dumps(copied)
        )
        self.assertEqual(len(self.store.inbox(another, "bob").messages), 1)

    def test_reply_selects_explicit_parent_not_newest(self):
        first = self.send("Question one")
        self.send("Question two", sender="carol")
        reply, warnings = self.store.reply(self.session, "bob", first["id"], "Answer one")
        self.assertEqual(reply["to"], ["alice"])
        self.assertEqual(reply["thread"], first["thread"])
        self.assertEqual(reply["in_reply_to"], first["id"])
        self.assertEqual(warnings, [])
        self.assertIn(first["id"], self.ids())
        with self.assertRaises(Error):
            self.store.reply(self.session, "bob", uuid.uuid4().hex, "Missing")
        with self.assertRaises(Error):
            self.store.reply(self.session, "carol", first["id"], "Not mine")

    def test_utf8_size_and_blank_body(self):
        self.send("é" * (BODY_LIMIT // 2))
        for body in ("é" * (BODY_LIMIT // 2 + 1), "", " \n", "\ud800"):
            with self.subTest(body=repr(body[:20])), self.assertRaises(Error):
                self.send(body)

    def test_malformed_and_temporary_files_do_not_hide_valid_messages(self):
        good = self.send()
        (self.messages / "unfinished.tmp").write_text("not json")
        (self.messages / ".hidden.json").write_text("not json")
        broken = self.messages / "broken.json"
        broken.write_text("{")
        result = self.store.scan(self.session)
        self.assertEqual(result.messages, [good])
        self.assertEqual(len(result.warnings), 1)
        late = dict(good, id=uuid.uuid4().hex, body="Repaired by source")
        broken.write_text(json.dumps(late))
        self.assertEqual(self.ids(), {good["id"], late["id"]})

    def test_invalid_schemas_and_conflicting_ids(self):
        good = self.send()
        self.write_record(good, "copy (conflicted copy).json")
        self.assertEqual(self.store.scan(self.session).messages, [good])
        self.write_record(dict(good, body="different"), "conflict.json")
        result = self.store.scan(self.session)
        self.assertEqual(result.messages, [])
        self.assertTrue(any("Conflicting contents" in w for w in result.warnings))
        for index, (field, value) in enumerate(
            (
                ("v", True),
                ("ts", True),
                ("ts", -1),
                ("ts", 10**30),
                ("from", "ALICE"),
                ("id", "../x"),
                ("thread", "bad"),
                ("session", "wrong"),
                ("in_reply_to", 123),
                ("to", "bob"),
                ("to", []),
                ("to", ["all", "bob"]),
                ("to", ["bob", "bob"]),
                ("kind", "unknown"),
                ("subject", "line1\nline2"),
                ("refs", "not-a-list"),
                ("refs", ["bad\nref"]),
            )
        ):
            invalid = dict(good, id=uuid.uuid4().hex)
            invalid[field] = value
            self.write_record(invalid, f"invalid-{index}-{field}.json")
        self.assertGreaterEqual(len(self.store.scan(self.session).warnings), 18)

    def test_unbounded_or_ambiguous_json_is_rejected(self):
        self.send()
        (self.messages / "huge.json").write_bytes(b" " * (512 * 1024 + 1))
        (self.messages / "duplicate.json").write_text('{"v":1,"v":1}')
        (self.messages / "nan.json").write_text('{"ts":NaN}')
        (self.messages / "deep.json").write_text("[" * 2000 + "]" * 2000)
        (self.messages / "encoding.json").write_bytes(b"\xff")
        result = self.store.scan(self.session)
        self.assertEqual(len(result.messages), 1)
        self.assertEqual(len(result.warnings), 5)

    def test_read_symlink_and_fifo_are_not_followed(self):
        original = self.send()
        (self.messages / "link.json").symlink_to(self.messages / f"{original['id']}.json")
        os.mkfifo(self.messages / "pipe.json")
        result = self.store.scan(self.session)
        self.assertEqual(len(result.messages), 1)
        self.assertEqual(len(result.warnings), 2)

    def test_message_directory_symlink_is_rejected(self):
        outside = self.root / "outside"
        outside.mkdir()
        self.messages.rmdir()
        self.messages.symlink_to(outside, target_is_directory=True)
        with self.assertRaises(OSError):
            self.send()
        with self.assertRaises(OSError):
            self.store.scan(self.session)
        self.assertEqual(list(outside.iterdir()), [])

    def test_session_directory_and_metadata_symlinks_are_rejected(self):
        metadata = self.path / "session.json"
        outside = self.root / "metadata"
        metadata.rename(outside)
        metadata.symlink_to(outside)
        with self.assertRaises(OSError):
            self.store.metadata(self.session)
        metadata.unlink()
        outside.rename(metadata)
        destination = self.root / "moved-session"
        self.path.rename(destination)
        self.path.symlink_to(destination, target_is_directory=True)
        with self.assertRaises(OSError):
            self.store.scan(self.session)

    def test_receipt_symlink_does_not_hide_or_ack_message(self):
        message = self.send()
        receipt = self.store.state_home / self.store.root_id / self.session / "bob" / message["id"]
        receipt.parent.mkdir(parents=True)
        outside = self.root / "outside"
        outside.write_bytes(b"")
        receipt.symlink_to(outside)
        result = self.store.inbox(self.session, "bob")
        self.assertEqual(result.messages, [message])
        self.assertEqual(len(result.warnings), 1)
        with self.assertRaises(OSError):
            self.store.ack(self.session, "bob", [message["id"]])
        self.assertTrue(receipt.is_symlink())

    def test_incomplete_session_is_reported(self):
        (self.path / "session.json").unlink()
        records, warnings = self.store.sessions()
        self.assertEqual(records, [])
        self.assertEqual(len(warnings), 1)
        with self.assertRaises(FileNotFoundError):
            self.store.scan(self.session)

    def test_two_machine_shuffled_replication(self):
        peer = Store(self.root / "peer-mail", self.root / "peer-state")
        shutil.copytree(self.store.home, peer.home, symlinks=True)
        question = self.send("Question")
        peer_messages = peer.session_path(self.session) / "messages"
        shutil.copy2(self.messages / f"{question['id']}.json", peer_messages)
        reply, _ = peer.reply(self.session, "bob", question["id"], "Answer")
        peer.ack(self.session, "bob", [question["id"]])
        # The author's clock goes backwards while its next message is offline.
        with patch("notedrop.store.time.time_ns", return_value=1000):
            late = self.send("Late broadcast", to="all")
        note = peer.send(self.session, "bob", "all", "Peer finding")
        transfers = [(p, peer_messages) for p in self.messages.glob("*.json")]
        transfers += [(p, self.messages) for p in peer_messages.glob("*.json")]
        random.Random(42).shuffle(transfers)
        for source, destination in transfers:
            shutil.copy2(source, destination / source.name)
            shutil.copy2(source, destination / f"duplicate-{source.name}")
        self.assertEqual(self.store.scan(self.session).messages, peer.scan(self.session).messages)
        self.assertEqual(len(self.store.scan(self.session).messages), 4)
        self.assertEqual({m["id"] for m in peer.inbox(self.session, "bob").messages}, {late["id"]})
        self.assertIn(question["id"], self.ids())
        self.assertEqual(self.ids(reader="alice"), {reply["id"], note["id"]})
        # Parent absence on a third reader must not invalidate the reply.
        third = Store(self.root / "third-mail", self.root / "third-state")
        shutil.copytree(
            self.store.home, third.home, symlinks=True, ignore=shutil.ignore_patterns("messages")
        )
        third_messages = third.session_path(self.session) / "messages"
        third_messages.mkdir()
        shutil.copy2(peer_messages / f"{reply['id']}.json", third_messages)
        self.assertEqual(third.inbox(self.session, "alice").messages, [reply])
        self.assertEqual((third.session_path(self.session) / "AGENTS.md").read_text(), AGENT_GUIDE)

    def test_multi_recipient_routing_and_reply_all(self):
        group = self.send(
            "Coordinate API change",
            sender="alice",
            to=["bob", "carol"],
            kind="question",
            subject="API schema",
            refs=["src/api.py@abc123"],
        )
        self.assertEqual(uuid.UUID(group["id"]).version, 7)
        self.assertEqual(group["to"], ["bob", "carol"])
        self.assertEqual(group["kind"], "question")
        self.assertEqual(group["subject"], "API schema")
        self.assertEqual(group["refs"], ["src/api.py@abc123"])
        self.assertIn(group["id"], self.ids(reader="bob"))
        self.assertIn(group["id"], self.ids(reader="carol"))
        self.assertNotIn(group["id"], self.ids(reader="dave"))

        reply_all, _ = self.store.reply(
            self.session, "bob", group["id"], "Looks good to me", reply_all=True, kind="note"
        )
        self.assertEqual(reply_all["to"], ["alice", "carol"])
        self.assertIn(reply_all["id"], self.ids(reader="alice"))
        self.assertIn(reply_all["id"], self.ids(reader="carol"))
        self.assertNotIn(reply_all["id"], self.ids(reader="bob"))

        broadcast = self.send("Team announcement", sender="alice", to="all", kind="decision")
        b_reply, _ = self.store.reply(
            self.session, "bob", broadcast["id"], "Acknowledged by team", reply_all=True
        )
        self.assertEqual(b_reply["to"], ["all"])
        self.assertIn(b_reply["id"], self.ids(reader="carol"))
        self.assertEqual(
            self.store.inbox(self.session, "carol", direct_only=True).messages,
            [group, reply_all],
        )

        with self.assertRaises(Error):
            self.send("Bad mix", to=["all", "bob"])

    def test_wait_wakes_coalesces_burst_and_never_acks(self):
        # Timeout when empty.
        snap, timed_out = self.store.wait(self.session, "bob", timeout=0.15, interval=0.05)
        self.assertTrue(timed_out)
        self.assertEqual(snap.messages, [])

        # Wakes on matching message and coalesces a burst within settle window.
        def deliver_burst():
            time.sleep(0.08)
            self.send("FYI broadcast", sender="alice", to="all", kind="note")
            time.sleep(0.05)
            self.send("Urgent question 1", sender="alice", to="bob", kind="question")
            time.sleep(0.05)
            self.send("Urgent question 2", sender="carol", to="bob", kind="blocker")

        worker = threading.Thread(target=deliver_burst)
        worker.start()
        try:
            snap, timed_out = self.store.wait(
                self.session,
                "bob",
                timeout=3.0,
                interval=0.05,
                settle=0.15,
                kinds=["question", "blocker"],
            )
        finally:
            worker.join()
        self.assertFalse(timed_out)
        self.assertEqual(len(snap.messages), 2)
        self.assertEqual([m["kind"] for m in snap.messages], ["question", "blocker"])
        # Wait must never acknowledge or create receipt state.
        self.assertFalse(self.store.state_home.exists())

    def test_status_and_threads_compute_open_questions_and_highlights(self):
        q1 = self.send("First question?", sender="alice", to="bob", kind="question", subject="Q1")
        q2 = self.send("Blocked on CI", sender="carol", to="alice", kind="blocker", subject="CI")
        self.store.reply(self.session, "bob", q1["id"], "Answered", kind="decision")
        self.send("Patch ready", sender="bob", to="alice", kind="handoff", subject="PR #1")

        summaries, warnings = self.store.threads(self.session)
        self.assertEqual(warnings, [])
        self.assertEqual(len(summaries), 3)
        by_thread = {item["thread"]: item for item in summaries}
        self.assertEqual(by_thread[q1["thread"]]["open_questions"], 0)
        self.assertEqual(by_thread[q2["thread"]]["open_questions"], 1)

        digest, warnings = self.store.status(self.session, reader="alice")
        self.assertEqual(warnings, [])
        self.assertEqual(digest["message_count"], 4)
        self.assertEqual(digest["thread_count"], 3)
        self.assertEqual(digest["unread_count"], 3)
        self.assertEqual([item["id"] for item in digest["open_questions"]], [q2["id"]])
        self.assertEqual(
            {item["kind"] for item in digest["recent_highlights"]}, {"decision", "handoff"}
        )

    def test_artifacts_are_immutable_content_addressed_and_symlink_safe(self):
        src = self.root / "sample.diff"
        src.write_bytes(b"diff --git a/x b/x\n+hello\n")
        first = self.store.attach(self.session, src)
        second = self.store.attach(self.session, src)
        self.assertEqual(first, second)
        self.assertTrue(first["ref"].startswith("artifact:"))
        self.assertEqual(self.store.fetch_artifact(self.session, first["ref"]), src.read_bytes())

        items, warnings = self.store.artifacts(self.session)
        self.assertEqual(warnings, [])
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["name"], first["name"])

        # Symlink inside artifacts/ is diagnosed and refused.
        artifacts_dir = self.path / "artifacts"
        outside = self.root / "secret.txt"
        outside.write_text("do not read")
        bad_link = artifacts_dir / ("0" * 16 + "-link.txt")
        bad_link.symlink_to(outside)
        items, warnings = self.store.artifacts(self.session)
        self.assertEqual(len(items), 1)
        self.assertEqual(len(warnings), 1)
        with self.assertRaises(OSError):
            self.store.fetch_artifact(self.session, bad_link.name)
        with self.assertRaises(Error):
            self.store.fetch_artifact(self.session, "../session.json")

    def test_idempotent_key_retries_and_rejects_mismatched_reuse(self):
        first = self.send("Stable payload", sender="alice", to="bob", kind="handoff", key="req-1")
        retry = self.send("Stable payload", sender="alice", to="bob", kind="handoff", key="req-1")
        self.assertEqual(first, retry)
        self.assertEqual(len(self.store.scan(self.session).messages), 1)
        with self.assertRaisesRegex(Error, "Idempotency key"):
            self.send("Different payload", sender="alice", to="bob", kind="handoff", key="req-1")

        r1, _ = self.store.reply(self.session, "bob", first["id"], "Reply once", key="rep-1")
        r2, _ = self.store.reply(self.session, "bob", first["id"], "Reply once", key="rep-1")
        self.assertEqual(r1, r2)
        self.assertEqual(len(self.store.scan(self.session).messages), 2)

    def test_search_ack_matching_and_doctor(self):
        m1 = self.send(
            "Hit 429 rate limit",
            sender="alice",
            to="bob",
            kind="blocker",
            subject="Backoff tuning",
            refs=["src/retry.py@111"],
        )
        m2 = self.send("All green now", sender="alice", to="bob", kind="note", subject="Status")

        by_body = self.store.search(self.session, "RATE LIMIT")
        self.assertEqual([m["id"] for m in by_body.messages], [m1["id"]])
        by_ref = self.store.search(self.session, "retry.py")
        self.assertEqual([m["id"] for m in by_ref.messages], [m1["id"]])
        by_regex = self.store.search(self.session, r"\b429\b", regex=True)
        self.assertEqual([m["id"] for m in by_regex.messages], [m1["id"]])
        self.assertFalse(self.store.state_home.exists())

        acked, warnings = self.store.ack_matching(self.session, "bob", kinds=["note"])
        self.assertEqual(warnings, [])
        self.assertEqual(acked, [m2["id"]])
        self.assertEqual(self.ids(reader="bob"), {m1["id"]})

        healthy = self.store.doctor(session=self.session, reader="bob")
        self.assertTrue(healthy["ok"])
        self.assertEqual(healthy["message_count"], 2)
        self.assertEqual(healthy["unread_count"], 1)

        (self.messages / ".leftover.tmp").write_text("partial")
        (self.messages / "corrupt.json").write_text("{")
        unhealthy = self.store.doctor(session=self.session, reader="bob")
        self.assertFalse(unhealthy["ok"])
        self.assertEqual(unhealthy["tmp_files"], [".leftover.tmp"])
        self.assertEqual(len(unhealthy["issues"]), 1)

    def test_v1_messages_are_preserved_read_only_alongside_v2(self):
        legacy_id = uuid.uuid4().hex
        legacy = {
            "v": 1,
            "id": legacy_id,
            "session": self.session,
            "ts": 1767268800000,
            "from": "alice",
            "to": "all",
            "thread": legacy_id,
            "in_reply_to": None,
            "body": "Legacy v1 broadcast",
        }
        legacy_path = self.write_record(legacy)
        before_bytes = legacy_path.read_bytes()

        inbox = self.store.inbox(self.session, "bob")
        self.assertEqual(inbox.warnings, [])
        self.assertEqual(inbox.messages, [legacy])

        reply, warnings = self.store.reply(
            self.session, "bob", legacy_id, "v2 reply", reply_all=True, kind="decision"
        )
        self.assertEqual(warnings, [])
        self.assertEqual(reply["v"], 2)
        self.assertEqual(reply["to"], ["all"])
        self.assertEqual(legacy_path.read_bytes(), before_bytes)

        digest, warnings = self.store.status(self.session, reader="carol")
        self.assertEqual(warnings, [])
        self.assertEqual(digest["message_count"], 2)
        self.assertEqual(digest["unread_count"], 2)
        self.assertEqual(len(self.store.search(self.session, "Legacy").messages), 1)
        self.assertEqual(len(self.store.threads(self.session)[0]), 1)

    def test_wait_does_not_miss_write_during_initial_scan(self):
        real_inbox = self.store.inbox
        injected = False

        def racing_inbox(*args, **kwargs):
            nonlocal injected
            result = real_inbox(*args, **kwargs)
            if not injected:
                injected = True
                self.send("Arrived during initial scan", sender="alice", to="bob")
            return result

        started = time.monotonic()
        with patch.object(self.store, "inbox", side_effect=racing_inbox):
            snap, timed_out = self.store.wait(
                self.session, "bob", timeout=2.0, interval=0.05, settle=0.0
            )
        elapsed = time.monotonic() - started
        self.assertFalse(timed_out)
        self.assertLess(elapsed, 0.5)
        self.assertEqual(len(snap.messages), 1)
        self.assertEqual(snap.messages[0]["body"], "Arrived during initial scan")

    def test_idempotent_key_resolves_provider_renamed_file(self):
        first = self.send("Stable payload", sender="alice", to="bob", key="renamed-key")
        canonical = self.messages / f"{first['id']}.json"
        renamed = self.messages / "provider-copy.json"
        canonical.rename(renamed)

        with patch("notedrop.store.time.time_ns", return_value=(first["ts"] + 5000) * 1_000_000):
            retry = self.send("Stable payload", sender="alice", to="bob", key="renamed-key")
        self.assertEqual(retry, first)
        self.assertFalse(canonical.exists())
        snap = self.store.scan(self.session)
        self.assertEqual(snap.warnings, [])
        self.assertEqual(snap.messages, [first])

        with self.assertRaisesRegex(Error, "Idempotency key"):
            self.send("Changed payload", sender="alice", to="bob", key="renamed-key")

    def test_attach_rejects_fifo_without_blocking(self):
        fifo = self.root / "input.fifo"
        os.mkfifo(fifo)
        with self.assertRaisesRegex(Error, "regular file"):
            self.store.attach(self.session, fifo)

    def test_wait_enforces_deadline_under_continuous_directory_churn(self):
        stop = threading.Event()

        def churn():
            i = 0
            while not stop.is_set():
                # Valid messages to another peer keep changing the directory fingerprint.
                self.send(f"other-{i}", sender="alice", to="carol")
                i += 1
                time.sleep(0.01)

        worker = threading.Thread(target=churn)
        worker.start()
        try:
            start = time.monotonic()
            snap, timed_out = self.store.wait(
                self.session, "bob", timeout=0.12, interval=0.05, settle=0.0
            )
            elapsed = time.monotonic() - start
        finally:
            stop.set()
            worker.join()
        self.assertTrue(timed_out)
        self.assertEqual(snap.messages, [])
        self.assertLess(elapsed, 0.6)

    def test_same_millisecond_sends_preserve_monotonic_order(self):
        fixed_ns = 1_800_000_000_000 * 1_000_000
        with patch("notedrop.store.time.time_ns", return_value=fixed_ns):
            sent = [self.send(f"msg-{i}", sender="alice", to="bob") for i in range(12)]
        scanned = self.store.scan(self.session).messages
        self.assertEqual([m["id"] for m in scanned], [m["id"] for m in sent])
        self.assertEqual([m["body"] for m in scanned], [f"msg-{i}" for i in range(12)])

    def test_fetch_artifact_rejects_corrupted_or_truncated_content(self):
        src = self.root / "report.bin"
        src.write_bytes(b"complete artifact content")
        info = self.store.attach(self.session, src)
        artifact_path = self.path / "artifacts" / info["name"]
        artifact_path.write_bytes(b"truncated")
        with self.assertRaisesRegex(Error, "digest verification"):
            self.store.fetch_artifact(self.session, info["ref"])

    def test_wait_resumes_when_post_settle_rescan_is_empty(self):
        real_sleep = time.sleep
        first_msg = None
        acked_during_settle = False

        def intercept_sleep(seconds):
            nonlocal first_msg, acked_during_settle
            if first_msg is None:
                first_msg = self.send("Will be acked during settle", sender="alice", to="bob")
            elif not acked_during_settle and abs(seconds - 0.12) < 0.05:
                acked_during_settle = True
                self.store.ack(self.session, "bob", [first_msg["id"]])
            real_sleep(min(seconds, 0.02))

        with patch("notedrop.store.time.sleep", side_effect=intercept_sleep):
            snap, timed_out = self.store.wait(
                self.session, "bob", timeout=0.18, interval=0.05, settle=0.12
            )
        self.assertTrue(acked_during_settle)
        self.assertTrue(timed_out)
        self.assertEqual(snap.messages, [])

    def test_attach_sanitizes_leading_underscores_and_punctuation_basenames(self):
        for filename in ("__init__.py", "___", "...", "---", "日本語.txt", "a" * 100 + ".log"):
            with self.subTest(filename=filename):
                src = self.root / filename
                src.write_bytes(f"payload-{filename}".encode("utf-8"))
                info = self.store.attach(self.session, src)
                self.assertEqual(
                    self.store.fetch_artifact(self.session, info["ref"]),
                    src.read_bytes(),
                )

    def test_wait_checks_once_more_before_returning_timeout(self):
        real_sleep = time.sleep
        sent = None

        def send_during_final_sleep(seconds):
            nonlocal sent
            real_sleep(seconds)
            if sent is None:
                sent = self.send("Arrived during final sleep", sender="alice", to="bob")

        with patch("notedrop.store.time.sleep", side_effect=send_during_final_sleep):
            snap, timed_out = self.store.wait(
                self.session, "bob", timeout=0.05, interval=0.05, settle=0.0
            )
        self.assertFalse(timed_out)
        self.assertIsNotNone(sent)
        self.assertEqual([m["id"] for m in snap.messages], [sent["id"]])

    def test_newer_schema_version_reports_upgrade_hint(self):
        future = self.send("Future")
        future_rec = dict(future, v=3, id=uuid.uuid4().hex)
        self.write_record(future_rec)
        snap = self.store.scan(self.session)
        self.assertTrue(any("upgrade notedrop" in w for w in snap.warnings))

    def test_wait_wakes_on_new_unreadable_file_and_ignores_preexisting(self):
        # Pre-existing unreadable file must not wake wait or cause a re-wake loop.
        (self.messages / "preexisting-bad.json").write_text("{", encoding="utf-8")
        snap, timed_out = self.store.wait(
            self.session, "bob", timeout=0.12, interval=0.05, settle=0.05
        )
        self.assertTrue(timed_out)
        self.assertEqual(snap.messages, [])

        # Newly arriving unreadable file that persists across settle wakes wait with warnings.
        real_sleep = time.sleep
        dropped = False

        def drop_on_first_sleep(seconds):
            nonlocal dropped
            if not dropped:
                dropped = True
                (self.messages / "new-v3.json").write_text(
                    json.dumps({"v": 3, "id": "a" * 32}), encoding="utf-8"
                )
            real_sleep(min(seconds, 0.02))

        with patch("notedrop.store.time.sleep", side_effect=drop_on_first_sleep):
            snap, timed_out = self.store.wait(
                self.session, "bob", timeout=2.0, interval=0.05, settle=0.05
            )
        self.assertFalse(timed_out)
        self.assertEqual(snap.messages, [])
        self.assertTrue(any("upgrade notedrop" in w for w in snap.warnings))

        # Re-arming wait after that file exists does not re-wake on it.
        snap2, timed_out2 = self.store.wait(
            self.session, "bob", timeout=0.12, interval=0.05, settle=0.05
        )
        self.assertTrue(timed_out2)
        self.assertEqual(snap2.messages, [])

    def test_wait_rescans_when_valid_message_arrives_on_third_settle(self):
        real_sleep = time.sleep
        step = 0
        valid_msg = None

        def mutate_each_settle(seconds):
            nonlocal step, valid_msg
            step += 1
            if step == 1:
                (self.messages / "syncing.json").write_text("{", encoding="utf-8")
            elif step in (2, 3):
                (self.messages / "syncing.json").write_text("{" * step, encoding="utf-8")
            elif step == 4:
                valid_msg = self.send("Arrived on third settle", sender="alice", to="bob")
            real_sleep(min(seconds, 0.01))

        with patch("notedrop.store.time.sleep", side_effect=mutate_each_settle):
            snap, timed_out = self.store.wait(
                self.session, "bob", timeout=2.0, interval=0.05, settle=0.02
            )
        self.assertFalse(timed_out)
        self.assertIsNotNone(valid_msg)
        self.assertEqual([m["id"] for m in snap.messages], [valid_msg["id"]])

    def test_brief_scoping_no_ack_and_tight_max_bytes(self):
        with patch("notedrop.store.time.time_ns", return_value=1_700_000_000_000 * 1_000_000):
            q1 = self.send(
                "こんにちは世界🚀" * 100,
                sender="alice",
                to="bob",
                kind="question",
                subject="Multibyte question",
            )
        with patch("notedrop.store.time.time_ns", return_value=1_700_000_100_000 * 1_000_000):
            d1 = self.send(
                "Decision body",
                sender="alice",
                to="bob",
                kind="decision",
                subject="Old decision",
            )
        with patch("notedrop.store.time.time_ns", return_value=1_700_000_200_000 * 1_000_000):
            h1, _ = self.store.reply(
                self.session,
                "bob",
                q1["id"],
                "Handoff reply",
                kind="handoff",
                subject="Handoff",
            )
        src = self.root / "spec.txt"
        src.write_text("spec content", encoding="utf-8")
        self.store.attach(self.session, src)

        no_reader, warnings = self.store.brief(self.session)
        self.assertEqual(warnings, [])
        self.assertIsNone(no_reader["unread"])
        self.assertIsNone(no_reader["unread_count"])
        self.assertEqual(no_reader["message_count"], 3)
        self.assertEqual(no_reader["artifact_count"], 1)

        with_reader, warnings = self.store.brief(self.session, reader="bob")
        self.assertEqual(warnings, [])
        self.assertEqual(with_reader["unread_count"], 2)
        self.assertEqual([m["id"] for m in with_reader["unread"]], [q1["id"], d1["id"]])
        self.assertFalse(self.store.state_home.exists())

        scoped_thread, _ = self.store.brief(self.session, reader="bob", thread=q1["thread"])
        self.assertEqual(scoped_thread["message_count"], 2)
        self.assertEqual(scoped_thread["thread_count"], 1)
        self.assertEqual([m["id"] for m in scoped_thread["unread"]], [q1["id"]])
        self.assertEqual([m["id"] for m in scoped_thread["recent_highlights"]], [h1["id"]])

        scoped_since, _ = self.store.brief(self.session, since_ms=1_700_000_150_000)
        self.assertEqual([m["id"] for m in scoped_since["recent_highlights"]], [h1["id"]])
        self.assertEqual([t["thread"] for t in scoped_since["threads"]], [q1["thread"]])

        tight, _ = self.store.brief(self.session, reader="bob", max_bytes=512)
        self.assertTrue(tight["truncated"])
        encoded = json.dumps(tight, ensure_ascii=False).encode("utf-8") + b"\n"
        self.assertLessEqual(len(encoded), 512)
        encoded.decode("utf-8")

        for bad_max in (511, 100, 0, -1, True):
            with self.subTest(max_bytes=bad_max), self.assertRaises(Error):
                self.store.brief(self.session, max_bytes=bad_max)

    def test_send_and_reply_attachments_idempotency_and_no_orphans(self):
        file_a = self.root / "alpha.txt"
        file_b = self.root / "beta.bin"
        file_a.write_bytes(b"alpha-content\n")
        file_b.write_bytes(b"\x00\x01\x02beta")

        sent = self.send(
            "With attachments",
            sender="alice",
            to="bob",
            refs=["src/app.py@v1"],
            attachments=[file_a, file_b],
            key="attach-key-1",
        )
        artifacts_dir = self.path / "artifacts"
        self.assertEqual(len(sent["refs"]), 3)
        self.assertEqual(len(list(artifacts_dir.iterdir())), 2)
        self.assertEqual(
            self.store.fetch_artifact(self.session, sent["refs"][1]), b"alpha-content\n"
        )
        self.assertEqual(
            self.store.fetch_artifact(self.session, sent["refs"][2]), b"\x00\x01\x02beta"
        )

        # Idempotent retry with identical attachment returns same message and writes no duplicates.
        retry = self.send(
            "With attachments",
            sender="alice",
            to="bob",
            refs=["src/app.py@v1"],
            attachments=[file_a, file_b],
            key="attach-key-1",
        )
        self.assertEqual(retry, sent)
        self.assertEqual(len(list(artifacts_dir.iterdir())), 2)

        # Duplicate content across reply deduplicates stored artifact file.
        copy_a = self.root / "alpha-copy" / "alpha.txt"
        copy_a.parent.mkdir()
        copy_a.write_bytes(b"alpha-content\n")
        reply, _ = self.store.reply(
            self.session,
            "bob",
            sent["id"],
            "Reply with same file",
            attachments=[copy_a],
            key="reply-attach-1",
        )
        self.assertEqual(reply["refs"], [sent["refs"][1]])
        self.assertEqual(len(list(artifacts_dir.iterdir())), 2)

        # Key conflict with modified attachment leaves zero new orphan artifacts.
        modified = self.root / "modified.txt"
        modified.write_bytes(b"changed-content\n")
        before_artifacts = {p.name for p in artifacts_dir.iterdir()}
        with self.assertRaisesRegex(Error, "Idempotency key"):
            self.send(
                "With attachments",
                sender="alice",
                to="bob",
                refs=["src/app.py@v1"],
                attachments=[modified, file_b],
                key="attach-key-1",
            )
        self.assertEqual({p.name for p in artifacts_dir.iterdir()}, before_artifacts)

        # Failing 2nd attachment leaves zero orphan artifacts for the 1st attachment.
        fresh_first = self.root / "fresh-first.txt"
        fresh_first.write_bytes(b"brand-new-first-payload")
        missing = self.root / "does-not-exist.txt"
        with self.assertRaises(Error):
            self.send("Fail second", attachments=[fresh_first, missing])
        self.assertEqual({p.name for p in artifacts_dir.iterdir()}, before_artifacts)

        # FIFO attachment rejects without blocking and writes no artifact.
        fifo = self.root / "pipe.dat"
        os.mkfifo(fifo)
        with self.assertRaisesRegex(Error, "regular file"):
            self.send("Fail fifo", attachments=[fresh_first, fifo])
        self.assertEqual({p.name for p in artifacts_dir.iterdir()}, before_artifacts)

        # REF_LIMIT_COUNT overflow rejects before writing any artifact.
        refs = [f"doc/{i}@1" for i in range(REF_LIMIT_COUNT)]
        with self.assertRaisesRegex(Error, f"At most {REF_LIMIT_COUNT} refs"):
            self.send("Too many refs", refs=refs, attachments=[fresh_first])
        self.assertEqual({p.name for p in artifacts_dir.iterdir()}, before_artifacts)

    def test_sessions_sorted_by_created_even_with_same_minute_names(self):
        with patch("notedrop.store.datetime") as mock_dt:
            mock_dt.now.return_value.__format__ = lambda _self, _fmt: "20260101-1200"
            with patch("notedrop.store.time.time_ns", return_value=2_000_000_000_000 * 1_000_000):
                zeta = self.store.new("zeta", "Created later")
            with patch("notedrop.store.time.time_ns", return_value=1_000_000_000_000 * 1_000_000):
                alpha = self.store.new("alpha", "Created earlier")
        records, warnings = self.store.sessions()
        self.assertEqual(warnings, [])
        names = [r["name"] for r in records]
        self.assertLess(names.index(alpha), names.index(zeta))

    def test_doctor_reports_artifact_tmp_files_and_missing_artifacts_fetch(self):
        with self.assertRaisesRegex(Error, "Artifact not found"):
            self.store.fetch_artifact(self.session, f"{'0' * 16}-missing.txt")
        artifacts_dir = self.path / "artifacts"
        artifacts_dir.mkdir()
        (artifacts_dir / ".pending.tmp").write_bytes(b"partial")
        report = self.store.doctor(session=self.session, reader="bob")
        self.assertTrue(report["ok"])
        self.assertEqual(report["tmp_files"], ["artifacts/.pending.tmp"])

    def test_new_rejects_surrogate_goal_without_creating_session(self):
        before = set(os.listdir(self.store.home / "sessions"))
        with self.assertRaisesRegex(Error, "valid UTF-8"):
            self.store.new("surrogate-goal", "\ud800")
        self.assertEqual(set(os.listdir(self.store.home / "sessions")), before)

    def test_single_scan_for_status_doctor_brief_and_reply_with_key(self):
        msg = self.send("Question", sender="alice", to="bob", kind="question")
        with patch.object(self.store, "scan", wraps=self.store.scan) as scan_mock:
            self.store.status(self.session, reader="bob")
            self.assertEqual(scan_mock.call_count, 1)

            scan_mock.reset_mock()
            self.store.doctor(session=self.session, reader="bob")
            self.assertEqual(scan_mock.call_count, 1)

            scan_mock.reset_mock()
            self.store.brief(self.session, reader="bob")
            self.assertEqual(scan_mock.call_count, 1)

            scan_mock.reset_mock()
            r1, _ = self.store.reply(self.session, "bob", msg["id"], "Reply once", key="rep-1")
            self.assertEqual(scan_mock.call_count, 1)

            scan_mock.reset_mock()
            r2, _ = self.store.reply(self.session, "bob", msg["id"], "Reply once", key="rep-1")
            self.assertEqual(scan_mock.call_count, 1)
            self.assertEqual(r1, r2)

    def test_inbox_and_search_tail_and_since(self):
        with patch("notedrop.store.time.time_ns", return_value=1_700_000_000_000 * 1_000_000):
            m1 = self.send("match one", sender="alice", to="bob")
        with patch("notedrop.store.time.time_ns", return_value=1_700_000_100_000 * 1_000_000):
            m2 = self.send("match two", sender="alice", to="bob")
        with patch("notedrop.store.time.time_ns", return_value=1_700_000_200_000 * 1_000_000):
            m3 = self.send("match three", sender="alice", to="bob")

        self.store.ack(self.session, "bob", [m3["id"]])
        self.assertEqual(
            [m["id"] for m in self.store.inbox(self.session, "bob").messages],
            [m1["id"], m2["id"]],
        )
        # Tail applies after unread filtering, so tail=1 returns m2, not empty.
        unread_tail = self.store.inbox(self.session, "bob", tail=1)
        self.assertEqual([m["id"] for m in unread_tail.messages], [m2["id"]])
        self.assertEqual(self.store.inbox(self.session, "bob", tail=0).messages, [])
        since_unread = self.store.inbox(self.session, "bob", since_ms=1_700_000_050_000)
        self.assertEqual([m["id"] for m in since_unread.messages], [m2["id"]])
        with self.assertRaises(Error):
            self.store.inbox(self.session, "bob", tail=-1)

        searched = self.store.search(self.session, "match", tail=2)
        self.assertEqual([m["id"] for m in searched.messages], [m2["id"], m3["id"]])
        self.assertEqual(self.store.search(self.session, "match", tail=0).messages, [])
        with self.assertRaises(Error):
            self.store.search(self.session, "match", tail=-1)


class RepositoryTest(unittest.TestCase):
    def test_example_has_no_symlinks_and_valid_guide(self):
        self.assertFalse((REPO / "CLAUDE.md").exists())
        self.assertFalse((REPO / "CLAUDE.md").is_symlink())
        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary) / "home"
            (home / "sessions").mkdir(parents=True)
            examples = list((REPO / "sessions" / "examples").glob("20*"))
            self.assertEqual(len(examples), 1)
            example = examples[0]
            self.assertFalse((example / "CLAUDE.md").exists())
            shutil.copytree(example, home / "sessions" / example.name)
            store = Store(home, Path(temporary) / "state")
            result = store.scan(example.name)
            self.assertGreaterEqual(len(result.messages), 4)
            self.assertEqual(result.warnings, [])
            self.assertEqual(
                (store.session_path(example.name) / "AGENTS.md").read_text(), AGENT_GUIDE
            )

    def test_gitignore_keeps_examples_and_ignores_real_traffic(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            shutil.copy2(REPO / ".gitignore", root / ".gitignore")
            subprocess.run(["git", "init", "-q", str(root)], check=True, capture_output=True)
            paths = [
                "sessions/private-job/messages/a.json",
                "sessions/README.md",
                "sessions/examples/demo/messages/a.json",
                "sessions/examples/demo/CLAUDE.md",
                ".active-session",
                ".notedrop-alias",
                ".notedrop/sessions/job/message.json",
                ".notedrop-state/ack.json",
                "exports/conversation.md",
                "conversation.md",
                ".env",
                ".env.local",
                ".envrc",
                ".env.example",
                "docs/protocol.md",
            ]
            result = subprocess.run(
                ["git", "-C", str(root), "check-ignore", "--stdin"],
                input="\n".join(paths) + "\n",
                text=True,
                capture_output=True,
                check=True,
            )
            self.assertEqual(set(result.stdout.splitlines()), {paths[0], *paths[4:13]})


if __name__ == "__main__":
    unittest.main()
