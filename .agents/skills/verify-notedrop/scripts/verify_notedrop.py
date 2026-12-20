#!/usr/bin/env python3
"""Isolated end-to-end empirical verification harness for notedrop.

Drives the real notedrop CLI across fresh subprocesses using dedicated temporary
NOTEDROP_HOME and NOTEDROP_STATE_HOME directories, verifies observable output
and on-disk state side effects, optionally writes proof artifacts to an external
--evidence-dir, and cleans up all temporary mailboxes and spawned child PIDs.
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[4]
BIN_NOTEDROP = REPO_ROOT / "bin" / "notedrop"
DEFAULT_SUBPROCESS_TIMEOUT = 15.0
FEATURES = ("delivery", "idempotency", "acknowledgement", "recovery")


class VerificationFailure(Exception):
    """Raised when an empirical verification assertion fails."""


@dataclass
class CommandRecord:
    argv: list[str]
    returncode: int
    stdout: str
    stderr: str
    elapsed_s: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "argv": self.argv,
            "returncode": self.returncode,
            "stdout": self.stdout,
            "stderr": self.stderr,
            "elapsed_s": round(self.elapsed_s, 4),
        }


class IsolatedHarness:
    """Manage one isolated temporary notedrop environment and tracked child PIDs."""

    def __init__(self, python_exe: str, timeout: float, repo_root: Path = REPO_ROOT) -> None:
        self.python_exe = python_exe
        self.timeout = timeout
        self.repo_root = repo_root.resolve()
        self.bin_script = self.repo_root / "bin" / "notedrop"
        if not self.bin_script.is_file():
            raise VerificationFailure(f"notedrop launcher not found: {self.bin_script}")

        self.temp_root = Path(tempfile.mkdtemp(prefix="notedrop-verify-")).resolve()
        self.home = self.temp_root / "home"
        self.state_home = self.temp_root / "state"
        self.home.mkdir(mode=0o700)
        self.state_home.mkdir(mode=0o700)
        self._children: list[subprocess.Popen[str]] = []

    def base_env(self) -> dict[str, str]:
        env = {k: v for k, v in os.environ.items() if not k.startswith("NOTEDROP_")}
        env["NOTEDROP_HOME"] = str(self.home)
        env["NOTEDROP_STATE_HOME"] = str(self.state_home)
        env["PYTHONUNBUFFERED"] = "1"
        return env

    def _cmd(self, args: list[str]) -> list[str]:
        return [self.python_exe, str(self.bin_script), *args]

    def run_cli(
        self,
        args: list[str],
        *,
        expected_code: int | None = 0,
        stdin_text: str | None = None,
        timeout: float | None = None,
    ) -> CommandRecord:
        cmd = self._cmd(args)
        start = time.monotonic()
        proc = subprocess.run(  # noqa: S603
            cmd,
            cwd=self.repo_root,
            env=self.base_env(),
            input=stdin_text,
            capture_output=True,
            text=True,
            timeout=timeout or self.timeout,
            check=False,
        )
        rec = CommandRecord(
            argv=args,
            returncode=proc.returncode,
            stdout=proc.stdout,
            stderr=proc.stderr,
            elapsed_s=time.monotonic() - start,
        )
        if expected_code is not None and rec.returncode != expected_code:
            raise VerificationFailure(
                f"Command {args!r} exited {rec.returncode} (expected {expected_code}). "
                f"stdout={rec.stdout!r} stderr={rec.stderr!r}"
            )
        return rec

    def spawn_cli(self, args: list[str]) -> subprocess.Popen[str]:
        proc = subprocess.Popen(  # noqa: S603
            self._cmd(args),
            cwd=self.repo_root,
            env=self.base_env(),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
        self._children.append(proc)
        return proc

    def root_id(self) -> str:
        return hashlib.sha256(os.fsencode(self.home.resolve())).hexdigest()

    def receipt_path(self, session: str, reader: str, message_id: str) -> Path:
        return self.state_home / self.root_id() / session / reader / message_id

    def claim_dir(self, session: str, reader: str) -> Path:
        return self.state_home / self.root_id() / session / ".claims" / reader

    def message_files(self, session: str) -> dict[str, tuple[int, str]]:
        messages_dir = self.home / "sessions" / session / "messages"
        if not messages_dir.is_dir():
            return {}
        out: dict[str, tuple[int, str]] = {}
        for entry in sorted(messages_dir.iterdir()):
            if entry.name.endswith(".json") and not entry.name.startswith("."):
                stat_info = entry.lstat()
                digest = hashlib.sha256(entry.read_bytes()).hexdigest()
                out[entry.name] = (stat_info.st_ino, digest)
        return out

    def list_receipts(self, session: str, reader: str) -> list[str]:
        receipt_dir = self.state_home / self.root_id() / session / reader
        if not receipt_dir.is_dir():
            return []
        return sorted(p.name for p in receipt_dir.iterdir() if p.is_file() and not p.is_symlink())

    def terminate_children(self) -> list[int]:
        terminated: list[int] = []
        for proc in self._children:
            if proc.poll() is not None:
                continue
            terminated.append(proc.pid)
            try:
                os.killpg(proc.pid, signal.SIGTERM)
            except ProcessLookupError:
                continue
            try:
                proc.wait(timeout=3.0)
            except subprocess.TimeoutExpired:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(proc.pid, signal.SIGKILL)
                proc.wait(timeout=3.0)
            if proc.stdout is not None:
                proc.stdout.close()
            if proc.stderr is not None:
                proc.stderr.close()
        self._children.clear()
        return terminated

    def cleanup(self, *, keep_temp: bool = False) -> dict[str, Any]:
        terminated = self.terminate_children()
        removed = False
        if not keep_temp and self.temp_root.exists():
            shutil.rmtree(self.temp_root)
            removed = not self.temp_root.exists()
        return {
            "temp_root": str(self.temp_root),
            "temp_removed": removed,
            "kept_temp": keep_temp,
            "terminated_child_pids": terminated,
        }


def _assert(condition: bool, message: str) -> None:
    if not condition:
        raise VerificationFailure(message)


def _parse_json(rec: CommandRecord, label: str) -> Any:
    try:
        return json.loads(rec.stdout)
    except json.JSONDecodeError as exc:
        raise VerificationFailure(
            f"{label} returned invalid JSON: {exc}; stdout={rec.stdout!r}"
        ) from exc


def run_doctor(harness: IsolatedHarness) -> dict[str, Any]:
    """Read-only readiness check confirming isolated storage and healthy CLI."""
    version_rec = harness.run_cli(["--version"])
    who_rec = harness.run_cli(["whoami", "--json"])
    doc_rec = harness.run_cli(["doctor", "--json"])

    who = _parse_json(who_rec, "whoami --json")
    doc = _parse_json(doc_rec, "doctor --json")

    live_home = (Path.home() / ".notedrop").resolve()
    live_state = (Path.home() / ".local" / "state" / "notedrop").resolve()
    resolved_home = Path(who["home"]["value"]).resolve()
    resolved_state = Path(who["state_home"]["value"]).resolve()

    _assert(
        version_rec.stdout.startswith("notedrop "),
        f"Unexpected version output: {version_rec.stdout!r}",
    )
    _assert(who["home"]["source"] == "NOTEDROP_HOME", f"Unexpected home source: {who['home']}")
    _assert(
        who["state_home"]["source"] == "NOTEDROP_STATE_HOME",
        f"Unexpected state_home source: {who['state_home']}",
    )
    _assert(resolved_home == harness.home.resolve(), "whoami home does not match temp home")
    _assert(
        resolved_state == harness.state_home.resolve(),
        "whoami state_home does not match temp state",
    )
    _assert(
        not (resolved_home.is_relative_to(live_home) or live_home.is_relative_to(resolved_home)),
        "Refusing to drive live ~/.notedrop",
    )
    _assert(
        not (
            resolved_state.is_relative_to(live_state) or live_state.is_relative_to(resolved_state)
        ),
        "Refusing to drive live ~/.local/state/notedrop",
    )
    _assert(doc.get("ok") is True, f"doctor reported issues: {doc}")
    _assert(doc.get("state_outside_home") is True, f"state overlaps home: {doc}")
    _assert(doc.get("issues") == [], f"Unexpected doctor issues: {doc}")

    return {
        "feature": "doctor",
        "passed": True,
        "version": version_rec.stdout.strip(),
        "whoami": who,
        "doctor": doc,
    }


def _create_session(harness: IsolatedHarness, slug: str, goal: str) -> tuple[str, CommandRecord]:
    rec = harness.run_cli(["new", slug, goal])
    session = rec.stdout.strip()
    _assert(bool(session), f"Empty session name from `new {slug}`")
    return session, rec


def verify_delivery(harness: IsolatedHarness) -> dict[str, Any]:
    """Two independent CLI processes send, receive via wait, and inspect via show/inbox."""
    session, new_rec = _create_session(
        harness, "verify-delivery", "Two-process filesystem delivery"
    )

    wait_args = [
        "--session",
        session,
        "--as",
        "bob",
        "wait",
        "--timeout",
        "10",
        "--interval",
        "0.05",
        "--settle",
        "0.05",
        "--json",
    ]
    wait_start = time.monotonic()
    waiter = harness.spawn_cli(wait_args)

    # Confirm the blocking waiter process is armed via its local .claims/bob lock directory.
    claim_path = harness.claim_dir(session, "bob")
    armed_deadline = time.monotonic() + 5.0
    while time.monotonic() < armed_deadline:
        if waiter.poll() is not None:
            out, err = waiter.communicate(timeout=2.0)
            raise VerificationFailure(
                f"wait exited prematurely with code {waiter.returncode}: stdout={out!r} stderr={err!r}"
            )
        if claim_path.is_dir():
            break
        time.sleep(0.02)
    _assert(claim_path.is_dir(), "Timed out waiting for bob's wait process to arm .claims/bob")

    # Independent sender CLI process writes through the real filesystem.
    send_rec = harness.run_cli(
        [
            "--session",
            session,
            "--as",
            "alice",
            "send",
            "bob",
            "Delivery check payload across two processes.",
            "--kind",
            "question",
            "--subject",
            "Two-process delivery",
            "--meta",
            "stage=delivery",
            "--json",
        ]
    )
    sent_msg = _parse_json(send_rec, "alice send --json")

    wait_stdout, wait_stderr = waiter.communicate(timeout=harness.timeout)
    wait_rec = CommandRecord(
        argv=wait_args,
        returncode=waiter.returncode,
        stdout=wait_stdout,
        stderr=wait_stderr,
        elapsed_s=time.monotonic() - wait_start,
    )
    _assert(
        wait_rec.returncode == 0,
        f"wait failed with exit {wait_rec.returncode}: stdout={wait_stdout!r} stderr={wait_stderr!r}",
    )
    waited_msgs = _parse_json(wait_rec, "bob wait --json")
    _assert(len(waited_msgs) == 1, f"Expected 1 message from wait, got {len(waited_msgs)}")
    _assert(waited_msgs[0] == sent_msg, "Message delivered by wait differs from sent record")

    # Inspect the same message via independent show and inbox processes; wait must not ack.
    show_rec = harness.run_cli(["--session", session, "show", sent_msg["id"], "--json"])
    shown_msg = _parse_json(show_rec, "show --json")
    _assert(shown_msg == sent_msg, "show returned a different record than send/wait")

    inbox_rec = harness.run_cli(["--session", session, "--as", "bob", "inbox", "--json"])
    inbox_msgs = _parse_json(inbox_rec, "bob inbox --json")
    _assert(inbox_msgs == [sent_msg], "bob inbox does not match delivered unread message")
    _assert(
        harness.list_receipts(session, "bob") == [],
        "wait/show/inbox unexpectedly created read receipts",
    )

    files = harness.message_files(session)
    _assert(f"{sent_msg['id']}.json" in files, "Published message file missing on disk")

    return {
        "feature": "delivery",
        "passed": True,
        "session": session,
        "message_id": sent_msg["id"],
        "message_files": sorted(files),
        "bob_receipts_after_wait_and_show": harness.list_receipts(session, "bob"),
        "commands": [
            new_rec.to_dict(),
            send_rec.to_dict(),
            wait_rec.to_dict(),
            show_rec.to_dict(),
            inbox_rec.to_dict(),
        ],
    }


def verify_idempotency(harness: IsolatedHarness) -> dict[str, Any]:
    """Identical --key retry yields one delivery; conflicting reuse fails with exit 2."""
    session, new_rec = _create_session(harness, "verify-idempotency", "Idempotency key contract")
    key = "wave2-idempotent-key"
    send_args = [
        "--session",
        session,
        "--as",
        "alice",
        "send",
        "bob",
        "Deterministic payload for retry check.",
        "--kind",
        "handoff",
        "--subject",
        "Idempotency check",
        "--meta",
        "attempt=logical-1",
        "--key",
        key,
        "--json",
    ]

    first_rec = harness.run_cli(send_args, expected_code=0)
    first_msg = _parse_json(first_rec, "first keyed send")
    files_after_first = harness.message_files(session)
    _assert(len(files_after_first) == 1, f"Expected 1 message file, got {files_after_first}")

    retry_rec = harness.run_cli(send_args, expected_code=0)
    retry_msg = _parse_json(retry_rec, "identical keyed retry")
    files_after_retry = harness.message_files(session)
    _assert(retry_msg == first_msg, "Identical keyed retry returned a different message record")
    _assert(
        files_after_retry == files_after_first,
        "Identical keyed retry mutated or duplicated files in messages/",
    )

    conflict_rec = harness.run_cli(
        [
            "--session",
            session,
            "--as",
            "alice",
            "send",
            "bob",
            "Conflicting payload reusing the same key.",
            "--kind",
            "handoff",
            "--subject",
            "Idempotency check",
            "--meta",
            "attempt=logical-1",
            "--key",
            key,
            "--json",
        ],
        expected_code=2,
    )
    _assert(
        conflict_rec.stdout == "", f"Conflicting keyed send printed stdout: {conflict_rec.stdout!r}"
    )
    _assert(
        "already used for a different message" in conflict_rec.stderr,
        f"Unexpected conflict stderr: {conflict_rec.stderr!r}",
    )
    files_after_conflict = harness.message_files(session)
    _assert(
        files_after_conflict == files_after_first,
        "Conflicting keyed send altered messages/ directory",
    )

    inbox_rec = harness.run_cli(["--session", session, "--as", "bob", "inbox", "--json"])
    inbox_msgs = _parse_json(inbox_rec, "bob inbox after idempotency checks")
    _assert(
        len(inbox_msgs) == 1 and inbox_msgs[0]["id"] == first_msg["id"],
        "Logical delivery count != 1",
    )

    return {
        "feature": "idempotency",
        "passed": True,
        "session": session,
        "message_id": first_msg["id"],
        "message_files_unchanged": files_after_conflict == files_after_first,
        "conflict_exit_code": conflict_rec.returncode,
        "conflict_stderr": conflict_rec.stderr.strip(),
        "commands": [
            new_rec.to_dict(),
            first_rec.to_dict(),
            retry_rec.to_dict(),
            conflict_rec.to_dict(),
            inbox_rec.to_dict(),
        ],
    }


def verify_acknowledgement(harness: IsolatedHarness) -> dict[str, Any]:
    """ack updates only the intended recipient's unread state; peer state stays isolated."""
    session, new_rec = _create_session(harness, "verify-ack", "Recipient receipt isolation")

    send_rec = harness.run_cli(
        [
            "--session",
            session,
            "--as",
            "alice",
            "send",
            "bob,carol",
            "Shared update for bob and carol.",
            "--kind",
            "decision",
            "--subject",
            "Isolation check",
            "--json",
        ]
    )
    msg = _parse_json(send_rec, "alice group send")
    msg_id = msg["id"]

    bob_before = _parse_json(
        harness.run_cli(["--session", session, "--as", "bob", "inbox", "--json"]),
        "bob inbox before ack",
    )
    carol_before = _parse_json(
        harness.run_cli(["--session", session, "--as", "carol", "inbox", "--json"]),
        "carol inbox before ack",
    )
    _assert([m["id"] for m in bob_before] == [msg_id], "bob should see message unread before ack")
    _assert(
        [m["id"] for m in carol_before] == [msg_id], "carol should see message unread before ack"
    )

    ack_rec = harness.run_cli(["--session", session, "--as", "bob", "ack", msg_id, "--json"])
    acked_ids = _parse_json(ack_rec, "bob ack --json")
    _assert(acked_ids == [msg_id], f"Unexpected ack output: {acked_ids!r}")

    bob_after_rec = harness.run_cli(["--session", session, "--as", "bob", "inbox", "--json"])
    bob_all_rec = harness.run_cli(["--session", session, "--as", "bob", "inbox", "--all", "--json"])
    carol_after_rec = harness.run_cli(["--session", session, "--as", "carol", "inbox", "--json"])

    bob_after = _parse_json(bob_after_rec, "bob inbox after ack")
    bob_all = _parse_json(bob_all_rec, "bob inbox --all after ack")
    carol_after = _parse_json(carol_after_rec, "carol inbox after bob ack")

    _assert(bob_after == [], f"bob still has unread messages after ack: {bob_after}")
    _assert([m["id"] for m in bob_all] == [msg_id], "bob inbox --all lost acknowledged message")
    _assert(
        [m["id"] for m in carol_after] == [msg_id],
        f"bob's ack leaked into carol's unread state: {carol_after}",
    )

    bob_receipt = harness.receipt_path(session, "bob", msg_id)
    _assert(
        bob_receipt.is_file() and not bob_receipt.is_symlink() and bob_receipt.stat().st_size == 0,
        f"Expected empty regular receipt file for bob at {bob_receipt}",
    )
    _assert(
        harness.list_receipts(session, "carol") == [],
        f"Unexpected receipts created for carol: {harness.list_receipts(session, 'carol')}",
    )
    leaked_in_home = [
        str(p.relative_to(harness.home))
        for p in harness.home.rglob("*")
        if p.name == msg_id or p.name.startswith(".seen")
    ]
    _assert(leaked_in_home == [], f"Receipt leaked into NOTEDROP_HOME: {leaked_in_home}")

    return {
        "feature": "acknowledgement",
        "passed": True,
        "session": session,
        "message_id": msg_id,
        "bob_receipts": harness.list_receipts(session, "bob"),
        "carol_receipts": harness.list_receipts(session, "carol"),
        "bob_unread_after_ack": [m["id"] for m in bob_after],
        "carol_unread_after_bob_ack": [m["id"] for m in carol_after],
        "commands": [
            new_rec.to_dict(),
            send_rec.to_dict(),
            ack_rec.to_dict(),
            bob_after_rec.to_dict(),
            bob_all_rec.to_dict(),
            carol_after_rec.to_dict(),
        ],
    }


