"""Interpretation setter — atomic write of the four interpretation columns.

This is a status-preserving "body-clock-style" write surface (PAT-902
analog). It deliberately does NOT route through `state_machine.transition`
because no state-machine edge fires — the row stays `pending`. The
distinct verb (`set_interpretation` vs `transition_status`) keeps the
PAT-001 bypass visible to future readers grepping for status-changing
writers.

See `plan/feature-interpretation-shelf-life-expiry-1.md` REQ-010..REQ-018.
"""

from __future__ import annotations

import time
from dataclasses import dataclass

from loose_feeds.domain.components import Components
from loose_feeds.domain.quality import (
    INTERPRETATION_SUMMARY_MAX_LEN,
    InterpretationValidationError,
    Quality,
)

_ALLOWED_QUALITY: frozenset[str] = frozenset({"concrete", "systematic", "surface"})


@dataclass(frozen=True)
class InterpretationResult:
    article_id: str
    interpreted_at: int
    was_rejudgement: bool


def set_interpretation(
    components: Components,
    article_id: str,
    *,
    interpretation_summary: str,
    quality: Quality,
    shelf_life_days: int | None,
) -> InterpretationResult:
    """Validate then atomically write the four interpretation columns.

    `interpreted_at` is stamped here as wall-clock seconds so callers do
    not need to thread a clock. `shelf_life_days=None` is the evergreen
    encoding (REQ-014).

    Raises:
        InterpretationValidationError: any of the validation checks fail
            (REQ-017). All validation collapses to this one `ValueError`
            subclass so the MCP layer only needs one `except ValueError`
            branch.
        ArticleNotFoundError / IllegalInterpretationStatusError: from the
            store; passed through unchanged so the MCP boundary can map
            each to its own message.
    """
    if quality not in _ALLOWED_QUALITY:
        raise InterpretationValidationError(
            f"quality must be one of {sorted(_ALLOWED_QUALITY)}, got {quality!r}"
        )
    if not interpretation_summary or not interpretation_summary.strip():
        raise InterpretationValidationError("interpretation_summary must be a non-blank string")
    if len(interpretation_summary) > INTERPRETATION_SUMMARY_MAX_LEN:
        raise InterpretationValidationError(
            f"interpretation_summary exceeds {INTERPRETATION_SUMMARY_MAX_LEN} chars"
        )
    if shelf_life_days is not None and shelf_life_days < 0:
        raise InterpretationValidationError(
            f"shelf_life_days must be >= 0 or None, got {shelf_life_days}"
        )

    now = int(time.time())
    was_rejudgement = components.meta.set_interpretation(
        article_id,
        interpretation_summary=interpretation_summary,
        quality=quality,
        shelf_life_days=shelf_life_days,
        interpreted_at=now,
    )
    return InterpretationResult(
        article_id=article_id,
        interpreted_at=now,
        was_rejudgement=was_rejudgement,
    )
