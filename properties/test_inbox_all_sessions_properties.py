"""Property-based tests for read-only multi-session `Store.inbox_all_sessions`."""

from __future__ import annotations

import hashlib
import os
import shutil
import tempfile
from pathlib import Path

import hypothesis
from hypothesis import example, given
from hypothesis import strategies as st

from notedrop import fs, store
from notedrop.store import Store
from properties import _profiles

assert hypothesis.__version__
assert _profiles.ACTIVE_PROFILE in _profiles.VALID_PROFILES

_PEERS = ("alice", "bob", "carol")
_READER = "bob"
_CORRUPTION_MODES = ("none", "missing_meta", "corrupt_meta", "missing_messages", "corrupt_message")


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
            snap[rel] = ("file", hashlib.sha256(entry.read_bytes()).hexdigest())
    return snap


@st.composite
def _message_spec(draw: st.DrawFn) -> dict[str, object]:
    version = draw(st.sampled_from((1, 2, 3)))
    sender = draw(st.sampled_from(_PEERS))
    is_broadcast = draw(st.booleans())
    if is_broadcast:
        to_val: object = "all" if version == 1 else ["all"]
    else:
        if version == 1:
            to_val = draw(st.sampled_from(_PEERS))
        else:
            to_val = draw(st.lists(st.sampled_from(_PEERS), min_size=1, max_size=3, unique=True))
    return {
        "v": version,
        "sender": sender,
        "to": to_val,
        "ts": draw(st.integers(min_value=1_767_268_800_000, max_value=1_767_268_800_050)),
        "kind": draw(st.sampled_from(store.KINDS)),
        "acked": draw(st.booleans()),
        "id_tag": draw(st.integers(min_value=0, max_value=31)),
    }


@st.composite
def _session_spec(draw: st.DrawFn) -> dict[str, object]:
    return {
        "slug": draw(st.sampled_from(("alpha", "beta", "gamma", "delta"))),
        "corruption": draw(st.sampled_from(_CORRUPTION_MODES)),
        "messages": draw(st.lists(_message_spec(), min_size=0, max_size=4)),
    }


def _build_mailbox(
    root: Path,
    sessions_spec: list[dict[str, object]],
    *,
    allow_corruption: bool,
) -> tuple[Store, list[str], list[str], bool]:
    mailbox = Store(root / "home", root / "state")
    valid_sessions: list[str] = []
    healthy_or_partial_sessions: list[str] = []
    any_corrupt = False

    for s_idx, spec in enumerate(sessions_spec):
        session = mailbox.new(f"{spec['slug']}-{s_idx}", f"Goal {s_idx}")
        msg_dir = mailbox.session_path(session) / "messages"
        used_ids: set[str] = set()
        msgs_spec = spec["messages"]
        assert isinstance(msgs_spec, list)

        for m_idx, mspec in enumerate(msgs_spec):
            # Allow deliberate cross-session ID reuse while keeping IDs unique within a session.
            msg_id = f"{mspec['id_tag']:016x}{m_idx:016x}"
            if msg_id in used_ids:
                continue
            used_ids.add(msg_id)
            version = mspec["v"]
            record: dict[str, object] = {
                "v": version,
                "id": msg_id,
                "session": session,
                "ts": mspec["ts"],
                "from": mspec["sender"],
                "to": mspec["to"],
                "thread": msg_id,
                "in_reply_to": None,
                "body": f"msg-{s_idx}-{m_idx}",
            }
            if version >= 2:
                record["kind"] = mspec["kind"]
                record["subject"] = f"subj-{s_idx}-{m_idx}"
                record["refs"] = []
            if version == 3:
                record["meta"] = {"slot": f"s{s_idx}"}
            (msg_dir / f"{msg_id}.json").write_bytes(fs.json_bytes(record))
            if mspec["acked"] and mailbox.addressed(record, _READER, direct_only=False):
                mailbox.ack(session, _READER, [msg_id])

        corruption = spec["corruption"] if allow_corruption else "none"
        if corruption == "none":
            valid_sessions.append(session)
            healthy_or_partial_sessions.append(session)
        elif corruption == "missing_meta":
            any_corrupt = True
            (mailbox.session_path(session) / "session.json").unlink()
        elif corruption == "corrupt_meta":
            any_corrupt = True
            (mailbox.session_path(session) / "session.json").write_text("{bad", encoding="utf-8")
        elif corruption == "missing_messages":
            any_corrupt = True
            shutil.rmtree(msg_dir)
        elif corruption == "corrupt_message":
            any_corrupt = True
            (msg_dir / "corrupt.json").write_text("not-json", encoding="utf-8")
            healthy_or_partial_sessions.append(session)
    return mailbox, valid_sessions, healthy_or_partial_sessions, any_corrupt


