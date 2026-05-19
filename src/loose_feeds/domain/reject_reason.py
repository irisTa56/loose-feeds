"""Vocabulary for the `articles.reject_reason` column.

Two disjoint `Literal` types live here (REQ-1304 in
`plan/feature-feedback-signal-split-1.md`):

- `RecommenderRejectReason` — emitted by the MCP `mark_rejected` tool, written
  by the recommender actor. Closed set plus an `"other"` escape hatch that
  requires a free-text `reject_note` companion.
- `UserRejectReason` — server-generated constants written by the HTTP / UI
  reject handlers. Today the UI exposes a single "Not interested" button so
  this Literal has exactly one value; future multi-button work widens this
  side without touching the recommender vocabulary.

Keeping the two types disjoint (no shared base Literal) means promotion of a
frequent `"other"` note to a first-class recommender value, or addition of new
`user:*` values, edits the appropriate side only — actor misattribution stays
impossible at the type level. The module lives under `domain/` (not `mcp/`)
so the HTTP layer can reference `USER_NOT_INTERESTED` without an MCP import.
"""

from __future__ import annotations

from typing import Literal

RecommenderRejectReason = Literal[
    "learn-triage:off-domain",
    "learn-triage:off-shape",
    "learn-triage:shallow",
    "learn-triage:deep",
    "anchor-fp:marketing",
    "anchor-fp:topical-drift",
    "anchor-fp:incidental-match",
    "haiku-fp:overconfident-deep",
    "other",
]

UserRejectReason = Literal["user:not_interested"]

# Single source of truth for the UI / HTTP-side reject constant. The HTTP JSON
# endpoint and the HTMX UI handler both import this so the two paths cannot
# drift on the persisted value.
USER_NOT_INTERESTED: UserRejectReason = "user:not_interested"


class RejectNoteRequiredError(ValueError):
    """`mark_rejected` was called with `reason="other"` but no usable note.

    Subclasses `ValueError` so the existing FastMCP / domain error-translation
    layer (`_apply_recommender_transition` in `mcp/server.py`) surfaces it as
    a tool error without a new mapping branch.
    """


def validate_recommender_reject_reason(reason: RecommenderRejectReason, note: str | None) -> None:
    """Enforce REQ-1305: `reason="other"` requires a non-blank `note`.

    The whitespace predicate (`note is None or not note.strip()`) is part of
    the requirement, not a test-only invention — a single space is as
    unactionable as the empty string. Recommender-side only; the HTTP / UI
    reject path writes a server-generated constant and bypasses this check.
    """
    if reason == "other" and (note is None or not note.strip()):
        raise RejectNoteRequiredError(
            "mark_rejected: reason='other' requires a non-blank reject_note"
        )
