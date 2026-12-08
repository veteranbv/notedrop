"""Immutable messages, session metadata, artifacts, and local acknowledgement markers."""

import hashlib
import json
import os
import re
import secrets
import stat
import threading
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
    read_regular_file,
)
from .instructions import AGENT_GUIDE

BODY_LIMIT = 64 * 1024
SUBJECT_LIMIT = 200
REF_LIMIT_COUNT = 32
REF_LIMIT_BYTES = 512
RECIPIENT_LIMIT = 64
ARTIFACT_LIMIT = 5 * 1024 * 1024
KEY_LIMIT = 128
BRIEF_DEFAULT_BYTES = 16384
BRIEF_MIN_BYTES = 512

SLUG = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,38}[a-z0-9])?\Z")
ALIAS = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}\Z")
SESSION = re.compile(r"\d{8}-\d{4}-[a-z0-9](?:[a-z0-9-]{0,38}[a-z0-9])?-[0-9a-f]{8}\Z")
ID = re.compile(r"[0-9a-f]{32}\Z")
ARTIFACT_NAME = re.compile(r"[0-9a-f]{16}-[A-Za-z0-9][A-Za-z0-9._-]{0,63}\Z")

KINDS = ("note", "question", "handoff", "decision", "blocker", "closeout")
KIND_SET = frozenset(KINDS)
OPEN_KINDS = frozenset({"question", "blocker"})
HIGHLIGHT_KINDS = frozenset({"decision", "handoff", "closeout"})

FIELDS_V1 = {"v", "id", "session", "ts", "from", "to", "thread", "in_reply_to", "body"}
FIELDS_V2 = FIELDS_V1 | {"kind", "subject", "refs"}


def message_recipients(message) -> list[str]:
    to = message["to"]
    return [to] if isinstance(to, str) else list(to)


def message_kind(message) -> str:
    return message.get("kind", "note")


def message_subject(message) -> str | None:
    return message.get("subject")


def message_refs(message) -> list[str]:
    return list(message.get("refs", ()))


_UUID7_LOCK = threading.Lock()
_UUID7_LAST_TS = -1
_UUID7_LAST_SEQ = 0


def uuid7_hex(ts_ms: int | None = None) -> str:
    """Generate a 32-char lowercase hex RFC 9562 UUIDv7 with per-ms monotonic ordering."""
    global _UUID7_LAST_TS, _UUID7_LAST_SEQ
    if ts_ms is None:
        ts_ms = time.time_ns() // 1_000_000
    with _UUID7_LOCK:
        if ts_ms > _UUID7_LAST_TS:
            _UUID7_LAST_TS = ts_ms
            # Leave at least 2048 strictly monotonic slots within the same millisecond.
            _UUID7_LAST_SEQ = secrets.randbelow(2048)
            seq = _UUID7_LAST_SEQ
        elif ts_ms == _UUID7_LAST_TS and _UUID7_LAST_SEQ < 0xFFF:
            _UUID7_LAST_SEQ += 1
            seq = _UUID7_LAST_SEQ
        else:
            seq = secrets.randbelow(4096)
    rand_b = secrets.token_bytes(8)
    ts_part = (ts_ms & ((1 << 48) - 1)) << 80
    ver_rand_a = (0x7000 | (seq & 0x0FFF)) << 64
    var_rand_b = ((0x80 | (rand_b[0] & 0x3F)) << 56) | int.from_bytes(rand_b[1:8], "big")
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
    payload = f"notedrop:v2:key\x00{session}\x00{sender}\x00{key}".encode("utf-8")
    return hashlib.sha256(payload).hexdigest()[:32]


