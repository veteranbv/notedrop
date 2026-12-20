"""Hypothesis profile registration for deterministic CI and weekly exploration."""

from __future__ import annotations

import os

import hypothesis
from hypothesis import settings

VALID_PROFILES = ("ci", "explore")

settings.register_profile(
    "ci",
    derandomize=True,
    database=None,
    deadline=None,
    print_blob=True,
    max_examples=100,
)
settings.register_profile(
    "explore",
    derandomize=False,
    database=None,
    deadline=None,
    print_blob=True,
    max_examples=500,
)


def load_active_profile() -> str:
    """Load the Hypothesis profile requested by HYPOTHESIS_PROFILE (default: ci)."""
    profile = os.environ.get("HYPOTHESIS_PROFILE", "ci")
    if profile not in VALID_PROFILES:
        raise ValueError(
            f"Unsupported HYPOTHESIS_PROFILE={profile!r}; expected one of {VALID_PROFILES}"
        )
    hypothesis.settings.load_profile(profile)
    return profile


ACTIVE_PROFILE = load_active_profile()
