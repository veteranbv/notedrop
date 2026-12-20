"""Property-based tests for notedrop.store normalization, truncation, brief, and validation."""

from __future__ import annotations

import copy
import json
from typing import Literal

import hypothesis
from hypothesis import example, given
from hypothesis import strategies as st

from notedrop import cli, fs, store
from notedrop.fs import Error
from properties import _profiles

assert hypothesis.__version__
assert _profiles.ACTIVE_PROFILE in _profiles.VALID_PROFILES

_ALIAS_FIRST = "abcdefghijklmnopqrstuvwxyz0123456789"
_ALIAS_REST = _ALIAS_FIRST + "._-"
_META_KEY_FIRST = "abcdefghijklmnopqrstuvwxyz"
_HEX = "0123456789abcdef"

_valid_non_all_alias = (
    st.tuples(
        st.sampled_from(_ALIAS_FIRST),
        st.text(alphabet=_ALIAS_REST, max_size=15),
    )
    .map(lambda pair: pair[0] + pair[1])
    .filter(lambda val: val != "all")
)

_small_alias_pool = st.sampled_from(("alice", "bob", "carol", "dave", "agent-1", "a.b_c", "z9"))

_hex32 = st.text(alphabet=_HEX, min_size=32, max_size=32)

_session_slug = st.one_of(
    st.sampled_from(_ALIAS_FIRST),
    st.tuples(
        st.sampled_from(_ALIAS_FIRST),
        st.text(alphabet=_ALIAS_FIRST + "-", max_size=38),
        st.sampled_from(_ALIAS_FIRST),
    ).map(lambda parts: "".join(parts)),
)

_session_name = st.tuples(
    st.integers(min_value=2020, max_value=2035),
    st.integers(min_value=1, max_value=12),
    st.integers(min_value=1, max_value=28),
    st.integers(min_value=0, max_value=23),
    st.integers(min_value=0, max_value=59),
    _session_slug,
    st.text(alphabet=_HEX, min_size=8, max_size=8),
).map(
    lambda parts: (
        f"{parts[0]:04d}{parts[1]:02d}{parts[2]:02d}-{parts[3]:02d}{parts[4]:02d}"
        f"-{parts[5]}-{parts[6]}"
    )
)

_UTF8_MIX_ALPHABET = (
    "a",
    "b",
    " ",
    '"',
    "\\",
    "\n",
    "\x00",
    "\x1b",
    "é",
    "ß",
    "Ω",
    "中",
    "€",
    "🚀",
    "𐍈",
    "\u200b",
    "\u202e",
    "\U000e0100",
)

_NO_SURROGATES: tuple[Literal["Cs"]] = ("Cs",)

_utf8_text = st.one_of(
    st.text(alphabet=st.characters(blacklist_categories=_NO_SURROGATES), max_size=80),
    st.lists(st.sampled_from(_UTF8_MIX_ALPHABET), max_size=80).map("".join),
)

_single_line_char = st.characters(
    blacklist_categories=_NO_SURROGATES,
    blacklist_characters="\n\r\x00\x0b\x0c\x1c\x1d\x1e\x85\u2028\u2029",
)


def _valid_single_line(max_bytes: int) -> st.SearchStrategy[str]:
    return st.text(alphabet=_single_line_char, min_size=1, max_size=min(max_bytes, 48)).filter(
        lambda s: bool(s.strip()) and len(s.encode("utf-8")) <= max_bytes
    )


_valid_body = st.text(
    alphabet=st.characters(blacklist_categories=_NO_SURROGATES),
    min_size=1,
    max_size=120,
).filter(lambda s: bool(s.strip()) and len(s.encode("utf-8")) <= store.BODY_LIMIT)

_valid_meta_key = st.tuples(
    st.sampled_from(_META_KEY_FIRST),
    st.text(alphabet=_ALIAS_REST, max_size=12),
).map(lambda pair: pair[0] + pair[1])