def verify_recovery(harness: IsolatedHarness) -> dict[str, Any]:
    """Fresh CLI processes preserve exact unread and acknowledged state across restarts."""
    session, new_rec = _create_session(harness, "verify-recovery", "Cold-process state recovery")

    send1_rec = harness.run_cli(
        [
            "--session",
            session,
            "--as",
            "alice",
            "send",
            "bob",
            "First message (will be acknowledged).",
            "--kind",
            "handoff",
            "--subject",
            "Handled item",
            "--json",
        ]
    )
    send2_rec = harness.run_cli(
        [
            "--session",
            session,
            "--as",
            "alice",
            "send",
            "bob",
            "Second message (remains unread across restart).",
            "--kind",
            "question",
            "--subject",
            "Pending item",
            "--json",
        ]
    )
    msg1 = _parse_json(send1_rec, "first recovery send")
    msg2 = _parse_json(send2_rec, "second recovery send")

    ack_rec = harness.run_cli(["--session", session, "--as", "bob", "ack", msg1["id"], "--json"])
    _assert(_parse_json(ack_rec, "bob ack msg1") == [msg1["id"]], "Failed to ack msg1")

    # Fresh processes verify persisted unread/acked state from disk alone.
    inbox_unread_rec = harness.run_cli(["--session", session, "--as", "bob", "inbox", "--json"])
    inbox_all_rec = harness.run_cli(
        ["--session", session, "--as", "bob", "inbox", "--all", "--json"]
    )
    status_rec = harness.run_cli(["--session", session, "--as", "bob", "status", "--json"])
    brief_rec = harness.run_cli(["--session", session, "--as", "bob", "brief", "--json"])
    doctor_rec = harness.run_cli(["--session", session, "--as", "bob", "doctor", "--json"])

    unread = _parse_json(inbox_unread_rec, "fresh inbox")
    all_msgs = _parse_json(inbox_all_rec, "fresh inbox --all")
    status = _parse_json(status_rec, "fresh status")
    brief = _parse_json(brief_rec, "fresh brief")
    doctor = _parse_json(doctor_rec, "fresh doctor")

    _assert([m["id"] for m in unread] == [msg2["id"]], f"Expected only msg2 unread, got {unread}")
    _assert(
        [m["id"] for m in all_msgs] == [msg1["id"], msg2["id"]],
        f"Expected [msg1, msg2] in inbox --all, got {all_msgs}",
    )
    _assert(status["message_count"] == 2 and status["unread_count"] == 1, f"Bad status: {status}")
    _assert(
        brief["unread_count"] == 1 and [m["id"] for m in brief["unread"]] == [msg2["id"]],
        f"Bad brief unread state: {brief}",
    )
    _assert(
        doctor["ok"] is True
        and doctor["state_outside_home"] is True
        and doctor["unread_count"] == 1
        and doctor["tmp_files"] == []
        and doctor["issues"] == [],
        f"Bad doctor report: {doctor}",
    )

    return {
        "feature": "recovery",
        "passed": True,
        "session": session,
        "acked_id": msg1["id"],
        "unread_id": msg2["id"],
        "status_unread_count": status["unread_count"],
        "brief_unread_ids": [m["id"] for m in brief["unread"]],
        "doctor_ok": doctor["ok"],
        "commands": [
            new_rec.to_dict(),
            send1_rec.to_dict(),
            send2_rec.to_dict(),
            ack_rec.to_dict(),
            inbox_unread_rec.to_dict(),
            inbox_all_rec.to_dict(),
            status_rec.to_dict(),
            brief_rec.to_dict(),
            doctor_rec.to_dict(),
        ],
    }


