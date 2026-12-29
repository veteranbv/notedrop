"""Immutable messages, session metadata, artifacts, and local acknowledgement markers."""

import hashlib
import json
import math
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
    canonical_path,
    component,
    dir_fingerprint,
    directory,
    json_bytes,
    paths_overlap,
    publish,
    read_bytes,
    read_json,
    read_regular_file,
    touch_exclusive,
    try_claim,
)
from .instructions import AGENT_GUIDE, is_agent_guide

BODY_LIMIT = 64 * 1024
SUBJECT_LIMIT = 200
REF_LIMIT_COUNT = 32
REF_LIMIT_BYTES = 512
META_LIMIT_COUNT = 16
META_VALUE_LIMIT = 256
RECIPIENT_LIMIT = 64
ARTIFACT_LIMIT = 5 * 1024 * 1024
KEY_LIMIT = 128
BRIEF_DEFAULT_BYTES = 16384
BRIEF_MIN_BYTES = 512
MAX_TIMESTAMP_MS = 253402300799999
SESSION_DOC_LIMIT = 512 * 1024
REGEX_PATTERN_LIMIT = 512

SLUG = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,38}[a-z0-9])?\Z")
ALIAS = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}\Z")
SESSION = re.compile(r"\d{8}-\d{4}-[a-z0-9](?:[a-z0-9-]{0,38}[a-z0-9])?-[0-9a-f]{8}\Z")
ID = re.compile(r"[0-9a-f]{32}\Z")
META_KEY = re.compile(r"[a-z][a-z0-9._-]{0,63}\Z")
ARTIFACT_NAME = re.compile(r"(?:[0-9a-f]{64}|[0-9a-f]{16})-[A-Za-z0-9][A-Za-z0-9._-]{0,63}\Z")
SINGLE_LINE_FORBIDDEN = re.compile(r"[\n\r\x00\x0b\x0c\x1c\x1d\x1e\x85\u2028\u2029]")

KINDS = ("note", "question", "handoff", "decision", "blocker", "closeout")
KIND_SET = frozenset(KINDS)
OPEN_KINDS = frozenset({"question", "blocker"})
HIGHLIGHT_KINDS = frozenset({"decision", "handoff", "closeout"})

FIELDS_V1 = {"v", "id", "session", "ts", "from", "to", "thread", "in_reply_to", "body"}
FIELDS_V2 = FIELDS_V1 | {"kind", "subject", "refs"}
FIELDS_V3 = FIELDS_V2 | {"meta"}


def _current_timestamp_ms() -> int:
    now = time.time_ns() // 1_000_000
    if not 0 <= now <= MAX_TIMESTAMP_MS:
        raise Error("System clock must be in the years 1970-9999")
    return now


def _safe_control_text(value: str) -> str:
    """Escape control and invisible characters while preserving ordinary text and newlines."""
    out = []
    for ch in value:
        code = ord(ch)
        if ch in "\n\t" or (
            ch.isprintable() and not (0xFE00 <= code <= 0xFE0F or 0xE0100 <= code <= 0xE01EF)
        ):
            out.append(ch)
        else:
            out.append(ascii(ch)[1:-1])
    return "".join(out)


def _format_session_goal(goal: str) -> str:
    if not goal.strip():
        return "(Not supplied.)"
    normalized = goal.replace("\r\n", "\n").replace("\r", "\n")
    sanitized = _safe_control_text(normalized)
    return "\n".join("    " + line for line in sanitized.split("\n"))


def _same_record_except_ts(first: dict, second: dict) -> bool:
    if {first["v"], second["v"]} == {2, 3}:
        # Compare validated records without rewriting either copy.
        older, newer = (first, second) if first["v"] == 2 else (second, first)
        return not newer["meta"] and all(older[k] == newer[k] for k in FIELDS_V2 - {"v", "ts"})
    if first["v"] != second["v"]:
        return False
    return all(first[k] == second[k] for k in first if k != "ts")


def message_recipients(message) -> list[str]:
    to = message["to"]
    return [to] if isinstance(to, str) else list(to)


def message_kind(message) -> str:
    return message.get("kind", "note")


def message_subject(message) -> str | None:
    return message.get("subject")


def message_refs(message) -> list[str]:
    return list(message.get("refs", ()))


def message_meta(message) -> dict[str, str]:
    return dict(message.get("meta", {}))


_UUID7_LOCK = threading.Lock()
_UUID7_LAST_TS = -1
_UUID7_LAST_SEQ = 0


def uuid7_hex(ts_ms: int | None = None) -> str:
    """Generate a 32-char lowercase hex RFC 9562 UUIDv7 with per-ms monotonic ordering."""
    global _UUID7_LAST_TS, _UUID7_LAST_SEQ
    if ts_ms is None:
        ts_ms = _current_timestamp_ms()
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


def expect_peers(value):
    """Validate and normalize --expect peer aliases (string or sequence of comma-separated strings)."""
    if value is None:
        return None
    if isinstance(value, str):
        raw_items = [value]
    elif isinstance(value, (list, tuple)):
        raw_items = list(value)
    else:
        raise Error("--expect must be a non-empty list of aliases")
    if not raw_items:
        raise Error(f"--expect must contain 1 to {RECIPIENT_LIMIT} aliases")
    items = []
    for entry in raw_items:
        if not isinstance(entry, str):
            raise Error("--expect must contain alias strings")
        items.extend(part.strip() for part in entry.split(","))
    if not items or len(items) > RECIPIENT_LIMIT:
        raise Error(f"--expect must contain 1 to {RECIPIENT_LIMIT} aliases")
    result = []
    seen = set()
    for item in items:
        validated = alias(item)
        if validated not in seen:
            seen.add(validated)
            result.append(validated)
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
    if SINGLE_LINE_FORBIDDEN.search(value):
        raise Error("Subject must be a single line without null bytes")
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
        if SINGLE_LINE_FORBIDDEN.search(item):
            raise Error("Each ref must be a single line without null bytes")
        try:
            size = len(item.encode("utf-8"))
        except UnicodeError as exc:
            raise Error("Each ref must be valid UTF-8 text") from exc
        if not item.strip() or size > REF_LIMIT_BYTES:
            raise Error(f"Each ref must be nonblank and at most {REF_LIMIT_BYTES} UTF-8 bytes")
        result.append(item)
    return result