@st.composite
def _valid_message_strategy(draw: st.DrawFn) -> dict[str, object]:
    version = draw(st.sampled_from((1, 2, 3)))
    msg_id = draw(_hex32)
    session = draw(_session_name)
    ts = draw(st.integers(min_value=0, max_value=store.MAX_TIMESTAMP_MS))
    sender = draw(st.one_of(_small_alias_pool, _valid_non_all_alias))
    thread = draw(st.one_of(st.just(msg_id), _hex32))
    in_reply_to = draw(st.one_of(st.none(), _hex32.filter(lambda pid: pid != msg_id)))
    body = draw(_valid_body)

    if version == 1:
        to_field: object = draw(st.one_of(st.just("all"), _small_alias_pool, _valid_non_all_alias))
        return {
            "v": 1,
            "id": msg_id,
            "session": session,
            "ts": ts,
            "from": sender,
            "to": to_field,
            "thread": thread,
            "in_reply_to": in_reply_to,
            "body": body,
        }

    to_list = draw(
        st.one_of(
            st.just(["all"]),
            st.lists(
                st.one_of(_small_alias_pool, _valid_non_all_alias),
                min_size=1,
                max_size=6,
                unique=True,
            ),
        )
    )
    msg: dict[str, object] = {
        "v": version,
        "id": msg_id,
        "session": session,
        "ts": ts,
        "from": sender,
        "to": to_list,
        "thread": thread,
        "in_reply_to": in_reply_to,
        "kind": draw(st.sampled_from(store.KINDS)),
        "subject": draw(st.one_of(st.none(), _valid_single_line(store.SUBJECT_LIMIT))),
        "refs": draw(st.lists(_valid_single_line(store.REF_LIMIT_BYTES), max_size=4)),
        "body": body,
    }
    if version == 3:
        raw_meta = draw(
            st.dictionaries(
                _valid_meta_key,
                _valid_single_line(store.META_VALUE_LIMIT),
                max_size=4,
            )
        )
        msg["meta"] = dict(sorted(raw_meta.items()))
    return msg


@st.composite
def _brief_item_strategy(draw: st.DrawFn) -> dict[str, object]:
    msg_id = draw(_hex32)
    body = draw(
        st.one_of(
            st.lists(st.sampled_from(_UTF8_MIX_ALPHABET), min_size=1, max_size=400).map("".join),
            st.sampled_from(
                (
                    "x" * 31,
                    "x" * 32,
                    "x" * 33,
                    "a" + "\x00" * 40,
                    "🚀" * 300,
                    "note body " * 120,
                )
            ),
        )
    )
    item: dict[str, object] = {
        "id": msg_id,
        "thread": msg_id,
        "ts": draw(st.integers(min_value=0, max_value=store.MAX_TIMESTAMP_MS)),
        "from": draw(_small_alias_pool),
        "to": [draw(_small_alias_pool)],
        "kind": draw(st.sampled_from(store.KINDS)),
        "subject": draw(_valid_single_line(60)),
        "refs": draw(st.lists(_valid_single_line(40), max_size=2)),
        "body": body,
        "body_truncated": False,
    }
    if draw(st.booleans()):
        item["meta"] = {"phase": "verify"}
    return item


