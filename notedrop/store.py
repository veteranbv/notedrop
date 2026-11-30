"""Immutable messages, session metadata, artifacts, and local acknowledgement markers."""

import hashlib
import os
import re
import secrets
import stat
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from .fs import (
    Error,
    component,
    dir_fingerprint,
    directory,
    json_bytes,
    publish,
    read_bytes,
    read_json,
)
from .instructions import AGENT_GUIDE

BODY_LIMIT = 64 * 1024
SUBJECT_LIMIT = 200
REF_LIMIT_COUNT = 32
REF_LIMIT_BYTES = 512
RECIPIENT_LIMIT = 64
ARTIFACT_LIMIT = 5 * 1024 * 1024
KEY_LIMIT = 128

SLUG = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,38}[a-z0-9])?\Z")
ALIAS = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}\Z")
SESSION = re.compile(r"\d{8}-\d{4}-[a-z0-9](?:[a-z0-9-]{0,38}[a-z0-9])?-[0-9a-f]{8}\Z")
ID = re.compile(r"[0-9a-f]{32}\Z")
ARTIFACT_NAME = re.compile(r"[0-9a-f]{16}-[A-Za-z0-9][A-Za-z0-9._-]{0,63}\Z")

KINDS = ("note", "question", "handoff", "decision", "blocker", "closeout")
KIND_SET = frozenset(KINDS)
OPEN_KINDS = frozenset({"question", "blocker"})
HIGHLIGHT_KINDS = frozenset({"decision", "handoff", "closeout"})

FIELDS = {
    "v",
    "id",
    "session",
    "ts",
    "from",
    "to",
    "thread",
    "in_reply_to",
    "kind",
    "subject",
    "refs",
    "body",
}


def uuid7_hex(ts_ms: int | None = None) -> str:
    """Generate a 32-char lowercase hex RFC 9562 UUIDv7."""
    if ts_ms is None:
        ts_ms = time.time_ns() // 1_000_000
    rand = secrets.token_bytes(10)
    ts_part = (ts_ms & ((1 << 48) - 1)) << 80
    ver_rand_a = (((0x70 | (rand[0] & 0x0F)) << 8) | rand[1]) << 64
    var_rand_b = ((0x80 | (rand[2] & 0x3F)) << 56) | int.from_bytes(rand[3:10], "big")
    return f"{ts_part | ver_rand_a | var_rand_b:032x}"


def checked(value, pattern, label):
    if not isinstance(value, str) or not pattern.fullmatch(value):
        raise Error(f"Invalid {label}: {value!r}")
    return value


def alias(value, recipient=False):
    checked(value, ALIAS, "alias")
    if value == "all" and not recipient:
        raise Error("'all' is reserved for broadcast recipients")
    return value


def recipients(value):
    """Validate and normalize a recipient list (or comma-separated string)."""
    if isinstance(value, str):
        items = [part.strip() for part in value.split(",")]
    elif isinstance(value, (list, tuple)):
        items = list(value)
    else:
        raise Error("Recipients must be a non-empty list of aliases")
    if not items or len(items) > RECIPIENT_LIMIT:
        raise Error(f"Recipients must contain 1 to {RECIPIENT_LIMIT} aliases")
    result = []
    seen = set()
    for item in items:
        validated = alias(item, recipient=True)
        if validated not in seen:
            seen.add(validated)
            result.append(validated)
    if "all" in seen and len(result) > 1:
        raise Error("'all' cannot be combined with specific recipients")
    return result


def kind_value(value):
    if not isinstance(value, str) or value not in KIND_SET:
        raise Error(f"Invalid message kind {value!r}; expected one of: {', '.join(KINDS)}")
    return value


def subject_text(value):
    if value is None:
        return None
    if not isinstance(value, str):
        raise Error("Subject must be text or null")
    if "\n" in value or "\r" in value:
        raise Error("Subject must be a single line")
    try:
        size = len(value.encode("utf-8"))
    except UnicodeError as exc:
        raise Error("Subject must be valid UTF-8 text") from exc
    if not value.strip() or size > SUBJECT_LIMIT:
        raise Error(f"Subject must be nonblank and at most {SUBJECT_LIMIT} UTF-8 bytes")
    return value