@given(
    sessions_spec=st.lists(_session_spec(), min_size=0, max_size=4),
    all_messages=st.booleans(),
)
@example(
    sessions_spec=[
        {
            "slug": "alpha",
            "corruption": "none",
            "messages": [
                {
                    "v": 3,
                    "sender": "alice",
                    "to": ["all"],
                    "ts": 1_767_268_800_001,
                    "kind": "note",
                    "acked": False,
                    "id_tag": 1,
                },
                {
                    "v": 1,
                    "sender": "carol",
                    "to": "all",
                    "ts": 1_767_268_800_002,
                    "kind": "note",
                    "acked": False,
                    "id_tag": 2,
                },
                {
                    "v": 3,
                    "sender": "alice",
                    "to": ["bob"],
                    "ts": 1_767_268_800_003,
                    "kind": "question",
                    "acked": False,
                    "id_tag": 3,
                },
            ],
        }
    ],
    all_messages=False,
)
def test_inbox_all_sessions_fail_closed_privacy_default_and_broadcast_superset(
    sessions_spec: list[dict[str, object]], all_messages: bool
) -> None:
    with tempfile.TemporaryDirectory() as tmp:
        mailbox, _, _, _ = _build_mailbox(Path(tmp), sessions_spec, allow_corruption=False)
        direct_snap = mailbox.inbox_all_sessions(_READER, all_messages=all_messages)
        broadcast_snap = mailbox.inbox_all_sessions(
            _READER, all_messages=all_messages, direct_only=False
        )

        # Default direct_only=True must NEVER surface broadcast ('all') messages.
        for msg in direct_snap.messages:
            recips = store.message_recipients(msg)
            assert _READER in recips
            assert "all" not in recips

        # Enabling broadcasts returns a strict superset; every extra message is an other-sender broadcast.
        direct_keys = {(m["session"], m["id"]) for m in direct_snap.messages}
        broadcast_keys = {(m["session"], m["id"]) for m in broadcast_snap.messages}
        assert direct_keys <= broadcast_keys
        for msg in broadcast_snap.messages:
            if (msg["session"], msg["id"]) not in direct_keys:
                assert "all" in store.message_recipients(msg)
                assert msg["from"] != _READER