@st.composite
def _brief_payload_strategy(draw: st.DrawFn) -> tuple[dict[str, object], int]:
    max_bytes = draw(st.integers(min_value=store.BRIEF_MIN_BYTES, max_value=4096))
    session = draw(_session_name)
    goal = draw(
        st.one_of(
            st.just(""),
            st.lists(st.sampled_from(_UTF8_MIX_ALPHABET), min_size=1, max_size=300).map("".join),
            st.just("goal-" + "🚀" * 200),
            st.just("goal-" + "\x00" * 100),
        )
    )
    unread_opt = draw(st.one_of(st.none(), st.lists(_brief_item_strategy(), max_size=3)))
    open_questions = draw(st.lists(_brief_item_strategy(), max_size=3))
    recent_highlights = draw(st.lists(_brief_item_strategy(), max_size=3))
    peers = [
        {"alias": name, "messages": idx + 1, "last_ts": 1_767_268_800_000 + idx}
        for idx, name in enumerate(draw(st.lists(_small_alias_pool, max_size=4, unique=True)))
    ]
    artifacts = [
        {
            "name": f"{'a' * 64}-file-{idx}.txt",
            "bytes": 128 + idx,
            "ref": f"artifact:{'a' * 64}-file-{idx}.txt",
        }
        for idx in range(draw(st.integers(min_value=0, max_value=4)))
    ]
    threads = [
        {
            "thread": draw(_hex32),
            "subject": draw(_valid_single_line(50)),
            "count": idx + 1,
            "participants": ["alice", "bob"],
            "kinds": ["note"],
            "first_ts": 1_767_268_800_000,
            "last_ts": 1_767_268_800_000 + idx,
            "last_from": "alice",
            "last_id": draw(_hex32),
            "open_questions": 0,
        }
        for idx in range(draw(st.integers(min_value=0, max_value=3)))
    ]
    payload: dict[str, object] = {
        "session": session,
        "goal": goal,
        "created": draw(st.integers(min_value=0, max_value=store.MAX_TIMESTAMP_MS)),
        "thread": draw(st.one_of(st.none(), _hex32)),
        "since_ms": draw(
            st.one_of(st.none(), st.integers(min_value=0, max_value=store.MAX_TIMESTAMP_MS))
        ),
        "max_bytes": max_bytes,
        "truncated": False,
        "message_count": len(open_questions) + len(recent_highlights),
        "thread_count": len(threads),
        "artifact_count": len(artifacts),
        "unread_count": None if unread_opt is None else len(unread_opt),
        "peers": peers,
        "artifacts": artifacts,
        "unread": unread_opt,
        "open_questions": open_questions,
        "recent_highlights": recent_highlights,
        "threads": threads,
    }
    return payload, max_bytes


@given(
    raw_aliases=st.one_of(
        st.lists(
            st.one_of(_small_alias_pool, _valid_non_all_alias),
            min_size=1,
            max_size=store.RECIPIENT_LIMIT,
        ),
        st.lists(st.just("all"), min_size=1, max_size=store.RECIPIENT_LIMIT),
    ),
    pad=st.sampled_from(("", " ", "  ", "\t")),
)
@example(raw_aliases=["bob", "alice", "bob", "carol", "alice"], pad=" ")
@example(raw_aliases=["all", "all"], pad=" ")
@example(raw_aliases=["a.b_c-1"], pad="")
def test_recipients_order_dedup_idempotent_and_string_equivalent(
    raw_aliases: list[str], pad: str
) -> None:
    result = store.recipients(raw_aliases)

    assert len(result) == len(set(result))
    assert set(result) == set(raw_aliases)
    for idx in range(len(result) - 1):
        assert raw_aliases.index(result[idx]) < raw_aliases.index(result[idx + 1])

    assert store.recipients(result) == result
    assert store.recipients(tuple(raw_aliases)) == result

    csv_input = ",".join(f"{pad}{item}{pad}" for item in raw_aliases)
    assert store.recipients(csv_input) == result


@given(
    specific=st.lists(
        st.one_of(_small_alias_pool, _valid_non_all_alias),
        min_size=1,
        max_size=8,
    ),
    all_count=st.integers(min_value=1, max_value=3),
    insert_at=st.integers(min_value=0, max_value=8),
    as_string=st.booleans(),
)
@example(specific=["bob"], all_count=1, insert_at=0, as_string=False)
@example(specific=["alice", "bob"], all_count=2, insert_at=1, as_string=True)
def test_recipients_rejects_mixed_broadcast(
    specific: list[str], all_count: int, insert_at: int, as_string: bool
) -> None:
    pos = min(insert_at, len(specific))
    mixed = [*specific[:pos], *(["all"] * all_count), *specific[pos:]]
    candidate: object = ", ".join(mixed) if as_string else mixed
    try:
        got = store.recipients(candidate)
    except Error:
        return
    raise AssertionError(f"Expected Error for mixed broadcast {candidate!r}, got {got!r}")


