"""The ack step the guides teach must not acknowledge mail the reader never saw."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from notedrop.instructions import AGENT_GUIDE

REPO = Path(__file__).resolve().parents[1]
GUIDES = {
    "session guide": AGENT_GUIDE,
    "skill": (REPO / "notedrop" / "SKILL.md").read_text(encoding="utf-8"),
    "quickstart": (REPO / "docs" / "agent-quickstart.md").read_text(encoding="utf-8"),
}


class AckGuidanceTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("NOTEDROP_")}
        self.env.update(NOTEDROP_HOME=str(root / "mail"), NOTEDROP_STATE_HOME=str(root / "state"))
        self.env["NOTEDROP_SESSION"] = self.run_cli("new", "ack", "Ack guidance").stdout.strip()

    def run_cli(self, *args):
        result = subprocess.run(
            [sys.executable, "-m", "notedrop", *args],
            env=self.env,
            cwd=REPO,
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return result

    def test_guides_teach_ack_by_id_and_state_the_ack_all_hazard(self):
        for name, text in GUIDES.items():
            with self.subTest(guide=name):
                flat = " ".join(text.split())
                self.assertTrue(
                    "arrived after your last read" in flat,
                    f"{name} does not say that ack --all takes mail the reader never saw",
                )
                self.assertFalse(
                    "(or `ack --all" in flat,
                    f"{name} still offers ack --all as the routine ack step",
                )

    def test_ack_by_id_leaves_a_late_message_unread_and_ack_all_takes_it(self):
        self.run_cli("--as", "alice", "send", "bob", "first")
        shown = json.loads(self.run_cli("--as", "bob", "wait", "--timeout", "5", "--json").stdout)
        self.assertEqual(len(shown), 1)
        # A second message lands while bob is still handling the batch he was shown.
        late = self.run_cli("--as", "alice", "send", "bob", "second").stdout.strip()

        self.run_cli("--as", "bob", "ack", *[message["id"] for message in shown])
        unread = json.loads(self.run_cli("--as", "bob", "inbox", "--json").stdout)
        self.assertEqual([message["id"] for message in unread], [late])

        # The hazard the guides now state: --all takes mail bob was never shown.
        acked = json.loads(self.run_cli("--as", "bob", "ack", "--all", "--json").stdout)
        self.assertEqual(acked, [late])
        self.assertEqual(json.loads(self.run_cli("--as", "bob", "inbox", "--json").stdout), [])


if __name__ == "__main__":
    unittest.main()
