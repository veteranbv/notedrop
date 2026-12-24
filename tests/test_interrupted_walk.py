"""An interrupt raised at any line of a directory walk must surface as that interrupt.

The CLI's SIGINT and SIGTERM handlers raise from wherever the signal lands. A walk that
closes a descriptor and only then repoints its variable lets the cleanup close it twice,
and the resulting EBADF replaces the interrupt (exit 2 where 130 or 143 is documented).
"""

import contextlib
import io
import os
import sys
import tempfile
import unittest
from pathlib import Path

from notedrop import cli, fs

DIRECTORY_CODE = fs.directory.__wrapped__.__code__
MKDIR_CODE = fs._mkdir_parents_0700.__code__


def lines_of(code):
    return sorted({line for _, _, line in code.co_lines() if line is not None})


def interrupted_at(code, lineno, exc_type, call, *args):
    """Run call(*args); raise exc_type the first time `code` is about to execute `lineno`."""
    fired = []

    def local(frame, event, _arg):
        if event == "line" and frame.f_lineno == lineno and not fired:
            fired.append(lineno)
            raise exc_type
        return local

    def tracer(frame, _event, _arg):
        return local if frame.f_code is code else None

    previous = sys.gettrace()
    sys.settrace(tracer)
    try:
        return call(*args), bool(fired)
    finally:
        sys.settrace(previous)


class InterruptedWalkTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()

    def test_interrupt_at_any_line_of_a_walk_is_not_replaced(self):
        def walk(root):
            with fs.directory(root, "a", "b", create=True):
                pass

        cases = ((DIRECTORY_CODE, walk), (MKDIR_CODE, fs._mkdir_parents_0700))
        for code, call in cases:
            for lineno in lines_of(code):
                target = self.root / code.co_name / str(lineno) / "x" / "y"
                # KeyboardInterrupt or a clean return are fine. An OSError is the bug.
                with (
                    self.subTest(function=code.co_name, line=lineno),
                    contextlib.suppress(KeyboardInterrupt),
                ):
                    interrupted_at(code, lineno, KeyboardInterrupt, call, target)

    def test_cli_keeps_the_signal_exit_code_wherever_the_walk_is_interrupted(self):
        env = {
            "NOTEDROP_HOME": str(self.root / "mail"),
            "NOTEDROP_STATE_HOME": str(self.root / "st"),
        }
        saved = {key: os.environ.get(key) for key in env}
        os.environ.update(env)
        self.addCleanup(
            lambda: [
                os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)
                for k, v in saved.items()
            ]
        )
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(cli.main(["new", "walk", "Interrupted walk"]), 0)
        session = out.getvalue().split()[0]
        argv = ["--session", session, "--as", "bob", "inbox"]
        hit = 0
        for exc_type, want in ((cli._Terminated, 143), (KeyboardInterrupt, 130)):
            for lineno in lines_of(DIRECTORY_CODE):
                sink = io.StringIO()
                with contextlib.redirect_stdout(sink), contextlib.redirect_stderr(sink):
                    code, fired = interrupted_at(DIRECTORY_CODE, lineno, exc_type, cli.main, argv)
                if fired:
                    hit += 1
                    with self.subTest(signal=want, line=lineno):
                        self.assertEqual(code, want, sink.getvalue())
        self.assertGreater(hit, 10, "the walk was interrupted at too few lines to mean anything")


if __name__ == "__main__":
    unittest.main()