@given(
    invalid=st.one_of(
        st.just([]),
        st.just(""),
        st.just("alice,"),
        st.just(",bob"),
        st.just(["alice"] * (store.RECIPIENT_LIMIT + 1)),
        st.just(["Alice"]),
        st.just(["-bad"]),
        st.just(["a" * 65]),
        st.just(123),
        st.just(None),
        st.just({"alice": True}),
    )
)
@example(invalid=[])
@example(invalid=["alice"] * (store.RECIPIENT_LIMIT + 1))
@example(invalid="alice, ")
def test_recipients_rejects_invalid_shapes_and_limits(invalid: object) -> None:
    try:
        got = store.recipients(invalid)
    except Error:
        return
    raise AssertionError(f"Expected Error for invalid recipients {invalid!r}, got {got!r}")


@given(
    text=_utf8_text,
    max_b=st.integers(min_value=-10, max_value=160),
)
@example(text="🚀é中a", max_b=0)
@example(text="🚀é中a", max_b=3)
@example(text="🚀é中a", max_b=4)
@example(text="🚀é中a", max_b=5)
@example(text="🚀é中a", max_b=6)
@example(text="🚀é中a", max_b=8)
@example(text="🚀é中a", max_b=9)
@example(text="hello", max_b=-1)
def test_utf8_truncate_longest_valid_prefix_within_bound(text: str, max_b: int) -> None:
    out = store._utf8_truncate(text, max_b)
    bound = max(0, max_b)

    assert text.startswith(out)
    out_bytes = out.encode("utf-8")
    assert len(out_bytes) <= bound

    if len(text.encode("utf-8")) <= bound:
        assert out == text
    else:
        assert len(out) < len(text)
        next_prefix = out + text[len(out)]
        assert len(next_prefix.encode("utf-8")) > bound

    assert store._utf8_truncate(out, max_b) == out


@given(case=_brief_payload_strategy())
@example(
    case=(
        {
            "session": "20260101-1200-" + "a" * 40 + "-1a2b3c4d",
            "goal": "g" + "\x00" * 120 + "🚀" * 40,
            "created": store.MAX_TIMESTAMP_MS,
            "thread": "f" * 32,
            "since_ms": store.MAX_TIMESTAMP_MS,
            "max_bytes": store.BRIEF_MIN_BYTES,
            "truncated": False,
            "message_count": 1,
            "thread_count": 1,
            "artifact_count": 1,
            "unread_count": 1,
            "peers": [{"alias": "alice", "messages": 1, "last_ts": 1_767_268_800_000}],
            "artifacts": [
                {
                    "name": f"{'0' * 64}-blob.bin",
                    "bytes": 100,
                    "ref": f"artifact:{'0' * 64}-blob.bin",
                }
            ],
            "unread": [
                {
                    "id": "1" * 32,
                    "thread": "1" * 32,
                    "ts": 1_767_268_800_000,
                    "from": "alice",
                    "to": ["bob"],
                    "kind": "question",
                    "subject": "NUL boundary test",
                    "refs": [],
                    "body": "a" + "\x00" * 100,
                    "body_truncated": False,
                }
            ],
            "open_questions": [],
            "recent_highlights": [],
            "threads": [],
        },
        store.BRIEF_MIN_BYTES,
    )
)
def test_fit_brief_json_enforces_bound_and_valid_json(
    case: tuple[dict[str, object], int],
) -> None:
    original, max_bytes = case
    working = copy.deepcopy(original)
    orig_size = len(json.dumps(original, ensure_ascii=False).encode("utf-8")) + 1

    store._fit_brief_json(working, max_bytes)

    encoded = json.dumps(working, ensure_ascii=False).encode("utf-8") + b"\n"
    assert len(encoded) <= max_bytes
    assert json.loads(encoded.decode("utf-8")) == working
    assert set(working) == set(original)

    if orig_size <= max_bytes:
        assert working == original
        assert working["truncated"] is False
    else:
        assert working["truncated"] is True

    assert isinstance(original["goal"], str)
    assert isinstance(working["goal"], str)
    assert original["goal"].startswith(working["goal"])

    for key in ("artifacts", "peers", "threads"):
        orig_list = original[key]
        got_list = working[key]
        assert isinstance(orig_list, list) and isinstance(got_list, list)
        assert got_list == orig_list[: len(got_list)]

    for key in ("recent_highlights", "open_questions", "unread"):
        orig_items = original[key]
        got_items = working[key]
        if orig_items is None:
            assert got_items is None
            continue
        assert isinstance(orig_items, list) and isinstance(got_items, list)
        assert len(got_items) <= len(orig_items)
        if got_items:
            orig_tail = orig_items[-len(got_items) :]
            assert [item["id"] for item in got_items] == [item["id"] for item in orig_tail]
            for got_item, orig_item in zip(got_items, orig_tail, strict=True):
                got_body = got_item["body"]
                orig_body = orig_item["body"]
                assert isinstance(got_body, str) and isinstance(orig_body, str)
                got_body.encode("utf-8")
                if not got_item["body_truncated"]:
                    assert got_body == orig_body
                else:
                    prefix = got_body[:-3] if got_body.endswith("...") else got_body
                    assert orig_body.startswith(prefix)

    second_pass = copy.deepcopy(working)
    store._fit_brief_json(second_pass, max_bytes)
    assert second_pass == working