def refs_list(value):
    if value is None:
        return []
    if not isinstance(value, list):
        raise Error("Refs must be a list of strings")
    if len(value) > REF_LIMIT_COUNT:
        raise Error(f"At most {REF_LIMIT_COUNT} refs are allowed per message")
    result = []
    for item in value:
        if not isinstance(item, str):
            raise Error("Each ref must be text")
        if "\n" in item or "\r" in item:
            raise Error("Each ref must be a single line")
        try:
            size = len(item.encode("utf-8"))
        except UnicodeError as exc:
            raise Error("Each ref must be valid UTF-8 text") from exc
        if not item.strip() or size > REF_LIMIT_BYTES:
            raise Error(f"Each ref must be nonblank and at most {REF_LIMIT_BYTES} UTF-8 bytes")
        result.append(item)
    return result


def body_text(body):
    if not isinstance(body, str):
        raise Error("Message body must be text")
    try:
        size = len(body.encode("utf-8"))
    except UnicodeError as exc:
        raise Error("Message body must be valid UTF-8 text") from exc
    if not body.strip() or size > BODY_LIMIT:
        raise Error("Message body must be nonblank and at most 65536 UTF-8 bytes")
    return body


def idempotency_key(value):
    if value is None:
        return None
    if not isinstance(value, str):
        raise Error("Idempotency key must be text")
    if "\n" in value or "\r" in value or "\x00" in value:
        raise Error("Idempotency key must be a single line without null bytes")
    try:
        size = len(value.encode("utf-8"))
    except UnicodeError as exc:
        raise Error("Idempotency key must be valid UTF-8 text") from exc
    if not value.strip() or size > KEY_LIMIT:
        raise Error(f"Idempotency key must be nonblank and at most {KEY_LIMIT} UTF-8 bytes")
    return value


def deterministic_key_id(session: str, sender: str, key: str) -> str:
    payload = f"notedrop:v1:key\x00{session}\x00{sender}\x00{key}".encode("utf-8")
    return hashlib.sha256(payload).hexdigest()[:32]


def validate_message(message, session):
    if not isinstance(message, dict) or set(message) != FIELDS:
        raise Error("Message fields do not match schema v1")
    if type(message["v"]) is not int or message["v"] != 1:
        raise Error("Unsupported message schema version")
    checked(message["id"], ID, "message ID")
    if message["session"] != session:
        raise Error("Message belongs to another session")
    if type(message["ts"]) is not int or not 0 <= message["ts"] <= 253402300799999:
        raise Error("Timestamp must be Unix milliseconds in the years 1970-9999")
    alias(message["from"])
    if not isinstance(message["to"], list):
        raise Error("Message 'to' field must be a list of aliases")
    normalized_to = recipients(message["to"])
    if len(normalized_to) != len(message["to"]):
        raise Error("Message 'to' field must not contain duplicate aliases")
    checked(message["thread"], ID, "thread ID")
    if message["in_reply_to"] is not None:
        checked(message["in_reply_to"], ID, "parent message ID")
    kind_value(message["kind"])
    subject_text(message["subject"])
    if not isinstance(message["refs"], list):
        raise Error("Message 'refs' field must be a list")
    refs_list(message["refs"])
    body_text(message["body"])
    return message


