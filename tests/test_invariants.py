"""Permanent structural, security, and state-machine invariant tests."""

from __future__ import annotations

import ast
import contextlib
import hashlib
import io
import json
import os
import re
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path
from unittest import mock

from notedrop import cli

REPO = Path(__file__).resolve().parents[1]
PACKAGE = REPO / "notedrop"
BIN_SCRIPT = REPO / "bin" / "notedrop"

FORBIDDEN_CORE_MODULES = frozenset(
    {
        "asyncio",
        "ftplib",
        "http",
        "imaplib",
        "multiprocessing",
        "poplib",
        "smtplib",
        "socket",
        "sqlite3",
        "ssl",
        "subprocess",
        "urllib",
        "webbrowser",
        "xmlrpc",
    }
)

ACK_COMMANDS = frozenset({"ack"})
NON_ACK_COMMANDS = frozenset(
    {
        "artifacts",
        "attach",
        "brief",
        "doctor",
        "export",
        "fetch",
        "inbox",
        "join",
        "ls",
        "new",
        "reply",
        "search",
        "send",
        "show",
        "skill",
        "status",
        "tail",
        "threads",
        "tree",
        "wait",
        "whoami",
    }
)

HOME_PATH_RE = re.compile(r"/(?:Users|home)/[A-Za-z0-9._-]+")
SECRET_PATTERNS = (
    ("github classic token", re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{10,}")),
    ("github fine-grained token", re.compile(r"\b(?:github_pat)_[A-Za-z0-9_]{10,}")),
    ("aws access key", re.compile(r"\b(?:AKIA)[0-9A-Z]{16}\b")),
    ("private key block", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
)
EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@([A-Za-z0-9.-]+\.[A-Za-z]{2,})")
ALLOWED_EMAIL_DOMAINS = frozenset(
    {
        "example.com",
        "example.net",
        "example.org",
        "example.test",
        "users.noreply.github.com",
    }
)
ALLOWED_EMAIL_SUFFIXES = (".example", ".invalid", ".test")


def _imported_top_modules(source: str) -> set[str]:
    tree = ast.parse(source)
    modules: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                modules.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            modules.add(node.module.split(".")[0])
    return modules


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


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
            snap[rel] = ("file", _sha256_file(entry))
    return snap


def _published_inodes(session_dir: Path) -> dict[str, tuple[int, str]]:
    records: dict[str, tuple[int, str]] = {}
    for subdir in ("messages", "artifacts"):
        folder = session_dir / subdir
        if not folder.is_dir():
            continue
        for entry in sorted(folder.iterdir()):
            if entry.is_file() and not entry.is_symlink():
                rel = entry.relative_to(session_dir).as_posix()
                records[rel] = (entry.lstat().st_ino, _sha256_file(entry))
    return records


class StructuralAndSecurityInvariantTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.home = self.root / "home"
        self.state_home = self.root / "state"
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("NOTEDROP_")}
        self.env["NOTEDROP_STATE_HOME"] = str(self.state_home)

    def _run_cli(self, argv: list[str]) -> tuple[int, str, str]:
        raw_out = io.BytesIO()
        stdout = io.TextIOWrapper(raw_out, encoding="utf-8", write_through=True)
        stderr = io.StringIO()
        with (
            mock.patch.dict(os.environ, self.env, clear=True),
            contextlib.redirect_stdout(stdout),
            contextlib.redirect_stderr(stderr),
        ):
            code = cli.main(argv)
        stdout.flush()
        return code, raw_out.getvalue().decode("utf-8", errors="replace"), stderr.getvalue()

    def test_zero_runtime_dependencies_and_stdlib_only_imports(self) -> None:
        with (REPO / "pyproject.toml").open("rb") as handle:
            config = tomllib.load(handle)
        self.assertEqual(config["project"]["dependencies"], [])

        allowed = set(sys.stdlib_module_names) | {"notedrop"}
        targets = [*sorted(PACKAGE.glob("*.py")), BIN_SCRIPT]
        self.assertTrue(targets)
        for path in targets:
            modules = _imported_top_modules(path.read_text(encoding="utf-8"))
            self.assertLessEqual(
                modules,
                allowed,
                f"Non-stdlib import in {path.relative_to(REPO)}: {sorted(modules - allowed)}",
            )
            forbidden = modules & FORBIDDEN_CORE_MODULES
            self.assertEqual(
                forbidden,
                set(),
                f"Forbidden core module import in {path.relative_to(REPO)}: {sorted(forbidden)}",
            )

    def _wait_state(self, session):
        root = hashlib.sha256(os.fsencode(self.home.resolve())).hexdigest()
        claim = Path(root, session, ".claims", "bob")
        return {str(path): ("dir", None) for path in (claim, *claim.parents) if path != Path(".")}

    def test_every_non_ack_subcommand_leaves_receipts_untouched(self) -> None:
        actual_commands = set(cli.parser()._cmd_parsers)
        self.assertEqual(
            actual_commands,
            ACK_COMMANDS | NON_ACK_COMMANDS,
            "Every CLI subcommand must be explicitly classified in ACK_COMMANDS or NON_ACK_COMMANDS",
        )

        home_arg = str(self.home)
        code, out, err = self._run_cli(["--home", home_arg, "new", "inv-check", "Verify read-only"])
        self.assertEqual(code, 0, err)
        session = out.strip()

        sample_file = self.root / "sample.txt"
        sample_file.write_text("attachment payload\n", encoding="utf-8")
        extra_file = self.root / "extra.txt"
        extra_file.write_text("extra attachment\n", encoding="utf-8")
        fetch_out = self.root / "fetched.txt"

        code, out, err = self._run_cli(
            [
                "--home",
                home_arg,
                "--session",
                session,
                "--as",
                "alice",
                "send",
                "bob",
                "Hello bob",
                "--subject",
                "Initial note",
                "--attach",
                str(sample_file),
                "--json",
            ]
        )
        self.assertEqual(code, 0, err)
        sent = json.loads(out)
        msg_id = sent["id"]
        art_ref = sent["refs"][0]

        self.assertEqual(_tree_snapshot(self.state_home), {})

        invocations: dict[str, list[str]] = {
            "new": ["--home", home_arg, "new", "second-session", "Another goal"],
            "ls": ["--home", home_arg, "ls", "--json"],
            "skill": ["skill"],
            "whoami": ["--home", home_arg, "--session", session, "--as", "bob", "whoami", "--json"],
            "join": ["--home", home_arg, "--as", "bob", "join", session],
            "send": [
                "--home",
                home_arg,
                "--session",
                session,
                "--as",
                "bob",
                "send",
                "alice",
                "Hello alice",
                "--json",
            ],
            "reply": [
                "--home",
                home_arg,
                "--session",
                session,
                "--as",
                "bob",
                "reply",
                msg_id,
                "Replying without acking",
                "--json",
            ],
            "inbox": ["--home", home_arg, "--session", session, "--as", "bob", "inbox", "--json"],
            "wait": [
                "--home",
                home_arg,
                "--session",
                session,
                "--as",
                "bob",
                "wait",
                "--timeout",
                "1",
                "--settle",
                "0",
                "--json",
            ],
            "tail": ["--home", home_arg, "--session", session, "--as", "bob", "tail", "--json"],
            "show": [
                "--home",
                home_arg,
                "--session",
                session,
                "--as",
                "bob",
                "show",
                msg_id,
                "--json",
            ],
            "export": [
                "--home",
                home_arg,
                "--session",
                session,
                "--as",
                "bob",
                "export",
                "--format",
                "markdown",
            ],
            "search": [
                "--home",
                home_arg,
                "--session",
                session,
                "--as",
                "bob",
                "search",
                "Hello",
                "--json",
            ],
            "tree": [
                "--home",
                home_arg,
                "--session",
                session,
                "--as",
                "bob",
                "tree",
                msg_id,
                "--json",
            ],
            "threads": [
                "--home",
                home_arg,
                "--session",
                session,
                "--as",
                "bob",
                "threads",
                "--json",
            ],
            "status": ["--home", home_arg, "--session", session, "--as", "bob", "status", "--json"],
            "brief": ["--home", home_arg, "--session", session, "--as", "bob", "brief", "--json"],
            "doctor": ["--home", home_arg, "--session", session, "--as", "bob", "doctor", "--json"],
            "attach": [
                "--home",
                home_arg,
                "--session",
                session,
                "--as",
                "bob",
                "attach",
                str(extra_file),
                "--json",
            ],
            "artifacts": [
                "--home",
                home_arg,
                "--session",
                session,
                "--as",
                "bob",
                "artifacts",
                "--json",
            ],
            "fetch": [
                "--home",
                home_arg,
                "--session",
                session,
                "--as",
                "bob",
                "fetch",
                art_ref,
                "-o",
                str(fetch_out),
            ],
        }
        self.assertEqual(set(invocations), NON_ACK_COMMANDS)

        expected_state = {}
        for name in sorted(NON_ACK_COMMANDS):
            with self.subTest(command=name):
                code, _out, err = self._run_cli(invocations[name])
                self.assertEqual(code, 0, f"{name} failed: {err}")
                if name == "wait":
                    expected_state = self._wait_state(session)
                self.assertEqual(
                    _tree_snapshot(self.state_home),
                    expected_state,
                    f"Non-ack command {name!r} mutated NOTEDROP_STATE_HOME",
                )

        # Confirm `inbox --all-sessions` leaves receipts and .claims untouched.
        code, _out, err = self._run_cli(
            ["--home", home_arg, "--as", "bob", "inbox", "--all-sessions", "--json"]
        )
        self.assertEqual(code, 0, f"inbox --all-sessions failed: {err}")
        self.assertEqual(
            _tree_snapshot(self.state_home),
            expected_state,
            "inbox --all-sessions mutated NOTEDROP_STATE_HOME",
        )

        # Confirm `ack` itself DOES create the receipt under NOTEDROP_STATE_HOME.
        code, _out, err = self._run_cli(
            ["--home", home_arg, "--session", session, "--as", "bob", "ack", msg_id]
        )
        self.assertEqual(code, 0, err)
        state_snap = _tree_snapshot(self.state_home)
        self.assertTrue(
            any(path.endswith(f"/{msg_id}") for path in state_snap),
            f"Expected receipt for {msg_id} in state_home, got {state_snap}",
        )

    def test_published_immutability_and_receipt_isolation_across_lifecycle(self) -> None:
        home_arg = str(self.home)
        code, out, err = self._run_cli(["--home", home_arg, "new", "immutable-demo", "Lifecycle"])
        self.assertEqual(code, 0, err)
        session = out.strip()
        session_dir = self.home / "sessions" / session

        art1 = self.root / "plan.txt"
        art1.write_text("plan v1\n", encoding="utf-8")
        art2 = self.root / "notes.txt"
        art2.write_text("notes v1\n", encoding="utf-8")
        fetch_out = self.root / "downloaded.txt"

        recorded: dict[str, tuple[int, str]] = {}

        def assert_monotonic_immutable() -> None:
            current = _published_inodes(session_dir)
            for rel, prev in recorded.items():
                self.assertIn(rel, current, f"Published file deleted: {rel}")
                self.assertEqual(
                    current[rel],
                    prev,
                    f"Published file mutated or replaced (ino, sha256): {rel}",
                )
            recorded.update(current)

        code, out, err = self._run_cli(
            [
                "--home",
                home_arg,
                "--session",
                session,
                "--as",
                "alice",
                "send",
                "bob",
                "First message",
                "--attach",
                str(art1),
                "--json",
            ]
        )
        self.assertEqual(code, 0, err)
        msg1 = json.loads(out)
        assert_monotonic_immutable()
        self.assertEqual(len(recorded), 2)

        code, out, err = self._run_cli(
            [
                "--home",
                home_arg,
                "--session",
                session,
                "--as",
                "bob",
                "reply",
                msg1["id"],
                "Follow-up reply",
                "--json",
            ]
        )
        self.assertEqual(code, 0, err)
        assert_monotonic_immutable()
        self.assertEqual(len(recorded), 3)

        code, _out, err = self._run_cli(
            [
                "--home",
                home_arg,
                "--session",
                session,
                "--as",
                "alice",
                "attach",
                str(art2),
                "--json",
            ]
        )
        self.assertEqual(code, 0, err)
        assert_monotonic_immutable()
        self.assertEqual(len(recorded), 4)

        for cmd in (
            ["--home", home_arg, "--session", session, "--as", "bob", "inbox", "--json"],
            ["--home", home_arg, "--session", session, "--as", "bob", "brief", "--json"],
            ["--home", home_arg, "--session", session, "--as", "bob", "export"],
            ["--home", home_arg, "--session", session, "--as", "bob", "doctor", "--json"],
            [
                "--home",
                home_arg,
                "--session",
                session,
                "--as",
                "bob",
                "fetch",
                msg1["refs"][0],
                "-o",
                str(fetch_out),
            ],
            ["--home", home_arg, "--session", session, "--as", "bob", "ack", msg1["id"]],
            ["--home", home_arg, "--session", session, "--as", "bob", "inbox", "--all", "--json"],
        ):
            code, _out, err = self._run_cli(cmd)
            self.assertEqual(code, 0, err)
            assert_monotonic_immutable()

        # Verify zero symlinks, zero leftover .tmp files, and zero receipts under NOTEDROP_HOME.
        for entry in self.home.rglob("*"):
            rel = entry.relative_to(self.home).as_posix()
            self.assertFalse(entry.is_symlink(), f"Unexpected symlink in NOTEDROP_HOME: {rel}")
            self.assertFalse(entry.name.endswith(".tmp"), f"Leftover temp file in home: {rel}")
            self.assertFalse(
                entry.name.startswith(".seen"), f"Receipt file leaked into home: {rel}"
            )
            self.assertNotIn(
                "/receipts/", f"/{rel}/", f"Receipts directory leaked into home: {rel}"
            )
            self.assertNotEqual(
                entry.name,
                msg1["id"],
                f"Bare message-ID receipt file leaked into NOTEDROP_HOME: {rel}",
            )

    def test_v1_v2_and_legacy_16hex_artifacts_never_silently_migrated_and_wait_expect_never_acks(
        self,
    ) -> None:
        home_arg = str(self.home)
        code, out, err = self._run_cli(["--home", home_arg, "new", "compat-inv", "No migration"])
        self.assertEqual(code, 0, err)
        session = out.strip()
        session_dir = self.home / "sessions" / session
        messages_dir = session_dir / "messages"
        artifacts_dir = session_dir / "artifacts"
        artifacts_dir.mkdir()

        v1_id = "1" * 32
        v1_path = messages_dir / f"{v1_id}.json"
        v1_path.write_text(
            json.dumps(
                {
                    "v": 1,
                    "id": v1_id,
                    "session": session,
                    "ts": 1700000000001,
                    "from": "alice",
                    "to": "bob",
                    "thread": v1_id,
                    "in_reply_to": None,
                    "body": "Legacy v1 message",
                }
            ),
            encoding="utf-8",
        )

        legacy_art_bytes = b"legacy-16-hex-bytes"
        legacy_art_name = f"{hashlib.sha256(legacy_art_bytes).hexdigest()[:16]}-Legacy.txt"
        legacy_art_path = artifacts_dir / legacy_art_name
        legacy_art_path.write_bytes(legacy_art_bytes)

        v2_id = "2" * 32
        v2_path = messages_dir / f"{v2_id}.json"
        v2_path.write_text(
            json.dumps(
                {
                    "v": 2,
                    "id": v2_id,
                    "session": session,
                    "ts": 1700000000002,
                    "from": "alice",
                    "to": ["bob"],
                    "thread": v2_id,
                    "in_reply_to": None,
                    "kind": "handoff",
                    "subject": "Legacy v2",
                    "refs": [f"artifact:{legacy_art_name}"],
                    "body": "Legacy v2 message",
                }
            ),
            encoding="utf-8",
        )

        legacy_before = _published_inodes(session_dir)
        fetch_out = self.root / "legacy-fetched.txt"

        expected_state = {}
        for argv, expected_code in (
            (["--home", home_arg, "--session", session, "--as", "bob", "inbox", "--json"], 0),
            (
                [
                    "--home",
                    home_arg,
                    "--session",
                    session,
                    "--as",
                    "bob",
                    "status",
                    "--thread",
                    v2_id,
                    "--json",
                ],
                0,
            ),
            (["--home", home_arg, "--session", session, "--as", "bob", "brief", "--json"], 0),
            (["--home", home_arg, "--session", session, "--as", "bob", "export"], 0),
            (["--home", home_arg, "--session", session, "--as", "bob", "artifacts", "--json"], 0),
            (
                [
                    "--home",
                    home_arg,
                    "--session",
                    session,
                    "--as",
                    "bob",
                    "fetch",
                    f"artifact:{legacy_art_name}",
                    "-o",
                    str(fetch_out),
                ],
                0,
            ),
            (
                [
                    "--home",
                    home_arg,
                    "--session",
                    session,
                    "--as",
                    "bob",
                    "wait",
                    "--expect",
                    "alice",
                    "--timeout",
                    "1",
                    "--settle",
                    "0",
                    "--json",
                ],
                0,
            ),
            (
                [
                    "--home",
                    home_arg,
                    "--session",
                    session,
                    "--as",
                    "bob",
                    "wait",
                    "--expect",
                    "alice,carol",
                    "--timeout",
                    "0.05",
                    "--interval",
                    "0.05",
                    "--settle",
                    "0",
                    "--json",
                ],
                4,
            ),
            (
                [
                    "--home",
                    home_arg,
                    "--session",
                    session,
                    "--as",
                    "carol",
                    "send",
                    "bob",
                    "New v3 message",
                    "--meta",
                    "phase=verify",
                    "--json",
                ],
                0,
            ),
        ):
            code, _out, err = self._run_cli(argv)
            self.assertEqual(code, expected_code, f"Command {argv} failed: {err}")
            if "wait" in argv:
                expected_state = self._wait_state(session)
            self.assertEqual(
                _tree_snapshot(self.state_home), expected_state, f"State mutated by {argv}"
            )
            current = _published_inodes(session_dir)
            for rel, prev in legacy_before.items():
                self.assertEqual(
                    current.get(rel), prev, f"Legacy published file modified or removed: {rel}"
                )

    def test_privacy_and_fixture_hygiene(self) -> None:
        scan_roots = (
            REPO / "tests",
            REPO / "properties",
            REPO / ".agents" / "skills" / "verify-notedrop",
            REPO / ".github" / "scripts" / "fixtures",
            REPO / "sessions" / "examples",
        )
        scanned = 0
        for root in scan_roots:
            self.assertTrue(root.is_dir(), f"Expected hygiene scan root missing: {root}")
            for path in sorted(root.rglob("*")):
                if not path.is_file() or "__pycache__" in path.parts or path.suffix == ".pyc":
                    continue
                scanned += 1
                rel = path.relative_to(REPO).as_posix()
                text = path.read_text(encoding="utf-8")
                self.assertIsNone(
                    HOME_PATH_RE.search(text),
                    f"Personal home path found in {rel}",
                )
                for label, pattern in SECRET_PATTERNS:
                    self.assertIsNone(
                        pattern.search(text),
                        f"Potential {label} found in {rel}",
                    )
                for match in EMAIL_RE.finditer(text):
                    domain = match.group(1).lower()
                    allowed = domain in ALLOWED_EMAIL_DOMAINS or domain.endswith(
                        ALLOWED_EMAIL_SUFFIXES
                    )
                    self.assertTrue(
                        allowed,
                        f"Non-synthetic email {match.group(0)!r} found in {rel}",
                    )
        self.assertGreater(scanned, 0)


if __name__ == "__main__":
    unittest.main()
