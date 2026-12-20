"""Property-based tests for notedrop.cli serializers and timestamp parsers."""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone
from typing import Literal
from unittest import mock

import hypothesis
from hypothesis import example, given
from hypothesis import strategies as st

from notedrop import cli
from notedrop.fs import Error
from properties import _profiles

assert hypothesis.__version__
assert _profiles.ACTIVE_PROFILE in _profiles.VALID_PROFILES

ISO_MS_UTC_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z\Z")

STEALTH_CHARS = (
    "\x00",
    "\x08",
    "\x0a",
    "\x0d",
    "\x1b",
    "\x1f",
    "\x7f",
    "\x80",
    "\x85",
    "\x9b",
    "\x9d",
    "\x9f",
    "\u00ad",
    "\u061c",
    "\u200b",
    "\u200e",
    "\u200f",
    "\u2028",
    "\u2029",
    "\u202a",
    "\u202e",
    "\u2060",
    "\u2064",
    "\u2066",
    "\u2069",
    "\ufe00",
    "\ufe0f",
    "\ufeff",
    "\U000e0000",
    "\U000e0041",
    "\U000e007f",
    "\U000e0100",
    "\U000e01ef",
)

SAFE_READABLE_CHARS = ("a", "Z", "0", " ", '"', "\\", "é", "中", "🚀", "\u200d")


def _is_forbidden_raw_json_char(ch: str) -> bool:
    """Return True if ch must never appear unescaped in _json_dumps output."""
    cp = ord(ch)
    if cp < 0x20 or 0x7F <= cp <= 0x9F:
        return True
    if cp in (0x00AD, 0x061C, 0x200B, 0x200E, 0x200F, 0x2028, 0x2029, 0xFEFF):
        return True
    if 0x202A <= cp <= 0x202E or 0x2060 <= cp <= 0x2064 or 0x2066 <= cp <= 0x2069:
        return True
    if 0xFE00 <= cp <= 0xFE0F:
        return True
    return 0xE0000 <= cp <= 0xE007F or 0xE0100 <= cp <= 0xE01EF


def _strict_json_equal(left: object, right: object) -> bool:
    """Compare JSON values without conflating bools with ints."""
    if type(left) is not type(right):
        return False
    if isinstance(left, list) and isinstance(right, list):
        return len(left) == len(right) and all(
            _strict_json_equal(a, b) for a, b in zip(left, right, strict=True)
        )
    if isinstance(left, dict) and isinstance(right, dict):
        return left.keys() == right.keys() and all(
            _strict_json_equal(left[k], right[k]) for k in left
        )
    return bool(left == right)


_NO_SURROGATES: tuple[Literal["Cs"]] = ("Cs",)

_json_text = st.one_of(
    st.text(
        alphabet=st.characters(blacklist_categories=_NO_SURROGATES),
        max_size=40,
    ),
    st.lists(
        st.sampled_from(STEALTH_CHARS + SAFE_READABLE_CHARS),
        max_size=24,
    ).map("".join),
)

_json_scalar = st.one_of(
    st.none(),
    st.booleans(),
    st.integers(min_value=-(2**53), max_value=2**53),
    st.floats(allow_nan=False, allow_infinity=False, min_value=-1e12, max_value=1e12),
    _json_text,
)

_json_value = st.recursive(
    _json_scalar,
    lambda children: st.one_of(
        st.lists(children, max_size=5),
        st.dictionaries(_json_text, children, max_size=5),
    ),
    max_leaves=15,
)