def _sanitize_artifact_basename(name: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", name.strip()).lstrip(".-")
    if not cleaned:
        cleaned = "artifact"
    return cleaned[:64]


@dataclass
class Snapshot:
    messages: list[dict] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


class Store:
    def __init__(self, home, state_home):
        if os.name != "posix":
            raise Error("notedrop v1 requires macOS or Linux POSIX file operations")
        self.home = Path(home).expanduser().resolve()
        self.state_home = Path(state_home).expanduser().resolve()
        if self.state_home.is_relative_to(self.home):
            raise Error("NOTEDROP_STATE_HOME must be outside NOTEDROP_HOME and outside sync")
        self.root_id = hashlib.sha256(os.fsencode(self.home)).hexdigest()

    def session_path(self, session):
        checked(session, SESSION, "session name")
        return self.home / "sessions" / session

    def new(self, slug, goal=""):
        checked(slug, SLUG, "slug (1-40 lowercase letters, digits, or hyphens)")
        if not isinstance(goal, str) or len(goal.encode("utf-8")) > BODY_LIMIT:
            raise Error("Goal must be text of at most 65536 UTF-8 bytes")
        with directory(self.home, "sessions", create=True) as sessions_fd:
            for _ in range(10):
                name = f"{datetime.now():%Y%m%d-%H%M}-{slug}-{secrets.token_hex(4)}"
                try:
                    os.mkdir(name, 0o700, dir_fd=sessions_fd)
                    break
                except FileExistsError:
                    continue
            else:
                raise Error("Could not allocate a unique session name; retry")
        record = {"v": 1, "name": name, "created": time.time_ns() // 1_000_000, "goal": goal}
        summary = (
            f"# {name}\n\n## Goal\n\n{goal or '(Not supplied.)'}\n\n"
            "## Expected deliverable\n\n(Not supplied. Clarify in a message.)\n\n"
            "## Success criteria\n\n(Not supplied. Clarify in a message.)\n\n"
            "## Participation\n\nRead AGENTS.md and choose a distinct alias. "
            "Record later decisions in messages.\n"
        )
        with directory(self.home, "sessions", name) as fd:
            os.mkdir("messages", 0o700, dir_fd=fd)
            publish(fd, "SESSION.md", summary.encode("utf-8"))
            publish(fd, "AGENTS.md", AGENT_GUIDE.encode("utf-8"))
            # Metadata is published last. Sync may still deliver these out of order.
            publish(fd, "session.json", json_bytes(record))
        return name

    def metadata(self, session):
        self.session_path(session)
        with directory(self.home, "sessions", session) as fd:
            record = read_json(fd, "session.json")
        if (
            not isinstance(record, dict)
            or set(record) != {"v", "name", "created", "goal"}
            or type(record["v"]) is not int
            or record["v"] != 1
            or record["name"] != session
            or type(record["created"]) is not int
            or not 0 <= record["created"] <= 253402300799999
            or not isinstance(record["goal"], str)
        ):
            raise Error(f"Invalid or unsupported session metadata: {session}")
        try:
            if len(record["goal"].encode("utf-8")) > BODY_LIMIT:
                raise Error("Session goal exceeds 65536 UTF-8 bytes")
        except UnicodeError as exc:
            raise Error("Session goal is not valid UTF-8") from exc
        return record

    def sessions(self):
        try:
            with directory(self.home, "sessions") as fd:
                names = sorted(os.listdir(fd))
        except FileNotFoundError:
            return [], []
        records, warnings = [], []
        for name in names:
            if not SESSION.fullmatch(name):
                continue
            try:
                records.append(self.metadata(name))
            except (Error, OSError) as exc:
                warnings.append(f"{name}: {exc}")
        return records, warnings

    def scan(self, session):
        self.metadata(session)
        by_id, conflicts = {}, set()
        result = Snapshot()
        with directory(self.home, "sessions", session, "messages") as fd:
            for name in sorted(os.listdir(fd)):
                if name.startswith(".") or not name.endswith(".json"):
                    continue
                try:
                    message = validate_message(read_json(fd, name), session)
                except (Error, OSError) as exc:
                    result.warnings.append(f"{name!r}: {exc}")
                    continue
                message_id = message["id"]
                if message_id in by_id and by_id[message_id] != message:
                    conflicts.add(message_id)
                else:
                    by_id[message_id] = message
        for message_id in sorted(conflicts):
            result.warnings.append(f"Conflicting contents for message {message_id}; excluded")
        result.messages = sorted(
            (m for key, m in by_id.items() if key not in conflicts),
            key=lambda m: (m["ts"], m["id"]),
        )
        return result

    def messages_fingerprint(self, session):
        with directory(self.home, "sessions", session, "messages") as fd:
            return dir_fingerprint(fd, ".json")

    def send(
        self,
        session,
        sender,
        recipient,
        body,
        thread=None,
        parent=None,
        kind="note",
        subject=None,
        refs=None,
        key=None,
    ):
        self.metadata(session)
        alias(sender)
        to_list = recipients(recipient)
        body_text(body)
        validated_kind = kind_value(kind)
        validated_subject = subject_text(subject)
        validated_refs = refs_list(refs)
        validated_key = idempotency_key(key)
        if thread is not None:
            checked(thread, ID, "thread ID")
        if parent is not None:
            checked(parent, ID, "parent message ID")
            if thread is None:
                raise Error("A reply must specify its thread")
        with directory(self.home, "sessions", session, "messages") as fd:
            attempts = 1 if validated_key is not None else 10
            for _ in range(attempts):
                ts_ms = time.time_ns() // 1_000_000
                message_id = (
                    deterministic_key_id(session, sender, validated_key)
                    if validated_key is not None
                    else uuid7_hex(ts_ms)
                )
                message = {
                    "v": 1,
                    "id": message_id,
                    "session": session,
                    "ts": ts_ms,
                    "from": sender,
                    "to": to_list,
                    "thread": thread or message_id,
                    "in_reply_to": parent,
                    "kind": validated_kind,
                    "subject": validated_subject,
                    "refs": validated_refs,
                    "body": body,
                }
                try:
                    publish(fd, f"{message_id}.json", json_bytes(message))
                    return message
                except FileExistsError:
                    if validated_key is None:
                        continue
                    existing = validate_message(read_json(fd, f"{message_id}.json"), session)
                    compare_fields = (
                        "from",
                        "to",
                        "thread",
                        "in_reply_to",
                        "kind",
                        "subject",
                        "refs",
                        "body",
                    )
                    if all(existing[f] == message[f] for f in compare_fields):
                        return existing
                    raise Error(
                        f"Idempotency key {validated_key!r} already used for a different message "
                        f"({message_id})"
                    ) from None
        raise Error("Could not allocate a message ID without overwriting a file; retry")

    @staticmethod
    def addressed(message, reader, direct_only=False):
        if reader in message["to"]:
            return True
        if not direct_only and "all" in message["to"] and message["from"] != reader:
            return True
        return False

    @staticmethod
    def filter_messages(
        messages, *, kinds=None, sender=None, thread=None, since_ms=None, tail=None
    ):
        result = messages
        if kinds is not None:
            allowed = {kind_value(k) for k in kinds}
            result = [m for m in result if m["kind"] in allowed]
        if sender is not None:
            alias(sender)
            result = [m for m in result if m["from"] == sender]
        if thread is not None:
            checked(thread, ID, "thread ID")
            result = [m for m in result if m["thread"] == thread]
        if since_ms is not None:
            result = [m for m in result if m["ts"] >= since_ms]
        if tail is not None:
            if tail < 0:
                raise Error("Tail count must be non-negative")
            result = result[-tail:] if tail > 0 else []
        return result

    def _receipt_parts(self, session, reader):
        self.session_path(session)
        alias(reader)
        return self.root_id, session, reader

    def inbox(
        self,
        session,
        reader,
        all_messages=False,
        *,
        direct_only=False,
        kinds=None,
        sender=None,
        thread=None,
    ):
        parts = self._receipt_parts(session, reader)
        result = self.scan(session)
        addressed = [m for m in result.messages if self.addressed(m, reader, direct_only)]
        addressed = self.filter_messages(addressed, kinds=kinds, sender=sender, thread=thread)
        if all_messages:
            result.messages = addressed
            return result
        seen = set()
        try:
            with directory(self.state_home, *parts) as fd:
                for message in addressed:
                    try:
                        content = read_bytes(fd, message["id"], 0)
                        if content == b"":
                            seen.add(message["id"])
                    except FileNotFoundError:
                        pass
                    except (Error, OSError) as exc:
                        result.warnings.append(f"Invalid receipt {message['id']}: {exc}")
        except FileNotFoundError:
            pass
        result.messages = [m for m in addressed if m["id"] not in seen]
        return result

    def wait(
        self,
        session,
        reader,
        *,
        timeout=0.0,
        interval=1.0,
        settle=0.5,
        direct_only=False,
        kinds=None,
        sender=None,
        thread=None,
    ):
        """Block until a matching unread message arrives, or until timeout expires."""
        if timeout < 0:
            raise Error("Timeout must be >= 0 (0 means unlimited)")
        if not 0.05 <= interval <= 60.0:
            raise Error("Interval must be between 0.05 and 60 seconds")
        if not 0.0 <= settle <= 30.0:
            raise Error("Settle window must be between 0 and 30 seconds")
        deadline = None if timeout == 0 else time.monotonic() + timeout
        result = self.inbox(
            session,
            reader,
            all_messages=False,
            direct_only=direct_only,
            kinds=kinds,
            sender=sender,
            thread=thread,
        )
        if result.messages:
            return result, False
        fingerprint = self.messages_fingerprint(session)
        while True:
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return Snapshot(messages=[], warnings=result.warnings), True
                sleep_for = min(interval, remaining)
            else:
                sleep_for = interval
            time.sleep(sleep_for)
            current = self.messages_fingerprint(session)
            if current == fingerprint:
                continue
            fingerprint = current
            # Briefly retry if a newly synced file is still being written.
            for attempt in range(3):
                result = self.inbox(
                    session,
                    reader,
                    all_messages=False,
                    direct_only=direct_only,
                    kinds=kinds,
                    sender=sender,
                    thread=thread,
                )
                if result.messages:
                    if settle > 0:
                        wait_settle = settle
                        if deadline is not None:
                            wait_settle = min(wait_settle, max(0.0, deadline - time.monotonic()))
                        if wait_settle > 0:
                            time.sleep(wait_settle)
                        result = self.inbox(
                            session,
                            reader,
                            all_messages=False,
                            direct_only=direct_only,
                            kinds=kinds,
                            sender=sender,
                            thread=thread,
                        )
                    return result, False
                if not result.warnings or attempt == 2:
                    break
                time.sleep(min(0.2, interval))

    def ack(self, session, reader, message_ids):
        parts = self._receipt_parts(session, reader)
        for message_id in message_ids:
            checked(message_id, ID, "message ID")
        result = self.scan(session)
        eligible = {m["id"] for m in result.messages if self.addressed(m, reader)}
        missing = set(message_ids) - eligible
        if missing:
            raise Error(f"Not valid inbox messages for {reader}: {', '.join(sorted(missing))}")
        with directory(self.state_home, *parts, create=True) as fd:
            for message_id in dict.fromkeys(message_ids):
                try:
                    # An empty, exclusively created marker is already a complete receipt.
                    handle = os.open(
                        message_id,
                        os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                        0o600,
                        dir_fd=fd,
                    )
                except FileExistsError:
                    read_bytes(fd, message_id, 0)
                else:
                    os.close(handle)
            os.fsync(fd)
        return result.warnings

    def ack_matching(
        self,
        session,
        reader,
        *,
        direct_only=False,
        kinds=None,
        sender=None,
        thread=None,
    ):
        """Explicitly acknowledge all currently unread messages matching filters."""
        result = self.inbox(
            session,
            reader,
            all_messages=False,
            direct_only=direct_only,
            kinds=kinds,
            sender=sender,
            thread=thread,
        )
        ids = [m["id"] for m in result.messages]
        if not ids:
            return [], result.warnings
        warnings = self.ack(session, reader, ids)
        return ids, warnings

    def reply(
        self,
        session,
        sender,
        message_id,
        body,
        *,
        reply_all=False,
        kind="note",
        subject=None,
        refs=None,
        key=None,
    ):
        checked(message_id, ID, "message ID")
        result = self.scan(session)
        original = next((m for m in result.messages if m["id"] == message_id), None)
        if original is None:
            raise Error(
                f"Message {message_id} is missing, invalid, or conflicted; "
                "run inbox --all and check sync before replying"
            )
        if not self.addressed(original, sender):
            raise Error("Reply requires a message addressed to your alias or all")
        if reply_all:
            if "all" in original["to"]:
                target = ["all"]
            else:
                others = [r for r in original["to"] if r != sender and r != original["from"]]
                target = [original["from"], *others]
        else:
            target = [original["from"]]
        return self.send(
            session,
            sender,
            target,
            body,
            thread=original["thread"],
            parent=message_id,
            kind=kind,
            subject=subject,
            refs=refs,
            key=key,
        ), result.warnings

    def threads(self, session):
        """Compute read-only thread summaries ordered by latest activity."""
        snapshot = self.scan(session)
        replied_ids = {m["in_reply_to"] for m in snapshot.messages if m["in_reply_to"] is not None}
        grouped: dict[str, list[dict]] = {}
        for message in snapshot.messages:
            grouped.setdefault(message["thread"], []).append(message)
        summaries = []
        for thread_id, messages in grouped.items():
            subject = next((m["subject"] for m in messages if m["subject"]), None)
            if subject is None:
                first_line = messages[0]["body"].strip().splitlines()[0]
                subject = first_line[:80]
            participants = []
            seen = set()
            for m in messages:
                if m["from"] not in seen:
                    seen.add(m["from"])
                    participants.append(m["from"])
            kinds = sorted({m["kind"] for m in messages})
            open_questions = sum(
                1 for m in messages if m["kind"] in OPEN_KINDS and m["id"] not in replied_ids
            )
            last = messages[-1]
            summaries.append(
                {
                    "thread": thread_id,
                    "subject": subject,
                    "count": len(messages),
                    "participants": participants,
                    "kinds": kinds,
                    "first_ts": messages[0]["ts"],
                    "last_ts": last["ts"],
                    "last_from": last["from"],
                    "last_id": last["id"],
                    "open_questions": open_questions,
                }
            )
        summaries.sort(key=lambda item: (item["last_ts"], item["thread"]), reverse=True)
        return summaries, snapshot.warnings

    def status(self, session, reader=None):
        """Compute a read-only session digest for fast context recovery."""
        record = self.metadata(session)
        snapshot = self.scan(session)
        messages = snapshot.messages
        warnings = list(snapshot.warnings)
        replied_ids = {m["in_reply_to"] for m in messages if m["in_reply_to"] is not None}

        peers: dict[str, dict] = {}
        for m in messages:
            entry = peers.get(m["from"])
            if entry is None:
                peers[m["from"]] = {"alias": m["from"], "messages": 1, "last_ts": m["ts"]}
            else:
                entry["messages"] += 1
                if m["ts"] > entry["last_ts"]:
                    entry["last_ts"] = m["ts"]
        peer_list = sorted(peers.values(), key=lambda p: (-p["last_ts"], p["alias"]))

        open_items = [
            {
                "id": m["id"],
                "thread": m["thread"],
                "ts": m["ts"],
                "from": m["from"],
                "to": m["to"],
                "kind": m["kind"],
                "subject": m["subject"] or m["body"].strip().splitlines()[0][:80],
            }
            for m in messages
            if m["kind"] in OPEN_KINDS and m["id"] not in replied_ids
        ]

        highlights = [
            {
                "id": m["id"],
                "thread": m["thread"],
                "ts": m["ts"],
                "from": m["from"],
                "to": m["to"],
                "kind": m["kind"],
                "subject": m["subject"] or m["body"].strip().splitlines()[0][:80],
            }
            for m in messages
            if m["kind"] in HIGHLIGHT_KINDS
        ][-5:]

        unread = None
        if reader is not None:
            inbox_snap = self.inbox(session, reader, all_messages=False)
            unread = len(inbox_snap.messages)
            for w in inbox_snap.warnings:
                if w not in warnings:
                    warnings.append(w)

        artifact_list, artifact_warnings = self.artifacts(session)
        warnings.extend(artifact_warnings)

        return {
            "session": session,
            "goal": record["goal"],
            "created": record["created"],
            "message_count": len(messages),
            "thread_count": len({m["thread"] for m in messages}),
            "artifact_count": len(artifact_list),
            "unread_count": unread,
            "peers": peer_list,
            "open_questions": open_items,
            "recent_highlights": highlights,
        }, warnings

    def attach(self, session, source_path):
        """Publish an immutable, content-addressed artifact into the session."""
        self.metadata(session)
        src = Path(source_path)
        try:
            with open(src, "rb") as stream:
                info = os.fstat(stream.fileno())
                if not stat.S_ISREG(info.st_mode):
                    raise Error(f"Artifact source must be a regular file: {source_path}")
                if info.st_size > ARTIFACT_LIMIT:
                    raise Error(f"Artifact exceeds {ARTIFACT_LIMIT} bytes: {source_path}")
                data = stream.read(ARTIFACT_LIMIT + 1)
        except FileNotFoundError:
            raise Error(f"Artifact source does not exist: {source_path}") from None
        if len(data) > ARTIFACT_LIMIT:
            raise Error(f"Artifact exceeds {ARTIFACT_LIMIT} bytes: {source_path}")
        digest = hashlib.sha256(data).hexdigest()
        safe_name = _sanitize_artifact_basename(src.name)
        artifact_name = f"{digest[:16]}-{safe_name}"
        checked(artifact_name, ARTIFACT_NAME, "artifact name")
        with directory(self.home, "sessions", session, "artifacts", create=True) as fd:
            try:
                publish(fd, artifact_name, data)
            except FileExistsError:
                existing = read_bytes(fd, artifact_name, ARTIFACT_LIMIT)
                if hashlib.sha256(existing).hexdigest() != digest:
                    raise Error(f"Conflicting artifact already exists: {artifact_name}") from None
        return {
            "name": artifact_name,
            "sha256": digest,
            "bytes": len(data),
            "ref": f"artifact:{artifact_name}",
        }

    def artifacts(self, session):
        """List immutable artifacts stored in the session."""
        self.metadata(session)
        items, warnings = [], []
        try:
            with directory(self.home, "sessions", session, "artifacts") as fd:
                for name in sorted(os.listdir(fd)):
                    if name.startswith("."):
                        continue
                    try:
                        checked(name, ARTIFACT_NAME, "artifact name")
                        info = os.stat(name, dir_fd=fd, follow_symlinks=False)
                        if not stat.S_ISREG(info.st_mode):
                            raise Error(f"Not a regular file: {name!r}")
                        items.append(
                            {"name": name, "bytes": info.st_size, "ref": f"artifact:{name}"}
                        )
                    except (Error, OSError) as exc:
                        warnings.append(f"artifact {name!r}: {exc}")
        except FileNotFoundError:
            return [], []
        return items, warnings

    def fetch_artifact(self, session, name):
        """Read an immutable artifact's bytes safely without following symlinks."""
        self.metadata(session)
        clean = name.removeprefix("artifact:")
        checked(clean, ARTIFACT_NAME, "artifact name")
        component(clean)
        with directory(self.home, "sessions", session, "artifacts") as fd:
            return read_bytes(fd, clean, ARTIFACT_LIMIT)

    def search(
        self,
        session,
        query,
        *,
        regex=False,
        case_sensitive=False,
        kinds=None,
        sender=None,
        thread=None,
        since_ms=None,
    ):
        """Search message subjects, bodies, and refs without acknowledging."""
        if not isinstance(query, str) or not query:
            raise Error("Search query must be non-empty")
        flags = 0 if case_sensitive else re.IGNORECASE
        if regex:
            try:
                pattern = re.compile(query, flags)
            except re.error as exc:
                raise Error(f"Invalid regular expression: {exc}") from exc
            matcher = lambda text: pattern.search(text) is not None  # noqa: E731
        else:
            needle = query if case_sensitive else query.lower()
            matcher = (  # noqa: E731
                (lambda text: needle in text)
                if case_sensitive
                else (lambda text: needle in text.lower())
            )

        snapshot = self.scan(session)
        candidates = self.filter_messages(
            snapshot.messages, kinds=kinds, sender=sender, thread=thread, since_ms=since_ms
        )
        matched = []
        for m in candidates:
            haystacks = [m["body"]]
            if m["subject"]:
                haystacks.append(m["subject"])
            haystacks.extend(m["refs"])
            if any(matcher(text) for text in haystacks):
                matched.append(m)
        snapshot.messages = matched
        return snapshot

    def doctor(self, session=None, reader=None):
        """Run read-only health and sync diagnostics on the mailbox."""
        report = {
            "ok": True,
            "home": str(self.home),
            "home_exists": self.home.exists(),
            "state_home": str(self.state_home),
            "state_outside_home": not self.state_home.is_relative_to(self.home),
            "session": session,
            "issues": [],
            "tmp_files": [],
        }
        if session is None:
            records, warnings = self.sessions()
            report["session_count"] = len(records)
            report["issues"].extend(warnings)
            report["ok"] = len(report["issues"]) == 0
            return report

        self.metadata(session)
        snapshot = self.scan(session)
        report["message_count"] = len(snapshot.messages)
        report["issues"].extend(snapshot.warnings)

        with directory(self.home, "sessions", session, "messages") as fd:
            for name in sorted(os.listdir(fd)):
                if name.endswith(".tmp"):
                    report["tmp_files"].append(name)

        artifact_list, artifact_warnings = self.artifacts(session)
        report["artifact_count"] = len(artifact_list)
        report["issues"].extend(artifact_warnings)

        if reader is not None:
            inbox_snap = self.inbox(session, reader, all_messages=False)
            report["unread_count"] = len(inbox_snap.messages)
            for w in inbox_snap.warnings:
                if w not in report["issues"]:
                    report["issues"].append(w)

        report["ok"] = len(report["issues"]) == 0
        return report
