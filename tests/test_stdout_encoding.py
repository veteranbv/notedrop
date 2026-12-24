"""A locale that is not UTF-8 must not hide a message or fail a finished send."""

import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from notedrop import cli

REPO = Path(__file__).resolve().parents[1]
BODY = "caf\u00e9 \u2192 \U0001f600"


class StdoutEncodingTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("NOTEDROP_")}
        self.env.update(NOTEDROP_HOME=str(root / "mail"), NOTEDROP_STATE_HOME=str(root / "state"))
        self.env["NOTEDROP_SESSION"] = self.run_cli("utf-8", "new", "text", BODY).strip()

    def run_cli(self, encoding, *args, body=None):
        result = subprocess.run(
            [sys.executable, "-m", "notedrop", *args],
            env={**self.env, "PYTHONUTF8": "0", "PYTHONIOENCODING": encoding},
            cwd=REPO,
            capture_output=True,
            input=body and body.encode(),
            timeout=15,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.decode(encoding.partition(":")[0])

    def test_json_is_the_same_message_in_every_encoding(self):
        for encoding in ("ascii", "latin-1", "utf-8"):
            with self.subTest(encoding=encoding):
                sent = json.loads(
                    self.run_cli(
                        encoding, "--as", "al", "send", "bo", "--stdin", "--json", body=BODY
                    )
                )
                self.assertEqual(sent["body"], BODY)
                for command in (("inbox",), ("wait",), ("search", "caf"), ("show", sent["id"])):
                    output = self.run_cli(encoding, "--as", "bo", *command, "--json")
                    message = json.loads(output)
                    self.assertEqual(message[-1] if isinstance(message, list) else message, sent)
                    self.assertEqual(output.isascii(), encoding != "utf-8")
                self.run_cli("utf-8", "--as", "bo", "ack", sent["id"])

    def test_text_shows_what_the_encoding_has_and_escapes_the_rest(self):
        self.run_cli("utf-8", "--as", "al", "send", "bo", "--stdin", body=BODY)
        for encoding, shown in (
            ("ascii", r"caf\xe9 \u2192 \U0001f600"),
            ("latin-1", "caf\u00e9 \\u2192 \\U0001f600"),
            ("ascii:replace", "caf? ? ?"),
            ("utf-8", BODY),
        ):
            for command in ("inbox", "tail", "brief", "export"):
                with self.subTest(encoding=encoding, command=command):
                    self.assertIn(shown, self.run_cli(encoding, "--as", "bo", command))

    def test_an_embedded_call_leaves_the_stream_of_its_caller_alone(self):
        stream = io.TextIOWrapper(io.BytesIO(), encoding="ascii")
        with patch.dict(os.environ, self.env), patch("sys.stdout", stream):
            self.assertEqual(cli.main(["whoami"]), 0)
        self.assertEqual(stream.errors, "strict")

    def test_brief_counts_the_bytes_it_prints(self):
        self.env["NOTEDROP_SESSION"] = self.run_cli("utf-8", "new", "long", BODY * 200).strip()
        for _ in range(4):
            self.run_cli("utf-8", "--as", "al", "send", "bo", "--stdin", body=BODY * 200)
        for encoding in ("ascii", "ascii:xmlcharrefreplace", "latin-1", "utf-8"):
            for limit in (512, 700, 4000, 16000):
                for form in ((), ("--json",)):
                    with self.subTest(encoding=encoding, limit=limit, form=form):
                        output = self.run_cli(
                            encoding, "--as", "bo", "brief", "--max-bytes", str(limit), *form
                        )
                        self.assertLessEqual(len(output.encode()), limit)
                        if form:
                            json.loads(output)


if __name__ == "__main__":
    unittest.main()
