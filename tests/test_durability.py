"""What was written survives a crash, and two writers at the same moment do not mix."""

import hashlib
import os
import secrets
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

from notedrop import fs
from notedrop.fs import Error
from notedrop.store import Store


class DurabilityTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.source = self.root / "source.txt"
        self.source.write_text("data", encoding="utf-8")
        self.mailbox = Store(self.root / "mail", self.root / "state")

    def exercise(self):
        """Use every path that writes a file."""
        session = self.mailbox.new("demo", "Goal")
        message = self.mailbox.send(
            session, "alice", "bob", "Hello", key="first", attachments=[self.source]
        )
        self.mailbox.reply(session, "bob", message["id"], "Answer")
        self.mailbox.ack(session, "bob", [message["id"]])
        fs.write_output_file(self.root / "out.txt", b"one")
        with self.assertRaises(Error):
            fs.write_output_file(self.root / "out.txt", b"two")
        fs.write_output_file(self.root / "mail" / "forced.txt", b"three", force=True)

    def test_contents_reach_the_disk_before_the_name_and_the_name_before_success(self):
        real = {name: getattr(os, name) for name in ("fsync", "link", "replace", "mkdir", "open")}
        synced = {}  # inode of a file: its size when it was last flushed to disk
        unsynced = {}  # inode of a directory: new names in it that a crash could lose
        named = []

        def add(name, dir_fd):
            unsynced.setdefault(os.fstat(dir_fd).st_ino, []).append(name)
            named.append(name)

        def fsync(fd):
            real["fsync"](fd)
            info = os.fstat(fd)
            synced[info.st_ino] = info.st_size
            unsynced.pop(info.st_ino, None)

        def publish(how):
            def call(source, target, *, src_dir_fd, dst_dir_fd, **options):
                info = os.stat(source, dir_fd=src_dir_fd)
                self.assertEqual(synced.get(info.st_ino), info.st_size, target)
                real[how](source, target, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd, **options)
                add(target, dst_dir_fd)

            return call

        def mkdir(name, mode=0o777, *, dir_fd=None):
            real["mkdir"](name, mode, dir_fd=dir_fd)
            add(name, dir_fd)

        def open_(name, flags, mode=0o777, *, dir_fd=None):
            fd = real["open"](name, flags, mode, dir_fd=dir_fd)
            if flags & os.O_CREAT and not str(name).endswith(".tmp"):
                add(name, dir_fd)
            return fd

        with (
            patch("os.fsync", fsync),
            patch("os.link", publish("link")),
            patch("os.replace", publish("replace")),
            patch("os.mkdir", mkdir),
            patch("os.open", open_),
        ):
            self.exercise()
        self.assertEqual(unsynced, {})
        # Three session files, two messages, an attachment, a receipt and two outputs,
        # and the directories that hold them.
        self.assertGreater(len(named), 9)

    def test_no_file_handle_stays_open(self):
        before = len(os.listdir("/dev/fd"))
        self.exercise()
        self.assertEqual(len(os.listdir("/dev/fd")), before)

    def test_a_key_that_another_process_uses_first_is_refused(self):
        session = self.mailbox.new("demo", "Goal")
        real_scan, real_publish = Store.scan, fs.publish
        other = Store(self.root / "mail", self.root / "other-state")

        def scan_then_lose(mailbox, name):
            result = real_scan(mailbox, name)
            if mailbox is self.mailbox and not raced:
                raced.append(other.send(session, "alice", "bob", "Theirs", key=key))
            return result

        def lose_then_publish(fd, name, content):
            if not raced:
                raced.append(None)
                raced[0] = other.send(session, "alice", "bob", "Theirs", key=key)
            real_publish(fd, name, content)

        for key, race in (
            ("before", patch.object(Store, "scan", scan_then_lose)),
            ("during", patch("notedrop.store.publish", lose_then_publish)),
        ):
            for body in ("Mine", "Theirs"):
                raced = []
                key = f"{key}-{body.lower()}"
                with self.subTest(key=key), race:
                    if body == "Mine":
                        with self.assertRaisesRegex(Error, "already used for a different message"):
                            self.mailbox.send(session, "alice", "bob", body, key=key)
                    else:
                        sent = self.mailbox.send(session, "alice", "bob", body, key=key)
                        self.assertEqual(sent, raced[0])
        snapshot = self.mailbox.scan(session)
        self.assertEqual([m["body"] for m in snapshot.messages], ["Theirs"] * 4)
        self.assertEqual(snapshot.warnings, [])

    def test_an_output_file_that_appears_meanwhile_is_kept(self):
        target = self.root / "out.txt"
        real_link = os.link

        def lose_then_link(*args, **options):
            target.write_text("theirs", encoding="utf-8")
            real_link(*args, **options)

        with patch("os.link", lose_then_link), self.assertRaisesRegex(Error, "already exists"):
            fs.write_output_file(target, b"mine")
        self.assertEqual(target.read_text(encoding="utf-8"), "theirs")
        self.assertEqual(list(self.root.glob(".*.tmp")), [])

    def test_a_keyed_send_returns_its_own_message_when_another_arrives(self):
        session = self.mailbox.new("demo", "Goal")
        real_publish = fs.publish

        def another_arrives(fd, name, content):
            with patch("notedrop.store.publish", real_publish):
                self.mailbox.send(session, "carol", "bob", "Unrelated")
            real_publish(fd, name, content)

        with patch("notedrop.store.publish", another_arrives):
            sent = self.mailbox.send(session, "alice", "bob", "Mine", key="key")
        self.assertEqual((sent["from"], sent["body"]), ("alice", "Mine"))
        self.assertEqual(len(self.mailbox.scan(session).messages), 2)

    def test_a_new_session_never_takes_over_an_existing_name(self):
        now = datetime(2026, 1, 2, 3, 4, tzinfo=UTC)
        real_token = secrets.token_hex

        def new(goal, *suffixes):
            left = list(suffixes)
            token = patch(
                "notedrop.store.secrets.token_hex",
                lambda size: left.pop(0) if size == 4 else real_token(size),
            )
            clock = patch(
                "notedrop.store.datetime", **{"now.return_value.astimezone.return_value": now}
            )
            with token, clock:
                return self.mailbox.new("demo", goal)

        first = new("First", "00000000")
        second = new("Second", "00000000", "11111111")
        with self.assertRaisesRegex(Error, "unique session name"):
            new("Third", *["00000000"] * 10)
        self.assertEqual(self.mailbox.metadata(first)["goal"], "First")
        self.assertEqual(self.mailbox.metadata(second)["goal"], "Second")

    def test_a_reference_has_the_exact_name_of_the_file(self):
        # Older versions kept capital letters. Another machine may have a case-sensitive disk.
        session = self.mailbox.new("demo", "Goal")
        artifacts = self.mailbox.session_path(session) / "artifacts"
        artifacts.mkdir()
        digest = hashlib.sha256(b"data").hexdigest()
        (artifacts / f"{digest}-Source.txt").write_text("data", encoding="utf-8")
        refs = [self.mailbox.attach(session, self.source)["ref"]]
        message = self.mailbox.send(session, "alice", "bob", "Hi", attachments=[self.source])
        for ref in refs + message["refs"]:
            self.assertIn(ref.removeprefix("artifact:"), os.listdir(artifacts))
            self.assertEqual(self.mailbox.fetch_artifact(session, ref), b"data")


if __name__ == "__main__":
    unittest.main()
