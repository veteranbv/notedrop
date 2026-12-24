import errno
import hashlib
import json
import os
import random
import secrets
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from notedrop import fs
from notedrop.instructions import AGENT_GUIDE
from notedrop.store import (
    ARTIFACT_LIMIT,
    BODY_LIMIT,
    MAX_TIMESTAMP_MS,
    REF_LIMIT_COUNT,
    REGEX_PATTERN_LIMIT,
    Error,
    Snapshot,
    Store,
    deterministic_key_id,
    uuid7_hex,
)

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
        with (
            patch("notedrop.fs.os.link", side_effect=OSError(errno.ENOTSUP, "no links")),
            self.assertRaisesRegex(Error, "safely publish"),
        ):
            self.send()
        self.assertEqual(list(self.messages.iterdir()), [])
        with (
            patch("notedrop.fs.os.fsync", side_effect=OSError("write failed")),
            self.assertRaises(Error),
        ):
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

        with (
            patch("notedrop.fs.os.fsync", side_effect=fsync),
            self.assertRaisesRegex(Error, "Published .*inspect it before retrying"),
        ):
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

    def test_folder_named_like_a_message_is_the_same_warning_every_time(self):
        self.send()
        (self.messages / "folder.json").mkdir()
        before = len(os.listdir("/dev/fd"))
        scans = [self.store.scan(self.session) for _ in range(3)]
        self.assertEqual(len(os.listdir("/dev/fd")), before)
        for result in scans:
            self.assertEqual(len(result.messages), 1)
            self.assertEqual(result.warnings, scans[0].warnings)
        self.assertIn("Not a regular file", scans[0].warnings[0])

    def test_wait_reads_once_per_change_beside_a_folder_named_like_a_message(self):
        (self.messages / "folder.json").mkdir()
        sleep, sent = time.sleep, []

        def send_once(seconds):
            if not sent:
                sent.append(self.send(to="carol"))
            sleep(seconds)

        with (
            patch("notedrop.store.time.sleep", side_effect=send_once),
            patch.object(self.store, "inbox", wraps=self.store.inbox) as inbox,
        ):
            result, timed_out = self.store.wait(
                self.session, "bob", timeout=1, interval=0.05, settle=0.05
            )
        self.assertTrue(timed_out)
        self.assertEqual((len(sent), result.messages), (1, []))
        # At the start, for the message to carol, and at the timeout.
        self.assertEqual(inbox.call_count, 3)

    def test_unusable_pattern_or_home_is_an_error_not_a_crash(self):
        with self.assertRaisesRegex(Error, "Invalid regular expression"):
            self.store.search(self.session, "a{99999999999999}", regex=True)
        with self.assertRaisesRegex(Error, "Could not resolve ~nosuchuser"):
            Store("~nosuchuser/mail", self.root / "state")
        loop = self.root / "loop"
        loop.symlink_to(loop)
        with self.assertRaises((Error, OSError)):
            Store(loop, self.root / "state").new("loop", "Goal")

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
        self.assertFalse(
            (self.store.state_home / self.store.root_id / self.session / "bob").exists()
        )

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
            self.session, "bob", legacy_id, "v3 reply", reply_all=True, kind="decision"
        )
        self.assertEqual(warnings, [])
        self.assertEqual(reply["v"], 3)
        self.assertEqual(reply["meta"], {})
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
        # The id generator remembers the last time it used. Restore it with the clock.
        with (
            patch("notedrop.store.time.time_ns", return_value=fixed_ns),
            patch("notedrop.store._UUID7_LAST_TS", -1),
            patch("notedrop.store._UUID7_LAST_SEQ", 0),
        ):
            sent = [self.send(f"msg-{i}", sender="alice", to="bob") for i in range(12)]
        scanned = self.store.scan(self.session).messages
        self.assertEqual([m["id"] for m in scanned], [m["id"] for m in sent])
        self.assertEqual([m["body"] for m in scanned], [f"msg-{i}" for i in range(12)])

    def test_fixed_clock_test_leaves_later_ids_in_order(self):
        # With the last-used time left in the future, every later id in the process is unordered.
        now_ms = 1_700_000_000_000
        with (
            patch("notedrop.store.time.time_ns", return_value=now_ms * 1_000_000),
            patch("notedrop.store._UUID7_LAST_TS", now_ms),
            patch("notedrop.store._UUID7_LAST_SEQ", 3000),
        ):
            ids = [uuid7_hex()]
            result = unittest.TestResult()
            MailboxTest("test_same_millisecond_sends_preserve_monotonic_order").run(result)
            self.assertTrue(result.wasSuccessful(), result.failures + result.errors)
            ids += [uuid7_hex() for _ in range(100)]
        self.assertEqual(ids, sorted(ids))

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
                src.write_bytes(f"payload-{filename}".encode())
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
        future_rec = dict(future, v=4, id=uuid.uuid4().hex)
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
                (self.messages / "new-v4.json").write_text(
                    json.dumps({"v": 4, "id": "a" * 32}), encoding="utf-8"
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
            mock_dt.now.return_value.astimezone.return_value.__format__ = (
                lambda _self, _fmt: "20260101-1200"
            )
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

    def test_publish_preserves_primary_exceptions_and_closes_fd_on_fdopen_error(self):
        pub_dir = self.root / "pub-edge"
        pub_dir.mkdir()
        (pub_dir / "taken.json").write_text("{}", encoding="utf-8")
        fd = os.open(pub_dir, os.O_RDONLY | os.O_DIRECTORY)
        try:
            # FileExistsError must not be masked by a cleanup unlink error.
            with (
                patch("notedrop.fs.os.unlink", side_effect=OSError(errno.EIO, "unlink failed")),
                self.assertRaises(FileExistsError),
            ):
                fs.publish(fd, "taken.json", b"{}")

            # Post-publish durability error must not be masked by a cleanup unlink error.
            real_fsync = os.fsync
            calls = 0

            def fail_dir_fsync(target_fd):
                nonlocal calls
                calls += 1
                if calls == 2:
                    raise OSError(errno.EIO, "dir fsync failed")
                real_fsync(target_fd)

            with (
                patch("notedrop.fs.os.fsync", side_effect=fail_dir_fsync),
                patch("notedrop.fs.os.unlink", side_effect=OSError(errno.EIO, "unlink failed")),
                self.assertRaisesRegex(Error, "Published .*durability confirmation failed"),
            ):
                fs.publish(fd, "durability.json", b"{}")

            # Cleanup failure with no primary error reports published=True, link_attempted=True.
            with (
                patch("notedrop.fs.os.unlink", side_effect=OSError(errno.EIO, "unlink failed")),
                self.assertRaisesRegex(Error, "published=True, link_attempted=True"),
            ):
                fs.publish(fd, "cleanup-only.json", b"{}")

            # Failure in os.fdopen closes raw fd and removes temp file cleanly.
            closed_fds: list[int] = []
            real_close = os.close

            def track_close(target_fd):
                closed_fds.append(target_fd)
                return real_close(target_fd)

            before_names = set(os.listdir(pub_dir))
            with (
                patch("notedrop.fs.os.fdopen", side_effect=OSError(errno.ENOMEM, "fdopen fail")),
                patch("notedrop.fs.os.close", side_effect=track_close),
                self.assertRaisesRegex(Error, "Could not safely publish"),
            ):
                fs.publish(fd, "fdopen-fail.json", b"{}")
            self.assertTrue(closed_fds)
            self.assertEqual(set(os.listdir(pub_dir)), before_names)
        finally:
            os.close(fd)

    def test_write_output_file_atomic_no_hardlink_clobber_and_clean_nonreg_errors(self):
        out_dir = self.root / "out-atomic"
        out_dir.mkdir()
        orig = out_dir / "orig.txt"
        orig.write_bytes(b"keep-original-bytes")
        os.chmod(orig, 0o644)
        hardlink = out_dir / "hardlink.txt"
        os.link(orig, hardlink)

        # force=True atomically replaces with a fresh 0o600 inode; hardlinked target is intact.
        fs.write_output_file(hardlink, b"new-payload", force=True)
        self.assertEqual(orig.read_bytes(), b"keep-original-bytes")
        self.assertEqual(hardlink.read_bytes(), b"new-payload")
        self.assertEqual(stat.S_IMODE(os.stat(hardlink).st_mode), 0o600)
        self.assertNotEqual(os.stat(orig).st_ino, os.stat(hardlink).st_ino)

        # Failure during force=True write leaves original file intact and no .tmp files.
        with (
            patch("notedrop.fs.os.fsync", side_effect=OSError(errno.ENOSPC, "disk full")),
            self.assertRaises(OSError),
        ):
            fs.write_output_file(hardlink, b"partial-fail", force=True)
        self.assertEqual(hardlink.read_bytes(), b"new-payload")
        self.assertFalse(any(p.name.endswith(".tmp") for p in out_dir.iterdir()))

        # Failure during force=False write leaves no partial output file and no .tmp files.
        fresh = out_dir / "fresh.txt"
        with (
            patch("notedrop.fs.os.fsync", side_effect=OSError(errno.ENOSPC, "disk full")),
            self.assertRaises(OSError),
        ):
            fs.write_output_file(fresh, b"partial-fail", force=False)
        self.assertFalse(fresh.exists())
        self.assertFalse(any(p.name.endswith(".tmp") for p in out_dir.iterdir()))

        # Non-regular targets (symlink, broken symlink, FIFO, directory) never suggest --force.
        sym = out_dir / "sym.txt"
        sym.symlink_to(orig)
        broken_sym = out_dir / "broken.txt"
        broken_sym.symlink_to(out_dir / "missing-target.txt")
        fifo = out_dir / "pipe.fifo"
        os.mkfifo(fifo)
        subdir = out_dir / "subdir"
        subdir.mkdir()

        for target in (sym, broken_sym, fifo, subdir):
            for force_flag in (False, True):
                with self.subTest(target=target.name, force=force_flag):
                    with self.assertRaises(Error) as ctx:
                        fs.write_output_file(target, b"x", force=force_flag)
                    self.assertIn("not a regular file", str(ctx.exception))
                    self.assertNotIn("--force", str(ctx.exception))
        self.assertEqual(orig.read_bytes(), b"keep-original-bytes")

    def test_read_regular_file_and_attach_refuse_symlinks(self):
        secret = self.root / "secret.txt"
        secret.write_bytes(b"sensitive-content")
        link = self.root / "link-to-secret.txt"
        link.symlink_to(secret)
        with self.assertRaisesRegex(Error, "symlink"):
            fs.read_regular_file(link, 1024)
        with self.assertRaisesRegex(Error, "symlink"):
            self.store.attach(self.session, link)
        with self.assertRaisesRegex(Error, "symlink"):
            self.send("Try symlink attach", attachments=[link])
        self.assertFalse((self.path / "artifacts").exists())

    def test_directory_create_uses_0700_parents_and_fsyncs_mkdir(self):
        nested_root = self.root / "p1" / "p2" / "p3"
        fsync_calls = 0
        real_fsync = os.fsync

        def count_fsync(target_fd):
            nonlocal fsync_calls
            fsync_calls += 1
            return real_fsync(target_fd)

        with (
            patch("notedrop.fs.os.fsync", side_effect=count_fsync),
            fs.directory(nested_root, "child", create=True),
        ):
            pass

        for path in (
            self.root / "p1",
            self.root / "p1" / "p2",
            nested_root,
            nested_root / "child",
        ):
            self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o700)
        # Three missing root ancestors + one child dir = 4 parent directory fsyncs.
        self.assertEqual(fsync_calls, 4)

    def test_dir_fingerprint_tracks_mode_and_ctime(self):
        fp_dir = self.root / "fp-mode"
        fp_dir.mkdir()
        target = fp_dir / "msg.json"
        target.write_text("{}", encoding="utf-8")
        os.chmod(target, 0o000)
        fd = os.open(fp_dir, os.O_RDONLY | os.O_DIRECTORY)
        try:
            before = fs.dir_fingerprint(fd, ".json")
            os.chmod(target, 0o600)
            after = fs.dir_fingerprint(fd, ".json")
        finally:
            os.close(fd)
        self.assertNotEqual(before, after)
        entry = next(iter(after))
        self.assertEqual(len(entry), 6)

    def test_paths_overlap_reverse_case_and_normalization_and_root_id(self):
        # Reverse containment (home inside state_home) must be rejected.
        with self.assertRaises(Error):
            Store(self.root / "outer-state" / "mail", self.root / "outer-state")
        # Equal paths must be rejected.
        with self.assertRaises(Error):
            Store(self.store.home, self.store.home)
        # Sibling prefix must be allowed.
        sibling = Store(self.root / "mail", self.root / "mail2")
        self.assertFalse(fs.paths_overlap(sibling.home, sibling.state_home))

        # On case-insensitive volumes (macOS APFS), case variants overlap and share root_id.
        cap_dir = self.root / "CaseMail"
        cap_dir.mkdir()
        low_dir = self.root / "casemail"
        if low_dir.exists() and os.path.samefile(cap_dir, low_dir):
            with self.assertRaises(Error):
                Store(cap_dir, low_dir / "state")
            with self.assertRaises(Error):
                Store(self.root / "FutureMail", self.root / "futuremail" / "state")
            s1 = Store(cap_dir, self.root / "s1")
            s2 = Store(low_dir, self.root / "s2")
            self.assertEqual(s1.home, s2.home)
            self.assertEqual(s1.root_id, s2.root_id)

            nfc_dir = self.root / unicodedata.normalize("NFC", "café-mail")
            nfd_dir = self.root / unicodedata.normalize("NFD", "café-mail")
            nfc_dir.mkdir()
            if nfd_dir.exists() and os.path.samefile(nfc_dir, nfd_dir):
                with self.assertRaises(Error):
                    Store(nfc_dir, nfd_dir / "state")
                sn1 = Store(nfc_dir, self.root / "sn1")
                sn2 = Store(nfd_dir, self.root / "sn2")
                self.assertEqual(sn1.root_id, sn2.root_id)

        # Post-init symlink swap redirecting state_home into home is caught by doctor() and ack().
        post_home = self.root / "post-mail"
        post_state_parent = self.root / "post-state-parent"
        post_store = Store(post_home, post_state_parent / "state")
        post_sess = post_store.new("post-overlap", "test")
        msg = post_store.send(post_sess, "alice", "bob", "hi")
        post_state_parent.symlink_to(post_home, target_is_directory=True)
        doc = post_store.doctor(session=post_sess, reader="bob")
        self.assertFalse(doc["state_outside_home"])
        self.assertFalse(doc["ok"])
        self.assertTrue(any("overlaps" in issue for issue in doc["issues"]))
        with self.assertRaisesRegex(Error, "NOTEDROP_STATE_HOME"):
            post_store.ack(post_sess, "bob", [msg["id"]])

    def test_wait_validation_and_messages_fingerprint_session_check(self):
        for bad_timeout in (float("nan"), float("inf"), float("-inf"), -1, True):
            with self.subTest(timeout=bad_timeout), self.assertRaises(Error):
                self.store.wait(self.session, "bob", timeout=bad_timeout)
        for bad_interval in (float("nan"), float("inf"), 0.01, 61.0, False):
            with self.subTest(interval=bad_interval), self.assertRaises(Error):
                self.store.wait(self.session, "bob", interval=bad_interval)
        for bad_settle in (float("nan"), float("inf"), -0.1, 31.0, True):
            with self.subTest(settle=bad_settle), self.assertRaises(Error):
                self.store.wait(self.session, "bob", settle=bad_settle)
        with self.assertRaisesRegex(Error, "Invalid session name"):
            self.store.messages_fingerprint("not-a-session")

    def test_wait_does_not_swallow_conflict_or_corruption_during_settle(self):
        real_sleep = time.sleep
        sent_msg = None
        injected = False

        def inject_conflict(seconds):
            nonlocal sent_msg, injected
            if sent_msg is None:
                sent_msg = self.send("Original for settle conflict")
            elif not injected:
                injected = True
                self.write_record(dict(sent_msg, body="Conflicting copy"), "conflict.json")
            real_sleep(min(seconds, 0.01))

        with patch("notedrop.store.time.sleep", side_effect=inject_conflict):
            snap, timed_out = self.store.wait(
                self.session, "bob", timeout=1.0, interval=0.05, settle=0.05
            )
        self.assertFalse(timed_out)
        self.assertEqual(snap.messages, [])
        self.assertTrue(any("Conflicting contents" in w for w in snap.warnings))

        # Also test concurrent ack + brand-new corrupt file arriving during Branch A settle.
        sess2 = self.store.new("settle-ack-bad", "test")
        msgs2 = self.store.session_path(sess2) / "messages"
        m2 = None
        acked_and_corrupted = False

        def ack_and_corrupt(seconds):
            nonlocal m2, acked_and_corrupted
            if m2 is None:
                m2 = self.store.send(sess2, "alice", "bob", "Will be acked")
            elif not acked_and_corrupted:
                acked_and_corrupted = True
                self.store.ack(sess2, "bob", [m2["id"]])
                (msgs2 / "late-corrupt.json").write_text("{", encoding="utf-8")
            real_sleep(min(seconds, 0.01))

        with patch("notedrop.store.time.sleep", side_effect=ack_and_corrupt):
            snap2, timed_out2 = self.store.wait(
                sess2, "bob", timeout=1.0, interval=0.05, settle=0.05
            )
        self.assertFalse(timed_out2)
        self.assertEqual(snap2.messages, [])
        self.assertTrue(any("late-corrupt.json" in w for w in snap2.warnings))

    def test_wait_unrelated_churn_truncated_settle_warning_prune_and_pacing(self):
        real_sleep = time.sleep

        # F-8a: unchanged bad.json wakes with exit 3 even under continuous unrelated traffic.
        sess_a = self.store.new("wait-f8a", "test")
        msgs_a = self.store.session_path(sess_a) / "messages"
        step_a = 0

        def sleep_f8a(seconds):
            nonlocal step_a
            step_a += 1
            if step_a == 1:
                (msgs_a / "bad.json").write_text("{", encoding="utf-8")
            else:
                self.store.send(sess_a, "alice", "carol", f"unrelated-{step_a}")
            real_sleep(min(seconds, 0.01))

        with patch("notedrop.store.time.sleep", side_effect=sleep_f8a):
            snap_a, timed_out_a = self.store.wait(
                sess_a, "bob", timeout=1.0, interval=0.05, settle=0.04
            )
        self.assertFalse(timed_out_a)
        self.assertEqual(snap_a.messages, [])
        self.assertTrue(any("bad.json" in w for w in snap_a.warnings))

        # F-8b: warning arriving with remaining < settle_window times out cleanly (exit 4).
        sess_b = self.store.new("wait-f8b", "test")
        msgs_b = self.store.session_path(sess_b) / "messages"
        dropped_b = False

        def sleep_f8b(seconds):
            nonlocal dropped_b
            if not dropped_b:
                dropped_b = True
                real_sleep(0.08)
                (msgs_b / "partial.json").write_text("{", encoding="utf-8")
            else:
                real_sleep(seconds)

        with patch("notedrop.store.time.sleep", side_effect=sleep_f8b):
            snap_b, timed_out_b = self.store.wait(
                sess_b, "bob", timeout=0.12, interval=0.05, settle=0.5
            )
        self.assertTrue(timed_out_b)
        self.assertEqual(snap_b.messages, [])

        # F-8c: resolved-then-recurred warning wakes cleanly because known_warnings is pruned.
        sess_c = self.store.new("wait-f8c", "test")
        msgs_c = self.store.session_path(sess_c) / "messages"
        bad_c = msgs_c / "bad.json"
        bad_c.write_text("{", encoding="utf-8")
        step_c = 0

        def sleep_f8c(seconds):
            nonlocal step_c
            step_c += 1
            if step_c == 1:
                bad_c.unlink()
            elif step_c == 2:
                bad_c.write_text("{", encoding="utf-8")
            real_sleep(min(seconds, 0.01))

        with patch("notedrop.store.time.sleep", side_effect=sleep_f8c):
            snap_c, timed_out_c = self.store.wait(
                sess_c, "bob", timeout=1.0, interval=0.05, settle=0.02
            )
        self.assertFalse(timed_out_c)
        self.assertEqual(snap_c.messages, [])
        self.assertTrue(any("bad.json" in w for w in snap_c.warnings))

        # F-17 / SEC-12: continuous unrelated churn is paced by interval (no 0ms CPU spin).
        sess_p = self.store.new("wait-pace", "test")
        scan_count = 0
        real_scan = self.store.scan

        def count_scan(s):
            nonlocal scan_count
            scan_count += 1
            self.store.send(s, "alice", "carol", f"churn-{scan_count}")
            return real_scan(s)

        with patch.object(self.store, "scan", side_effect=count_scan):
            snap_p, timed_out_p = self.store.wait(
                sess_p, "bob", timeout=0.14, interval=0.05, settle=0.0
            )
        self.assertTrue(timed_out_p)
        self.assertEqual(snap_p.messages, [])
        self.assertLessEqual(scan_count, 8)

    def test_cross_version_key_retry_requires_empty_meta(self):
        record = self.send(key="same")
        legacy = dict(record, v=2, ts=record["ts"] - 1)
        del legacy["meta"]
        for name in ("000-copy.json", "zzz-copy.json"):
            path = self.write_record(legacy, name)
            snap = self.store.scan(self.session)
            self.assertEqual(snap.messages, [legacy])
            self.assertFalse(snap.warnings)
            self.assertEqual(self.send(key="same"), legacy)
            self.assertEqual(json.loads(path.read_text()), legacy)
        self.write_record(dict(record, meta={"phase": "new"}), "changed.json")
        self.assertIn(record["id"], self.store.scan(self.session).conflicts)

    def test_ack_racing_creator_and_partial_failure(self):
        first, second = self.send()["id"], self.send("next")["id"]
        receipts = self.store.state_home / self.store.root_id / self.session / "bob"
        receipts.mkdir(parents=True)

        def race(fd, name):
            (receipts / name).write_bytes(b"" if name == first else b"invalid")
            fs.touch_exclusive(fd, name)

        with (
            patch("notedrop.store.touch_exclusive", side_effect=race),
            patch("notedrop.store.os.fsync", wraps=os.fsync) as sync,
        ):
            self.store.ack(self.session, "bob", [first])
            sync.assert_called_once()
            (receipts / first).unlink()
            with self.assertRaises(Error) as caught:
                self.store.ack(self.session, "bob", [first, second])
            self.assertEqual(sync.call_count, 2)
            self.assertIn(first, caught.exception.__notes__[0])
            self.assertNotIn(second, caught.exception.__notes__[0])

    def test_publish_temp_collision_preserves_other_writer(self):
        name = "." + "a" * 32 + ".tmp"
        temp = self.messages / name
        temp.write_bytes(b"other")
        with (
            fs.directory(self.messages) as fd,
            patch("notedrop.fs.secrets.token_hex", return_value="a" * 32),
            self.assertRaises(Error),
        ):
            fs.publish(fd, "new.json", b"mine")
        self.assertEqual(temp.read_bytes(), b"other")

    def test_scan_deduplicates_ts_only_duplicates_with_min_ts_and_conflicts_on_diffs(self):
        # Identical payload differing only in ts resolves deterministically to min(ts) regardless of order.
        base = self.send("Same keyed body", key="crdt-key")
        earlier_ts = base["ts"] - 5000
        later_ts = base["ts"] + 5000
        # Test both filename orderings (a-early vs z-early).
        self.write_record(dict(base, ts=later_ts), "000-later.json")
        self.write_record(dict(base, ts=earlier_ts), "zzz-earlier.json")
        snap = self.store.scan(self.session)
        self.assertEqual(snap.warnings, [])
        self.assertEqual(snap.conflicts, frozenset())
        self.assertEqual(len(snap.messages), 1)
        self.assertEqual(snap.messages[0]["ts"], earlier_ts)

        # Schema-version mismatch (v1 vs v2) with same ID still conflicts.
        v1_id = uuid.uuid4().hex
        v1_rec = {
            "v": 1,
            "id": v1_id,
            "session": self.session,
            "ts": 1700000000000,
            "from": "alice",
            "to": "bob",
            "thread": v1_id,
            "in_reply_to": None,
            "body": "Same text",
        }
        v2_rec = {
            "v": 2,
            "id": v1_id,
            "session": self.session,
            "ts": 1700000000000,
            "from": "alice",
            "to": ["bob"],
            "thread": v1_id,
            "in_reply_to": None,
            "kind": "note",
            "subject": None,
            "refs": [],
            "body": "Same text",
        }
        self.write_record(v1_rec, "ver1.json")
        self.write_record(v2_rec, "ver2.json")
        snap2 = self.store.scan(self.session)
        self.assertIn(v1_id, snap2.conflicts)
        self.assertNotIn(v1_id, {m["id"] for m in snap2.messages})

    def test_keyed_send_hardening_spoof_precheck_fallback_conflicts_and_dedupe_refs(self):
        # Warning-substring filename spoof must NOT block keyed send.
        spoof_id = deterministic_key_id(self.session, "alice", "spoof-key")
        (self.messages / f"Conflicting contents for message {spoof_id};.json").write_text(
            "{", encoding="utf-8"
        )
        sent, warnings = self.store.send_with_warnings(
            self.session, "alice", "bob", "Not conflicted", key="spoof-key"
        )
        self.assertEqual(sent["id"], spoof_id)
        self.assertTrue(warnings)

        # Pre-existing corrupt keyed file rejects BEFORE publishing any attachments.
        corrupt_id = deterministic_key_id(self.session, "alice", "corrupt-key")
        (self.messages / f"{corrupt_id}.json").write_text("{", encoding="utf-8")
        att = self.root / "orphan-check.bin"
        att.write_bytes(b"must-not-be-orphaned")
        with self.assertRaises(Error):
            self.send("Corrupt keyed", key="corrupt-key", attachments=[att])
        self.assertFalse((self.path / "artifacts").exists())

        # Pre-existing <keyed_id>.json holding a valid message with a different ID must fail.
        wrong_id_key = deterministic_key_id(self.session, "alice", "wrong-id-key")
        other_id = "1" * 32
        thread_id = "2" * 32
        self.write_record(
            {
                "v": 2,
                "id": other_id,
                "session": self.session,
                "ts": 1700000000000,
                "from": "alice",
                "to": ["bob"],
                "thread": thread_id,
                "in_reply_to": None,
                "kind": "note",
                "subject": None,
                "refs": [],
                "body": "matching body",
            },
            f"{wrong_id_key}.json",
        )
        with self.assertRaisesRegex(Error, "unrelated message"):
            self.send("matching body", thread=thread_id, key="wrong-id-key", attachments=[att])
        self.assertFalse((self.path / "artifacts").exists())

        # FileExistsError fallback rejects if message_id is conflicted in post-scan.
        race_key_id = deterministic_key_id(self.session, "alice", "race-conflict")
        real_publish = fs.publish

        def racing_conflict_publish(fd, name, content):
            if name == f"{race_key_id}.json":
                rec = json.loads(content.decode("utf-8"))
                self.write_record(rec, f"{race_key_id}.json")
                self.write_record(dict(rec, body="conflicting-body"), "peer-conflict.json")
                raise FileExistsError(name)
            return real_publish(fd, name, content)

        with (
            patch("notedrop.store.publish", side_effect=racing_conflict_publish),
            self.assertRaisesRegex(Error, "conflicted message"),
        ):
            self.send("race body", key="race-conflict")

        # Post-publish race where a conflicting copy arrives between scan() and publish().
        post_race_id = deterministic_key_id(self.session, "alice", "post-race-conflict")

        def racing_post_publish(fd, name, content):
            real_publish(fd, name, content)
            if name == f"{post_race_id}.json":
                rec = json.loads(content.decode("utf-8"))
                self.write_record(dict(rec, body="conflicting-other"), "late-conflict.json")

        with (
            patch("notedrop.store.publish", side_effect=racing_post_publish),
            self.assertRaisesRegex(Error, "conflicted message"),
        ):
            self.send("post race body", key="post-race-conflict")

        # Pre-check existing artifact digest conflict prevents orphaning attachment #1.
        good_att = self.root / "first-clean.txt"
        good_att.write_bytes(b"first-clean-bytes")
        clash_att = self.root / "clash.txt"
        clash_att.write_bytes(b"clash-real-bytes")
        clash_name = f"{hashlib.sha256(b'clash-real-bytes').hexdigest()}-clash.txt"
        art_dir = self.path / "artifacts"
        art_dir.mkdir(exist_ok=True)
        (art_dir / clash_name).write_bytes(b"corrupted-different-bytes")
        before_arts = set(os.listdir(art_dir))
        with self.assertRaisesRegex(Error, "Conflicting artifact"):
            self.send("Conflict precheck", attachments=[good_att, clash_att])
        self.assertEqual(set(os.listdir(art_dir)), before_arts)

        # Missing messages/ rejects BEFORE writing any attachment (M4-2).
        sess_no_msg = self.store.new("no-messages-dir", "test")
        (self.store.session_path(sess_no_msg) / "messages").rmdir()
        with self.assertRaises(FileNotFoundError):
            self.store.send(sess_no_msg, "alice", "bob", "hi", attachments=[good_att])
        self.assertFalse((self.store.session_path(sess_no_msg) / "artifacts").exists())

        # Duplicate refs and attachments are deduplicated while preserving order.
        deduped = self.send(
            "Dedupe refs",
            refs=["src/a.py@1", "src/b.py@2", "src/a.py@1"],
            attachments=[good_att, good_att],
        )
        expected_art_ref = (
            f"artifact:{hashlib.sha256(b'first-clean-bytes').hexdigest()}-first-clean.txt"
        )
        self.assertEqual(deduped["refs"], ["src/a.py@1", "src/b.py@2", expected_art_ref])

    def test_artifact_case_normalization_and_on_disk_ref_match(self):
        # New artifacts are lowercased so Report.txt and report.txt cannot diverge.
        upper = self.root / "Report.txt"
        upper.write_bytes(b"same-report-bytes")
        info = self.store.attach(self.session, upper)
        self.assertTrue(info["name"].endswith("-report.txt"))
        self.assertIn(info["name"], os.listdir(self.path / "artifacts"))

        # Legacy uppercase artifact on disk: re-attaching identical bytes on case-insensitive FS
        # returns the exact on-disk filename so cross-OS fetches never break.
        legacy_data = b"legacy-uppercase-payload"
        legacy_name = f"{hashlib.sha256(legacy_data).hexdigest()[:16]}-LegacyDoc.txt"
        art_dir = self.path / "artifacts"
        art_dir.mkdir(exist_ok=True)
        (art_dir / legacy_name).write_bytes(legacy_data)
        src = self.root / "legacydoc.txt"
        src.write_bytes(legacy_data)
        reattached = self.store.attach(self.session, src)
        self.assertIn(reattached["name"], os.listdir(art_dir))
        self.assertEqual(self.store.fetch_artifact(self.session, reattached["ref"]), legacy_data)

    def test_ack_empty_guard_prevalidation_fsync_and_ack_matching_resilience(self):
        # Empty ack creates no state directory.
        warnings = self.store.ack(self.session, "bob", [])
        self.assertEqual(warnings, [])
        self.assertFalse(self.store.state_home.exists())

        m1 = self.send("First message")
        m2 = self.send("Second message")
        rdir = self.store.state_home / self.store.root_id / self.session / "bob"
        rdir.mkdir(parents=True)
        (rdir / m2["id"]).write_bytes(b"corrupt")

        # Multi-ID explicit ack pre-validates m2 before creating m1.
        with self.assertRaises(Error):
            self.store.ack(self.session, "bob", [m1["id"], m2["id"]])
        self.assertFalse((rdir / m1["id"]).exists())

        # If a mid-loop error occurs after m1 is created, finally still calls os.fsync(fd).
        m3 = self.send("Third message")
        real_touch = fs.touch_exclusive
        real_fsync = os.fsync
        fsync_calls = 0

        def count_fsync(target_fd):
            nonlocal fsync_calls
            fsync_calls += 1
            return real_fsync(target_fd)

        def fail_second_touch(fd, name):
            if name == m3["id"]:
                raise OSError(errno.EIO, "simulated disk error")
            return real_touch(fd, name)

        with (
            patch("notedrop.store.touch_exclusive", side_effect=fail_second_touch),
            patch("notedrop.store.os.fsync", side_effect=count_fsync),
            self.assertRaises(OSError),
        ):
            self.store.ack(self.session, "bob", [m1["id"], m3["id"]])
        self.assertTrue((rdir / m1["id"]).exists())
        self.assertGreaterEqual(fsync_calls, 1)

        # Reset m1 receipt and verify ack_matching skips corrupt m2, acks m1 & m3 in 1 scan.
        (rdir / m1["id"]).unlink()
        with patch.object(self.store, "scan", wraps=self.store.scan) as scan_mock:
            acked, ack_warnings = self.store.ack_matching(self.session, "bob")
        self.assertEqual(scan_mock.call_count, 1)
        self.assertEqual(set(acked), {m1["id"], m3["id"]})
        self.assertTrue(any(m2["id"] in w for w in ack_warnings))
        self.assertEqual(self.ids(reader="bob"), {m2["id"]})

    def test_new_fsync_timestamp_bounds_session_md_isolation_and_sessions_messages_check(self):
        # Out-of-range timestamps rejected before creating sessions or messages.
        before_sessions = set(os.listdir(self.store.home / "sessions"))
        for bad_ns in (-1_000_000, (MAX_TIMESTAMP_MS + 1) * 1_000_000):
            with (
                patch("notedrop.store.time.time_ns", return_value=bad_ns),
                self.assertRaisesRegex(Error, "1970-9999"),
            ):
                self.store.new("bad-clock", "goal")
            with (
                patch("notedrop.store.time.time_ns", return_value=bad_ns),
                self.assertRaisesRegex(Error, "1970-9999"),
            ):
                self.send("bad clock body")
        self.assertEqual(set(os.listdir(self.store.home / "sessions")), before_sessions)

        # new() calls os.fsync on sessions_fd after mkdir.
        fsync_fds: list[int] = []
        real_fsync = os.fsync

        def record_fsync(target_fd):
            fsync_fds.append(target_fd)
            return real_fsync(target_fd)

        with patch("notedrop.store.os.fsync", side_effect=record_fsync):
            self.store.new("fsync-check", "test")
        # At least sessions_fd + session root fd after mkdir("messages").
        self.assertGreaterEqual(len(fsync_fds), 2)

        # SESSION.md indents and sanitizes goal to block heading/control injection.
        hostile_goal = "Line 1\r\n## Participation\rBreak\nEvil\x1b[31m\x00"
        sess = self.store.new("safe-goal", hostile_goal)
        sess_md = (self.store.session_path(sess) / "SESSION.md").read_text(encoding="utf-8")
        self.assertNotIn("\r", sess_md)
        self.assertNotIn("\x1b", sess_md)
        self.assertNotIn("\x00", sess_md)
        self.assertIn(
            "    Line 1\n    ## Participation\n    Break\n    Evil\\x1b[31m\\x00", sess_md
        )
        self.assertEqual(sess_md.count("\n## Participation\n"), 1)

        # sessions() warns on missing or symlinked messages/ directory.
        (self.store.session_path(sess) / "messages").rmdir()
        records, warnings = self.store.sessions()
        self.assertNotIn(sess, [r["name"] for r in records])
        self.assertTrue(any(sess in w for w in warnings))

    def test_brief_prioritizes_unread_and_open_questions_over_artifacts(self):
        self.send("Critical unread question?", sender="alice", to="bob", kind="question")
        for i in range(15):
            af = self.root / f"brief-art-{i}.txt"
            af.write_bytes(f"artifact-content-{i}".encode())
            self.store.attach(self.session, af)

        tight_700, _ = self.store.brief(self.session, reader="bob", max_bytes=700)
        encoded_700 = json.dumps(tight_700, ensure_ascii=False).encode("utf-8") + b"\n"
        self.assertLessEqual(len(encoded_700), 700)
        self.assertEqual(len(tight_700["artifacts"]), 0)
        self.assertEqual(len(tight_700["unread"]), 1)

        tight_900, _ = self.store.brief(self.session, reader="bob", max_bytes=900)
        encoded_900 = json.dumps(tight_900, ensure_ascii=False).encode("utf-8") + b"\n"
        self.assertLessEqual(len(encoded_900), 900)
        self.assertEqual(len(tight_900["artifacts"]), 0)
        self.assertEqual(len(tight_900["unread"]), 1)
        self.assertEqual(len(tight_900["open_questions"]), 1)

        # Guard non-monotonic JSON escaping at limit=32 with NUL-heavy body.
        sess_nul = self.store.new("nul-brief", "g")
        self.store.send(sess_nul, "alice", "bob", "a" + "\x00" * 100, kind="question")
        tight_nul, _ = self.store.brief(sess_nul, reader="bob", max_bytes=512)
        encoded_nul = json.dumps(tight_nul, ensure_ascii=False).encode("utf-8") + b"\n"
        self.assertLessEqual(len(encoded_nul), 512)

    def test_validate_message_rejects_self_reply_and_unicode_line_separators(self):
        # Self-reply file is rejected by scan() and never hides open questions.
        self_id = uuid.uuid4().hex
        self.write_record(
            {
                "v": 2,
                "id": self_id,
                "session": self.session,
                "ts": 1700000000000,
                "from": "alice",
                "to": ["bob"],
                "thread": self_id,
                "in_reply_to": self_id,
                "kind": "question",
                "subject": "Self reply",
                "refs": [],
                "body": "Invalid self reply",
            }
        )
        snap = self.store.scan(self.session)
        self.assertEqual(snap.messages, [])
        self.assertTrue(any("cannot reply to itself" in w for w in snap.warnings))

        # Keyed send whose deterministic ID matches parent is rejected before publishing.
        keyed_parent = deterministic_key_id(self.session, "alice", "self-key")
        with self.assertRaisesRegex(Error, "cannot reply to itself"):
            self.send("nope", thread=keyed_parent, parent=keyed_parent, key="self-key")

        # NUL and Unicode line separators rejected in subject and refs.
        for bad_char in (
            "\x00",
            "\x0b",
            "\x0c",
            "\x1c",
            "\x1d",
            "\x1e",
            "\x85",
            "\u2028",
            "\u2029",
        ):
            with self.subTest(char=repr(bad_char)):
                with self.assertRaisesRegex(Error, "single line"):
                    self.send("body", subject=f"a{bad_char}b")
                with self.assertRaisesRegex(Error, "single line"):
                    self.send("body", refs=[f"ref{bad_char}x"])

    def test_doctor_artifacts_oversized_session_docs_symlinks_and_search_regex_cap(self):
        # Oversized artifact emits warning instead of listing as valid.
        art_dir = self.path / "artifacts"
        art_dir.mkdir()
        oversized = art_dir / f"{'0' * 16}-huge.bin"
        oversized.write_bytes(b"x" * (ARTIFACT_LIMIT + 1))
        items, warnings = self.store.artifacts(self.session)
        self.assertEqual(items, [])
        self.assertTrue(any("exceeds" in w for w in warnings))

        # doctor() detects session-root .tmp, tampered AGENTS.md, and symlinked SESSION.md.
        (self.path / ".root.tmp").write_text("partial", encoding="utf-8")
        (self.path / "AGENTS.md").write_text("TAMPERED", encoding="utf-8")
        outside = self.root / "outside-doc.md"
        outside.write_text("secret", encoding="utf-8")
        (self.path / "SESSION.md").unlink()
        (self.path / "SESSION.md").symlink_to(outside)

        doc = self.store.doctor(session=self.session, reader="bob")
        self.assertFalse(doc["ok"])
        self.assertIn("session/.root.tmp", doc["tmp_files"])
        self.assertTrue(any("SESSION.md:" in i for i in doc["issues"]))
        self.assertTrue(any("AGENTS.md differs" in i for i in doc["issues"]))
        self.assertTrue(any("exceeds" in i for i in doc["issues"]))

        # doctor() catches symlinked artifacts/ and receipt dirs as issues instead of crashing.
        shutil.rmtree(art_dir)
        ext_dir = self.root / "ext-dir"
        ext_dir.mkdir()
        art_dir.symlink_to(ext_dir, target_is_directory=True)
        receipt_parent = self.store.state_home / self.store.root_id / self.session
        receipt_parent.mkdir(parents=True)
        (receipt_parent / "bob").symlink_to(ext_dir, target_is_directory=True)

        doc2 = self.store.doctor(session=self.session, reader="bob")
        self.assertFalse(doc2["ok"])
        self.assertTrue(any("artifacts directory:" in i for i in doc2["issues"]))
        self.assertTrue(any("receipt directory:" in i for i in doc2["issues"]))

        # doctor() reports corrupt and stray entries in receipt dir without mutating state_home.
        sess_r = self.store.new("doc-receipts", "test")
        rdir = self.store.state_home / self.store.root_id / sess_r / "bob"
        rdir.mkdir(parents=True)
        (rdir / ("a" * 32)).write_bytes(b"corrupt-orphan-receipt")
        (rdir / "stray-note.txt").write_bytes(b"")
        doc_r = self.store.doctor(session=sess_r, reader="bob")
        self.assertFalse(doc_r["ok"])
        self.assertTrue(any("Invalid receipt" in i for i in doc_r["issues"]))
        self.assertTrue(any("Stray receipt entry" in i for i in doc_r["issues"]))

        # doctor() rejects invalid reader aliases cleanly instead of swallowing Error.
        for bad_reader in ("all", "../evil", "UPPER"):
            with self.subTest(bad_reader=bad_reader):
                with self.assertRaises(Error):
                    self.store.doctor(session=self.session, reader=bad_reader)
                with self.assertRaises(Error):
                    self.store.doctor(session=None, reader=bad_reader)

        # search --regex caps overly long patterns cleanly.
        with self.assertRaisesRegex(Error, f"exceeds {REGEX_PATTERN_LIMIT}"):
            self.store.search(self.session, "a" * (REGEX_PATTERN_LIMIT + 1), regex=True)

    def test_wait_immediate_wakeup_third_settle_mid_scan_and_preexisting_bad_churn(self):
        # 1. Third-settle arrival does not incur an extra interval sleep.
        sess1 = self.store.new("wait-3rd-wake", "test")
        msgs1 = self.store.session_path(sess1) / "messages"
        sleeps1: list[float] = []
        valid_msg = None

        def sleep_3rd(seconds):
            nonlocal valid_msg
            sleeps1.append(seconds)
            step = len(sleeps1)
            if step == 1:
                (msgs1 / "syncing.json").write_text("{", encoding="utf-8")
            elif step in (2, 3):
                (msgs1 / "syncing.json").write_text("{" * step, encoding="utf-8")
            elif step == 4:
                (msgs1 / "syncing.json").write_text("{" * step, encoding="utf-8")
                valid_msg = self.store.send(sess1, "alice", "bob", "Arrived on 3rd settle")

        with patch("notedrop.store.time.sleep", side_effect=sleep_3rd):
            snap1, timed_out1 = self.store.wait(
                sess1, "bob", timeout=0.0, interval=30.0, settle=0.02
            )
        self.assertFalse(timed_out1)
        self.assertIsNotNone(valid_msg)
        self.assertEqual([m["id"] for m in snap1.messages], [valid_msg["id"]])
        self.assertEqual(sleeps1, [30.0, 0.02, 0.02, 0.02, 0.02])

        # 2. Mid-scan arrival during an unrelated-message scan wakes immediately without interval sleep.
        sess2 = self.store.new("wait-mid-scan", "test")
        sleeps2: list[float] = []
        real_inbox = self.store.inbox
        mid_msg = None
        scan_calls = 0

        def sleep_mid(seconds):
            sleeps2.append(seconds)
            if len(sleeps2) == 1:
                self.store.send(sess2, "alice", "carol", "Unrelated trigger")

        def racing_inbox(*args, **kwargs):
            nonlocal mid_msg, scan_calls
            scan_calls += 1
            res = real_inbox(*args, **kwargs)
            if scan_calls == 2 and mid_msg is None:
                mid_msg = self.store.send(sess2, "alice", "bob", "Arrived mid-scan")
            return res

        with (
            patch("notedrop.store.time.sleep", side_effect=sleep_mid),
            patch.object(self.store, "inbox", side_effect=racing_inbox),
        ):
            snap2, timed_out2 = self.store.wait(
                sess2, "bob", timeout=0.0, interval=30.0, settle=0.0
            )
        self.assertFalse(timed_out2)
        self.assertIsNotNone(mid_msg)
        self.assertEqual([m["id"] for m in snap2.messages], [mid_msg["id"]])
        self.assertEqual(sleeps2, [30.0])

        # 3. Churn on a pre-existing broken file does not block settling a brand-new broken file.
        sess3 = self.store.new("wait-preexisting-churn", "test")
        msgs3 = self.store.session_path(sess3) / "messages"
        pre_bad = msgs3 / "preexisting.json"
        pre_bad.write_text("{", encoding="utf-8")
        sleeps3: list[float] = []

        def sleep_pre_churn(seconds):
            sleeps3.append(seconds)
            if len(sleeps3) == 1:
                (msgs3 / "new-bad.json").write_text("{", encoding="utf-8")
            else:
                # Keep mutating pre-existing broken file while new-bad.json stays unchanged.
                pre_bad.write_text("{" * (len(sleeps3) + 1), encoding="utf-8")

        with patch("notedrop.store.time.sleep", side_effect=sleep_pre_churn):
            snap3, timed_out3 = self.store.wait(
                sess3, "bob", timeout=0.0, interval=30.0, settle=0.05
            )
        self.assertFalse(timed_out3)
        self.assertEqual(snap3.messages, [])
        self.assertTrue(any("new-bad.json" in w for w in snap3.warnings))
        self.assertEqual(sleeps3, [30.0, 0.05])

    def test_precheck_artifacts_transient_missing_first_still_checks_second(self):
        att1 = self.root / "transient-first.txt"
        att2 = self.root / "conflicting-second.txt"
        att1.write_bytes(b"first-transient-bytes")
        att2.write_bytes(b"second-real-bytes")
        name1 = f"{hashlib.sha256(b'first-transient-bytes').hexdigest()}-transient-first.txt"
        name2 = f"{hashlib.sha256(b'second-real-bytes').hexdigest()}-conflicting-second.txt"
        art_dir = self.path / "artifacts"
        art_dir.mkdir(exist_ok=True)
        (art_dir / name1).write_bytes(b"first-transient-bytes")
        (art_dir / name2).write_bytes(b"corrupted-second-bytes")

        real_read_bytes = fs.read_bytes

        def vanishing_first(fd, name, limit):
            if name == name1:
                raise FileNotFoundError(name)
            return real_read_bytes(fd, name, limit)

        with (
            patch("notedrop.store.read_bytes", side_effect=vanishing_first),
            self.assertRaisesRegex(Error, f"Conflicting artifact already exists: {name2}"),
        ):
            self.send("Precheck both", attachments=[att1, att2])

    def test_keyed_retry_preserves_legacy_mixed_case_attachment_refs(self):
        data = b"legacy-mixed-case-report-bytes\n"
        digest_prefix = hashlib.sha256(data).hexdigest()[:16]
        report = self.root / "Report.txt"
        report.write_bytes(data)

        # Simulate a pre-existing keyed message created before basename lowercasing.
        keyed_id = deterministic_key_id(self.session, "alice", "legacy-mixed-key")
        legacy_ref = f"artifact:{digest_prefix}-Report.txt"
        legacy_msg = {
            "v": 2,
            "id": keyed_id,
            "session": self.session,
            "ts": 1700000000000,
            "from": "alice",
            "to": ["bob"],
            "thread": keyed_id,
            "in_reply_to": None,
            "kind": "note",
            "subject": None,
            "refs": ["src/app.py@v1", legacy_ref],
            "body": "Retry with legacy mixed-case attachment",
        }
        self.write_record(legacy_msg)

        # Even without artifacts/ matching on disk (as on case-sensitive Linux), retry is idempotent
        # and creates zero new artifact files.
        retried = self.send(
            "Retry with legacy mixed-case attachment",
            refs=["src/app.py@v1"],
            attachments=[report],
            key="legacy-mixed-key",
        )
        self.assertEqual(retried, legacy_msg)
        self.assertFalse((self.path / "artifacts").exists())

        # FileExistsError fallback path also accepts the legacy mixed-case ref idempotently.
        race_id = deterministic_key_id(self.session, "alice", "legacy-race-key")
        race_msg = dict(legacy_msg, id=race_id, thread=race_id)
        real_publish = fs.publish

        def racing_legacy_publish(fd, name, content):
            if name == f"{race_id}.json":
                self.write_record(race_msg)
                raise FileExistsError(name)
            return real_publish(fd, name, content)

        with patch("notedrop.store.publish", side_effect=racing_legacy_publish):
            raced = self.send(
                "Retry with legacy mixed-case attachment",
                refs=["src/app.py@v1"],
                attachments=[report],
                key="legacy-race-key",
            )
        self.assertEqual(raced, race_msg)

        # A genuinely different basename with the same bytes still fails as a key conflict.
        other_name = self.root / "Other.txt"
        other_name.write_bytes(data)
        with self.assertRaisesRegex(Error, "Idempotency key"):
            self.send(
                "Retry with legacy mixed-case attachment",
                refs=["src/app.py@v1"],
                attachments=[other_name],
                key="legacy-mixed-key",
            )

        # Modified bytes with the same basename still fail as a key conflict.
        modified = self.root / "mod" / "Report.txt"
        modified.parent.mkdir()
        modified.write_bytes(b"different-report-bytes\n")
        with self.assertRaisesRegex(Error, "Idempotency key"):
            self.send(
                "Retry with legacy mixed-case attachment",
                refs=["src/app.py@v1"],
                attachments=[modified],
                key="legacy-mixed-key",
            )

        # Fresh keyed sends publish full 64-hex lowercase artifact names.
        fresh = self.send("Brand new mixed-case send", attachments=[report], key="fresh-mixed-key")
        full_digest = hashlib.sha256(data).hexdigest()
        self.assertEqual(fresh["refs"], [f"artifact:{full_digest}-report.txt"])

    def test_wait_forces_pending_rescan_after_exhausting_warning_retries(self):
        # 1. Successive partial JSON rewrites across 3 settle attempts followed by a steady
        # unreadable file must rescan immediately and wake with exit 3 (no hang or interval sleep).
        sess1 = self.store.new("wait-exhaust-fp", "test")
        msgs1 = self.store.session_path(sess1) / "messages"
        sleeps1: list[float] = []

        def sleep_partial_rewrites(seconds):
            sleeps1.append(seconds)
            step = len(sleeps1)
            if step <= 4:
                (msgs1 / "partial.json").write_text("{" * step, encoding="utf-8")

        with patch("notedrop.store.time.sleep", side_effect=sleep_partial_rewrites):
            snap1, timed_out1 = self.store.wait(
                sess1, "bob", timeout=0.0, interval=30.0, settle=0.02
            )
        self.assertFalse(timed_out1)
        self.assertEqual(snap1.messages, [])
        self.assertTrue(any("partial.json" in w for w in snap1.warnings))
        self.assertEqual(sleeps1, [30.0, 0.02, 0.02, 0.02, 0.02])

        # 2. Rotating diagnostics with unchanged fingerprint across all 3 attempts (needs_rescan
        # at attempt == 2 with fingerprint == after_settle) followed by a steady warning must bypass
        # the unchanged-fingerprint sleep, rescan immediately, and wake with exit 3.
        sess2 = self.store.new("wait-exhaust-diag", "test")
        msgs2 = self.store.session_path(sess2) / "messages"
        sleeps2: list[float] = []
        inbox_calls = 0

        def sleep_rotating(seconds):
            sleeps2.append(seconds)
            if len(sleeps2) == 1:
                # Trigger initial fingerprint change once, then leave directory unchanged.
                (msgs2 / "steady.json").write_text("{", encoding="utf-8")
            elif len(sleeps2) > 6:
                raise AssertionError(f"wait hung instead of rescanning: sleeps={sleeps2}")

        def rotating_inbox(*args, **kwargs):
            nonlocal inbox_calls
            inbox_calls += 1
            if inbox_calls == 1:
                return Snapshot(messages=[], warnings=[])
            # Rotate warning strings across the 3 attempts (calls 2..7), then hold steady at w4.
            seq = ["w1", "w2", "w2", "w3", "w3", "w4", "w4", "w4"]
            label = seq[min(inbox_calls - 2, len(seq) - 1)]
            return Snapshot(messages=[], warnings=[label])

        with (
            patch("notedrop.store.time.sleep", side_effect=sleep_rotating),
            patch.object(self.store, "inbox", side_effect=rotating_inbox),
        ):
            snap2, timed_out2 = self.store.wait(
                sess2, "bob", timeout=0.0, interval=30.0, settle=0.02
            )
        self.assertFalse(timed_out2)
        self.assertEqual(snap2.messages, [])
        self.assertEqual(snap2.warnings, ["w4"])
        self.assertEqual(sleeps2, [30.0, 0.02, 0.02, 0.02, 0.02])

    def test_v3_meta_validation_sorting_filtering_search_brief_and_idempotency(self):
        # Default send writes v: 3 with empty meta; supplied meta is sorted deterministically.
        plain = self.send("Plain v3")
        self.assertEqual(plain["v"], 3)
        self.assertEqual(plain["meta"], {})

        tagged = self.send(
            "Tagged v3",
            kind="handoff",
            subject="Review ready",
            meta={"z.key": "last", "a_key": "first", "phase": "review"},
        )
        self.assertEqual(tagged["v"], 3)
        self.assertEqual(list(tagged["meta"]), ["a_key", "phase", "z.key"])
        on_disk = (self.messages / f"{tagged['id']}.json").read_text(encoding="utf-8")
        self.assertIn('"meta": {"a_key": "first", "phase": "review", "z.key": "last"}', on_disk)

        reply_msg, reply_warnings = self.store.reply(
            self.session,
            "bob",
            tagged["id"],
            "Reply with meta",
            meta={"phase": "review", "verdict": "approve"},
        )
        self.assertEqual(reply_warnings, [])
        self.assertEqual(reply_msg["v"], 3)
        self.assertEqual(reply_msg["meta"], {"phase": "review", "verdict": "approve"})

        # Boundary tests: 16 entries and 256 UTF-8 bytes succeed; 17 and 257 fail.
        max_meta = {f"k{i:02d}": f"v{i}" for i in range(16)}
        max_msg = self.send("Sixteen meta entries", meta=max_meta)
        self.assertEqual(len(max_msg["meta"]), 16)
        with self.assertRaisesRegex(Error, "At most 16"):
            self.send("Too many meta", meta={f"k{i:02d}": "v" for i in range(17)})

        utf8_256 = "é" * 128  # 128 * 2 = 256 UTF-8 bytes
        self.assertEqual(len(utf8_256.encode("utf-8")), 256)
        self.send("Exact 256B meta value", meta={"exact": utf8_256})
        with self.assertRaisesRegex(Error, "256 UTF-8 bytes"):
            self.send("257B meta value", meta={"over": utf8_256 + "x"})

        # Invalid keys, values, and types are rejected.
        for bad_meta in (
            "not-a-dict",
            ["k=v"],
            {"": "v"},
            {"Uppercase": "v"},
            {"0starts-digit": "v"},
            {"-leading-dash": "v"},
            {"a" + "b" * 64: "v"},
            {"bad key": "v"},
            {"a\n": "v"},
            {"ok": ""},
            {"ok": "   "},
            {"ok": 123},
            {"ok": None},
            {"ok": "line1\nline2"},
            {"ok": "bad\x00nul"},
            {"ok": "bad\u2028sep"},
            {"ok": "\ud800"},
        ):
            with self.subTest(bad_meta=bad_meta), self.assertRaises(Error):
                self.send("Bad meta", meta=bad_meta)

        # Read-time schema checks reject malformed v3 and extra fields on v2.
        bad_v3_null = dict(plain, id=uuid.uuid4().hex, meta=None)
        self.write_record(bad_v3_null, "bad-v3-null.json")
        bad_v3_missing = {k: v for k, v in plain.items() if k != "meta"}
        bad_v3_missing["id"] = uuid.uuid4().hex
        self.write_record(bad_v3_missing, "bad-v3-missing.json")
        bad_v2_extra = dict(plain, v=2, id=uuid.uuid4().hex)
        self.write_record(bad_v2_extra, "bad-v2-extra.json")
        bad_snap = self.store.scan(self.session)
        self.assertTrue(any("bad-v3-null.json" in w for w in bad_snap.warnings))
        self.assertTrue(any("bad-v3-missing.json" in w for w in bad_snap.warnings))
        self.assertTrue(any("bad-v2-extra.json" in w for w in bad_snap.warnings))
        for fname in ("bad-v3-null.json", "bad-v3-missing.json", "bad-v2-extra.json"):
            (self.messages / fname).unlink()

        # Pre-existing v1 and v2 records stay untouched (no silent migration) and support keyed retry.
        v1_id = uuid.uuid4().hex
        v1_rec = {
            "v": 1,
            "id": v1_id,
            "session": self.session,
            "ts": 1700000000001,
            "from": "alice",
            "to": "bob",
            "thread": v1_id,
            "in_reply_to": None,
            "body": "Legacy v1 body",
        }
        v2_key_id = deterministic_key_id(self.session, "alice", "v2-legacy-key")
        v2_rec = {
            "v": 2,
            "id": v2_key_id,
            "session": self.session,
            "ts": 1700000000002,
            "from": "alice",
            "to": ["bob"],
            "thread": v2_key_id,
            "in_reply_to": None,
            "kind": "note",
            "subject": "Legacy v2",
            "refs": [],
            "body": "Legacy v2 body",
        }
        v1_path = self.write_record(v1_rec)
        v2_path = self.write_record(v2_rec)
        v1_before = (v1_path.lstat().st_ino, hashlib.sha256(v1_path.read_bytes()).hexdigest())
        v2_before = (v2_path.lstat().st_ino, hashlib.sha256(v2_path.read_bytes()).hexdigest())

        # Retrying a v2 keyed message with empty meta returns the existing v2 record idempotently.
        retried_v2 = self.send(
            "Legacy v2 body",
            subject="Legacy v2",
            key="v2-legacy-key",
        )
        self.assertEqual(retried_v2, v2_rec)
        # Adding differing meta on the same key fails as a conflict.
        with self.assertRaisesRegex(Error, "Idempotency key"):
            self.send(
                "Legacy v2 body",
                subject="Legacy v2",
                key="v2-legacy-key",
                meta={"phase": "review"},
            )
        # Keyed v3 send with meta matches regardless of key order and rejects changed meta.
        k3 = self.send("Keyed v3", key="k3-meta", meta={"b": "2", "a": "1"})
        k3_retry = self.send("Keyed v3", key="k3-meta", meta={"a": "1", "b": "2"})
        self.assertEqual(k3_retry, k3)
        with self.assertRaisesRegex(Error, "Idempotency key"):
            self.send("Keyed v3", key="k3-meta", meta={"a": "1", "b": "3"})

        self.assertEqual(
            (v1_path.lstat().st_ino, hashlib.sha256(v1_path.read_bytes()).hexdigest()),
            v1_before,
        )
        self.assertEqual(
            (v2_path.lstat().st_ino, hashlib.sha256(v2_path.read_bytes()).hexdigest()),
            v2_before,
        )

        # Filtering by meta uses AND semantics on inbox, search, and ack_matching.
        only_tagged = self.store.inbox(
            self.session, "bob", meta={"phase": "review", "a_key": "first"}
        )
        self.assertEqual([m["id"] for m in only_tagged.messages], [tagged["id"]])
        no_match = self.store.inbox(self.session, "bob", meta={"phase": "review", "a_key": "wrong"})
        self.assertEqual(no_match.messages, [])

        # Search matches both k=v and v (including anchored regexes).
        by_kv = self.store.search(self.session, "verdict=approve")
        self.assertEqual([m["id"] for m in by_kv.messages], [reply_msg["id"]])
        by_val_regex = self.store.search(self.session, r"^approve$", regex=True)
        self.assertEqual([m["id"] for m in by_val_regex.messages], [reply_msg["id"]])
        by_kv_regex = self.store.search(
            self.session, r"^phase=review$", regex=True, meta={"verdict": "approve"}
        )
        self.assertEqual([m["id"] for m in by_kv_regex.messages], [reply_msg["id"]])

        # ack_matching with meta only acknowledges matching unread messages.
        acked, ack_warnings = self.store.ack_matching(
            self.session, "bob", meta={"phase": "review", "a_key": "first"}
        )
        self.assertEqual(ack_warnings, [])
        self.assertEqual(acked, [tagged["id"]])
        remaining_ids = {m["id"] for m in self.store.inbox(self.session, "bob").messages}
        self.assertNotIn(tagged["id"], remaining_ids)
        self.assertIn(plain["id"], remaining_ids)

        # Brief includes meta when non-empty and still strictly obeys max_bytes=512 with huge meta.
        brief_full, _ = self.store.brief(self.session, reader="alice")
        highlights_by_id = {item["id"]: item for item in brief_full["recent_highlights"]}
        self.assertEqual(
            highlights_by_id[tagged["id"]]["meta"],
            {"a_key": "first", "phase": "review", "z.key": "last"},
        )
        sess_huge = self.store.new("huge-meta-brief", "Goal")
        self.store.send(
            sess_huge,
            "alice",
            "bob",
            "Body text",
            kind="question",
            meta={f"k{i:02d}": "v" * 250 for i in range(16)},
        )
        tight_512, _ = self.store.brief(sess_huge, reader="bob", max_bytes=512)
        encoded_512 = json.dumps(tight_512, ensure_ascii=False).encode("utf-8") + b"\n"
        self.assertLessEqual(len(encoded_512), 512)

    def test_full_64hex_artifacts_and_legacy_16hex_read_only_compat(self):
        payload = b"artifact-64hex-content\n"
        full_digest = hashlib.sha256(payload).hexdigest()
        src = self.root / "DesignDoc.txt"
        src.write_bytes(payload)

        info = self.store.attach(self.session, src)
        self.assertEqual(info["name"], f"{full_digest}-designdoc.txt")
        self.assertEqual(len(info["name"].split("-", 1)[0]), 64)
        self.assertEqual(self.store.fetch_artifact(self.session, info["ref"]), payload)

        # Tampered 64-hex artifact fails verification.
        tamper_src = self.root / "tamper.bin"
        tamper_src.write_bytes(b"original-256-bit-data")
        tamper_info = self.store.attach(self.session, tamper_src)
        (self.path / "artifacts" / tamper_info["name"]).write_bytes(b"modified-256-bit-data")
        with self.assertRaisesRegex(Error, "digest verification"):
            self.store.fetch_artifact(self.session, tamper_info["ref"])

        # Legacy 16-hex artifact remains listable and readable without modification.
        legacy_bytes = b"legacy-16hex-artifact-bytes"
        legacy_name = f"{hashlib.sha256(legacy_bytes).hexdigest()[:16]}-OldReport.txt"
        legacy_path = self.path / "artifacts" / legacy_name
        legacy_path.write_bytes(legacy_bytes)
        legacy_before = (
            legacy_path.lstat().st_ino,
            hashlib.sha256(legacy_path.read_bytes()).hexdigest(),
        )
        listed, warnings = self.store.artifacts(self.session)
        self.assertEqual(warnings, [])
        listed_names = {item["name"] for item in listed}
        self.assertIn(info["name"], listed_names)
        self.assertIn(legacy_name, listed_names)
        self.assertEqual(self.store.fetch_artifact(self.session, legacy_name), legacy_bytes)
        self.assertEqual(
            (legacy_path.lstat().st_ino, hashlib.sha256(legacy_path.read_bytes()).hexdigest()),
            legacy_before,
        )

        # Tampered legacy 16-hex artifact fails digest verification.
        bad_legacy = f"{hashlib.sha256(b'expected').hexdigest()[:16]}-broken.txt"
        (self.path / "artifacts" / bad_legacy).write_bytes(b"corrupted")
        with self.assertRaisesRegex(Error, "digest verification"):
            self.store.fetch_artifact(self.session, bad_legacy)

        # Keyed retry matches pre-0.4.0 16-hex lowercase ref too without writing a new artifact.
        sess_retry = self.store.new("legacy-16-retry", "test")
        att1 = self.root / "Summary.txt"
        att1.write_bytes(b"summary-bytes")
        att2 = self.root / "Patch.diff"
        att2.write_bytes(b"diff-bytes")
        d1 = hashlib.sha256(b"summary-bytes").hexdigest()
        d2 = hashlib.sha256(b"diff-bytes").hexdigest()
        keyed_id = deterministic_key_id(sess_retry, "alice", "multi-legacy-key")
        legacy_v2 = {
            "v": 2,
            "id": keyed_id,
            "session": sess_retry,
            "ts": 1700000000010,
            "from": "alice",
            "to": ["bob"],
            "thread": keyed_id,
            "in_reply_to": None,
            "kind": "handoff",
            "subject": "Two files",
            "refs": [f"artifact:{d1[:16]}-summary.txt", f"artifact:{d2[:16]}-Patch.diff"],
            "body": "Legacy multi-attach retry",
        }
        msg_path = self.store.session_path(sess_retry) / "messages" / f"{keyed_id}.json"
        msg_path.write_text(json.dumps(legacy_v2), encoding="utf-8")
        retried = self.store.send(
            sess_retry,
            "alice",
            "bob",
            "Legacy multi-attach retry",
            kind="handoff",
            subject="Two files",
            attachments=[att1, att2],
            key="multi-legacy-key",
        )
        self.assertEqual(retried, legacy_v2)
        self.assertFalse((self.store.session_path(sess_retry) / "artifacts").exists())

        # A v3 keyed message with explicit legacy 16-hex --ref must NOT false-match a later --attach.
        self.store.send(
            sess_retry,
            "alice",
            "bob",
            "Explicit legacy ref",
            refs=[f"artifact:{d1[:16]}-summary.txt"],
            key="v3-explicit-16hex",
        )
        with self.assertRaisesRegex(Error, "Idempotency key"):
            self.store.send(
                sess_retry,
                "alice",
                "bob",
                "Explicit legacy ref",
                attachments=[att1],
                key="v3-explicit-16hex",
            )
        self.assertFalse((self.store.session_path(sess_retry) / "artifacts").exists())

        # Mixing 16-hex and 64-hex refs in a v2 record must NOT match --attach retries.
        mixed_id = deterministic_key_id(sess_retry, "alice", "v2-mixed-hex")
        mixed_v2 = {
            "v": 2,
            "id": mixed_id,
            "session": sess_retry,
            "ts": 1700000000011,
            "from": "alice",
            "to": ["bob"],
            "thread": mixed_id,
            "in_reply_to": None,
            "kind": "note",
            "subject": None,
            "refs": [f"artifact:{d1[:16]}-summary.txt", f"artifact:{d2}-patch.diff"],
            "body": "Mixed hex",
        }
        (self.store.session_path(sess_retry) / "messages" / f"{mixed_id}.json").write_text(
            json.dumps(mixed_v2), encoding="utf-8"
        )
        with self.assertRaisesRegex(Error, "Idempotency key"):
            self.store.send(
                sess_retry,
                "alice",
                "bob",
                "Mixed hex",
                attachments=[att1, att2],
                key="v2-mixed-hex",
            )

    def test_wait_expect_quorum_validation_delivery_conflicts_and_timeout(self):
        # Validation errors.
        for bad_expect in ("", [], ["all"], "alice,all", "alice,", [f"p{i}" for i in range(65)]):
            with self.subTest(bad_expect=bad_expect), self.assertRaises(Error):
                self.store.wait(self.session, "coord", expect=bad_expect, timeout=0.05)
        with self.assertRaisesRegex(Error, "Cannot combine --expect with --from"):
            self.store.wait(self.session, "coord", sender="alice", expect=["alice"], timeout=0.05)

        # 1. Baseline quorum met immediately; unrelated sender is excluded.
        s1 = self.store.new("quorum-base", "test")
        m_a = self.store.send(s1, "alice", "coord", "from alice", meta={"round": "1"})
        self.store.send(s1, "carol", "coord", "from carol", meta={"round": "1"})
        m_b = self.store.send(s1, "bob", "coord", "from bob", meta={"round": "1"})
        snap, timed_out = self.store.wait(
            s1,
            "coord",
            expect=["alice,bob", "alice"],
            meta={"round": "1"},
            timeout=1.0,
            interval=0.05,
            settle=0.0,
        )
        self.assertFalse(timed_out)
        self.assertEqual([m["id"] for m in snap.messages], [m_a["id"], m_b["id"]])
        self.assertFalse((self.store.state_home / self.store.root_id / s1 / "coord").exists())

        # 2. Arrives over time; non-matching meta does not satisfy quorum.
        s2 = self.store.new("quorum-arrive", "test")
        self.store.send(s2, "alice", "coord", "wrong phase", meta={"phase": "draft"})
        real_sleep = time.sleep
        step = 0

        def deliver_peers(seconds):
            nonlocal step
            step += 1
            if step == 1:
                self.store.send(s2, "alice", "coord", "alice ready", meta={"phase": "final"})
            elif step == 2:
                self.store.send(s2, "carol", "coord", "unrelated", meta={"phase": "final"})
            elif step == 3:
                self.store.send(s2, "bob", "coord", "bob ready", meta={"phase": "final"})
            real_sleep(min(seconds, 0.01))

        with patch("notedrop.store.time.sleep", side_effect=deliver_peers):
            snap2, timed_out2 = self.store.wait(
                s2,
                "coord",
                expect="alice,bob",
                meta={"phase": "final"},
                timeout=2.0,
                interval=0.05,
                settle=0.0,
            )
        self.assertFalse(timed_out2)
        self.assertEqual({m["from"] for m in snap2.messages}, {"alice", "bob"})
        self.assertFalse((self.store.state_home / self.store.root_id / s2 / "coord").exists())

        # 3. Conflict arriving during settle drops quorum and NEVER swallows the warning (exit 3).
        s3 = self.store.new("quorum-settle-conflict", "test")
        self.store.send(s3, "alice", "coord", "alice ok")
        bob_msg = None
        conflicted = False

        def conflict_during_settle(seconds):
            nonlocal bob_msg, conflicted
            if bob_msg is None:
                bob_msg = self.store.send(s3, "bob", "coord", "bob ok")
            elif not conflicted:
                conflicted = True
                conflict_copy = dict(bob_msg, body="bob tampered conflict")
                (self.store.session_path(s3) / "messages" / "bob-conflict.json").write_text(
                    json.dumps(conflict_copy), encoding="utf-8"
                )
            real_sleep(min(seconds, 0.01))

        with patch("notedrop.store.time.sleep", side_effect=conflict_during_settle):
            snap3, timed_out3 = self.store.wait(
                s3, "coord", expect=["alice", "bob"], timeout=2.0, interval=0.05, settle=0.05
            )
        self.assertFalse(timed_out3)
        self.assertEqual(snap3.messages, [])
        self.assertTrue(
            any("Conflicting contents" in w and "bob-conflict.json" in w for w in snap3.warnings)
        )

        # 4. Concurrent ack during settle drops quorum without warnings -> keeps waiting to timeout
        # and returns remaining partial message.
        s4 = self.store.new("quorum-settle-ack", "test")
        alice_m4 = self.store.send(s4, "alice", "coord", "alice acked later")
        bob_m4 = None
        acked_during = False

        def ack_during_settle(seconds):
            nonlocal bob_m4, acked_during
            if bob_m4 is None:
                bob_m4 = self.store.send(s4, "bob", "coord", "bob remains")
            elif not acked_during:
                acked_during = True
                self.store.ack(s4, "coord", [alice_m4["id"]])
            real_sleep(min(seconds, 0.02))

        with patch("notedrop.store.time.sleep", side_effect=ack_during_settle):
            snap4, timed_out4 = self.store.wait(
                s4, "coord", expect=["alice", "bob"], timeout=0.15, interval=0.05, settle=0.05
            )
        self.assertTrue(acked_during)
        self.assertTrue(timed_out4)
        self.assertEqual([m["id"] for m in snap4.messages], [bob_m4["id"]])

        # 5. Persistent unreadable file before quorum met -> exit 3 (messages=[]).
        s5 = self.store.new("quorum-unreadable", "test")
        self.store.send(s5, "alice", "coord", "alice partial")
        dropped_bad = False

        def drop_bad(seconds):
            nonlocal dropped_bad
            if not dropped_bad:
                dropped_bad = True
                (self.store.session_path(s5) / "messages" / "corrupt-bob.json").write_text(
                    "{", encoding="utf-8"
                )
            real_sleep(min(seconds, 0.01))

        with patch("notedrop.store.time.sleep", side_effect=drop_bad):
            snap5, timed_out5 = self.store.wait(
                s5, "coord", expect=["alice", "bob"], timeout=2.0, interval=0.05, settle=0.05
            )
        self.assertFalse(timed_out5)
        self.assertEqual(snap5.messages, [])
        self.assertTrue(any("corrupt-bob.json" in w for w in snap5.warnings))

        # 6. Timeout preserves partial unread messages and does not ack.
        s6 = self.store.new("quorum-timeout", "test")
        m_partial = self.store.send(s6, "alice", "coord", "only alice arrived")
        self.store.send(s6, "dave", "coord", "unrelated peer")
        snap6, timed_out6 = self.store.wait(
            s6, "coord", expect=["alice", "bob"], timeout=0.08, interval=0.05, settle=0.0
        )
        self.assertTrue(timed_out6)
        self.assertEqual([m["id"] for m in snap6.messages], [m_partial["id"]])

    def test_status_thread_scoping_and_meta_visibility(self):
        att_t1 = self.root / "t1.txt"
        att_t1.write_bytes(b"thread-1-artifact")
        att_unused = self.root / "unused.txt"
        att_unused.write_bytes(b"unused-session-artifact")
        self.store.attach(self.session, att_unused)

        q_t1 = self.send(
            "Thread 1 question",
            sender="alice",
            to="bob",
            kind="question",
            subject="Q in thread 1",
            attachments=[att_t1],
            meta={"priority": "high"},
        )
        # Second message in thread 1 reusing the same artifact ref + bogus non-existent artifact
        # refs verifies unique counting of only locally present validated artifacts.
        legacy_t1_bytes = b"legacy-thread-1-artifact"
        legacy_t1_name = f"{hashlib.sha256(legacy_t1_bytes).hexdigest()[:16]}-legacy-t1.txt"
        (self.path / "artifacts" / legacy_t1_name).write_bytes(legacy_t1_bytes)
        h_t1 = self.send(
            "Thread 1 handoff",
            sender="alice",
            to="bob",
            thread=q_t1["thread"],
            kind="handoff",
            subject="H in thread 1",
            refs=[
                *q_t1["refs"],
                f"artifact:{legacy_t1_name}",
                "artifact:does-not-exist",
                "artifact:",
            ],
            meta={"phase": "review"},
        )
        # Separate thread 2 without meta.
        q_t2 = self.send(
            "Thread 2 question",
            sender="carol",
            to="bob",
            kind="question",
            subject="Q in thread 2",
        )

        unscoped, warnings = self.store.status(self.session, reader="bob")
        self.assertEqual(warnings, [])
        self.assertNotIn("thread", unscoped)
        self.assertEqual(unscoped["message_count"], 3)
        self.assertEqual(unscoped["thread_count"], 2)
        self.assertEqual(unscoped["artifact_count"], 3)
        self.assertEqual(unscoped["unread_count"], 3)
        open_by_id = {item["id"]: item for item in unscoped["open_questions"]}
        self.assertEqual(open_by_id[q_t1["id"]]["meta"], {"priority": "high"})
        self.assertNotIn("meta", open_by_id[q_t2["id"]])
        self.assertEqual(unscoped["recent_highlights"][0]["id"], h_t1["id"])
        self.assertEqual(unscoped["recent_highlights"][0]["meta"], {"phase": "review"})

        # Add an invalid entry in artifacts/ to prove status --thread preserves artifact warnings.
        (self.path / "artifacts" / "bad-name.txt").write_bytes(b"invalid")
        scoped, scoped_warnings = self.store.status(
            self.session, reader="bob", thread=q_t1["thread"]
        )
        self.assertTrue(any("bad-name.txt" in w for w in scoped_warnings))
        self.assertEqual(scoped["thread"], q_t1["thread"])
        self.assertEqual(scoped["message_count"], 2)
        self.assertEqual(scoped["thread_count"], 1)
        self.assertEqual(scoped["artifact_count"], 2)
        self.assertEqual(scoped["unread_count"], 2)
        self.assertEqual([p["alias"] for p in scoped["peers"]], ["alice"])
        self.assertEqual([item["id"] for item in scoped["open_questions"]], [q_t1["id"]])
        self.assertEqual([item["id"] for item in scoped["recent_highlights"]], [h_t1["id"]])

        with self.assertRaises(Error):
            self.store.status(self.session, thread="not-a-valid-thread-id")

    def test_conflict_diagnostics_surface_filenames_in_scan_and_doctor(self):
        original = self.send("Original body")
        cid = original["id"]
        canonical = f"{cid}.json"
        non_canonical = "provider-conflict-copy.json"
        self.write_record(dict(original, body="Conflicting body"), non_canonical)

        expected = (
            f"Conflicting contents for message {cid} "
            f"({', '.join(repr(n) for n in sorted([canonical, non_canonical]))}); excluded"
        )
        snap = self.store.scan(self.session)
        self.assertIn(cid, snap.conflicts)
        self.assertIn(expected, snap.warnings)

        report = self.store.doctor(session=self.session)
        self.assertFalse(report["ok"])
        self.assertIn(expected, report["issues"])

        # Comma, paren, and control characters in conflicting filenames are repr-quoted and escaped.
        second = self.send("Second body")
        cid2 = second["id"]
        tricky = "conflict (1, 2)\x1b[31m.json"
        self.write_record(dict(second, body="Tricky conflict"), tricky)
        expected2 = (
            f"Conflicting contents for message {cid2} "
            f"({', '.join(repr(n) for n in sorted([f'{cid2}.json', tricky]))}); excluded"
        )
        snap2 = self.store.scan(self.session)
        self.assertIn(expected2, snap2.warnings)
        self.assertTrue(all("\x1b" not in w for w in snap2.warnings))
        report2 = self.store.doctor(session=self.session)
        self.assertIn(expected2, report2["issues"])
        self.assertTrue(all("\x1b" not in issue for issue in report2["issues"]))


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