FEATURE_RUNNERS = {
    "delivery": verify_delivery,
    "idempotency": verify_idempotency,
    "acknowledgement": verify_acknowledgement,
    "recovery": verify_recovery,
}


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        description="Run isolated end-to-end empirical verification for notedrop."
    )
    ap.add_argument(
        "--feature",
        choices=("all", "doctor", *FEATURES),
        default="all",
        help="Which mapped feature(s) to verify (default: all).",
    )
    ap.add_argument(
        "--evidence-dir",
        type=Path,
        default=None,
        help="Optional directory outside temp storage to persist JSON proof artifacts.",
    )
    ap.add_argument(
        "--python",
        default=sys.executable,
        help="Python interpreter to invoke bin/notedrop (default: current interpreter).",
    )
    ap.add_argument(
        "--timeout",
        type=float,
        default=DEFAULT_SUBPROCESS_TIMEOUT,
        help=f"Per-subprocess timeout in seconds (default: {DEFAULT_SUBPROCESS_TIMEOUT}).",
    )
    ap.add_argument(
        "--keep-temp",
        action="store_true",
        help="Keep temporary NOTEDROP_HOME and NOTEDROP_STATE_HOME for debugging.",
    )
    return ap


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.timeout <= 0:
        print("verify_notedrop: --timeout must be > 0", file=sys.stderr)
        return 2

    evidence_dir = args.evidence_dir.resolve() if args.evidence_dir is not None else None
    harness = IsolatedHarness(python_exe=args.python, timeout=args.timeout)

    if evidence_dir is not None:
        try:
            evidence_dir.relative_to(harness.temp_root)
        except ValueError:
            pass
        else:
            harness.cleanup(keep_temp=False)
            print("verify_notedrop: --evidence-dir must be outside temp root", file=sys.stderr)
            return 2

    results: dict[str, Any] = {}
    error_message: str | None = None
    ok = False
    try:
        doctor_result = run_doctor(harness)
        results["doctor"] = doctor_result
        if evidence_dir is not None:
            _write_json(evidence_dir / "doctor.json", doctor_result)

        selected = (
            ()
            if args.feature == "doctor"
            else (FEATURES if args.feature == "all" else (args.feature,))
        )
        for name in selected:
            feature_result = FEATURE_RUNNERS[name](harness)
            results[name] = feature_result
            if evidence_dir is not None:
                _write_json(evidence_dir / f"{name}.json", feature_result)
        ok = True
    except (VerificationFailure, subprocess.TimeoutExpired, OSError) as exc:
        error_message = str(exc)
    finally:
        cleanup_report = harness.cleanup(keep_temp=args.keep_temp)

    if not args.keep_temp and not cleanup_report["temp_removed"]:
        ok = False
        error_message = error_message or "Temporary directory was not removed during cleanup"

    summary = {
        "ok": ok,
        "feature_selection": args.feature,
        "verified": sorted(results),
        "cleanup": cleanup_report,
        "evidence_dir": str(evidence_dir) if evidence_dir is not None else None,
        "error": error_message,
    }
    if evidence_dir is not None:
        _write_json(evidence_dir / "summary.json", summary)

    print(json.dumps(summary, indent=2))
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