def meta_dict(value) -> dict[str, str]:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise Error("Meta must be an object mapping string keys to string values")
    if len(value) > META_LIMIT_COUNT:
        raise Error(f"At most {META_LIMIT_COUNT} meta entries are allowed per message")
    result = {}
    for key, item in value.items():
        checked(key, META_KEY, "meta key")
        if not isinstance(item, str):
            raise Error(f"Meta value for {key!r} must be text")
        if SINGLE_LINE_FORBIDDEN.search(item):
            raise Error(f"Meta value for {key!r} must be a single line without null bytes")
        try:
            size = len(item.encode("utf-8"))
        except UnicodeError as exc:
            raise Error(f"Meta value for {key!r} must be valid UTF-8 text") from exc
        if not item.strip() or size > META_VALUE_LIMIT:
            raise Error(
                f"Meta value for {key!r} must be nonblank and at most {META_VALUE_LIMIT} UTF-8 bytes"
            )
        result[key] = item
    return dict(sorted(result.items()))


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
    if SINGLE_LINE_FORBIDDEN.search(value):
        raise Error("Idempotency key must be a single line without null bytes")
    try:
        size = len(value.encode("utf-8"))
    except UnicodeError as exc:
        raise Error("Idempotency key must be valid UTF-8 text") from exc
    if not value.strip() or size > KEY_LIMIT:
        raise Error(f"Idempotency key must be nonblank and at most {KEY_LIMIT} UTF-8 bytes")
    return value


def deterministic_key_id(session: str, sender: str, key: str) -> str:
    payload = f"notedrop:v2:key\x00{session}\x00{sender}\x00{key}".encode()
    return hashlib.sha256(payload).hexdigest()[:32]


def validate_message(message, session):
    if not isinstance(message, dict) or "v" not in message:
        raise Error("Message fields do not match schema v1, v2, or v3")
    version = message["v"]
    if type(version) is not int or version not in (1, 2, 3):
        if type(version) is int and version > 3:
            raise Error(
                f"Unsupported message schema version {version}; upgrade notedrop to read it"
            )
        raise Error("Unsupported message schema version")
    if version == 1:
        expected_fields = FIELDS_V1
    elif version == 2:
        expected_fields = FIELDS_V2
    else:
        expected_fields = FIELDS_V3
    if set(message) != expected_fields:
        raise Error(f"Message fields do not match schema v{version}")
    checked(message["id"], ID, "message ID")
    if message["session"] != session:
        raise Error("Message belongs to another session")
    if type(message["ts"]) is not int or not 0 <= message["ts"] <= MAX_TIMESTAMP_MS:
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
        if version == 3:
            if not isinstance(message["meta"], dict):
                raise Error("Message 'meta' field must be an object")
            meta_dict(message["meta"])
    checked(message["thread"], ID, "thread ID")
    if message["in_reply_to"] is not None:
        checked(message["in_reply_to"], ID, "parent message ID")
        if message["in_reply_to"] == message["id"]:
            raise Error("Message cannot reply to itself")
    body_text(message["body"])
    return message


def _sanitize_artifact_basename(name: str, *, lowercase: bool = True) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", name.strip()).lstrip("._-")
    if lowercase:
        cleaned = cleaned.lower()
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
    artifact_name = f"{digest}-{safe_name}"
    checked(artifact_name, ARTIFACT_NAME, "artifact name")
    return artifact_name, digest, data


def _legacy_v2_attachment_ref_variants(source_path, digest: str) -> frozenset[str]:
    lower_name = _sanitize_artifact_basename(Path(source_path).name, lowercase=True)
    raw_name = _sanitize_artifact_basename(Path(source_path).name, lowercase=False)
    names = {
        f"{digest[:16]}-{lower_name}",
        f"{digest[:16]}-{raw_name}",
    }
    return frozenset(f"artifact:{name}" for name in names)


def _refs_match_variants(
    existing_refs: list[str],
    validated_refs: list[str],
    attachment_variants: list[frozenset[str]],
) -> bool:
    base = list(dict.fromkeys(validated_refs))
    if len(existing_refs) < len(base) or existing_refs[: len(base)] != base:
        return False
    if len(existing_refs) != len(set(existing_refs)):
        return False
    n_att = len(attachment_variants)
    total = len(existing_refs)
    reachable = {len(base)}
    for i in range(n_att):
        variants = attachment_variants[i]
        next_reachable = set()
        for pos in reachable:
            if variants & set(existing_refs[:pos]):
                next_reachable.add(pos)
            if pos < total and existing_refs[pos] in variants:
                next_reachable.add(pos + 1)
        if not next_reachable:
            return False
        reachable = next_reachable
    return total in reachable