@given(
    sessions_spec=st.lists(_session_spec(), min_size=0, max_size=4),
    all_messages=st.booleans(),
    direct_only=st.booleans(),
    tail=st.one_of(st.none(), st.integers(min_value=0, max_value=6)),
    sender_filter=st.one_of(st.none(), st.sampled_from(_PEERS)),
)
@example(
    sessions_spec=[
        {
            "slug": "alpha",
            "corruption": "none",
            "messages": [
                {
                    "v": 3,
                    "sender": "alice",
                    "to": ["bob"],
                    "ts": 1_767_268_800_010,
                    "kind": "handoff",
                    "acked": True,
                    "id_tag": 7,
                }
            ],
        },
        {
            "slug": "beta",
            "corruption": "none",
            "messages": [
                {
                    "v": 3,
                    "sender": "alice",
                    "to": ["bob"],
                    "ts": 1_767_268_800_010,
                    "kind": "handoff",
                    "acked": False,
                    "id_tag": 7,
                }
            ],
        },
    ],
    all_messages=False,
    direct_only=True,
    tail=1,
    sender_filter=None,
)
def test_inbox_all_sessions_matches_sorted_union_and_monotonic_unread_subset(
    sessions_spec: list[dict[str, object]],
    all_messages: bool,
    direct_only: bool,
    tail: int | None,
    sender_filter: str | None,
) -> None:
    with tempfile.TemporaryDirectory() as tmp:
        mailbox, valid_sessions, _, _ = _build_mailbox(
            Path(tmp), sessions_spec, allow_corruption=False
        )
        merged = mailbox.inbox_all_sessions(
            _READER,
            all_messages=all_messages,
            direct_only=direct_only,
            sender=sender_filter,
            tail=tail,
        )
        assert merged.warnings == []

        expected: list[dict] = []
        for sess in valid_sessions:
            expected.extend(
                mailbox.inbox(
                    sess,
                    _READER,
                    all_messages=all_messages,
                    direct_only=direct_only,
                    sender=sender_filter,
                ).messages
            )
        expected.sort(key=lambda m: (m["ts"], m["id"], m["session"]))
        if tail is not None:
            expected = expected[-tail:] if tail > 0 else []

        assert merged.messages == expected
        sort_keys = [(m["ts"], m["id"], m["session"]) for m in merged.messages]
        assert sort_keys == sorted(sort_keys)

        if tail is None:
            unread = mailbox.inbox_all_sessions(
                _READER, all_messages=False, direct_only=direct_only, sender=sender_filter
            )
            with_acked = mailbox.inbox_all_sessions(
                _READER, all_messages=True, direct_only=direct_only, sender=sender_filter
            )
            assert {(m["session"], m["id"]) for m in unread.messages} <= {
                (m["session"], m["id"]) for m in with_acked.messages
            }


@given(
    sessions_spec=st.lists(_session_spec(), min_size=1, max_size=4),
    all_messages=st.booleans(),
    direct_only=st.booleans(),
)
@example(
    sessions_spec=[
        {
            "slug": "alpha",
            "corruption": "missing_meta",
            "messages": [
                {
                    "v": 3,
                    "sender": "alice",
                    "to": ["bob"],
                    "ts": 1_767_268_800_001,
                    "kind": "note",
                    "acked": False,
                    "id_tag": 1,
                }
            ],
        },
        {
            "slug": "beta",
            "corruption": "corrupt_message",
            "messages": [
                {
                    "v": 3,
                    "sender": "carol",
                    "to": ["bob"],
                    "ts": 1_767_268_800_002,
                    "kind": "question",
                    "acked": False,
                    "id_tag": 2,
                }
            ],
        },
    ],
    all_messages=False,
    direct_only=True,
)
def test_inbox_all_sessions_partial_survival_and_zero_mutation(
    sessions_spec: list[dict[str, object]],
    all_messages: bool,
    direct_only: bool,
) -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        mailbox, _, readable_sessions, any_corrupt = _build_mailbox(
            root, sessions_spec, allow_corruption=True
        )
        home_before = _tree_snapshot(root / "home")
        state_before = _tree_snapshot(root / "state")

        snap = mailbox.inbox_all_sessions(
            _READER, all_messages=all_messages, direct_only=direct_only
        )

        # Strictly read-only: zero mutations to home, state_home, or .claims/.
        assert _tree_snapshot(root / "home") == home_before
        assert _tree_snapshot(root / "state") == state_before
        assert list((root / "state").rglob(".claims")) == []

        # Warnings accurately reflect corruption presence (driving CLI exit 3 vs exit 0).
        assert bool(snap.warnings) == any_corrupt

        # All valid messages from non-broken (and partially corrupt) sessions survive intact.
        expected: list[dict] = []
        for sess in readable_sessions:
            expected.extend(
                mailbox.inbox(
                    sess,
                    _READER,
                    all_messages=all_messages,
                    direct_only=direct_only,
                ).messages
            )
        expected.sort(key=lambda m: (m["ts"], m["id"], m["session"]))
        assert snap.messages == expected
