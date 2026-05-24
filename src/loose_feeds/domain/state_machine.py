from typing import Literal

from loose_feeds.domain.components import Components

# `ArticleNotFoundError` lives in the store layer (it describes a SQL-row
# absence), but is re-exported here so callers that historically imported
# it from `domain.state_machine` keep working without churn.
from loose_feeds.store.sqlite import ArticleNotFoundError as ArticleNotFoundError

Status = Literal["pending", "recommended", "rejected", "interested", "expired"]
Actor = Literal["recommender", "user", "expiry"]

ALLOWED_TRANSITIONS: dict[tuple[str, str], str] = {
    ("pending", "recommended"): "recommender",
    ("pending", "rejected"): "recommender",
    ("recommended", "interested"): "user",
    ("recommended", "rejected"): "user",
    # User-explicit revive: a previously-rejected URL re-submitted via
    # `submit_url` with `revive_rejected=True` returns to `pending`
    # so the recommender re-evaluates it with whatever signals are
    # now available (e.g., a backfilled title). Driven by `user` because
    # the operator's explicit re-submit is the source of intent; the
    # recommender never produces this edge on its own.
    ("rejected", "pending"): "user",
    # Periodic expiry sweep — the sole writer of this edge by construction
    # of the allow-table (REQ-105). The sweep job in
    # `scheduler/expiry.py` is the only caller; the uniqueness is what
    # makes the forensic recipe in `store/audit.py` identify the writer
    # from the state-pair alone.
    ("pending", "expired"): "expiry",
    # User revive of expired (REQ-300): symmetric with `rejected → pending`.
    # The transition clears the four interpretation columns so re-judgement
    # starts from scratch under current policy (REQ-103).
    ("expired", "pending"): "user",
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
    # `rejected → pending` (the revive edge) MUST clear the prior
    # `reject_reason` / `reject_note` columns: the rejection they
    # describe has been undone, and leaving them populated would mislead
    # any UI / API reader who sees `status="pending"` alongside a stale
    # reject reason. `recommend_category` is preserved — if the row had
    # previously been recommended (the `recommended → rejected` by user
    # path), that recommendation signal stays meaningful after revive.
    clear_reject_signals = from_status == "rejected" and to_state == "pending"
    # `expired → pending` (user revive) clears the four interpretation columns
    # (REQ-103). The row is going back through the recommender pipeline; any
    # judgement attached to the previous shelf-life is no longer applicable.
    clear_interpretation_signals = from_status == "expired" and to_state == "pending"
    # actor is enforced at the state-machine edge via ALLOWED_TRANSITIONS;
    # not persisted to a parallel log (REQ-1507).
    store.transition_status(
        article_id,
        from_status,
        to_state,
        summary=summary,
        recommend_category=recommend_category,
        reject_reason=reject_reason,
        reject_note=reject_note,
        clear_reject_signals=clear_reject_signals,
        clear_interpretation_signals=clear_interpretation_signals,
    )
    # PAT-702: any transition that adds to or removes from the `interested`
    # cohort must invalidate the cached centroid. The "remove" arm has no
    # live edge today (PRD §5.3) but the guard belongs in the invalidation
    # logic, not in an assumption about which edges exist.
    if to_state == "interested" or from_status == "interested":
        components.invalidate_centroid_cache()
