from typing import Literal

from loose_feeds.domain.components import Components

# `ArticleNotFoundError` lives in the store layer (it describes a SQL-row
# absence), but is re-exported here so callers that historically imported
# it from `domain.state_machine` keep working without churn.
from loose_feeds.store.sqlite import ArticleNotFoundError as ArticleNotFoundError

Status = Literal["pending", "recommended", "rejected", "interested"]
Actor = Literal["recommender", "user"]

ALLOWED_TRANSITIONS: dict[tuple[str, str], str] = {
    ("pending", "recommended"): "recommender",
    ("pending", "rejected"): "recommender",
    ("recommended", "interested"): "user",
    ("recommended", "rejected"): "user",
}


class IllegalTransitionError(Exception):
    def __init__(self, from_status: str, to_status: str, actor: str) -> None:
        super().__init__(f"illegal transition {from_status!r} -> {to_status!r} by actor {actor!r}")
        self.from_status = from_status
        self.to_status = to_status
        self.actor = actor


def transition(
    components: Components,
    article_id: str,
    to_state: Status,
    actor: Actor,
    *,
    summary: str | None = None,
    recommend_category: str | None = None,
    reject_reason: str | None = None,
    reject_note: str | None = None,
) -> None:
    """Single state-machine entry point (PAT-001).

    Takes `Components` (not just `MetadataStore`) because the transition is
    the right place to invalidate the centroid cache when `interested`
    membership changes (PAT-702). Routing the call through `Components` keeps
    the invalidation reachable without a hidden global.
    """
    store = components.meta
    article = store.get_article(article_id)
    if article is None:
        raise ArticleNotFoundError(article_id)

    expected_actor = ALLOWED_TRANSITIONS.get((article.status, to_state))
    if expected_actor is None or expected_actor != actor:
        raise IllegalTransitionError(article.status, to_state, actor)

    from_status = article.status
    store.transition_status(
        article_id,
        from_status,
        to_state,
        actor,
        summary=summary,
        recommend_category=recommend_category,
        reject_reason=reject_reason,
        reject_note=reject_note,
    )
    # PAT-702: any transition that adds to or removes from the `interested`
    # cohort must invalidate the cached centroid. The "remove" arm has no
    # live edge today (PRD §5.3) but the guard belongs in the invalidation
    # logic, not in an assumption about which edges exist.
    if to_state == "interested" or from_status == "interested":
        components.invalidate_centroid_cache()
