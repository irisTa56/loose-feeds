"""Tests for `domain/reject_reason.py` validator (REQ-1305 / TASK-1342)."""

from __future__ import annotations

import pytest

from loose_feeds.domain.reject_reason import (
    USER_NOT_INTERESTED,
    RecommenderRejectReason,
    RejectNoteRequiredError,
    validate_recommender_reject_reason,
)

_CLOSED_VALUES: tuple[RecommenderRejectReason, ...] = (
    "learn-triage:off-domain",
    "learn-triage:off-shape",
    "learn-triage:shallow",
    "learn-triage:deep",
    "anchor-fp:marketing",
    "anchor-fp:topical-drift",
    "anchor-fp:incidental-match",
    "haiku-fp:overconfident-deep",
)


@pytest.mark.parametrize("value", _CLOSED_VALUES)
def test_closed_vocab_accepts_without_note(value: RecommenderRejectReason) -> None:
    validate_recommender_reject_reason(value, None)
    validate_recommender_reject_reason(value, "")
    validate_recommender_reject_reason(value, "anything")


def test_other_requires_non_blank_note() -> None:
    with pytest.raises(RejectNoteRequiredError):
        validate_recommender_reject_reason("other", None)
    with pytest.raises(RejectNoteRequiredError):
        validate_recommender_reject_reason("other", "")
    with pytest.raises(RejectNoteRequiredError):
        validate_recommender_reject_reason("other", "   ")
    # tabs / newlines also count as blank per REQ-1305 (`note.strip()`).
    with pytest.raises(RejectNoteRequiredError):
        validate_recommender_reject_reason("other", "\t\n")


def test_other_passes_with_real_text() -> None:
    validate_recommender_reject_reason("other", "saw a novel failure mode: X")


def test_user_not_interested_is_the_module_constant() -> None:
    """REQ-1304: the UI / HTTP path imports this single constant so the two
    surfaces cannot drift on the persisted value."""
    assert USER_NOT_INTERESTED == "user:not_interested"