@given(msg=_valid_message_strategy())
@example(
    msg={
        "v": 1,
        "id": "1" * 32,
        "session": "20260101-1200-demo-1a2b3c4d",
        "ts": 0,
        "from": "alice",
        "to": "all",
        "thread": "1" * 32,
        "in_reply_to": None,
        "body": "legacy v1",
    }
)
@example(
    msg={
        "v": 3,
        "id": "0195012345677abc8def0123456789ab",
        "session": "20260101-1200-demo-1a2b3c4d",
        "ts": store.MAX_TIMESTAMP_MS,
        "from": "alice",
        "to": ["bob", "carol"],
        "thread": "0195012345677abc8def0123456789ab",
        "in_reply_to": "f" * 32,
        "kind": "handoff",
        "subject": "Status café",
        "refs": ["docs/protocol.md@main"],
        "meta": {"phase": "verify", "task": "pbt"},
        "body": "Line 1\nLine 2 🚀",
    }
)
def test_validate_message_round_trip_valid_schemas(msg: dict[str, object]) -> None:
    session = msg["session"]
    assert isinstance(session, str)

    validated = store.validate_message(msg, session)
    assert validated == msg

    wire_round_trip = json.loads(fs.json_bytes(msg).decode("utf-8"))
    assert store.validate_message(wire_round_trip, session) == msg

    cli_round_trip = json.loads(cli._json_dumps(msg))
    assert store.validate_message(cli_round_trip, session) == msg


_MUTATION_KINDS = (
    "not_dict",
    "bad_version_bool",
    "bad_version_zero",
    "bad_version_future",
    "missing_field",
    "extra_field",
    "wrong_session",
    "bad_id_uppercase",
    "bad_id_trailing_newline",
    "bad_ts_bool",
    "bad_ts_negative",
    "bad_ts_overflow",
    "bad_from_all",
    "bad_to_wrong_type",
    "bad_to_duplicate_or_invalid",
    "bad_to_mixed_all",
    "self_reply",
    "bad_body_blank",
    "bad_body_oversize",
    "bad_body_lone_surrogate",
    "bad_kind",
    "bad_subject_newline",
    "bad_subject_oversize",
    "bad_refs_none",
    "bad_refs_control",
    "bad_meta_none",
    "bad_meta_key",
    "bad_meta_val_newline",
)