def validate_message(message, session):
    if not isinstance(message, dict) or "v" not in message:
        raise Error("Message fields do not match schema v1 or v2")
    version = message["v"]
    if type(version) is not int or version not in (1, 2):
        if type(version) is int and version > 2:
            raise Error(
                f"Unsupported message schema version {version}; upgrade notedrop to read it"
            )
        raise Error("Unsupported message schema version")
    expected_fields = FIELDS_V1 if version == 1 else FIELDS_V2
    if set(message) != expected_fields:
        raise Error(f"Message fields do not match schema v{version}")
    checked(message["id"], ID, "message ID")
    if message["session"] != session:
        raise Error("Message belongs to another session")
    if type(message["ts"]) is not int or not 0 <= message["ts"] <= 253402300799999:
        raise Error("Timestamp must be Unix milliseconds in the years 1970-9999")
    alias(message["from"])
    if version == 1:
        alias(message["to"], recipient=True)
    else:
        if not isinstance(message["to"], list):
            raise Error("Message 'to' field must be a list of aliases")
        normalized_to = recipients(message["to"])
        if len(normalized_to) != len(message["to"]):
            raise Error("Message 'to' field must not contain duplicate aliases")
        kind_value(message["kind"])
        subject_text(message["subject"])
        if not isinstance(message["refs"], list):
            raise Error("Message 'refs' field must be a list")
        refs_list(message["refs"])
    checked(message["thread"], ID, "thread ID")
    if message["in_reply_to"] is not None:
        checked(message["in_reply_to"], ID, "parent message ID")
    body_text(message["body"])
    return message


