"""What the CLI accepts stays readable, inside its directory and closed to other users."""

import json
import os
import stat
import tempfile
import unittest
from functools import partial
from pathlib import Path

from notedrop import fs, store
from notedrop.fs import Error
from notedrop.store import Store


class LimitsTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()

    def test_the_largest_message_can_be_read_back(self):
        mailbox = Store(self.root / "mail", self.root / "state")
        session = mailbox.new("s" * 40, "Goal")
        # JSON needs six bytes for this one, more than for any other character.
        wide = "\x01"
        peers = [f"{i:02d}".ljust(64, "p") for i in range(store.RECIPIENT_LIMIT)]
        largest = mailbox.send(
            session,
            peers[0],
            peers,
            wide * store.BODY_LIMIT,
            thread="0" * 32,
            kind="question",
            subject=wide * store.SUBJECT_LIMIT,
            refs=[
                f"{i:02d}".ljust(store.REF_LIMIT_BYTES, wide) for i in range(store.REF_LIMIT_COUNT)
            ],
            meta={
                f"k{i:02d}".ljust(64, "k"): wide * store.META_VALUE_LIMIT
                for i in range(store.META_LIMIT_COUNT)
            },
        )
        snapshot = mailbox.scan(session)
        self.assertEqual(snapshot.warnings, [])
        self.assertEqual(snapshot.messages, [largest])

    def test_a_name_that_is_not_one_plain_component_is_refused(self):
        (self.root / "inner").mkdir()
        (self.root / "secret.json").write_text("{}", encoding="utf-8")
        for name in ("", ".", "..", "../secret.json", "/etc/hosts", "a/b", "a\x00b"):
            with self.subTest(name=name), fs.directory(self.root, "inner") as fd:
                for use in (
                    partial(fs.read_bytes, fd, name, 10),
                    partial(fs.publish, fd, name, b"x"),
                    partial(fs.touch_exclusive, fd, name),
                    fs.directory(self.root, "inner", name).__enter__,
                    fs.directory(self.root, "inner", name, create=True).__enter__,
                ):
                    with self.assertRaisesRegex(Error, "Invalid path component"):
                        use()
        self.assertEqual(sorted(os.listdir(self.root)), ["inner", "secret.json"])
        self.assertEqual(os.listdir(self.root / "inner"), [])

    def test_other_users_cannot_open_anything_that_notedrop_creates(self):
        self.addCleanup(os.umask, os.umask(0))
        source = self.root / "source.txt"
        source.write_text("data", encoding="utf-8")
        created = self.root / "created"
        mailbox = Store(created / "new" / "mail", created / "state")
        session = mailbox.new("demo", "Goal")
        message = mailbox.send(session, "alice", "bob", "Hello", attachments=[source])
        mailbox.wait(session, "bob", timeout=5)
        mailbox.ack(session, "bob", [message["id"]])
        fs.write_output_file(created / "copy.txt", b"data")
        paths = [created, *created.rglob("*")]
        # The guide, the message, its attachment, the receipt and the claim are all there.
        self.assertEqual(sum(path.is_file() for path in paths), 7)
        self.assertTrue(any(path.parent.name == ".claims" for path in paths))
        for path in paths:
            with self.subTest(path=path.relative_to(self.root).as_posix()):
                expected = 0o700 if path.is_dir() else 0o600
                self.assertEqual(stat.S_IMODE(path.lstat().st_mode), expected)

    def test_an_oversized_or_unreadable_goal_creates_no_session(self):
        mailbox = Store(self.root / "mail", self.root / "state")
        for goal in ("x" * (store.BODY_LIMIT + 1), "\ud800", None):
            with self.subTest(goal=str(goal)[:1]), self.assertRaisesRegex(Error, "[Gg]oal"):
                mailbox.new("demo", goal)
        self.assertFalse((self.root / "mail").exists())
        self.assertEqual(
            len(mailbox.metadata(mailbox.new("demo", "x" * store.BODY_LIMIT))["goal"]),
            store.BODY_LIMIT,
        )

    def test_damaged_session_metadata_is_refused(self):
        mailbox = Store(self.root / "mail", self.root / "state")
        session = mailbox.new("demo", "Goal")
        path = mailbox.session_path(session) / "session.json"
        good = json.loads(path.read_text(encoding="utf-8"))
        for change in (
            {"v": 2},
            {"v": True},
            {"name": "20260101-0000-other-00000000"},
            {"created": -1},
            {"created": store.MAX_TIMESTAMP_MS + 1},
            {"created": "0"},
            {"goal": None},
            {"goal": "x" * (store.BODY_LIMIT + 1)},
            {"goal": "\ud800"},
            {"extra": 1},
        ):
            with self.subTest(change=str(change)[:40]):
                path.write_text(json.dumps(good | change), encoding="utf-8")
                with self.assertRaisesRegex(Error, "session metadata|Session goal"):
                    mailbox.send(session, "alice", "bob", "Hello")
        self.assertEqual(os.listdir(path.parent / "messages"), [])
        path.write_text(json.dumps(good), encoding="utf-8")
        mailbox.send(session, "alice", "bob", "Hello")

    def test_bad_arguments_are_refused_before_anything_happens(self):
        mailbox = Store(self.root / "mail", self.root / "state")
        session = mailbox.new("demo", "Goal")
        for arguments in (
            {"kinds": ["unknown"]},
            {"sender": "Not An Alias"},
            {"thread": "short"},
            {"expect": 5},
            {"expect": []},
            {"expect": [5]},
        ):
            with self.subTest(wait=arguments), self.assertRaises(Error):
                mailbox.wait(session, "bob", timeout=0.05, interval=0.05, **arguments)
        for arguments in ({"thread": "short"}, {"attachments": "one.txt"}):
            with self.subTest(send=arguments), self.assertRaises(Error):
                mailbox.send(session, "alice", "bob", "Hello", **arguments)
        self.assertEqual(os.listdir(mailbox.session_path(session) / "messages"), [])

    def test_a_folder_watch_ignores_hidden_and_unrelated_files(self):
        for name in ("a.json", ".b.json", "c.txt", ".d.tmp"):
            (self.root / name).write_text("{}", encoding="utf-8")
        with fs.directory(self.root) as fd:
            self.assertEqual({entry[0] for entry in fs.dir_fingerprint(fd)}, {"a.json"})


if __name__ == "__main__":
    unittest.main()
