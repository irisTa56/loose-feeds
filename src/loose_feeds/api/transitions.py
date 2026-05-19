from fastapi import HTTPException

from loose_feeds.domain.components import Components
from loose_feeds.domain.state_machine import (
    Actor,
    ArticleNotFoundError,
    IllegalTransitionError,
    Status,
    transition,
)
from loose_feeds.store.sqlite import StaleStateError


def apply_transition(
    components: Components,
    article_id: str,
    to_state: Status,
    actor: Actor,
    *,
    summary: str | None = None,
    reject_reason: str | None = None,
) -> None:
    """Run a state-machine transition and translate domain errors to HTTP.

    Shared by the JSON API (`POST /api/articles/{id}/interested` and
    `.../rejected`) and the HTMX UI action endpoint so the two paths cannot
    drift on error mapping.

    `recommend_category` / `reject_note` are intentionally NOT exposed here
    (FILE-1307): the user-side edges (`recommended → interested | rejected`)
    do not carry the former (recommender-side) and only carry the latter
    when `reason == "other"` over MCP — at the HTTP boundary the reject
    reason is the hard-coded `USER_NOT_INTERESTED` constant, so the note
    column stays NULL by construction.
    """
    try:
        transition(
            components,
            article_id,
            to_state,
            actor,
            summary=summary,
            reject_reason=reject_reason,
        )
    except ArticleNotFoundError as exc:
        raise HTTPException(status_code=404, detail="article not found") from exc
    except IllegalTransitionError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except StaleStateError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