def _sanitize_artifact_basename(name: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", name.strip()).lstrip("._-")
    if not cleaned:
        cleaned = "artifact"
    return cleaned[:64]


def _utf8_truncate(text: str, max_b: int) -> str:
    """Truncate text to at most max_b UTF-8 bytes on a character boundary."""
    if max_b <= 0:
        return ""
    encoded = text.encode("utf-8")
    if len(encoded) <= max_b:
        return text
    cut = max_b
    while cut > 0 and (encoded[cut] & 0xC0) == 0x80:
        cut -= 1
    return encoded[:cut].decode("utf-8")


def _prepare_artifact(source_path) -> tuple[str, str, bytes]:
    src = Path(source_path)
    data = read_regular_file(src, ARTIFACT_LIMIT)
    digest = hashlib.sha256(data).hexdigest()
    safe_name = _sanitize_artifact_basename(src.name)
    artifact_name = f"{digest[:16]}-{safe_name}"
    checked(artifact_name, ARTIFACT_NAME, "artifact name")
    return artifact_name, digest, data


def _brief_item(message: dict) -> dict:
    return {
        "id": message["id"],
        "thread": message["thread"],
        "ts": message["ts"],
        "from": message["from"],
        "to": message_recipients(message),
        "kind": message_kind(message),
        "subject": message_subject(message) or message["body"].strip().splitlines()[0][:80],
        "refs": message_refs(message),
        "body": message["body"],
        "body_truncated": False,
    }


def _json_size(payload: dict) -> int:
    return len(json.dumps(payload, ensure_ascii=False).encode("utf-8")) + 1


def _trim_body(item: dict, limit: int) -> bool:
    body = item["body"]
    if len(body.encode("utf-8")) <= limit:
        return False
    if limit >= 32:
        item["body"] = _utf8_truncate(body, limit - 3) + "..."
    else:
        item["body"] = _utf8_truncate(body, limit)
    item["body_truncated"] = True
    return True


def _shrink_list(payload: dict, key: str, max_bytes: int, *, keep_end: bool) -> list[dict]:
    items = payload[key]
    if not items:
        return []
    saved = list(items)
    items.clear()
    if _json_size(payload) > max_bytes:
        return saved
    lo, hi = 0, len(saved)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        payload[key] = saved[-mid:] if keep_end else saved[:mid]
        if _json_size(payload) <= max_bytes:
            lo = mid
        else:
            hi = mid - 1
    payload[key] = saved[-lo:] if (keep_end and lo > 0) else (saved[:lo] if lo > 0 else [])
    return saved


def _fit_single_item(payload: dict, key: str, original: dict, max_bytes: int) -> bool:
    candidate = dict(original)
    candidate["body"] = ""
    candidate["body_truncated"] = True
    payload[key] = [candidate]
    if _json_size(payload) > max_bytes:
        payload[key] = []
        return False
    orig_body = original["body"]
    orig_len = len(orig_body.encode("utf-8"))
    lo, hi = 0, orig_len
    while lo < hi:
        mid = (lo + hi + 1) // 2
        test_item = dict(original)
        _trim_body(test_item, mid)
        payload[key] = [test_item]
        if _json_size(payload) <= max_bytes:
            lo = mid
        else:
            hi = mid - 1
    final_item = dict(original)
    _trim_body(final_item, lo)
    payload[key] = [final_item]
    return True


def _fit_brief_json(payload: dict, max_bytes: int) -> None:
    if _json_size(payload) <= max_bytes:
        return
    payload["truncated"] = True
    for cap in (1024, 512, 256):
        for key in ("recent_highlights", "open_questions", "unread"):
            items = payload[key]
            if not items:
                continue
            changed = False
            for item in items:
                if _trim_body(item, cap):
                    changed = True
            if changed and _json_size(payload) <= max_bytes:
                return

    _shrink_list(payload, "threads", max_bytes, keep_end=False)
    if _json_size(payload) <= max_bytes:
        return

    for key in ("recent_highlights", "open_questions", "unread"):
        items = payload[key]
        if not items:
            continue
        saved = _shrink_list(payload, key, max_bytes, keep_end=True)
        if not payload[key] and saved:
            _fit_single_item(payload, key, saved[-1], max_bytes)
        if _json_size(payload) <= max_bytes:
            return

    _shrink_list(payload, "artifacts", max_bytes, keep_end=False)
    if _json_size(payload) <= max_bytes:
        return

    _shrink_list(payload, "peers", max_bytes, keep_end=False)
    if _json_size(payload) <= max_bytes:
        return

    orig_goal = payload["goal"]
    lo, hi = 0, len(orig_goal.encode("utf-8"))
    while lo < hi:
        mid = (lo + hi + 1) // 2
        payload["goal"] = _utf8_truncate(orig_goal, mid)
        if _json_size(payload) <= max_bytes:
            lo = mid
        else:
            hi = mid - 1
    payload["goal"] = _utf8_truncate(orig_goal, lo)


@dataclass
class Snapshot:
    messages: list[dict] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


class Store:
    def __init__(self, home, state_home):
        if os.name != "posix":
            raise Error("notedrop requires macOS or Linux POSIX file operations")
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
        if not isinstance(goal, str):
            raise Error("Goal must be text of at most 65536 UTF-8 bytes")
        try:
            goal_size = len(goal.encode("utf-8"))
        except UnicodeError as exc:
            raise Error("Session goal is not valid UTF-8") from exc
        if goal_size > BODY_LIMIT:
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
        records.sort(key=lambda record: (record["created"], record["name"]))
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

    def baseline_and_read(self, session, read):
        baseline = self.messages_fingerprint(session)
        return baseline, read()

    def _publish_artifact_bytes(self, session, artifact_name, digest, data):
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

    def send_with_warnings(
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
        attachments=None,
        *,
        existing_snap=None,
    ):
        if existing_snap is None:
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

        if attachments is None:
            attachment_paths = []
        elif isinstance(attachments, (list, tuple)):
            attachment_paths = list(attachments)
        else:
            raise Error("Attachments must be a list of file paths")
        if len(validated_refs) + len(attachment_paths) > REF_LIMIT_COUNT:
            raise Error(f"At most {REF_LIMIT_COUNT} refs are allowed per message")

        prepared_attachments = [_prepare_artifact(path) for path in attachment_paths]
        seen_artifacts: dict[str, str] = {}
        for name, digest, _ in prepared_attachments:
            prev = seen_artifacts.get(name)
            if prev is not None and prev != digest:
                raise Error(f"Conflicting attachment artifact name: {name}")
            seen_artifacts[name] = digest

        combined_refs = refs_list(
            list(validated_refs) + [f"artifact:{name}" for name, _, _ in prepared_attachments]
        )

        def _same_keyed_payload(existing, candidate):
            return (
                existing["from"] == candidate["from"]
                and message_recipients(existing) == candidate["to"]
                and existing["thread"] == candidate["thread"]
                and existing["in_reply_to"] == candidate["in_reply_to"]
                and message_kind(existing) == candidate["kind"]
                and message_subject(existing) == candidate["subject"]
                and message_refs(existing) == candidate["refs"]
                and existing["body"] == candidate["body"]
            )

        warnings = list(existing_snap.warnings) if existing_snap is not None else []
        if validated_key is not None:
            keyed_id = deterministic_key_id(session, sender, validated_key)
            candidate_check = {
                "from": sender,
                "to": to_list,
                "thread": thread or keyed_id,
                "in_reply_to": parent,
                "kind": validated_kind,
                "subject": validated_subject,
                "refs": combined_refs,
                "body": body,
            }
            if existing_snap is None:
                existing_snap = self.scan(session)
                warnings = list(existing_snap.warnings)
            if any(
                f"Conflicting contents for message {keyed_id};" in w for w in existing_snap.warnings
            ):
                raise Error(
                    f"Idempotency key {validated_key!r} refers to conflicted message {keyed_id}"
                )
            existing = next((m for m in existing_snap.messages if m["id"] == keyed_id), None)
            if existing is not None:
                if _same_keyed_payload(existing, candidate_check):
                    return existing, warnings
                raise Error(
                    f"Idempotency key {validated_key!r} already used for a different message "
                    f"({keyed_id})"
                )

        for name, digest, data in prepared_attachments:
            self._publish_artifact_bytes(session, name, digest, data)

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
                    "v": 2,
                    "id": message_id,
                    "session": session,
                    "ts": ts_ms,
                    "from": sender,
                    "to": to_list,
                    "thread": thread or message_id,
                    "in_reply_to": parent,
                    "kind": validated_kind,
                    "subject": validated_subject,
                    "refs": combined_refs,
                    "body": body,
                }
                try:
                    publish(fd, f"{message_id}.json", json_bytes(message))
                    return message, warnings
                except FileExistsError:
                    if validated_key is None:
                        continue
                    existing = validate_message(read_json(fd, f"{message_id}.json"), session)
                    if _same_keyed_payload(existing, message):
                        return existing, warnings
                    raise Error(
                        f"Idempotency key {validated_key!r} already used for a different message "
                        f"({message_id})"
                    ) from None
        raise Error("Could not allocate a message ID without overwriting a file; retry")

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
        attachments=None,
    ):
        message, _ = self.send_with_warnings(
            session,
            sender,
            recipient,
            body,
            thread=thread,
            parent=parent,
            kind=kind,
            subject=subject,
            refs=refs,
            key=key,
            attachments=attachments,
        )
        return message

    @staticmethod
    def addressed(message, reader, direct_only=False):
        to_list = message_recipients(message)
        if reader in to_list:
            return True
        if not direct_only and "all" in to_list and message["from"] != reader:
            return True
        return False

    @staticmethod
    def filter_messages(
        messages, *, kinds=None, sender=None, thread=None, since_ms=None, tail=None
    ):
        result = messages
        if kinds is not None:
            allowed = {kind_value(k) for k in kinds}
            result = [m for m in result if message_kind(m) in allowed]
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

    def _read_receipt_ids(self, session, reader, addressed):
        parts = self._receipt_parts(session, reader)
        seen = set()
        warnings = []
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
                        warnings.append(f"Invalid receipt {message['id']}: {exc}")
        except FileNotFoundError:
            pass
        return seen, warnings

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
        since_ms=None,
        tail=None,
    ):
        if tail is not None and tail < 0:
            raise Error("Tail count must be non-negative")
        self._receipt_parts(session, reader)
        result = self.scan(session)
        addressed = [m for m in result.messages if self.addressed(m, reader, direct_only)]
        addressed = self.filter_messages(
            addressed, kinds=kinds, sender=sender, thread=thread, since_ms=since_ms
        )
        if all_messages:
            result.messages = self.filter_messages(addressed, tail=tail)
            return result
        seen, receipt_warnings = self._read_receipt_ids(session, reader, addressed)
        result.warnings.extend(receipt_warnings)
        unread = [m for m in addressed if m["id"] not in seen]
        result.messages = self.filter_messages(unread, tail=tail)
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
        fingerprint, result = self.baseline_and_read(
            session,
            lambda: self.inbox(
                session,
                reader,
                all_messages=False,
                direct_only=direct_only,
                kinds=kinds,
                sender=sender,
                thread=thread,
            ),
        )
        if result.messages:
            return result, False
        known_warnings = set(result.warnings)

        def _final_timeout_check():
            final = self.inbox(
                session,
                reader,
                all_messages=False,
                direct_only=direct_only,
                kinds=kinds,
                sender=sender,
                thread=thread,
            )
            if final.messages:
                return final, False
            return Snapshot(messages=[], warnings=final.warnings), True

        while True:
            if deadline is not None and time.monotonic() >= deadline:
                return _final_timeout_check()
            current = self.messages_fingerprint(session)
            if current == fingerprint:
                if deadline is not None:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        return _final_timeout_check()
                    sleep_for = min(interval, remaining)
                else:
                    sleep_for = interval
                time.sleep(sleep_for)
                continue
            fingerprint = current
            # Check newly arrived files; settle before treating a new warning as unreadable.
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
                        fingerprint = self.messages_fingerprint(session)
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
                    known_warnings.update(result.warnings)
                    break
                new_warnings = [w for w in result.warnings if w not in known_warnings]
                if not new_warnings:
                    break
                settle_window = settle if settle > 0 else min(0.2, interval)
                if deadline is not None:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        return _final_timeout_check()
                    time.sleep(min(settle_window, remaining))
                else:
                    time.sleep(settle_window)
                after_settle = self.messages_fingerprint(session)
                if after_settle != fingerprint:
                    if attempt < 2:
                        fingerprint = after_settle
                        continue
                    # Keep fingerprint at the last scanned state so the outer loop rescans.
                    break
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
                still_new = [w for w in result.warnings if w not in known_warnings]
                if still_new:
                    return Snapshot(messages=[], warnings=result.warnings), False
                if attempt == 2:
                    break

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
        attachments=None,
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
            orig_to = message_recipients(original)
            if "all" in orig_to:
                target = ["all"]
            else:
                others = [r for r in orig_to if r != sender and r != original["from"]]
                target = [original["from"], *others]
        else:
            target = [original["from"]]
        return self.send_with_warnings(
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
            attachments=attachments,
            existing_snap=result,
        )

    @staticmethod
    def _thread_summaries(messages, replied_ids=None):
        if replied_ids is None:
            replied_ids = {m["in_reply_to"] for m in messages if m["in_reply_to"] is not None}
        grouped: dict[str, list[dict]] = {}
        for message in messages:
            grouped.setdefault(message["thread"], []).append(message)
        summaries = []
        for thread_id, thread_msgs in grouped.items():
            subject = next((message_subject(m) for m in thread_msgs if message_subject(m)), None)
            if subject is None:
                first_line = thread_msgs[0]["body"].strip().splitlines()[0]
                subject = first_line[:80]
            participants = []
            seen = set()
            for m in thread_msgs:
                if m["from"] not in seen:
                    seen.add(m["from"])
                    participants.append(m["from"])
            kinds = sorted({message_kind(m) for m in thread_msgs})
            open_questions = sum(
                1
                for m in thread_msgs
                if message_kind(m) in OPEN_KINDS and m["id"] not in replied_ids
            )
            last = thread_msgs[-1]
            summaries.append(
                {
                    "thread": thread_id,
                    "subject": subject,
                    "count": len(thread_msgs),
                    "participants": participants,
                    "kinds": kinds,
                    "first_ts": thread_msgs[0]["ts"],
                    "last_ts": last["ts"],
                    "last_from": last["from"],
                    "last_id": last["id"],
                    "open_questions": open_questions,
                }
            )
        summaries.sort(key=lambda item: (item["last_ts"], item["thread"]), reverse=True)
        return summaries

    def threads(self, session):
        """Compute read-only thread summaries ordered by latest activity."""
        snapshot = self.scan(session)
        return self._thread_summaries(snapshot.messages), snapshot.warnings

    @staticmethod
    def _peer_summaries(messages):
        peers: dict[str, dict] = {}
        for m in messages:
            entry = peers.get(m["from"])
            if entry is None:
                peers[m["from"]] = {"alias": m["from"], "messages": 1, "last_ts": m["ts"]}
            else:
                entry["messages"] += 1
                if m["ts"] > entry["last_ts"]:
                    entry["last_ts"] = m["ts"]
        return sorted(peers.values(), key=lambda p: (-p["last_ts"], p["alias"]))

    def status(self, session, reader=None):
        """Compute a read-only session digest for fast context recovery."""
        record = self.metadata(session)
        snapshot = self.scan(session)
        messages = snapshot.messages
        warnings = list(snapshot.warnings)
        replied_ids = {m["in_reply_to"] for m in messages if m["in_reply_to"] is not None}

        peer_list = self._peer_summaries(messages)

        open_items = [
            {
                "id": m["id"],
                "thread": m["thread"],
                "ts": m["ts"],
                "from": m["from"],
                "to": message_recipients(m),
                "kind": message_kind(m),
                "subject": message_subject(m) or m["body"].strip().splitlines()[0][:80],
            }
            for m in messages
            if message_kind(m) in OPEN_KINDS and m["id"] not in replied_ids
        ]

        highlights = [
            {
                "id": m["id"],
                "thread": m["thread"],
                "ts": m["ts"],
                "from": m["from"],
                "to": message_recipients(m),
                "kind": message_kind(m),
                "subject": message_subject(m) or m["body"].strip().splitlines()[0][:80],
            }
            for m in messages
            if message_kind(m) in HIGHLIGHT_KINDS
        ][-5:]

        unread = None
        if reader is not None:
            addressed = [m for m in messages if self.addressed(m, reader)]
            seen, receipt_warnings = self._read_receipt_ids(session, reader, addressed)
            unread = sum(1 for m in addressed if m["id"] not in seen)
            for w in receipt_warnings:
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

    def brief(
        self,
        session,
        reader=None,
        *,
        since_ms=None,
        thread=None,
        max_bytes=BRIEF_DEFAULT_BYTES,
        fit_json=True,
    ):
        """Compute a bounded read-only session brief for fast context recovery."""
        if (
            isinstance(max_bytes, bool)
            or not isinstance(max_bytes, int)
            or max_bytes < BRIEF_MIN_BYTES
        ):
            raise Error("Max bytes must be at least 512")
        if thread is not None:
            checked(thread, ID, "thread ID")
        if reader is not None:
            alias(reader)

        record = self.metadata(session)
        snapshot = self.scan(session)
        warnings = list(snapshot.warnings)
        artifact_list, artifact_warnings = self.artifacts(session)
        warnings.extend(artifact_warnings)

        base_messages = (
            [m for m in snapshot.messages if m["thread"] == thread]
            if thread is not None
            else snapshot.messages
        )
        replied_ids = {m["in_reply_to"] for m in base_messages if m["in_reply_to"] is not None}

        unread_items = None
        unread_count = None
        if reader is not None:
            addressed = [m for m in base_messages if self.addressed(m, reader)]
            seen, receipt_warnings = self._read_receipt_ids(session, reader, addressed)
            unread_items = [_brief_item(m) for m in addressed if m["id"] not in seen]
            unread_count = len(unread_items)
            for w in receipt_warnings:
                if w not in warnings:
                    warnings.append(w)

        open_questions = [
            _brief_item(m)
            for m in base_messages
            if message_kind(m) in OPEN_KINDS and m["id"] not in replied_ids
        ]
        recent_highlights = [
            _brief_item(m)
            for m in base_messages
            if message_kind(m) in HIGHLIGHT_KINDS and (since_ms is None or m["ts"] >= since_ms)
        ]
        thread_summaries = self._thread_summaries(base_messages, replied_ids=replied_ids)
        if since_ms is not None:
            thread_summaries = [t for t in thread_summaries if t["last_ts"] >= since_ms]

        payload = {
            "session": session,
            "goal": record["goal"],
            "created": record["created"],
            "thread": thread,
            "since_ms": since_ms,
            "max_bytes": max_bytes,
            "truncated": False,
            "message_count": len(base_messages),
            "thread_count": len({m["thread"] for m in base_messages}),
            "artifact_count": len(artifact_list),
            "unread_count": unread_count,
            "peers": self._peer_summaries(base_messages),
            "artifacts": artifact_list,
            "unread": unread_items,
            "open_questions": open_questions,
            "recent_highlights": recent_highlights,
            "threads": thread_summaries,
        }
        if fit_json:
            _fit_brief_json(payload, max_bytes)
        return payload, warnings

    def attach(self, session, source_path):
        """Publish an immutable, content-addressed artifact into the session."""
        self.metadata(session)
        artifact_name, digest, data = _prepare_artifact(source_path)
        return self._publish_artifact_bytes(session, artifact_name, digest, data)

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
        """Read an immutable artifact's bytes safely and verify its content digest."""
        self.metadata(session)
        clean = name.removeprefix("artifact:")
        checked(clean, ARTIFACT_NAME, "artifact name")
        component(clean)
        try:
            with directory(self.home, "sessions", session, "artifacts") as fd:
                data = read_bytes(fd, clean, ARTIFACT_LIMIT)
        except FileNotFoundError:
            raise Error(f"Artifact not found: {clean!r}") from None
        expected_prefix = clean.split("-", 1)[0]
        actual_prefix = hashlib.sha256(data).hexdigest()[:16]
        if actual_prefix != expected_prefix:
            raise Error(
                f"Artifact {clean!r} failed digest verification; file may be truncated or corrupted"
            )
        return data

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
        tail=None,
    ):
        """Search message subjects, bodies, and refs without acknowledging."""
        if tail is not None and tail < 0:
            raise Error("Tail count must be non-negative")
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
            subj = message_subject(m)
            if subj:
                haystacks.append(subj)
            haystacks.extend(message_refs(m))
            if any(matcher(text) for text in haystacks):
                matched.append(m)
        snapshot.messages = self.filter_messages(matched, tail=tail)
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

        try:
            with directory(self.home, "sessions", session, "artifacts") as fd:
                for name in sorted(os.listdir(fd)):
                    if name.endswith(".tmp"):
                        report["tmp_files"].append(f"artifacts/{name}")
        except FileNotFoundError:
            pass

        artifact_list, artifact_warnings = self.artifacts(session)
        report["artifact_count"] = len(artifact_list)
        report["issues"].extend(artifact_warnings)

        if reader is not None:
            addressed = [m for m in snapshot.messages if self.addressed(m, reader)]
            seen, receipt_warnings = self._read_receipt_ids(session, reader, addressed)
            report["unread_count"] = sum(1 for m in addressed if m["id"] not in seen)
            for w in receipt_warnings:
                if w not in report["issues"]:
                    report["issues"].append(w)

        report["ok"] = len(report["issues"]) == 0
        return report
