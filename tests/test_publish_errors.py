"""Publish error diagnostics distinguish write denial from unsupported filesystems."""

from __future__ import annotations

import contextlib
import errno
import io
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from notedrop import cli, fs
from notedrop.fs import Error
from notedrop.store import Store


class PublishErrorDiagnosticsTest(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.pub_dir = self.root / "pub"
        self.pub_dir.mkdir()

    def _open_dir(self) -> int:
        fd = os.open(self.pub_dir, os.O_RDONLY | os.O_DIRECTORY)
        self.addCleanup(os.close, fd)
        return fd

    def test_open_eacces_and_eperm_report_write_permission_denied_with_target_path(self) -> None:
        fd = self._open_dir()
        target = str(self.pub_dir / "msg.json")
        for code, msg in (
            (errno.EACCES, "Permission denied"),
            (errno.EPERM, "Operation not permitted"),
        ):
            with self.subTest(errno=code):
                with (
                    patch("notedrop.fs.os.open", side_effect=PermissionError(code, msg)),
                    self.assertRaises(Error) as caught,
                ):
                    fs.publish(fd, "msg.json", b"{}")
                text = str(caught.exception)
                self.assertIn(target, text)
                self.assertIn("write permission denied", text)
                self.assertIn("sandbox writable roots", text)
                self.assertNotIn("hard links and fsync", text)
        self.assertEqual(os.listdir(self.pub_dir), [])

    def test_link_eacces_and_eperm_report_write_denied_and_clean_up_temp(self) -> None:
        fd = self._open_dir()
        target = str(self.pub_dir / "linked.json")

        with (
            patch(
                "notedrop.fs.os.link",
                side_effect=PermissionError(errno.EACCES, "Permission denied"),
            ),
            self.assertRaises(Error) as caught_eacces,
        ):
            fs.publish(fd, "linked.json", b"{}")
        text_eacces = str(caught_eacces.exception)
        self.assertIn(target, text_eacces)
        self.assertIn("write permission denied", text_eacces)
        self.assertIn("sandbox writable roots", text_eacces)
        self.assertNotIn("hard links and fsync", text_eacces)
        self.assertEqual(os.listdir(self.pub_dir), [])

        with (
            patch(
                "notedrop.fs.os.link",
                side_effect=PermissionError(errno.EPERM, "Operation not permitted"),
            ),
            self.assertRaises(Error) as caught_eperm,
        ):
            fs.publish(fd, "linked.json", b"{}")
        text_eperm = str(caught_eperm.exception)
        self.assertIn(target, text_eperm)
        self.assertIn("write permission denied", text_eperm)
        self.assertIn("sandbox writable roots", text_eperm)
        self.assertNotIn("hard links and fsync", text_eperm)
        self.assertEqual(os.listdir(self.pub_dir), [])

    def test_unsupported_filesystem_errnos_preserve_hardlink_fsync_diagnostic(self) -> None:
        fd = self._open_dir()
        target = str(self.pub_dir / "unsupported.json")
        for name in ("ENOTSUP", "EOPNOTSUPP", "EXDEV", "EINVAL", "ENOSYS"):
            code = getattr(errno, name, None)
            if code is None:
                continue
            with self.subTest(errno=name):
                with (
                    patch("notedrop.fs.os.link", side_effect=OSError(code, name)),
                    self.assertRaises(Error) as caught,
                ):
                    fs.publish(fd, "unsupported.json", b"{}")
                text = str(caught.exception)
                self.assertIn(target, text)
                self.assertIn("this filesystem must support hard links and fsync", text)
                self.assertEqual(os.listdir(self.pub_dir), [])

        with (
            patch("notedrop.fs.os.fsync", side_effect=OSError(errno.EINVAL, "EINVAL")),
            self.assertRaises(Error) as caught_fsync,
        ):
            fs.publish(fd, "fsync-unsupported.json", b"{}")
        self.assertIn(
            "this filesystem must support hard links and fsync", str(caught_fsync.exception)
        )
        self.assertEqual(os.listdir(self.pub_dir), [])

    def test_erofs_reports_read_only_filesystem(self) -> None:
        fd = self._open_dir()
        target = str(self.pub_dir / "ro.json")
        with (
            patch("notedrop.fs.os.open", side_effect=OSError(errno.EROFS, "Read-only file system")),
            self.assertRaises(Error) as caught,
        ):
            fs.publish(fd, "ro.json", b"{}")
        text = str(caught.exception)
        self.assertIn(target, text)
        self.assertIn("read-only", text)
        self.assertNotIn("hard links and fsync", text)

    def test_fd_path_fallback_uses_leaf_name_when_path_lookup_unavailable(self) -> None:
        fd = self._open_dir()
        with (
            patch("notedrop.fs._fd_path", return_value=None),
            patch(
                "notedrop.fs.os.open",
                side_effect=PermissionError(errno.EPERM, "Operation not permitted"),
            ),
            self.assertRaises(Error) as caught,
        ):
            fs.publish(fd, "fallback.json", b"{}")
        text = str(caught.exception)
        self.assertIn("'fallback.json'", text)
        self.assertIn("write permission denied", text)

    def test_cli_send_write_denied_reports_path_and_permission_error(self) -> None:
        home = self.root / "mail"
        state = self.root / "state"
        store = Store(home, state)
        session = store.new("perm-test", "Check permission diagnostic")
        messages_dir = store.session_path(session) / "messages"

        env = {k: v for k, v in os.environ.items() if not k.startswith("NOTEDROP_")}
        env["NOTEDROP_HOME"] = str(home)
        env["NOTEDROP_STATE_HOME"] = str(state)

        stdout, stderr = io.StringIO(), io.StringIO()
        real_open = os.open

        def deny_tmp_open(path, flags, *args, **kwargs):
            if isinstance(path, str) and path.endswith(".tmp") and (flags & os.O_CREAT):
                raise PermissionError(errno.EPERM, "Operation not permitted", path)
            return real_open(path, flags, *args, **kwargs)

        with (
            patch.dict(os.environ, env, clear=True),
            patch("notedrop.fs.os.open", side_effect=deny_tmp_open),
            contextlib.redirect_stdout(stdout),
            contextlib.redirect_stderr(stderr),
        ):
            code = cli.main(["--session", session, "--as", "alice", "send", "bob", "hello"])

        self.assertEqual(code, 2)
        self.assertEqual(stdout.getvalue(), "")
        self.assertIn(str(messages_dir), stderr.getvalue())
        self.assertIn("write permission denied", stderr.getvalue())
        self.assertIn("sandbox writable roots", stderr.getvalue())
        self.assertNotIn("hard links and fsync", stderr.getvalue())

    def test_real_readonly_messages_dir_reports_write_permission_denied(self) -> None:
        if os.geteuid() == 0:
            self.skipTest("chmod 0o500 does not block writes for root")
        home = self.root / "ro-mail"
        state = self.root / "ro-state"
        store = Store(home, state)
        session = store.new("ro-dir", "Check real chmod denial")
        messages_dir = store.session_path(session) / "messages"
        os.chmod(messages_dir, 0o500)
        self.addCleanup(os.chmod, messages_dir, 0o700)

        with self.assertRaises(Error) as caught:
            store.send(session, "alice", "bob", "blocked")
        text = str(caught.exception)
        self.assertIn(str(messages_dir), text)
        self.assertIn("write permission denied", text)
        self.assertNotIn("hard links and fsync", text)


if __name__ == "__main__":
    unittest.main()