@given(value=_json_value, sort_keys=st.booleans())
@example(
    value={
        "stealth": "café\x00\x1b\x7f\x9b\u00ad\u200b\u202e\ufe0f\ufeff\U000e0041\U000e01ef🚀",
        "escaped_prefix": "\\\u200b\\\U000e0100",
    },
    sort_keys=True,
)
@example(value=["\u2028", "\u2029", "\u061c", "\u2060", "\u2066"], sort_keys=False)
def test_json_dumps_round_trip_and_no_stealth_or_control_leak(
    value: object, sort_keys: bool
) -> None:
    rendered = cli._json_dumps(value, sort_keys=sort_keys)
    rendered.encode("utf-8")

    leaked = [ch for ch in rendered if _is_forbidden_raw_json_char(ch)]
    assert leaked == [], f"Raw control/stealth character leaked: {[hex(ord(c)) for c in leaked]}"

    parsed = json.loads(rendered)
    assert _strict_json_equal(parsed, value)

    if isinstance(value, str):
        for ch in value:
            if ord(ch) >= 0x20 and ch not in ('"', "\\") and not _is_forbidden_raw_json_char(ch):
                assert ch in rendered

    if sort_keys and isinstance(value, dict):
        pairs = json.loads(rendered, object_pairs_hook=list)
        keys = [k for k, _ in pairs]
        assert keys == sorted(keys)


@given(
    ms_a=st.integers(min_value=0, max_value=cli.MAX_EPOCH_MS),
    ms_b=st.integers(min_value=0, max_value=cli.MAX_EPOCH_MS),
)
@example(ms_a=0, ms_b=1)
@example(ms_a=999, ms_b=1000)
@example(ms_a=1_767_268_800_000, ms_b=cli.MAX_EPOCH_MS)
@example(ms_a=cli.MAX_EPOCH_MS, ms_b=cli.MAX_EPOCH_MS)
def test_timestamp_format_monotonicity_and_parse_since_round_trip(ms_a: int, ms_b: int) -> None:
    ts_a = cli.timestamp(ms_a)
    ts_b = cli.timestamp(ms_b)

    assert ISO_MS_UTC_RE.fullmatch(ts_a) is not None, f"Unexpected timestamp format: {ts_a!r}"
    assert ISO_MS_UTC_RE.fullmatch(ts_b) is not None, f"Unexpected timestamp format: {ts_b!r}"
    assert int(ts_a[20:23]) == ms_a % 1000
    assert int(ts_b[20:23]) == ms_b % 1000

    assert (ms_a < ms_b) == (ts_a < ts_b)
    assert (ms_a == ms_b) == (ts_a == ts_b)

    assert cli.parse_since(ts_a) == ms_a
    assert cli.parse_since(ts_b) == ms_b


@given(
    ms=st.integers(min_value=0, max_value=cli.MAX_EPOCH_MS),
    extra_us=st.integers(min_value=0, max_value=999),
    offset_minutes=st.integers(min_value=-1439, max_value=1439),
    pad_left=st.sampled_from(("", " ", "\t")),
    pad_right=st.sampled_from(("", " ", "\n")),
)
@example(ms=0, extra_us=0, offset_minutes=0, pad_left="", pad_right="")
@example(ms=0, extra_us=999, offset_minutes=120, pad_left=" ", pad_right=" ")
@example(ms=cli.MAX_EPOCH_MS, extra_us=999, offset_minutes=-300, pad_left="", pad_right="")
@example(ms=1_767_268_800_123, extra_us=456, offset_minutes=330, pad_left="\t", pad_right="\n")
def test_parse_since_iso_offsets_equivalence(
    ms: int,
    extra_us: int,
    offset_minutes: int,
    pad_left: str,
    pad_right: str,
) -> None:
    utc_dt = cli.EPOCH_UTC + timedelta(milliseconds=ms, microseconds=extra_us)
    z_form = f"{pad_left}{utc_dt.isoformat().replace('+00:00', 'Z')}{pad_right}"
    naive_form = f"{pad_left}{utc_dt.replace(tzinfo=None).isoformat()}{pad_right}"

    assert cli.parse_since(z_form) == ms
    assert cli.parse_since(naive_form) == ms

    tz = timezone(timedelta(minutes=offset_minutes))
    try:
        local_dt = utc_dt.astimezone(tz)
    except OverflowError:
        # Local wall clock crosses year 0000 or 10000; skip offset conversion.
        return
    offset_form = f"{pad_left}{local_dt.isoformat()}{pad_right}"
    assert cli.parse_since(offset_form) == ms


