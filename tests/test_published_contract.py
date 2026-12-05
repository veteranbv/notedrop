"""Published numbers have to match the code. Docs-only CI still runs this file."""

import hashlib
import re
import unittest
from pathlib import Path

from notedrop.cli import parser
from notedrop.store import deterministic_key_id

REPO = Path(__file__).resolve().parents[1]
EXIT_CODES = {0, 2, 3, 4, 130, 143}
CONTRACT_PATHS = ("README.md", "docs/protocol.md", "docs/commands.md")


def _exit_codes(text):
    return {int(number) for number in re.findall(r"\b\d+\b", text)}


class PublishedContractTest(unittest.TestCase):
    def test_idempotency_formula_matches_code(self):
        protocol = (REPO / "docs/protocol.md").read_text()
        publication = protocol.split("## Publication", 1)[1].split("## Acknowledgements", 1)[0]
        self.assertIn("hexdigest()[:32]", publication)
        self.assertNotIn("[:16]", publication)
        self.assertIn("notedrop:v2:key", publication)
        session = "20260101-1200-demo-collab-1a2b3c4d"
        sender = "alice"
        key = "retry-token"
        payload = f"notedrop:v2:key\x00{session}\x00{sender}\x00{key}".encode()
        derived = hashlib.sha256(payload).hexdigest()[:32]
        self.assertEqual(derived, deterministic_key_id(session, sender, key))
        self.assertEqual(len(derived), 32)

    def test_exit_codes_match_help_command_reference_and_protocol(self):
        epilog = parser().epilog
        self.assertIn("Exit codes:", epilog)
        documented = _exit_codes(epilog)
        self.assertTrue(EXIT_CODES <= documented)
        commands = (REPO / "docs/commands.md").read_text()
        protocol = (REPO / "docs/protocol.md").read_text()
        for code in documented:
            self.assertIn(f"`{code}`", commands)
            self.assertRegex(protocol, rf"(?m)^- {code}:")
        readme = (REPO / "README.md").read_text()
        callout = readme.split("If you are an agent", 1)[1].split("## ", 1)[0]
        self.assertIn("notedrop --help", callout)
        self.assertNotRegex(callout, r"`\d+`")

    def test_contract_docs_still_run_tests(self):
        workflow = (REPO / ".github/workflows/ci.yml").read_text()
        self.assertIn("|".join(CONTRACT_PATHS), workflow)
