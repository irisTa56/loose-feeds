"""Vocabulary and limits for the `articles.quality` interpretation column.

Mirrors the structure of `domain/reject_reason.py`: a closed `Literal`
plus dedicated exception classes the MCP / domain boundary translates
to `ValueError`. See `plan/feature-interpretation-shelf-life-expiry-1.md`
REQ-012 / REQ-017.
"""

from __future__ import annotations

from typing import Literal

# `IllegalInterpretationStatusError` lives in the store layer (it describes a
# SQL-row status mismatch) and is re-exported here so domain / MCP callers can
# import the full interpretation error set from this module. Mirrors how
# `domain/state_machine.py` re-exports `ArticleNotFoundError`.
from loose_feeds.store.sqlite import (
    IllegalInterpretationStatusError as IllegalInterpretationStatusError,
)

Quality = Literal["concrete", "systematic", "surface"]

# Upper bound on `interpretation_summary` length at the MCP boundary
# (REQ-017). Aligned with the LLM-driven handoff: anything longer than
# ~4KB is signal of a prompt-format break, not legitimate output.
INTERPRETATION_SUMMARY_MAX_LEN: int = 4096


class InterpretationValidationError(ValueError):
    """Raised when the MCP boundary's interpretation arguments fail validation.

    Subclasses `ValueError` so the FastMCP layer's `ValueError → tool-error`
    mapping catches it without a new mapping branch.
    """