@given(
    out_of_range=st.one_of(
        st.integers(min_value=-62_135_596_800_000_000, max_value=-1).map(
            lambda us: (cli.EPOCH_UTC + timedelta(microseconds=us))
            .isoformat()
            .replace("+00:00", "Z")
        ),
        st.integers(min_value=1, max_value=1439).map(
            lambda mins: (
                datetime(1970, 1, 1, tzinfo=timezone(timedelta(minutes=mins))).isoformat()
            )
        ),
        st.integers(min_value=1, max_value=1439).map(
            lambda mins: (
                datetime(
                    9999, 12, 31, 23, 59, 59, 999999, tzinfo=timezone(timedelta(minutes=-mins))
                ).isoformat()
            )
        ),
    )
)
@example(out_of_range="1969-12-31T23:59:59.999999Z")
@example(out_of_range="1970-01-01T00:00:00+00:01")
@example(out_of_range="9999-12-31T23:59:59.999999-00:01")
@example(out_of_range="0001-01-01T00:00:00+05:00")
def test_parse_since_rejects_out_of_range_iso(out_of_range: str) -> None:
    try:
        result = cli.parse_since(out_of_range)
    except Error:
        return
    raise AssertionError(f"Expected Error for out-of-range {out_of_range!r}, got {result!r}")


_EXPECTED_UNIT_SECONDS = {"s": 1, "m": 60, "h": 3600, "d": 86400}


@given(
    now_ms=st.integers(min_value=0, max_value=cli.MAX_EPOCH_MS),
    sub_ms_ns=st.integers(min_value=0, max_value=999_999),
    amount=st.one_of(
        st.integers(min_value=0, max_value=10**8),
        st.integers(min_value=10**18, max_value=10**20),
    ),
    unit=st.sampled_from(("s", "m", "h", "d")),
)
@example(now_ms=1_767_268_800_000, sub_ms_ns=500_000, amount=0, unit="s")
@example(now_ms=1_767_268_800_000, sub_ms_ns=0, amount=2, unit="h")
@example(now_ms=1_000, sub_ms_ns=0, amount=2, unit="s")
@example(now_ms=cli.MAX_EPOCH_MS, sub_ms_ns=0, amount=10**18, unit="s")
def test_parse_since_durations_exact_and_bounded(
    now_ms: int, sub_ms_ns: int, amount: int, unit: str
) -> None:
    raw = f"{amount}{unit}"
    expected_ms = now_ms - amount * _EXPECTED_UNIT_SECONDS[unit] * 1000
    with mock.patch.object(cli.time, "time_ns", return_value=now_ms * 1_000_000 + sub_ms_ns):
        if len(str(amount)) > 18 or not 0 <= expected_ms <= cli.MAX_EPOCH_MS:
            try:
                got = cli.parse_since(raw)
            except Error:
                return
            raise AssertionError(f"Expected Error for {raw!r} at now_ms={now_ms}, got {got!r}")
        got = cli.parse_since(raw)
        assert got == expected_ms
        assert 0 <= got <= now_ms <= cli.MAX_EPOCH_MS


@given(raw=st.one_of(st.none(), st.text(max_size=64)))
@example(raw=None)
@example(raw="")
@example(raw="9" * 19 + "d")
@example(raw="not-a-timestamp")
@example(raw="2026-13-45T99:99:99Z")
def test_parse_since_arbitrary_input_contract(raw: str | None) -> None:
    if raw is None:
        assert cli.parse_since(raw) is None
        return
    try:
        result = cli.parse_since(raw)
    except Error:
        return
    assert type(result) is int
    assert 0 <= result <= cli.MAX_EPOCH_MS