def _brief_item(message: dict) -> dict:
    item = {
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
    msg_meta = message_meta(message)
    if msg_meta:
        item["meta"] = msg_meta
    return item


def _status_item(message: dict) -> dict:
    item = {
        "id": message["id"],
        "thread": message["thread"],
        "ts": message["ts"],
        "from": message["from"],
        "to": message_recipients(message),
        "kind": message_kind(message),
        "subject": message_subject(message) or message["body"].strip().splitlines()[0][:80],
    }
    msg_meta = message_meta(message)
    if msg_meta:
        item["meta"] = msg_meta
    return item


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
    # Guard against non-monotonic JSON escaping around the limit=32 ellipsis boundary.
    while lo > 0 and _json_size(payload) > max_bytes:
        lo -= 1
        final_item = dict(original)
        _trim_body(final_item, lo)
        payload[key] = [final_item]
    if _json_size(payload) > max_bytes:
        payload[key] = []
        return False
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

    for key in ("artifacts", "peers", "threads"):
        _shrink_list(payload, key, max_bytes, keep_end=False)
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
    conflicts: frozenset[str] = frozenset()
    _warning_files: dict[str, frozenset[str]] = field(
        default_factory=dict, repr=False, compare=False
    )
    _file_entries: frozenset[tuple[str, int, int, int, int, int]] | None = field(
        default=None, repr=False, compare=False
    )


class Store:
    def __init__(self, home, state_home):
        if os.name != "posix":
            raise Error("notedrop requires macOS or Linux POSIX file operations")
        self.home = canonical_path(home)
        self.state_home = canonical_path(state_home)
        if paths_overlap(self.state_home, self.home):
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
        created = _current_timestamp_ms()
        with directory(self.home, "sessions", create=True) as sessions_fd:
            for _ in range(10):
                name = f"{datetime.now().astimezone():%Y%m%d-%H%M}-{slug}-{secrets.token_hex(4)}"
                try:
                    os.mkdir(name, 0o700, dir_fd=sessions_fd)
                    os.fsync(sessions_fd)
                    break
                except FileExistsError:
                    continue
            else:
                raise Error("Could not allocate a unique session name; retry")
        record = {"v": 1, "name": name, "created": created, "goal": goal}
        goal_block = _format_session_goal(goal)
        summary = (
            f"# {name}\n\n## Goal\n\n{goal_block}\n\n"
            "## Expected deliverable\n\n(Not supplied. Clarify in a message.)\n\n"
            "## Success criteria\n\n(Not supplied. Clarify in a message.)\n\n"
            "## Participation\n\nRead AGENTS.md and choose a distinct alias. "
            "Record later decisions in messages.\n"
        )
        with directory(self.home, "sessions", name) as fd:
            os.mkdir("messages", 0o700, dir_fd=fd)
            os.fsync(fd)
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
            or not 0 <= record["created"] <= MAX_TIMESTAMP_MS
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
                record = self.metadata(name)
                with directory(self.home, "sessions", name, "messages"):
                    pass
                records.append(record)
            except (Error, OSError) as exc:
                warnings.append(f"{name}: {exc}")
        records.sort(key=lambda record: (record["created"], record["name"]))
        return records, warnings

    def scan(self, session):
        self.metadata(session)
        by_id: dict[str, dict] = {}
        files_by_id: dict[str, list[str]] = {}
        conflicts: set[str] = set()
        warning_files: dict[str, set[str]] = {}
        file_entries: set[tuple[str, int, int, int, int, int]] = set()
        result = Snapshot()
        with directory(self.home, "sessions", session, "messages") as fd:
            for name in sorted(os.listdir(fd)):
                if name.startswith(".") or not name.endswith(".json"):
                    continue
                try:
                    info = os.stat(name, dir_fd=fd, follow_symlinks=False)
                    file_entries.add(
                        (
                            name,
                            info.st_ino,
                            info.st_mode,
                            info.st_size,
                            info.st_mtime_ns,
                            info.st_ctime_ns,
                        )
                    )
                    message = validate_message(read_json(fd, name), session)
                except (Error, OSError) as exc:
                    warning = f"{name!r}: {exc}"
                    result.warnings.append(warning)
                    warning_files.setdefault(warning, set()).add(name)
                    continue
                message_id = message["id"]
                files_by_id.setdefault(message_id, []).append(name)
                existing = by_id.get(message_id)
                if existing is not None:
                    if _same_record_except_ts(existing, message):
                        if message["ts"] < existing["ts"]:
                            by_id[message_id] = message
                    else:
                        conflicts.add(message_id)
                else:
                    by_id[message_id] = message
        for message_id in sorted(conflicts):
            filenames = ", ".join(repr(name) for name in sorted(files_by_id[message_id]))
            warning = f"Conflicting contents for message {message_id} ({filenames}); excluded"
            result.warnings.append(warning)
            warning_files.setdefault(warning, set()).update(files_by_id.get(message_id, ()))
        result.conflicts = frozenset(conflicts)
        result._warning_files = {w: frozenset(files) for w, files in warning_files.items()}
        result._file_entries = frozenset(file_entries)
        result.messages = sorted(
            (m for key, m in by_id.items() if key not in conflicts),
            key=lambda m: (m["ts"], m["id"]),
        )
        return result

    def messages_fingerprint(self, session):
        self.session_path(session)
        with directory(self.home, "sessions", session, "messages") as fd:
            return dir_fingerprint(fd, ".json")

    def baseline_and_read(self, session, read):
        baseline = self.messages_fingerprint(session)
        return baseline, read()

    def _publish_artifact_bytes(self, session, artifact_name, digest, data):
        actual_name = artifact_name
        with directory(self.home, "sessions", session, "artifacts", create=True) as fd:
            try:
                publish(fd, artifact_name, data)
            except FileExistsError:
                entries = os.listdir(fd)
                if artifact_name in entries:
                    actual_name = artifact_name
                else:
                    matches = [entry for entry in entries if entry.lower() == artifact_name.lower()]
                    if len(matches) == 1:
                        actual_name = matches[0]
                    else:
                        raise Error(
                            f"Conflicting case-variant artifact already exists for {artifact_name}"
                        ) from None
                existing = read_bytes(fd, actual_name, ARTIFACT_LIMIT)
                if hashlib.sha256(existing).hexdigest() != digest:
                    raise Error(f"Conflicting artifact already exists: {actual_name}") from None
        return {
            "name": actual_name,
            "sha256": digest,
            "bytes": len(data),
            "ref": f"artifact:{actual_name}",
        }

    @staticmethod
    def _precheck_artifacts_in_dir(art_fd, prepared_attachments):
        entries = os.listdir(art_fd)
        entry_set = set(entries)
        by_lower: dict[str, list[str]] = {}
        for entry in entries:
            by_lower.setdefault(entry.lower(), []).append(entry)
        resolved = []
        for name, digest, data in prepared_attachments:
            if name in entry_set:
                try:
                    existing = read_bytes(art_fd, name, ARTIFACT_LIMIT)
                except FileNotFoundError:
                    resolved.append((name, digest, data))
                    continue
                if hashlib.sha256(existing).hexdigest() != digest:
                    raise Error(f"Conflicting artifact already exists: {name}")
                resolved.append((name, digest, data))
                continue
            matches = by_lower.get(name.lower(), [])
            if matches:
                try:
                    probe = os.stat(name, dir_fd=art_fd, follow_symlinks=False)
                except FileNotFoundError:
                    resolved.append((name, digest, data))
                    continue
                if len(matches) != 1:
                    raise Error(f"Conflicting case-variant artifact already exists for {name}")
                disk_name = matches[0]
                try:
                    disk_stat = os.stat(disk_name, dir_fd=art_fd, follow_symlinks=False)
                except FileNotFoundError:
                    resolved.append((name, digest, data))
                    continue
                if (probe.st_dev, probe.st_ino) == (disk_stat.st_dev, disk_stat.st_ino):
                    try:
                        existing = read_bytes(art_fd, disk_name, ARTIFACT_LIMIT)
                    except FileNotFoundError:
                        resolved.append((name, digest, data))
                        continue
                    if hashlib.sha256(existing).hexdigest() != digest:
                        raise Error(f"Conflicting artifact already exists: {disk_name}")
                    resolved.append((disk_name, digest, data))
                    continue
            resolved.append((name, digest, data))
        return resolved

    def _precheck_artifacts(self, session, prepared_attachments):
        """Verify existing artifacts before writing any; resolve case-folded matches on disk."""
        if not prepared_attachments:
            return []
        try:
            with directory(self.home, "sessions", session, "artifacts") as art_fd:
                return self._precheck_artifacts_in_dir(art_fd, prepared_attachments)
        except FileNotFoundError:
            return prepared_attachments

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
        meta=None,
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
        validated_meta = meta_dict(meta)
        validated_key = idempotency_key(key)
        if thread is not None:
            checked(thread, ID, "thread ID")
        if parent is not None:
            checked(parent, ID, "parent message ID")
            if thread is None:
                raise Error("A reply must specify its thread")
        elif thread is not None:
            self.check_thread(self.scan(session).messages, thread)

        if attachments is None:
            attachment_paths = []
        elif isinstance(attachments, (list, tuple)):
            attachment_paths = list(attachments)
        else:
            raise Error("Attachments must be a list of file paths")
        if len(attachment_paths) > REF_LIMIT_COUNT:
            raise Error(f"At most {REF_LIMIT_COUNT} refs are allowed per message")

        _current_timestamp_ms()

        prepared_attachments = [_prepare_artifact(path) for path in attachment_paths]
        prepared_attachments = self._precheck_artifacts(session, prepared_attachments)
        legacy_v2_variants = [
            _legacy_v2_attachment_ref_variants(path, digest)
            for path, (_, digest, _) in zip(attachment_paths, prepared_attachments, strict=True)
        ]
        seen_artifacts: dict[str, str] = {}
        unique_attachments: list[tuple[str, str, bytes]] = []
        for name, digest, data in prepared_attachments:
            prev = seen_artifacts.get(name)
            if prev is not None:
                if prev != digest:
                    raise Error(f"Conflicting attachment artifact name: {name}")
                continue
            seen_artifacts[name] = digest
            unique_attachments.append((name, digest, data))

        deduped_refs = list(
            dict.fromkeys(
                list(validated_refs) + [f"artifact:{name}" for name, _, _ in prepared_attachments]
            )
        )
        combined_refs = refs_list(deduped_refs)

        def _same_keyed_payload(existing, candidate):
            existing_refs = message_refs(existing)
            if existing["v"] == 2 and legacy_v2_variants:
                refs_equal = _refs_match_variants(existing_refs, validated_refs, legacy_v2_variants)
            else:
                refs_equal = existing_refs == combined_refs
            return (
                existing["from"] == candidate["from"]
                and message_recipients(existing) == candidate["to"]
                and existing["thread"] == candidate["thread"]
                and existing["in_reply_to"] == candidate["in_reply_to"]
                and message_kind(existing) == candidate["kind"]
                and message_subject(existing) == candidate["subject"]
                and refs_equal
                and message_meta(existing) == message_meta(candidate)
                and existing["body"] == candidate["body"]
            )

        warnings = list(existing_snap.warnings) if existing_snap is not None else []
        keyed_id = None
        candidate_check = None
        if validated_key is not None:
            keyed_id = deterministic_key_id(session, sender, validated_key)
            if parent is not None and parent == keyed_id:
                raise Error("Message cannot reply to itself")
            candidate_check = {
                "from": sender,
                "to": to_list,
                "thread": thread or keyed_id,
                "in_reply_to": parent,
                "kind": validated_kind,
                "subject": validated_subject,
                "refs": combined_refs,
                "meta": validated_meta,
                "body": body,
            }
            if existing_snap is None:
                existing_snap = self.scan(session)
                warnings = list(existing_snap.warnings)
            if keyed_id in existing_snap.conflicts:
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

        # Verify messages/ exists and (when keyed) target filename is free before writing artifacts.
        with directory(self.home, "sessions", session, "messages") as msg_fd:
            if keyed_id is not None:
                try:
                    os.stat(f"{keyed_id}.json", dir_fd=msg_fd, follow_symlinks=False)
                except FileNotFoundError:
                    pass
                else:
                    existing = validate_message(read_json(msg_fd, f"{keyed_id}.json"), session)
                    if existing["id"] != keyed_id:
                        raise Error(
                            f"Cannot publish idempotency key {validated_key!r}: "
                            f"{keyed_id}.json already holds unrelated message {existing['id']}"
                        )
                    post_snap = self.scan(session)
                    if keyed_id in post_snap.conflicts:
                        raise Error(
                            f"Idempotency key {validated_key!r} refers to conflicted message "
                            f"{keyed_id}"
                        )
                    if _same_keyed_payload(existing, candidate_check):
                        resolved = next(
                            (m for m in post_snap.messages if m["id"] == keyed_id), existing
                        )
                        return resolved, list(post_snap.warnings)
                    raise Error(
                        f"Idempotency key {validated_key!r} already used for a different message "
                        f"({keyed_id})"
                    )

        for name, digest, data in unique_attachments:
            self._publish_artifact_bytes(session, name, digest, data)

        with directory(self.home, "sessions", session, "messages") as fd:
            attempts = 1 if validated_key is not None else 10
            for _ in range(attempts):
                ts_ms = _current_timestamp_ms()
                message_id = keyed_id if keyed_id is not None else uuid7_hex(ts_ms)
                if parent is not None and parent == message_id:
                    if validated_key is not None:
                        raise Error("Message cannot reply to itself")
                    continue
                message = {
                    "v": 3,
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
                    "meta": validated_meta,
                    "body": body,
                }
                try:
                    publish(fd, f"{message_id}.json", json_bytes(message))
                    if validated_key is not None:
                        try:
                            post_fp = dir_fingerprint(fd, ".json")
                            other_changed = existing_snap._file_entries is None or any(
                                entry[0] != f"{message_id}.json"
                                and entry not in existing_snap._file_entries
                                for entry in post_fp
                            )
                            post_snap = self.scan(session) if other_changed else None
                        except (Error, OSError) as exc:
                            raise Error(
                                f"Published {message_id}, but could not check it for conflicts; "
                                f"retry with the same key: {exc}"
                            ) from exc
                        if post_snap is not None:
                            if message_id in post_snap.conflicts:
                                raise Error(
                                    f"Idempotency key {validated_key!r} refers to conflicted "
                                    f"message {message_id}"
                                )
                            resolved = next(
                                (m for m in post_snap.messages if m["id"] == message_id), message
                            )
                            return resolved, list(post_snap.warnings)
                    return message, warnings
                except FileExistsError:
                    if validated_key is None:
                        continue
                    existing = validate_message(read_json(fd, f"{message_id}.json"), session)
                    if existing["id"] != message_id:
                        raise Error(
                            f"Cannot publish idempotency key {validated_key!r}: "
                            f"{message_id}.json already holds unrelated message {existing['id']}"
                        ) from None
                    post_snap = self.scan(session)
                    if message_id in post_snap.conflicts:
                        raise Error(
                            f"Idempotency key {validated_key!r} refers to conflicted message "
                            f"{message_id}"
                        ) from None
                    if _same_keyed_payload(existing, message):
                        resolved = next(
                            (m for m in post_snap.messages if m["id"] == message_id), existing
                        )
                        return resolved, list(post_snap.warnings)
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
        meta=None,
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
            meta=meta,
        )
        return message

    @staticmethod
    def addressed(message, reader, direct_only=False):
        to_list = message_recipients(message)
        if reader in to_list:
            return True
        return not direct_only and "all" in to_list and message["from"] != reader

    @staticmethod
    def check_thread(messages, thread):
        """Refuse the ID of a later message in a thread, which would silently match nothing.

        An unknown ID is allowed, because the messages of that thread may still be syncing.
        """
        if thread is None or any(m["thread"] == thread for m in messages):
            return
        message = next((m for m in messages if m["id"] == thread), None)
        if message is not None:
            raise Error(
                f"{thread} is a message in thread {message['thread']}, not a thread ID; "
                f"use {message['thread']}"
            )

    @staticmethod
    def filter_messages(
        messages, *, kinds=None, sender=None, thread=None, meta=None, since_ms=None, tail=None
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
        if meta is not None:
            required_meta = meta_dict(meta)
            if required_meta:
                result = [
                    m
                    for m in result
                    if (m_meta := message_meta(m))
                    and all(m_meta.get(k) == v for k, v in required_meta.items())
                ]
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

    def join_warnings(self, session, peers):
        snapshot = self.scan(session)
        known = {m["from"] for m in snapshot.messages}
        for message in snapshot.messages:
            known.update(message_recipients(message))
        warnings = list(snapshot.warnings)
        for peer in peers:
            root, name, reader = self._receipt_parts(session, peer)
            reasons = []
            if reader in known:
                reasons.append("session messages")
            try:
                with directory(self.state_home, root, name, reader):
                    reasons.append("local receipts")
            except FileNotFoundError:
                pass
            try:
                with directory(self.state_home, root, name, ".claims", reader) as fd:
                    if not try_claim(fd, probe=True):
                        reasons.append("active local wait")
            except FileNotFoundError:
                pass
            if reasons:
                warnings.append(
                    f"Alias {reader} already in use ({', '.join(reasons)}). "
                    "Choose a distinct alias unless resuming."
                )
        return warnings

    def _read_receipt_state(self, session, reader, addressed):
        parts = self._receipt_parts(session, reader)
        seen = set()
        invalid_ids = set()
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
                        invalid_ids.add(message["id"])
                        warnings.append(f"Invalid receipt {message['id']}: {exc}")
        except FileNotFoundError:
            pass
        return seen, invalid_ids, warnings

    def _read_receipt_ids(self, session, reader, addressed):
        seen, _, warnings = self._read_receipt_state(session, reader, addressed)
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
        meta=None,
        since_ms=None,
        tail=None,
    ):
        if tail is not None and tail < 0:
            raise Error("Tail count must be non-negative")
        meta_filter = meta_dict(meta) if meta is not None else None
        self._receipt_parts(session, reader)
        result = self.scan(session)
        self.check_thread(result.messages, thread)
        addressed = [m for m in result.messages if self.addressed(m, reader, direct_only)]
        addressed = self.filter_messages(
            addressed,
            kinds=kinds,
            sender=sender,
            thread=thread,
            meta=meta_filter,
            since_ms=since_ms,
        )
        if all_messages:
            result.messages = self.filter_messages(addressed, tail=tail)
            return result
        seen, receipt_warnings = self._read_receipt_ids(session, reader, addressed)
        result.warnings.extend(receipt_warnings)
        unread = [m for m in addressed if m["id"] not in seen]
        result.messages = self.filter_messages(unread, tail=tail)
        return result

    def inbox_all_sessions(
        self,
        reader,
        all_messages=False,
        *,
        direct_only=True,
        kinds=None,
        sender=None,
        thread=None,
        meta=None,
        since_ms=None,
        tail=None,
    ):
        """Read matching messages across all valid sessions without acknowledging."""
        alias(reader)
        if tail is not None and tail < 0:
            raise Error("Tail count must be non-negative")
        allowed_kinds = [kind_value(k) for k in kinds] if kinds is not None else None
        if sender is not None:
            alias(sender)
        if thread is not None:
            checked(thread, ID, "thread ID")
        meta_filter = meta_dict(meta) if meta is not None else None

        try:
            with directory(self.home, "sessions") as fd:
                names = sorted(os.listdir(fd))
        except FileNotFoundError:
            return Snapshot()

        combined: list[dict] = []
        warnings: list[str] = []
        thread_seen_as_thread = False
        reply_thread_owner: str | None = None

        for name in names:
            if not SESSION.fullmatch(name):
                continue
            try:
                snap = self.scan(name)
            except (Error, OSError) as exc:
                warnings.append(f"{name}: {exc}")
                continue
            warnings.extend(f"{name}: {w}" for w in snap.warnings)
            if thread is not None and not thread_seen_as_thread:
                for m in snap.messages:
                    if m["thread"] == thread:
                        thread_seen_as_thread = True
                        break
                    if reply_thread_owner is None and m["id"] == thread:
                        reply_thread_owner = m["thread"]
            addressed = [m for m in snap.messages if self.addressed(m, reader, direct_only)]
            addressed = self.filter_messages(
                addressed,
                kinds=allowed_kinds,
                sender=sender,
                thread=thread,
                meta=meta_filter,
                since_ms=since_ms,
            )
            if all_messages:
                combined.extend(addressed)
                continue
            try:
                seen, receipt_warnings = self._read_receipt_ids(name, reader, addressed)
            except (Error, OSError) as exc:
                warnings.append(f"{name}: {exc}")
                continue
            warnings.extend(f"{name}: {w}" for w in receipt_warnings)
            combined.extend(m for m in addressed if m["id"] not in seen)

        if thread is not None and not thread_seen_as_thread and reply_thread_owner is not None:
            raise Error(
                f"{thread} is a message in thread {reply_thread_owner}, not a thread ID; "
                f"use {reply_thread_owner}"
            )

        combined.sort(key=lambda m: (m["ts"], m["id"], m["session"]))
        if tail is not None:
            combined = combined[-tail:] if tail > 0 else []
        return Snapshot(messages=combined, warnings=warnings)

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
        meta=None,
        expect=None,
    ):
        """Block until a matching unread message (or peer quorum) arrives, or timeout expires."""
        if (
            isinstance(timeout, bool)
            or not isinstance(timeout, (int, float))
            or not math.isfinite(timeout)
            or timeout < 0
        ):
            raise Error("Timeout must be >= 0 (0 means unlimited)")
        if (
            isinstance(interval, bool)
            or not isinstance(interval, (int, float))
            or not math.isfinite(interval)
            or not 0.05 <= interval <= 60.0
        ):
            raise Error("Interval must be between 0.05 and 60 seconds")
        if (
            isinstance(settle, bool)
            or not isinstance(settle, (int, float))
            or not math.isfinite(settle)
            or not 0.0 <= settle <= 30.0
        ):
            raise Error("Settle window must be between 0 and 30 seconds")
        self.session_path(session)
        alias(reader)
        if kinds is not None:
            for k in kinds:
                kind_value(k)
        if sender is not None:
            alias(sender)
        if thread is not None:
            checked(thread, ID, "thread ID")
        meta_filter = meta_dict(meta) if meta is not None else None
        expect_list = expect_peers(expect)
        if expect_list is not None and sender is not None:
            raise Error("Cannot combine --expect with --from")
        expect_set = frozenset(expect_list) if expect_list is not None else None

        deadline = None if timeout == 0 else time.monotonic() + timeout

        def _read_inbox():
            snap = self.inbox(
                session,
                reader,
                all_messages=False,
                direct_only=direct_only,
                kinds=kinds,
                sender=sender,
                thread=thread,
                meta=meta_filter,
            )
            if expect_set is not None:
                snap.messages = [m for m in snap.messages if m["from"] in expect_set]
            return snap

        with directory(
            self.state_home, self.root_id, session, ".claims", reader, create=True
        ) as fd:
            claimed = try_claim(fd, deadline=deadline)
            if claimed is None:
                final = _read_inbox()
                quorum_met = (
                    bool(final.messages)
                    if expect_set is None
                    else expect_set.issubset({m["from"] for m in final.messages})
                )
                if quorum_met:
                    return final, False
                if expect_set is not None:
                    return Snapshot(messages=final.messages, warnings=final.warnings), True
                return Snapshot(messages=[], warnings=final.warnings), True
            if not claimed:
                raise Error(f"Alias {reader} already has an active local wait in {session}")
            return self._wait_poll(session, _read_inbox, expect_set, deadline, interval, settle)

    def _wait_poll(self, session, _read_inbox, expect_set, deadline, interval, settle):
        def _quorum_met(messages):
            if expect_set is None:
                return bool(messages)
            return expect_set.issubset({m["from"] for m in messages})

        def _warning_entries(fp, warning_files):
            return frozenset(entry for entry in fp if entry[0] in warning_files)

        def _sleep_poll():
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                time.sleep(min(interval, remaining))
            else:
                time.sleep(interval)
            return True

        fingerprint, result = self.baseline_and_read(session, _read_inbox)
        if _quorum_met(result.messages):
            return result, False
        # A file can arrive or change between the baseline and the first read.
        # Only suppress warnings attributable to unchanged, preexisting files.
        unchanged = {entry[0] for entry in fingerprint.intersection(result._file_entries or ())}
        known_warnings = {
            w for w in result.warnings if result._warning_files.get(w, frozenset()) <= unchanged
        }

        def _final_timeout_check():
            final = _read_inbox()
            if _quorum_met(final.messages):
                return final, False
            if expect_set is not None:
                return Snapshot(messages=final.messages, warnings=final.warnings), True
            return Snapshot(messages=[], warnings=final.warnings), True

        consecutive_empty = 0
        needs_rescan = False
        while True:
            if deadline is not None and time.monotonic() >= deadline:
                return _final_timeout_check()
            current = self.messages_fingerprint(session)
            if not needs_rescan and current == fingerprint:
                consecutive_empty = 0
                if not _sleep_poll():
                    return _final_timeout_check()
                continue
            fingerprint = current
            needs_rescan = False
            # Check newly arrived files; settle before treating a new warning as unreadable.
            for attempt in range(3):
                result = _read_inbox()
                if _quorum_met(result.messages):
                    if settle > 0:
                        wait_settle = settle
                        if deadline is not None:
                            wait_settle = min(wait_settle, max(0.0, deadline - time.monotonic()))
                        if wait_settle > 0:
                            time.sleep(wait_settle)
                        fingerprint = self.messages_fingerprint(session)
                        result = _read_inbox()
                    if _quorum_met(result.messages):
                        return result, False
                    # Fall through to check whether post-settle warnings are new (never swallow).

                new_warnings = [w for w in result.warnings if w not in known_warnings]
                if not new_warnings:
                    known_warnings &= set(result.warnings)
                    break

                before_new = set(new_warnings)
                warning_files = frozenset().union(
                    *(result._warning_files.get(w, ()) for w in new_warnings)
                )
                before_fp = self.messages_fingerprint(session)
                before_warn_fp = _warning_entries(before_fp, warning_files)

                settle_window = settle if settle > 0 else min(0.2, interval)
                if deadline is not None:
                    remaining = deadline - time.monotonic()
                    if remaining < settle_window:
                        if remaining > 0:
                            time.sleep(remaining)
                        return _final_timeout_check()
                    time.sleep(settle_window)
                else:
                    time.sleep(settle_window)

                after_settle = self.messages_fingerprint(session)
                after_warn_fp = _warning_entries(after_settle, warning_files)
                if after_warn_fp != before_warn_fp:
                    if attempt < 2:
                        fingerprint = after_settle
                        continue
                    # Keep fingerprint at the pre-settle state so the outer loop rescans.
                    fingerprint = before_fp
                    needs_rescan = True
                    break

                fingerprint = after_settle
                result = _read_inbox()
                if _quorum_met(result.messages):
                    return result, False
                still_new = [w for w in result.warnings if w not in known_warnings]
                if still_new and any(w in before_new for w in still_new):
                    return Snapshot(messages=[], warnings=result.warnings), False
                if not still_new:
                    known_warnings &= set(result.warnings)
                    break
                if attempt == 2:
                    needs_rescan = True
                    break

            if needs_rescan:
                consecutive_empty = 0
                continue
            consecutive_empty += 1
            # Pace sustained non-matching directory churn while keeping 0ms single mid-scan wake.
            if consecutive_empty >= 2 and not _sleep_poll():
                return _final_timeout_check()

    def _ack_with_snapshot(self, reader, parts, message_ids, result):
        eligible = {m["id"] for m in result.messages if self.addressed(m, reader)}
        unique_ids = list(dict.fromkeys(message_ids))
        missing = set(unique_ids) - eligible
        if missing:
            raise Error(f"Not valid inbox messages for {reader}: {', '.join(sorted(missing))}")
        if paths_overlap(self.state_home, self.home):
            raise Error("NOTEDROP_STATE_HOME must be outside NOTEDROP_HOME and outside sync")

        already_valid: set[str] = set()
        try:
            with directory(self.state_home, *parts) as existing_fd:
                for message_id in unique_ids:
                    try:
                        content = read_bytes(existing_fd, message_id, 0)
                    except FileNotFoundError:
                        continue
                    if content == b"":
                        already_valid.add(message_id)
        except FileNotFoundError:
            pass

        to_create = [mid for mid in unique_ids if mid not in already_valid]

        completed = []
        with directory(self.state_home, *parts, create=True) as fd:
            try:
                try:
                    for message_id in to_create:
                        try:
                            touch_exclusive(fd, message_id)
                        except FileExistsError:
                            read_bytes(fd, message_id, 0)
                        completed.append(message_id)
                finally:
                    # Sync even if every receipt already exists. An earlier attempt
                    # or a racing creator may have left directory durability uncertain.
                    os.fsync(fd)
            except (Error, OSError) as exc:
                if completed:
                    exc.add_note(
                        f"Receipts written or verified before failure: {', '.join(completed)}"
                    )
                raise
        return result.warnings

    def ack(self, session, reader, message_ids):
        parts = self._receipt_parts(session, reader)
        for message_id in message_ids:
            checked(message_id, ID, "message ID")
        result = self.scan(session)
        if not message_ids:
            return result.warnings
        return self._ack_with_snapshot(reader, parts, message_ids, result)

    def ack_matching(
        self,
        session,
        reader,
        *,
        direct_only=False,
        kinds=None,
        sender=None,
        thread=None,
        meta=None,
    ):
        """Explicitly acknowledge all currently unread messages matching filters."""
        meta_filter = meta_dict(meta) if meta is not None else None
        parts = self._receipt_parts(session, reader)
        result = self.scan(session)
        self.check_thread(result.messages, thread)
        addressed = [m for m in result.messages if self.addressed(m, reader, direct_only)]
        addressed = self.filter_messages(
            addressed, kinds=kinds, sender=sender, thread=thread, meta=meta_filter
        )
        seen, invalid_ids, receipt_warnings = self._read_receipt_state(session, reader, addressed)
        warnings = list(result.warnings)
        warnings.extend(receipt_warnings)
        ids = [m["id"] for m in addressed if m["id"] not in seen and m["id"] not in invalid_ids]
        if not ids:
            return [], warnings
        self._ack_with_snapshot(reader, parts, ids, result)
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
        meta=None,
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
            meta=meta,
            existing_snap=result,
        )

    @staticmethod
    def _thread_summaries(messages, replied_ids=None):
        if replied_ids is None:
            replied_ids = {
                m["in_reply_to"]
                for m in messages
                if m["in_reply_to"] is not None and m["in_reply_to"] != m["id"]
            }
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

    def status(self, session, reader=None, *, thread=None):
        """Compute a read-only session (or thread-scoped) digest for fast context recovery."""
        if thread is not None:
            checked(thread, ID, "thread ID")
        if reader is not None:
            alias(reader)
        record = self.metadata(session)
        snapshot = self.scan(session)
        self.check_thread(snapshot.messages, thread)
        messages = (
            [m for m in snapshot.messages if m["thread"] == thread]
            if thread is not None
            else snapshot.messages
        )
        warnings = list(snapshot.warnings)
        replied_ids = {
            m["in_reply_to"]
            for m in messages
            if m["in_reply_to"] is not None and m["in_reply_to"] != m["id"]
        }

        peer_list = self._peer_summaries(messages)

        open_items = [
            _status_item(m)
            for m in messages
            if message_kind(m) in OPEN_KINDS and m["id"] not in replied_ids
        ]

        highlights = [_status_item(m) for m in messages if message_kind(m) in HIGHLIGHT_KINDS][-5:]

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
        if thread is not None:
            valid_refs = {a["ref"] for a in artifact_list}
            artifact_count = len(
                {ref for m in messages for ref in message_refs(m) if ref in valid_refs}
            )
        else:
            artifact_count = len(artifact_list)

        digest = {
            "session": session,
            "goal": record["goal"],
            "created": record["created"],
            "message_count": len(messages),
            "thread_count": len({m["thread"] for m in messages}),
            "artifact_count": artifact_count,
            "unread_count": unread,
            "peers": peer_list,
            "open_questions": open_items,
            "recent_highlights": highlights,
        }
        if thread is not None:
            digest["thread"] = thread
        return digest, warnings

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
        self.check_thread(snapshot.messages, thread)
        warnings = list(snapshot.warnings)
        artifact_list, artifact_warnings = self.artifacts(session)
        warnings.extend(artifact_warnings)

        base_messages = (
            [m for m in snapshot.messages if m["thread"] == thread]
            if thread is not None
            else snapshot.messages
        )
        replied_ids = {
            m["in_reply_to"]
            for m in base_messages
            if m["in_reply_to"] is not None and m["in_reply_to"] != m["id"]
        }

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
                        if info.st_size > ARTIFACT_LIMIT:
                            raise Error(f"File exceeds {ARTIFACT_LIMIT} bytes: {name!r}")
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
            raise Error(
                f"Artifact not found: {clean!r}; if it comes from another machine, "
                "it may still be syncing"
            ) from None
        expected_prefix = clean.split("-", 1)[0]
        actual_digest = hashlib.sha256(data).hexdigest()
        if not actual_digest.startswith(expected_prefix):
            raise Error(
                f"Artifact {clean!r} failed digest verification; "
                "it may still be syncing, or the file is damaged"
            )
        return data

    def _artifact_issues(self, session, messages, listed, reported):
        """Name artifacts that are damaged, or that a message refers to but are not here."""
        attached = {}
        for message in messages:
            for ref in message_refs(message):
                name = ref.removeprefix("artifact:")
                if name != ref and ARTIFACT_NAME.fullmatch(name):
                    attached.setdefault(name, message["id"])
        issues = []
        for name in sorted({item["name"] for item in listed} | attached.keys()):
            if any(issue.startswith(f"artifact {name!r}: ") for issue in reported):
                continue
            try:
                self.fetch_artifact(session, name)
            except (Error, OSError) as exc:
                source = f" (attached to message {attached[name]})" if name in attached else ""
                issues.append(f"{exc}{source}")
        return issues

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
        meta=None,
        since_ms=None,
        tail=None,
    ):
        """Search message subjects, bodies, refs, and meta without acknowledging."""
        if tail is not None and tail < 0:
            raise Error("Tail count must be non-negative")
        if not isinstance(query, str) or not query:
            raise Error("Search query must be non-empty")
        meta_filter = meta_dict(meta) if meta is not None else None
        flags = 0 if case_sensitive else re.IGNORECASE
        if regex:
            if len(query) > REGEX_PATTERN_LIMIT:
                raise Error(f"Regular expression exceeds {REGEX_PATTERN_LIMIT} characters")
            try:
                pattern = re.compile(query, flags)
            except (re.error, OverflowError) as exc:
                raise Error(f"Invalid regular expression: {exc}") from exc

            def matcher(text: str) -> bool:
                return pattern.search(text) is not None
        elif case_sensitive:

            def matcher(text: str) -> bool:
                return query in text
        else:
            needle = query.lower()

            def matcher(text: str) -> bool:
                return needle in text.lower()

        snapshot = self.scan(session)
        self.check_thread(snapshot.messages, thread)
        candidates = self.filter_messages(
            snapshot.messages,
            kinds=kinds,
            sender=sender,
            thread=thread,
            meta=meta_filter,
            since_ms=since_ms,
        )
        matched = []
        for m in candidates:
            haystacks = [m["body"]]
            subj = message_subject(m)
            if subj:
                haystacks.append(subj)
            haystacks.extend(message_refs(m))
            for k, v in message_meta(m).items():
                haystacks.append(f"{k}={v}")
                haystacks.append(v)
            if any(matcher(text) for text in haystacks):
                matched.append(m)
        snapshot.messages = self.filter_messages(matched, tail=tail)
        return snapshot

    def doctor(self, session=None, reader=None):
        """Run read-only health and sync diagnostics on the mailbox."""
        if reader is not None:
            alias(reader)
        state_outside = not paths_overlap(self.state_home, self.home)
        report = {
            "ok": True,
            "home": str(self.home),
            "home_exists": self.home.exists(),
            "state_home": str(self.state_home),
            "state_outside_home": state_outside,
            "session": session,
            "issues": [],
            "tmp_files": [],
        }
        if not state_outside:
            report["issues"].append("NOTEDROP_STATE_HOME overlaps NOTEDROP_HOME")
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

        with directory(self.home, "sessions", session) as sfd:
            for name in sorted(os.listdir(sfd)):
                if name.endswith(".tmp"):
                    report["tmp_files"].append(f"session/{name}")
            try:
                read_bytes(sfd, "SESSION.md", SESSION_DOC_LIMIT)
            except (Error, OSError) as exc:
                report["issues"].append(f"SESSION.md: {exc}")
            try:
                guide_bytes = read_bytes(sfd, "AGENTS.md", SESSION_DOC_LIMIT)
            except (Error, OSError) as exc:
                report["issues"].append(f"AGENTS.md: {exc}")
            else:
                if not is_agent_guide(guide_bytes):
                    report["issues"].append(
                        "AGENTS.md differs from every guide this notedrop version knows; "
                        "it was modified or written by a newer version"
                    )

        with directory(self.home, "sessions", session, "messages") as fd:
            for name in sorted(os.listdir(fd)):
                if name.endswith(".tmp"):
                    report["tmp_files"].append(name)

        try:
            with directory(self.home, "sessions", session, "artifacts") as fd:
                for name in sorted(os.listdir(fd)):
                    # An attached file may itself be called something.tmp.
                    if name.endswith(".tmp") and not ARTIFACT_NAME.fullmatch(name):
                        report["tmp_files"].append(f"artifacts/{name}")
        except FileNotFoundError:
            pass
        except (Error, OSError) as exc:
            report["issues"].append(f"artifacts directory: {exc}")

        try:
            artifact_list, artifact_warnings = self.artifacts(session)
        except (Error, OSError) as exc:
            report["artifact_count"] = 0
            issue = f"artifacts directory: {exc}"
            if issue not in report["issues"]:
                report["issues"].append(issue)
        else:
            report["artifact_count"] = len(artifact_list)
            report["issues"].extend(artifact_warnings)
            report["issues"].extend(
                self._artifact_issues(session, snapshot.messages, artifact_list, artifact_warnings)
            )

        if reader is not None:
            parts = self._receipt_parts(session, reader)
            addressed = [m for m in snapshot.messages if self.addressed(m, reader)]
            try:
                seen, receipt_warnings = self._read_receipt_ids(session, reader, addressed)
            except (Error, OSError) as exc:
                report["unread_count"] = len(addressed)
                report["issues"].append(f"receipt directory: {exc}")
            else:
                report["unread_count"] = sum(1 for m in addressed if m["id"] not in seen)
                for w in receipt_warnings:
                    if w not in report["issues"]:
                        report["issues"].append(w)
                addressed_ids = {m["id"] for m in addressed}
                try:
                    with directory(self.state_home, *parts) as rfd:
                        for name in sorted(os.listdir(rfd)):
                            if name in addressed_ids:
                                continue
                            if not ID.fullmatch(name):
                                issue = f"Stray receipt entry {name!r}"
                                if issue not in report["issues"]:
                                    report["issues"].append(issue)
                                continue
                            try:
                                read_bytes(rfd, name, 0)
                            except (Error, OSError) as exc:
                                issue = f"Invalid receipt {name}: {exc}"
                                if issue not in report["issues"]:
                                    report["issues"].append(issue)
                except FileNotFoundError:
                    pass
                except (Error, OSError) as exc:
                    issue = f"receipt directory: {exc}"
                    if issue not in report["issues"]:
                        report["issues"].append(issue)

        report["ok"] = len(report["issues"]) == 0
        return report
