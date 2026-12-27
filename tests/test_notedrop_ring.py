"""End-to-end and unit tests for contrib/notedrop-ring and contrib/ring-webhook."""

from __future__ import annotations

import ast
import base64
import hashlib
import hmac
import http.server
import json
import os
import secrets
import shutil
import signal
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
BIN_NOTEDROP = REPO / "bin" / "notedrop"
RING_SCRIPT = REPO / "contrib" / "notedrop-ring"
WEBHOOK_SCRIPT = REPO / "contrib" / "ring-webhook"

FORBIDDEN_RING_NETWORK_MODULES = frozenset(
    {
        "asyncio",
        "ftplib",
        "http",
        "imaplib",
        "poplib",
        "smtplib",
        "socket",
        "ssl",
        "urllib",
        "webbrowser",
        "xmlrpc",
    }
)


class _WebhookRecorder:
    """Thread-safe local loopback HTTP test receiver."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.requests: list[dict[str, object]] = []
        self.redirect_hits = 0
        self.status_queue: list[int] = []
        self.default_status = 200
        self.redirect_target_path = "/redirected-target"

    def set_statuses(self, statuses: list[int], *, default: int = 200) -> None:
        with self.lock:
            self.status_queue = list(statuses)
            self.default_status = default

    def snapshot(self) -> list[dict[str, object]]:
        with self.lock:
            return list(self.requests)

    def clear(self) -> None:
        with self.lock:
            self.requests.clear()
            self.redirect_hits = 0

    def next_status(self) -> int:
        with self.lock:
            if self.status_queue:
                return self.status_queue.pop(0)
            return self.default_status


def _start_mock_server(
    recorder: _WebhookRecorder,
) -> tuple[http.server.ThreadingHTTPServer, str, threading.Thread]:
    class _Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            return

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            raw_body = self.rfile.read(length) if length > 0 else b""
            if self.path == recorder.redirect_target_path:
                with recorder.lock:
                    recorder.redirect_hits += 1
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"redirect-landed")
                return

            status = recorder.next_status()
            headers_lower = {k.lower(): v for k, v in self.headers.items()}
            with recorder.lock:
                recorder.requests.append(
                    {
                        "path": self.path,
                        "headers": headers_lower,
                        "raw_body": raw_body,
                        "status_returned": status,
                    }
                )
            self.send_response(status)
            if 300 <= status < 400:
                host, port = self.server.server_address[:2]
                self.send_header("Location", f"http://{host}:{port}{recorder.redirect_target_path}")
            self.send_header("Content-Type", "text/plain")
            self.end_headers()
            self.wfile.write(b"SENSITIVE-RESPONSE-TOKEN-DO-NOT-LOG")

        def do_GET(self) -> None:
            if self.path == recorder.redirect_target_path:
                with recorder.lock:
                    recorder.redirect_hits += 1
            self.send_response(200)
            self.end_headers()

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    host, port = server.server_address[:2]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, f"http://{host}:{port}/hooks/notedrop", thread


def _write_0600(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(path.parent, 0o700)
    path.write_text(text, encoding="utf-8")
    os.chmod(path, 0o600)
    return path


class NotedropRingTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.home = self.root / "shared-home"
        self.home.mkdir(mode=0o700)
        self.agent_state = self.root / "agent-state"
        self.ring_state = self.root / "ring-state"
        self.ring_state.mkdir(mode=0o700)
        self.ledger = self.ring_state / "ring.sqlite3"
        self.health = self.ring_state / "health.json"

        self.recorder = _WebhookRecorder()
        self.server, self.webhook_url, self.server_thread = _start_mock_server(self.recorder)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

        self.url_file = _write_0600(self.ring_state / "webhook.url", self.webhook_url + "\n")
        self.signing_key = f"synthetic-hmac-key-{secrets.token_hex(12)}"
        self.secret_file = _write_0600(self.ring_state / "webhook.secret", self.signing_key + "\n")

    def _base_env(self, *, extra: dict[str, str] | None = None) -> dict[str, str]:
        env = {k: v for k, v in os.environ.items() if not k.startswith("NOTEDROP_")}
        env.update(
            {
                "WEBHOOK_URL_FILE": str(self.url_file),
                "WEBHOOK_SECRET_FILE": str(self.secret_file),
                "WEBHOOK_SIGNING_MODE": "stripe-hmac-sha256",
                "WEBHOOK_ALLOW_LOOPBACK_HTTP": "1",
            }
        )
        if extra:
            env.update(extra)
        return env

    def _run_notedrop(
        self,
        args: list[str],
        *,
        home: Path | None = None,
        state_home: Path | None = None,
    ) -> subprocess.CompletedProcess[str]:
        env = {k: v for k, v in os.environ.items() if not k.startswith("NOTEDROP_")}
        env["NOTEDROP_STATE_HOME"] = str(state_home or self.agent_state)
        cmd = [sys.executable, str(BIN_NOTEDROP), "--home", str(home or self.home), *args]
        return subprocess.run(cmd, capture_output=True, text=True, env=env, check=False)

    def _new_session(self, slug: str, goal: str = "Synthetic goal", *, home: Path | None = None):
        proc = self._run_notedrop(["new", slug, goal], home=home)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return proc.stdout.strip()

    def _send(
        self,
        session: str,
        sender: str,
        to: str,
        body: str,
        *,
        kind: str = "note",
        subject: str | None = None,
        home: Path | None = None,
    ) -> dict[str, object]:
        args = [
            "--session",
            session,
            "--as",
            sender,
            "send",
            to,
            body,
            "--kind",
            kind,
            "--json",
        ]
        if subject is not None:
            args.extend(["--subject", subject])
        proc = self._run_notedrop(args, home=home)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return json.loads(proc.stdout)

    def _run_ring(
        self,
        ring_args: list[str],
        *,
        with_hook: bool = True,
        env_extra: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        cmd = [
            sys.executable,
            str(RING_SCRIPT),
            "--notedrop-bin",
            str(BIN_NOTEDROP),
            *ring_args,
        ]
        if with_hook:
            cmd.extend(["--", sys.executable, str(WEBHOOK_SCRIPT)])
        return subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            env=self._base_env(extra=env_extra),
            check=False,
        )

    def _fast_ring_args(
        self,
        *,
        home: Path | None = None,
        alias: str = "bot",
        ledger: Path | None = None,
        scope: str = "shared-root",
        sessions: list[str] | None = None,
        extra: list[str] | None = None,
    ) -> list[str]:
        args = [
            "--home",
            str(home or self.home),
            "--as",
            alias,
            "--ledger",
            str(ledger or self.ledger),
            "--scope",
            scope,
            "--health-file",
            str(self.health),
            "--settle-seconds",
            "0",
            "--max-wait-seconds",
            "0",
            "--min-interval-seconds",
            "0",
            "--retry-base-seconds",
            "0.05",
            "--retry-max-seconds",
            "0.2",
            "--no-jitter",
        ]
        for sess in sessions or []:
            args.extend(["--session", sess])
        if extra:
            args.extend(extra)
        return args

    # 1. Zero networking in notedrop-ring + offline send + opaque E2E wake + ledger privacy
    def test_notedrop_ring_has_zero_network_imports(self) -> None:
        tree = ast.parse(RING_SCRIPT.read_text(encoding="utf-8"))
        imported: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    imported.add(alias.name.split(".")[0])
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                imported.add(node.module.split(".")[0])
        self.assertEqual(imported & FORBIDDEN_RING_NETWORK_MODULES, set())
        self.assertLessEqual(imported, set(sys.stdlib_module_names))

    def test_offline_sandbox_send_and_e2e_opaque_wake_and_ledger_privacy(self) -> None:
        session = self._new_session("opaque-wake", "TopSecretSessionGoal9911")
        enroll = self._run_ring(
            [*self._fast_ring_args(), "--enroll"],
            with_hook=False,
        )
        self.assertEqual(enroll.returncode, 0, enroll.stderr)

        # Verify offline send works without network access (plus macOS sandbox-exec when usable).
        sandbox_bin = shutil.which("sandbox-exec")
        if sys.platform == "darwin" and sandbox_bin is not None:
            probe = subprocess.run(
                [sandbox_bin, "-p", "(version 1)(allow default)(deny network*)", "/usr/bin/true"],
                capture_output=True,
                text=True,
                check=False,
            )
            if probe.returncode == 0:
                env = {k: v for k, v in os.environ.items() if not k.startswith("NOTEDROP_")}
                env["NOTEDROP_STATE_HOME"] = str(self.agent_state)
                send_proc = subprocess.run(
                    [
                        sandbox_bin,
                        "-p",
                        "(version 1)(allow default)(deny network*)",
                        sys.executable,
                        str(BIN_NOTEDROP),
                        "--home",
                        str(self.home),
                        "--session",
                        session,
                        "--as",
                        "alice",
                        "send",
                        "bot",
                        "SuperSecretBodyPayload7744",
                        "--subject",
                        "ConfidentialSubject5533",
                        "--json",
                    ],
                    capture_output=True,
                    text=True,
                    env=env,
                    check=False,
                )
                self.assertEqual(send_proc.returncode, 0, send_proc.stderr)
                sent = json.loads(send_proc.stdout)
            else:
                sent = self._send(
                    session,
                    "alice",
                    "bot",
                    "SuperSecretBodyPayload7744",
                    subject="ConfidentialSubject5533",
                )
        else:
            sent = self._send(
                session,
                "alice",
                "bot",
                "SuperSecretBodyPayload7744",
                subject="ConfidentialSubject5533",
            )

        res = self._run_ring([*self._fast_ring_args(), "--once"])
        self.assertEqual(res.returncode, 0, res.stderr)

        reqs = self.recorder.snapshot()
        self.assertEqual(len(reqs), 1)
        raw_body = reqs[0]["raw_body"]
        assert isinstance(raw_body, bytes)
        body_obj = json.loads(raw_body.decode("utf-8"))
        self.assertEqual(set(body_obj.keys()), {"event", "v", "event_id"})
        self.assertEqual(body_obj["event"], "notedrop.wake")
        self.assertEqual(body_obj["v"], 1)
        self.assertRegex(body_obj["event_id"], r"^[0-9a-f]{32}$")

        # Verify ZERO sensitive metadata or content leaked into HTTP payload, headers, or stderr.
        headers = reqs[0]["headers"]
        assert isinstance(headers, dict)
        wire_blob = raw_body.decode("utf-8") + json.dumps(headers) + res.stderr + res.stdout
        for sensitive in (
            session,
            "TopSecretSessionGoal9911",
            "SuperSecretBodyPayload7744",
            "ConfidentialSubject5533",
            "alice",
            "bot",
            str(sent["id"]),
            self.signing_key,
            "SENSITIVE-RESPONSE-TOKEN-DO-NOT-LOG",
        ):
            self.assertNotIn(sensitive, wire_blob)

        # Verify Stripe-style HMAC signature cryptographically.
        sig_hdr = headers["x-notedrop-signature"]
        parts = dict(item.split("=", 1) for item in sig_hdr.split(","))
        expected_sig = hmac.new(
            self.signing_key.encode("utf-8"),
            parts["t"].encode("ascii") + b"." + raw_body,
            hashlib.sha256,
        ).hexdigest()
        self.assertEqual(parts["v1"], expected_sig)

        # Verify strict permissions (0700 dir, 0600 ledger & health file) and zero content in DB.
        self.assertEqual(stat.S_IMODE(os.stat(self.ring_state).st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(os.stat(self.ledger).st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(os.stat(self.health).st_mode), 0o600)
        raw_db_bytes = self.ledger.read_bytes()
        wal_path = Path(f"{self.ledger}-wal")
        if wal_path.exists():
            raw_db_bytes += wal_path.read_bytes()
        for forbidden in (
            b"TopSecretSessionGoal9911",
            b"SuperSecretBodyPayload7744",
            b"ConfidentialSubject5533",
            b"alice",
        ):
            self.assertNotIn(forbidden, raw_db_bytes)

        health_data = json.loads(self.health.read_text(encoding="utf-8"))
        self.assertTrue(health_data["ok"])
        self.assertTrue(health_data["last_scan_ok"])
        self.assertFalse(health_data["budget_paused"])
        self.assertEqual(health_data["parked_count"], 0)

    def test_ring_webhook_signing_modes_redirects_and_hardening(self) -> None:
        payload = b'{"event":"notedrop.wake","v":1,"event_id":"0123456789abcdef0123456789abcdef"}'

        def run_hook(extra_env: dict[str, str], body: bytes = payload, cli_args=None):
            env = self._base_env(extra=extra_env)
            cmd = [sys.executable, str(WEBHOOK_SCRIPT), *(cli_args or [])]
            return subprocess.run(cmd, input=body, capture_output=True, env=env, check=False)

        # 1) stripe-hmac-sha256 with custom signature header
        self.recorder.clear()
        p = run_hook(
            {
                "WEBHOOK_SIGNING_MODE": "stripe-hmac-sha256",
                "WEBHOOK_SIGNATURE_HEADER": "X-Custom-Sig",
            }
        )
        self.assertEqual(p.returncode, 0, p.stderr)
        hdrs = self.recorder.snapshot()[0]["headers"]
        assert isinstance(hdrs, dict)
        parts = dict(item.split("=", 1) for item in hdrs["x-custom-sig"].split(","))
        expected = hmac.new(
            self.signing_key.encode("utf-8"),
            parts["t"].encode("ascii") + b"." + payload,
            hashlib.sha256,
        ).hexdigest()
        self.assertEqual(parts["v1"], expected)

        # 2) github-hmac-sha256
        self.recorder.clear()
        p = run_hook({"WEBHOOK_SIGNING_MODE": "github-hmac-sha256"})
        self.assertEqual(p.returncode, 0, p.stderr)
        hdrs = self.recorder.snapshot()[0]["headers"]
        assert isinstance(hdrs, dict)
        gh_expected = (
            "sha256="
            + hmac.new(self.signing_key.encode("utf-8"), payload, hashlib.sha256).hexdigest()
        )
        self.assertEqual(hdrs["x-hub-signature-256"], gh_expected)

        # 3) standard-webhooks with plain secret AND whsec_<b64> secret
        for sec_raw, expected_key in (
            ("plain-std-secret", b"plain-std-secret"),
            (
                "whsec_" + base64.b64encode(b"0123456789abcdef0123456789abcdef").decode("ascii"),
                b"0123456789abcdef0123456789abcdef",
            ),
        ):
            self.recorder.clear()
            sec_file = _write_0600(self.ring_state / "std.secret", sec_raw + "\n")
            p = run_hook(
                {
                    "WEBHOOK_SIGNING_MODE": "standard-webhooks",
                    "WEBHOOK_SECRET_FILE": str(sec_file),
                }
            )
            self.assertEqual(p.returncode, 0, p.stderr)
            hdrs = self.recorder.snapshot()[0]["headers"]
            assert isinstance(hdrs, dict)
            wid = hdrs["webhook-id"]
            wts = hdrs["webhook-timestamp"]
            self.assertEqual(wid, "msg_0123456789abcdef0123456789abcdef")
            signed = f"{wid}.{wts}.".encode() + payload
            b64_sig = base64.b64encode(hmac.new(expected_key, signed, hashlib.sha256).digest())
            self.assertEqual(hdrs["webhook-signature"], "v1," + b64_sig.decode("ascii"))

        # 4) bearer and none
        self.recorder.clear()
        p = run_hook({"WEBHOOK_SIGNING_MODE": "bearer"})
        self.assertEqual(p.returncode, 0, p.stderr)
        hdrs = self.recorder.snapshot()[0]["headers"]
        assert isinstance(hdrs, dict)
        self.assertEqual(hdrs["authorization"], f"Bearer {self.signing_key}")

        self.recorder.clear()
        p = run_hook({"WEBHOOK_SIGNING_MODE": "none"})
        self.assertEqual(p.returncode, 0, p.stderr)
        hdrs = self.recorder.snapshot()[0]["headers"]
        assert isinstance(hdrs, dict)
        self.assertNotIn("authorization", hdrs)
        self.assertNotIn("x-notedrop-signature", hdrs)

        # 5) 301/302/307 redirects MUST NOT be followed and MUST NOT leak URL/secret/body
        for code in (301, 302, 307):
            self.recorder.clear()
            self.recorder.set_statuses([code])
            p = run_hook({"WEBHOOK_SIGNING_MODE": "bearer"})
            self.assertEqual(p.returncode, 1)
            self.assertEqual(self.recorder.redirect_hits, 0)
            stderr_text = p.stderr.decode("utf-8", errors="replace")
            self.assertIn(f"HTTP {code}", stderr_text)
            self.assertNotIn(self.webhook_url, stderr_text)
            self.assertNotIn(self.signing_key, stderr_text)
            self.assertNotIn("SENSITIVE-RESPONSE-TOKEN-DO-NOT-LOG", stderr_text)
        self.recorder.set_statuses([], default=200)

        # 6) Refuse HTTP without loopback opt-in, refuse non-loopback HTTP even with opt-in
        self.recorder.clear()
        p = run_hook({"WEBHOOK_ALLOW_LOOPBACK_HTTP": "0"})
        self.assertEqual(p.returncode, 2)
        self.assertEqual(len(self.recorder.snapshot()), 0)

        bad_url_file = _write_0600(
            self.ring_state / "nonloopback.url", "http://agent.example.test/hooks\n"
        )
        p = run_hook({"WEBHOOK_URL_FILE": str(bad_url_file), "WEBHOOK_ALLOW_LOOPBACK_HTTP": "1"})
        self.assertEqual(p.returncode, 2)

        # 7) Refuse world/group-readable secret files and symlinks
        leaky_secret = self.ring_state / "leaky.secret"
        leaky_secret.write_text("leaky-secret\n", encoding="utf-8")
        os.chmod(leaky_secret, 0o644)
        p = run_hook({"WEBHOOK_SECRET_FILE": str(leaky_secret)})
        self.assertEqual(p.returncode, 2)

        os.chmod(leaky_secret, 0o640)
        p = run_hook({"WEBHOOK_SECRET_FILE": str(leaky_secret)})
        self.assertEqual(p.returncode, 2)

        sym_secret = self.ring_state / "sym.secret"
        sym_secret.symlink_to(self.secret_file)
        p = run_hook({"WEBHOOK_SECRET_FILE": str(sym_secret)})
        self.assertEqual(p.returncode, 2)

        fifo_secret = self.ring_state / "fifo.secret"
        os.mkfifo(fifo_secret, 0o600)
        p = run_hook({"WEBHOOK_SECRET_FILE": str(fifo_secret)})
        self.assertEqual(p.returncode, 2)

        # 8) Reject CLI arguments (no secrets in argv), empty/oversized stdin, bad CA, reserved header, allow --help
        self.assertEqual(run_hook({}, cli_args=["--help"]).returncode, 0)
        self.assertEqual(run_hook({}, cli_args=["--secret", "nope"]).returncode, 2)
        self.assertEqual(run_hook({}, body=b"").returncode, 2)
        self.assertEqual(run_hook({}, body=b"{" + b"a" * (64 * 1024) + b"}").returncode, 2)
        self.assertEqual(
            run_hook({"WEBHOOK_CA_CERT": str(self.ring_state / "missing-ca.pem")}).returncode, 2
        )
        self.assertEqual(run_hook({"WEBHOOK_SIGNATURE_HEADER": "Host"}).returncode, 2)

    # 2. Zero-leak privacy: private root + unenrolled sessions + broadcast opt-in + kind filter
    def test_zero_leak_private_root_and_unenrolled_sessions(self) -> None:
        private_home = self.root / "private-home"
        private_home.mkdir(mode=0o700)
        priv_sess = self._new_session("priv-work", "Private", home=private_home)
        s_enrolled = self._new_session("enrolled-work", "Enrolled")
        s_unenrolled = self._new_session("unenrolled-work", "Unenrolled")

        # Enroll in enrolled-sessions mode watching ONLY s_enrolled on self.home
        enroll = self._run_ring(
            [
                *self._fast_ring_args(scope="enrolled-sessions", sessions=[s_enrolled]),
                "--enroll",
            ],
            with_hook=False,
        )
        self.assertEqual(enroll.returncode, 0, enroll.stderr)

        # Drop direct + broadcast messages into private root and into unenrolled session,
        # plus an `all` broadcast into the enrolled session (broadcasts are off by default).
        self._send(priv_sess, "alice", "bot", "private direct", home=private_home)
        self._send(priv_sess, "alice", "all", "private broadcast", home=private_home)
        self._send(s_unenrolled, "alice", "bot", "unenrolled direct")
        self._send(s_unenrolled, "alice", "all", "unenrolled broadcast")
        self._send(s_enrolled, "alice", "all", "enrolled broadcast ignored by default")

        res = self._run_ring(
            [*self._fast_ring_args(scope="enrolled-sessions", sessions=[s_enrolled]), "--once"]
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(len(self.recorder.snapshot()), 0)

        # Direct message in enrolled session triggers 1 wake.
        self._send(s_enrolled, "alice", "bot", "enrolled direct wakes")
        res = self._run_ring(
            [*self._fast_ring_args(scope="enrolled-sessions", sessions=[s_enrolled]), "--once"]
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(len(self.recorder.snapshot()), 1)

        # Verify shared-root broadcast exclusion vs explicit --include-broadcasts & --kind filter.
        ledger2 = self.ring_state / "shared-kind.sqlite3"
        enroll2 = self._run_ring(
            [*self._fast_ring_args(ledger=ledger2, extra=["--kind", "handoff"]), "--enroll"],
            with_hook=False,
        )
        self.assertEqual(enroll2.returncode, 0, enroll2.stderr)
        self.recorder.clear()

        self._send(s_unenrolled, "alice", "bot", "just a note", kind="note")
        self._send(s_unenrolled, "alice", "all", "broadcast handoff", kind="handoff")
        res = self._run_ring(
            [*self._fast_ring_args(ledger=ledger2, extra=["--kind", "handoff"]), "--once"]
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(len(self.recorder.snapshot()), 0)

        # Same broadcast handoff wakes when --include-broadcasts is explicitly passed.
        res = self._run_ring(
            [
                *self._fast_ring_args(
                    ledger=ledger2,
                    extra=["--kind", "handoff", "--include-broadcasts"],
                ),
                "--once",
            ]
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(len(self.recorder.snapshot()), 1)

    # 3. Late-synced file with 24h-old timestamp triggers 1 wake
    def test_late_synced_message_with_24h_old_timestamp_triggers_wake(self) -> None:
        session = self._new_session("late-sync", "Sync delay test")
        enroll = self._run_ring([*self._fast_ring_args(), "--enroll"], with_hook=False)
        self.assertEqual(enroll.returncode, 0, enroll.stderr)

        old_id = "a" * 32
        old_ts_ms = int((time.time() - 86_400) * 1000)
        msg_path = self.home / "sessions" / session / "messages" / f"{old_id}.json"
        msg_path.write_text(
            json.dumps(
                {
                    "v": 3,
                    "id": old_id,
                    "session": session,
                    "ts": old_ts_ms,
                    "from": "alice",
                    "to": ["bot"],
                    "thread": old_id,
                    "in_reply_to": None,
                    "kind": "handoff",
                    "subject": "Delayed sync message",
                    "refs": [],
                    "meta": {},
                    "body": "Arrived 24h late from offline peer.",
                }
            ),
            encoding="utf-8",
        )
        os.chmod(msg_path, 0o600)

        res = self._run_ring([*self._fast_ring_args(), "--once"])
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(len(self.recorder.snapshot()), 1)

        # Second scan deduplicates cleanly -> 0 additional wakes.
        res = self._run_ring([*self._fast_ring_args(), "--once"])
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(len(self.recorder.snapshot()), 1)

    # 4. Burst + out-of-order session.json sync coalesce into 1 wake
    def test_burst_and_out_of_order_session_json_coalesce_into_single_wake(self) -> None:
        enroll = self._run_ring([*self._fast_ring_args(), "--enroll"], with_hook=False)
        self.assertEqual(enroll.returncode, 0, enroll.stderr)

        # Simulate Syncthing replicating 5 message files BEFORE session.json arrives.
        session = "20261227-1200-delayed-meta-1a2b3c4d"
        sess_dir = self.home / "sessions" / session
        msgs_dir = sess_dir / "messages"
        msgs_dir.mkdir(parents=True, mode=0o700)
        base_ts = int(time.time() * 1000)
        for i in range(5):
            mid = f"{i + 1:032x}"
            p = msgs_dir / f"{mid}.json"
            p.write_text(
                json.dumps(
                    {
                        "v": 3,
                        "id": mid,
                        "session": session,
                        "ts": base_ts + i,
                        "from": "alice",
                        "to": ["bot"],
                        "thread": mid,
                        "in_reply_to": None,
                        "kind": "note",
                        "subject": None,
                        "refs": [],
                        "meta": {},
                        "body": f"Burst message {i}",
                    }
                ),
                encoding="utf-8",
            )
            os.chmod(p, 0o600)

        # Scan before session.json arrives: notedrop inbox --all-sessions exits 3, 0 wakes.
        res = self._run_ring([*self._fast_ring_args(), "--once"])
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(len(self.recorder.snapshot()), 0)

        # Now session.json lands; all 5 messages appear together and coalesce into 1 wake.
        meta_path = sess_dir / "session.json"
        meta_path.write_text(
            json.dumps(
                {
                    "v": 1,
                    "name": session,
                    "created": base_ts,
                    "goal": "Delayed metadata arrival",
                }
            ),
            encoding="utf-8",
        )
        os.chmod(meta_path, 0o600)

        res = self._run_ring([*self._fast_ring_args(), "--once"])
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(len(self.recorder.snapshot()), 1)

        # Also test multi-step burst coalescing across the settle window.
        self.recorder.clear()
        settle_args = [
            "--home",
            str(self.home),
            "--as",
            "bot",
            "--ledger",
            str(self.ledger),
            "--scope",
            "shared-root",
            "--settle-seconds",
            "0.25",
            "--max-wait-seconds",
            "2.0",
            "--min-interval-seconds",
            "0",
            "--no-jitter",
        ]
        for i in range(3):
            self._send(session, "alice", "bot", f"burst part 1 msg {i}")
        self.assertEqual(self._run_ring([*settle_args, "--once"]).returncode, 0)
        self.assertEqual(len(self.recorder.snapshot()), 0)

        time.sleep(0.05)
        for i in range(2):
            self._send(session, "alice", "bot", f"burst part 2 msg {i}")
        self.assertEqual(self._run_ring([*settle_args, "--once"]).returncode, 0)
        self.assertEqual(len(self.recorder.snapshot()), 0)

        time.sleep(0.30)
        self.assertEqual(self._run_ring([*settle_args, "--once"]).returncode, 0)
        self.assertEqual(len(self.recorder.snapshot()), 1)

    # 5. Crash mid-retry + frozen event_id + untouched agent receipts
    def test_crash_mid_retry_preserves_frozen_event_id_and_leaves_receipts_untouched(self) -> None:
        session = self._new_session("retry-crash", "Crash recovery")
        enroll = self._run_ring([*self._fast_ring_args(), "--enroll"], with_hook=False)
        self.assertEqual(enroll.returncode, 0, enroll.stderr)

        sent_ids = []
        for i in range(5):
            msg = self._send(session, "alice", "bot", f"batch 1 msg {i}")
            sent_ids.append(msg["id"])

        # Attempt 1 fails with 503; notedrop-ring process exits (simulating crash/restart).
        self.recorder.set_statuses([503], default=200)
        res1 = self._run_ring([*self._fast_ring_args(), "--once"])
        self.assertEqual(res1.returncode, 0, res1.stderr)
        reqs1 = self.recorder.snapshot()
        self.assertEqual(len(reqs1), 1)
        first_event_id = json.loads(reqs1[0]["raw_body"].decode("utf-8"))["event_id"]

        st_proc = self._run_ring([*self._fast_ring_args(), "--status"], with_hook=False)
        self.assertEqual(st_proc.returncode, 0, st_proc.stderr)
        status = json.loads(st_proc.stdout)
        self.assertEqual(status["retrying_count"], 1)
        self.assertEqual(status["delivered_count"], 0)

        # Drop 6th message while Batch 1 is retrying, wait past retry backoff, restart ring.
        msg6 = self._send(session, "alice", "bot", "batch 2 msg 6")
        sent_ids.append(msg6["id"])
        time.sleep(0.08)

        res2 = self._run_ring([*self._fast_ring_args(), "--once"])
        self.assertEqual(res2.returncode, 0, res2.stderr)

        reqs = self.recorder.snapshot()
        self.assertEqual(len(reqs), 3)
        retry_event_id = json.loads(reqs[1]["raw_body"].decode("utf-8"))["event_id"]
        second_batch_event_id = json.loads(reqs[2]["raw_body"].decode("utf-8"))["event_id"]
        self.assertEqual(retry_event_id, first_event_id)
        self.assertNotEqual(second_batch_event_id, first_event_id)

        # Agent's NOTEDROP_STATE_HOME was never touched; all 6 messages remain unread until ack.
        self.assertFalse(self.agent_state.exists())
        inbox_before = self._run_notedrop(["--session", session, "--as", "bot", "inbox", "--json"])
        self.assertEqual(inbox_before.returncode, 0, inbox_before.stderr)
        self.assertEqual(len(json.loads(inbox_before.stdout)), 6)

        ack_proc = self._run_notedrop(["--session", session, "--as", "bot", "ack", *sent_ids])
        self.assertEqual(ack_proc.returncode, 0, ack_proc.stderr)
        inbox_after = self._run_notedrop(["--session", session, "--as", "bot", "inbox", "--json"])
        self.assertEqual(json.loads(inbox_after.stdout), [])

    # 6. Dead-letter parking + healthy route continuity + --replay-parked
    def test_dead_letter_parking_replay_and_healthy_route_continuity(self) -> None:
        session = self._new_session("dead-letter", "Parking test")
        ring_args = self._fast_ring_args(
            extra=["--max-attempts", "3", "--retry-base-seconds", "0.01"]
        )
        self.assertEqual(self._run_ring([*ring_args, "--enroll"], with_hook=False).returncode, 0)

        self._send(session, "alice", "bot", "doomed batch")
        self.recorder.set_statuses([500, 500, 500], default=200)

        # Attempt 1 & 2 -> retrying; Attempt 3 -> parked (exit 1, health ok=False).
        self.assertEqual(self._run_ring([*ring_args, "--once"]).returncode, 0)
        time.sleep(0.03)
        self.assertEqual(self._run_ring([*ring_args, "--once"]).returncode, 0)
        time.sleep(0.04)
        parked_res = self._run_ring([*ring_args, "--once"])
        self.assertEqual(parked_res.returncode, 1)
        self.assertIn("parked after 3 failed attempts", parked_res.stderr)

        reqs_after_park = self.recorder.snapshot()
        self.assertEqual(len(reqs_after_park), 3)
        parked_event_id = json.loads(reqs_after_park[0]["raw_body"].decode("utf-8"))["event_id"]
        for r in reqs_after_park:
            self.assertEqual(json.loads(r["raw_body"].decode("utf-8"))["event_id"], parked_event_id)

        health = json.loads(self.health.read_text(encoding="utf-8"))
        self.assertFalse(health["ok"])
        self.assertEqual(health["parked_count"], 1)

        # Next cycle issues 0 further requests for parked batch.
        self.assertEqual(self._run_ring([*ring_args, "--once"]).returncode, 1)
        self.assertEqual(len(self.recorder.snapshot()), 3)

        # A new healthy message still delivers cleanly while Batch 1 stays parked.
        self._send(session, "alice", "bot", "healthy batch")
        healthy_res = self._run_ring([*ring_args, "--once"])
        self.assertEqual(healthy_res.returncode, 1)  # Batch 1 is still parked
        reqs_with_healthy = self.recorder.snapshot()
        self.assertEqual(len(reqs_with_healthy), 4)
        healthy_event_id = json.loads(reqs_with_healthy[3]["raw_body"].decode("utf-8"))["event_id"]
        self.assertNotEqual(healthy_event_id, parked_event_id)

        # Replay parked batch: preserves original event_id and delivers on next cycle.
        replay = self._run_ring([*ring_args, "--replay-parked"], with_hook=False)
        self.assertEqual(replay.returncode, 0, replay.stderr)
        replay_info = json.loads(replay.stdout)
        self.assertEqual(replay_info["replayed_count"], 1)
        self.assertEqual(replay_info["event_ids"], [parked_event_id])

        recovered = self._run_ring([*ring_args, "--once"])
        self.assertEqual(recovered.returncode, 0, recovered.stderr)
        reqs_final = self.recorder.snapshot()
        self.assertEqual(len(reqs_final), 5)
        self.assertEqual(
            json.loads(reqs_final[4]["raw_body"].decode("utf-8"))["event_id"],
            parked_event_id,
        )
        health_final = json.loads(self.health.read_text(encoding="utf-8"))
        self.assertTrue(health_final["ok"])
        self.assertEqual(health_final["parked_count"], 0)

    # 7. Revocation before retry in enrolled-sessions mode
    def test_revocation_before_retry_cancels_retrying_batch(self) -> None:
        s1 = self._new_session("rev-one", "Session one")
        s2 = self._new_session("rev-two", "Session two")
        both_args = self._fast_ring_args(
            scope="enrolled-sessions",
            sessions=[s1, s2],
            extra=["--retry-base-seconds", "0.01"],
        )
        self.assertEqual(self._run_ring([*both_args, "--enroll"], with_hook=False).returncode, 0)

        self._send(s1, "alice", "bot", "will be revoked before retry")
        self.recorder.set_statuses([503], default=200)
        self.assertEqual(self._run_ring([*both_args, "--once"]).returncode, 0)
        self.assertEqual(len(self.recorder.snapshot()), 1)

        # Remove s1 from --session allowlist; retrying batch must be revoked with 0 further sends.
        time.sleep(0.03)
        s2_only_args = self._fast_ring_args(scope="enrolled-sessions", sessions=[s2])
        res = self._run_ring([*s2_only_args, "--once"])
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(len(self.recorder.snapshot()), 1)

        st = json.loads(self._run_ring([*s2_only_args, "--status"], with_hook=False).stdout)
        self.assertEqual(st["retrying_count"], 0)
        self.assertEqual(st["revoked_count"], 1)
        self.assertEqual(st["delivered_count"], 0)

    # 8. Hourly wake budget cap pauses dispatch without dropping pending batches
    def test_hourly_wake_budget_cap_pauses_and_resumes(self) -> None:
        session = self._new_session("budget-cap", "Hourly budget")
        ring_args = self._fast_ring_args(extra=["--max-rings-per-hour", "2"])
        self.assertEqual(self._run_ring([*ring_args, "--enroll"], with_hook=False).returncode, 0)

        # Batch 1 & Batch 2 consume the 2/hour budget.
        self._send(session, "alice", "bot", "ring 1")
        self.assertEqual(self._run_ring([*ring_args, "--once"]).returncode, 0)
        self._send(session, "alice", "bot", "ring 2")
        self.assertEqual(self._run_ring([*ring_args, "--once"]).returncode, 0)
        self.assertEqual(len(self.recorder.snapshot()), 2)

        # Batch 3 hits budget cap -> paused, 0 requests, batch preserved.
        self._send(session, "alice", "bot", "ring 3 paused")
        paused = self._run_ring([*ring_args, "--once"])
        self.assertEqual(paused.returncode, 1)
        self.assertEqual(len(self.recorder.snapshot()), 2)

        health = json.loads(self.health.read_text(encoding="utf-8"))
        self.assertTrue(health["budget_paused"])
        self.assertFalse(health["ok"])
        self.assertEqual(health["pending_count"], 1)

        st = json.loads(self._run_ring([*ring_args, "--status"], with_hook=False).stdout)
        self.assertTrue(st["budget_paused"])
        self.assertFalse(st["ok"])
        self.assertEqual(st["rings_last_hour"], 2)
        self.assertEqual(st["pending_count"], 1)

        # Simulate 1 hour passing by backdating ring_events rows.
        conn = sqlite3.connect(str(self.ledger))
        try:
            conn.execute("UPDATE ring_events SET ring_ts = ring_ts - 3700.0")
            conn.commit()
        finally:
            conn.close()

        resumed = self._run_ring([*ring_args, "--once"])
        self.assertEqual(resumed.returncode, 0, resumed.stderr)
        self.assertEqual(len(self.recorder.snapshot()), 3)
        health_after = json.loads(self.health.read_text(encoding="utf-8"))
        self.assertFalse(health_after["budget_paused"])
        self.assertTrue(health_after["ok"])

    # 9. Enrollment guards, path overlap checks, env hygiene, and continuous SIGTERM shutdown
    def test_enrollment_guards_path_overlap_env_hygiene_and_continuous_loop(self) -> None:
        session = self._new_session("guards", "Enrollment guards")
        self._send(session, "alice", "bot", "preexisting 1")
        self._send(session, "alice", "bot", "preexisting 2")

        # Refuses to start before --enroll and does NOT create ledger.
        uninit = self._run_ring([*self._fast_ring_args(), "--once"])
        self.assertEqual(uninit.returncode, 2)
        self.assertFalse(self.ledger.exists())

        # Path overlap guards: ledger inside home, home inside ledger parent, health inside home.
        bad_cases = [
            (self.home / "ring.sqlite3", self.health),
            (self.home / "sub" / "ring.sqlite3", self.health),
            (self.root / "ring.sqlite3", self.health),  # self.home is inside self.root!
            (self.ledger, self.home / "health.json"),
            (self.ledger, self.root / "health.json"),  # self.home is inside self.root!
        ]
        for bad_ledger, bad_health in bad_cases:
            proc = self._run_ring(
                [
                    "--home",
                    str(self.home),
                    "--as",
                    "bot",
                    "--ledger",
                    str(bad_ledger),
                    "--health-file",
                    str(bad_health),
                    "--scope",
                    "shared-root",
                    "--enroll",
                ],
                with_hook=False,
            )
            self.assertEqual(proc.returncode, 2, f"Expected overlap refusal for {bad_ledger}")

        # Corrupt message file causes exit 3: --enroll refuses unless --allow-partial-enroll.
        bad_msg = self.home / "sessions" / session / "messages" / ("b" * 32 + ".json")
        bad_msg.write_text("{not valid json", encoding="utf-8")
        os.chmod(bad_msg, 0o600)

        denied_enroll = self._run_ring([*self._fast_ring_args(), "--enroll"], with_hook=False)
        self.assertEqual(denied_enroll.returncode, 2)
        self.assertFalse(self.ledger.exists())

        partial_enroll = self._run_ring(
            [*self._fast_ring_args(), "--enroll", "--allow-partial-enroll"], with_hook=False
        )
        self.assertEqual(partial_enroll.returncode, 0, partial_enroll.stderr)
        enroll_data = json.loads(partial_enroll.stdout)
        self.assertEqual(enroll_data["baselined_count"], 2)
        self.assertGreaterEqual(enroll_data["warnings_count"], 1)

        # Preexisting messages cause 0 wakes; empty NOTEDROP_* env vars do not trip notedrop.
        res = self._run_ring(
            [*self._fast_ring_args(), "--once"],
            env_extra={"NOTEDROP_SESSION": "", "NOTEDROP_STATE_HOME": "", "NOTEDROP_ALIAS": ""},
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(len(self.recorder.snapshot()), 0)

        # Mismatched --home, --as, or --scope refuses to start (exit 2).
        other_home = self.root / "other-home"
        other_home.mkdir(mode=0o700)
        self.assertEqual(
            self._run_ring([*self._fast_ring_args(home=other_home), "--once"]).returncode, 2
        )
        self.assertEqual(
            self._run_ring([*self._fast_ring_args(alias="otherbot"), "--once"]).returncode, 2
        )
        self.assertEqual(
            self._run_ring(
                [
                    *self._fast_ring_args(scope="enrolled-sessions", sessions=[session]),
                    "--once",
                ]
            ).returncode,
            2,
        )

        # Symlink --ledger and --health-file must be refused before resolution.
        sym_ledger = self.ring_state / "sym-ledger.sqlite3"
        sym_ledger.symlink_to(self.ledger)
        self.assertEqual(
            self._run_ring([*self._fast_ring_args(ledger=sym_ledger), "--once"]).returncode, 2
        )
        sym_health = self.ring_state / "sym-health.json"
        sym_health.symlink_to(self.health)
        self.assertEqual(
            self._run_ring(
                [*self._fast_ring_args(extra=["--health-file", str(sym_health)]), "--once"]
            ).returncode,
            2,
        )

        # Continuous loop wakes on new message and shuts down cleanly on SIGTERM.
        loop_cmd = [
            sys.executable,
            str(RING_SCRIPT),
            "--notedrop-bin",
            str(BIN_NOTEDROP),
            *self._fast_ring_args(extra=["--interval", "0.05"]),
            "--",
            sys.executable,
            str(WEBHOOK_SCRIPT),
        ]
        daemon = subprocess.Popen(
            loop_cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=self._base_env(),
        )
        try:
            self._send(session, "alice", "bot", "wake running loop")
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline and len(self.recorder.snapshot()) < 1:
                time.sleep(0.05)
            self.assertEqual(len(self.recorder.snapshot()), 1)
            # Second concurrent process on the same ledger fails fast with exit 2 (flock).
            dup = self._run_ring([*self._fast_ring_args(), "--once"])
            self.assertEqual(dup.returncode, 2)
            self.assertIn("locked", dup.stderr.lower())
            daemon.send_signal(signal.SIGTERM)
            _out, err = daemon.communicate(timeout=5.0)
            self.assertEqual(daemon.returncode, 0, err)
        finally:
            if daemon.poll() is None:
                daemon.kill()
                daemon.communicate(timeout=5.0)

    # 10. Wheel purity check: contrib/ is excluded from the PyPI package
    def test_pyproject_wheel_packaging_excludes_contrib(self) -> None:
        with (REPO / "pyproject.toml").open("rb") as handle:
            config = tomllib.load(handle)
        self.assertEqual(config["project"]["dependencies"], [])
        find_cfg = config["tool"]["setuptools"]["packages"]["find"]
        self.assertEqual(find_cfg["include"], ["notedrop*"])
        try:
            from setuptools.discovery import PackageFinder
        except ImportError:
            return
        found = PackageFinder.find(where=str(REPO), include=find_cfg["include"])
        self.assertEqual(found, ["notedrop"])
        self.assertFalse(any("contrib" in pkg for pkg in found))


if __name__ == "__main__":
    unittest.main()