def _apply_corruption(msg: dict[str, object], kind: str) -> tuple[object, str]:
    session = str(msg["session"])
    broken = copy.deepcopy(msg)
    version = broken["v"]

    if kind == "not_dict":
        return ["not-a-dict"], session
    if kind == "bad_version_bool":
        broken["v"] = True
        return broken, session
    if kind == "bad_version_zero":
        broken["v"] = 0
        return broken, session
    if kind == "bad_version_future":
        broken["v"] = 4
        return broken, session
    if kind == "missing_field":
        broken.pop("body")
        return broken, session
    if kind == "extra_field":
        broken["unexpected"] = "nope"
        return broken, session
    if kind == "wrong_session":
        return broken, "20260101-1200-other-deadbeef"
    if kind == "bad_id_uppercase":
        broken["id"] = "A" * 32
        return broken, session
    if kind == "bad_id_trailing_newline":
        broken["id"] = f"{broken['id']}\n"
        return broken, session
    if kind == "bad_ts_bool":
        broken["ts"] = True
        return broken, session
    if kind == "bad_ts_negative":
        broken["ts"] = -1
        return broken, session
    if kind == "bad_ts_overflow":
        broken["ts"] = store.MAX_TIMESTAMP_MS + 1
        return broken, session
    if kind == "bad_from_all":
        broken["from"] = "all"
        return broken, session
    if kind == "bad_to_wrong_type":
        broken["to"] = ["bob"] if version == 1 else "bob"
        return broken, session
    if kind == "bad_to_duplicate_or_invalid":
        broken["to"] = "BadAlias" if version == 1 else ["bob", "bob"]
        return broken, session
    if kind == "bad_to_mixed_all":
        broken["to"] = "all,bob" if version == 1 else ["all", "bob"]
        return broken, session
    if kind == "self_reply":
        broken["in_reply_to"] = broken["id"]
        return broken, session
    if kind == "bad_body_blank":
        broken["body"] = "   \n\t\u00a0  "
        return broken, session
    if kind == "bad_body_oversize":
        broken["body"] = "x" * (store.BODY_LIMIT + 1)
        return broken, session
    if kind == "bad_body_lone_surrogate":
        broken["body"] = "ok\ud800"
        return broken, session
    if version == 1:
        broken["thread"] = "not-hex"
        return broken, session
    if kind == "bad_kind":
        broken["kind"] = "unknown"
        return broken, session
    if kind == "bad_subject_newline":
        broken["subject"] = "line1\u2028line2"
        return broken, session
    if kind == "bad_subject_oversize":
        broken["subject"] = "s" * (store.SUBJECT_LIMIT + 1)
        return broken, session
    if kind == "bad_refs_none":
        broken["refs"] = None
        return broken, session
    if kind == "bad_refs_control":
        broken["refs"] = ["path\x00bad"]
        return broken, session
    if version == 2:
        broken["refs"] = ["x"] * (store.REF_LIMIT_COUNT + 1)
        return broken, session
    if kind == "bad_meta_none":
        broken["meta"] = None
        return broken, session
    if kind == "bad_meta_key":
        broken["meta"] = {"9bad": "ok"}
        return broken, session
    if kind == "bad_meta_val_newline":
        broken["meta"] = {"ok": "a\nb"}
        return broken, session
    raise AssertionError(f"Unhandled mutation kind: {kind}")


@given(msg=_valid_message_strategy(), mutation=st.sampled_from(_MUTATION_KINDS))
@example(
    msg={
        "v": 3,
        "id": "0" * 32,
        "session": "20260101-1200-demo-1a2b3c4d",
        "ts": 1_767_268_800_000,
        "from": "alice",
        "to": ["bob"],
        "thread": "0" * 32,
        "in_reply_to": None,
        "kind": "note",
        "subject": "ok",
        "refs": [],
        "meta": {"phase": "verify"},
        "body": "hello",
    },
    mutation="self_reply",
)
@example(
    msg={
        "v": 3,
        "id": "0" * 32,
        "session": "20260101-1200-demo-1a2b3c4d",
        "ts": 1_767_268_800_000,
        "from": "alice",
        "to": ["bob"],
        "thread": "0" * 32,
        "in_reply_to": None,
        "kind": "note",
        "subject": "ok",
        "refs": [],
        "meta": {"phase": "verify"},
        "body": "hello",
    },
    mutation="bad_to_duplicate_or_invalid",
)
def test_validate_message_rejects_malformed_records(msg: dict[str, object], mutation: str) -> None:
    corrupted, session = _apply_corruption(msg, mutation)
    try:
        got = store.validate_message(corrupted, session)
    except Error:
        return
    raise AssertionError(
        f"Expected Error for mutation={mutation!r}, corrupted={corrupted!r}, got {got!r}"
    )
