from __future__ import annotations

from typing import TYPE_CHECKING, Literal

if TYPE_CHECKING:
    from loose_feeds.store.sqlite import MetadataStore

Status = Literal["pending", "recommended", "rejected", "read", "stocked", "archived"]
Actor = Literal["recommender", "user", "consumer"]

ALLOWED_TRANSITIONS: dict[tuple[str, str], str] = {
    ("pending", "recommended"): "recommender",
    ("pending", "rejected"): "recommender",
    ("recommended", "rejected"): "user",
    ("recommended", "read"): "user",
    ("recommended", "stocked"): "user",
    ("stocked", "archived"): "consumer",
}


class IllegalTransitionError(Exception):
    def __init__(self, from_status: str, to_status: str, actor: str) -> None:
        super().__init__(f"illegal transition {from_status!r} -> {to_status!r} by actor {actor!r}")
        self.from_status = from_status
        self.to_status = to_status
        self.actor = actor


class ArticleNotFoundError(Exception):
    pass


def transition(
    store: MetadataStore,
    article_id: str,
    to_state: Status,
    actor: Actor,
    *,
    summary: str | None = None,
    reason: str | None = None,
) -> None:
    article = store.get_article(article_id)
    if article is None:
        raise ArticleNotFoundError(article_id)

    expected_actor = ALLOWED_TRANSITIONS.get((article.status, to_state))
    if expected_actor is None or expected_actor != actor:
        raise IllegalTransitionError(article.status, to_state, actor)

    store.transition_status(
        article_id,
        article.status,
        to_state,
        actor,
        summary=summary,
        reason=reason,
    )
