"""Tests for the expiry sweep, state-machine widening, and interpretation domain.

Covers REQ-100..REQ-107, REQ-300..REQ-303, REQ-103, RISK-001/002, and the
audit-recipe pairs in REQ-400.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest

from loose_feeds.domain.components import Components
from loose_feeds.domain.interpretation import set_interpretation
from loose_feeds.domain.quality import (
    INTERPRETATION_SUMMARY_MAX_LEN,
    InterpretationValidationError,
)
from loose_feeds.domain.state_machine import (
    ALLOWED_TRANSITIONS,
    IllegalTransitionError,
    transition,
)
from loose_feeds.domain.submit import (
    SubmitExpiredError,
    submit_url,
)
from loose_feeds.scheduler.expiry import make_expiry_job
from loose_feeds.store.migrations import LANCE_DIRNAME, SQLITE_FILENAME, run_migrations
from loose_feeds.store.sqlite import MetadataStore
from loose_feeds.store.vector import LanceVectorStore
from tests.conftest import FakeEmbedder


@pytest.fixture
def components(tmp_path: Path) -> Iterator[Components]:
    run_migrations(tmp_path, dim=FakeEmbedder.dim)
    meta = MetadataStore(tmp_path / SQLITE_FILENAME)
    vector = LanceVectorStore(tmp_path / LANCE_DIRNAME, dim=FakeEmbedder.dim)
    http_client = httpx.AsyncClient()
    c = Components(meta=meta, vector=vector, embedder=FakeEmbedder(), http_client=http_client)
    try:
        yield c
    finally:
        asyncio.run(http_client.aclose())
        meta.close()
        vector.close()


def _seed_pending(components: Components, aid: str, url: str) -> None:
    components.meta.insert_article(id=aid, canonical_url=url, status="pending", title="t")
    [vec] = components.embedder.embed([url])
    components.vector.upsert(aid, vec, int(time.time()), content="body")


# --- state-machine widening (REQ-100..REQ-103) ----------------------------


def test_allowed_transitions_has_expiry_and_revive_edges() -> None:
    assert ALLOWED_TRANSITIONS[("pending", "expired")] == "expiry"
    assert ALLOWED_TRANSITIONS[("expired", "pending")] == "user"


def test_expired_to_pending_revive_clears_interpretation_columns(
    components,
) -> None:
    """REQ-103: revive clears the four interpretation columns."""
    aid = "a" * 32
    _seed_pending(components, aid, "https://t/a")
    components.meta.set_interpretation(
        aid,
        interpretation_summary="s",
        quality="concrete",
        shelf_life_days=0,
        interpreted_at=int(time.time()) - 100,
    )
    transition(components, aid, "expired", "expiry")
    article = components.meta.get_article(aid)
    assert article is not None and article.status == "expired"
    assert article.interpretation_summary == "s"  # preserved on expiry
    transition(components, aid, "pending", "user")
    article = components.meta.get_article(aid)
    assert article is not None and article.status == "pending"
    assert article.interpretation_summary is None
    assert article.quality is None
    assert article.shelf_life_days is None
    assert article.interpreted_at is None


# --- expiry sweep (REQ-104..REQ-107, RISK-001) -----------------------------


async def test_expiry_sweep_transitions_only_matching_rows(components) -> None:
    now = int(time.time())
    # match: judged-finite past deadline.
    aid0 = "0" * 32
    _seed_pending(components, aid0, "https://t/0")
    components.meta.set_interpretation(
        aid0,
        interpretation_summary="s",
        quality="concrete",
        shelf_life_days=0,
        interpreted_at=now - 100,
    )
    # non-match: unjudged.
    aid1 = "1" * 32
    _seed_pending(components, aid1, "https://t/1")
    # non-match: evergreen.
    aid2 = "2" * 32
    _seed_pending(components, aid2, "https://t/2")
    components.meta.set_interpretation(
        aid2,
        interpretation_summary="s",
        quality="concrete",
        shelf_life_days=None,
        interpreted_at=now - 100,
    )
    job = make_expiry_job(components)
    await job()
    assert components.meta.get_article(aid0).status == "expired"
    assert components.meta.get_article(aid1).status == "pending"
    assert components.meta.get_article(aid2).status == "pending"


# --- domain validation (REQ-017) -----------------------------------------


def test_set_interpretation_rejects_blank_summary(components) -> None:
    aid = "a" * 32
    _seed_pending(components, aid, "https://t/a")
    with pytest.raises(InterpretationValidationError):
        set_interpretation(
            components,
            aid,
            interpretation_summary="   ",
            quality="concrete",
            shelf_life_days=None,
        )


def test_set_interpretation_rejects_over_length_summary(components) -> None:
    aid = "a" * 32
    _seed_pending(components, aid, "https://t/a")
    with pytest.raises(InterpretationValidationError):
        set_interpretation(
            components,
            aid,
            interpretation_summary="x" * (INTERPRETATION_SUMMARY_MAX_LEN + 1),
            quality="concrete",
            shelf_life_days=None,
        )


def test_set_interpretation_rejects_negative_shelf_life(components) -> None:
    aid = "a" * 32
    _seed_pending(components, aid, "https://t/a")
    with pytest.raises(InterpretationValidationError):
        set_interpretation(
            components,
            aid,
            interpretation_summary="s",
            quality="concrete",
            shelf_life_days=-2,
        )


def test_set_interpretation_rejects_invalid_quality(components) -> None:
    aid = "a" * 32
    _seed_pending(components, aid, "https://t/a")
    with pytest.raises(InterpretationValidationError):
        set_interpretation(
            components,
            aid,
            interpretation_summary="s",
            quality="bogus",
            shelf_life_days=None,  # type: ignore[arg-type]
        )


# --- submit revive of expired (REQ-300..REQ-302) -------------------------


async def test_submit_expired_without_revive_raises(components) -> None:
    aid = "a" * 32
    _seed_pending(components, aid, "https://example.com/a")
    components.meta.set_interpretation(
        aid,
        interpretation_summary="s",
        quality="concrete",
        shelf_life_days=0,
        interpreted_at=int(time.time()) - 100,
    )
    transition(components, aid, "expired", "expiry")
    with pytest.raises(SubmitExpiredError):
        await submit_url("https://example.com/a", components)


async def test_submit_expired_with_revive_transitions_to_pending(components) -> None:
    aid = "a" * 32
    _seed_pending(components, aid, "https://example.com/a")
    components.meta.set_interpretation(
        aid,
        interpretation_summary="s",
        quality="concrete",
        shelf_life_days=0,
        interpreted_at=int(time.time()) - 100,
    )
    transition(components, aid, "expired", "expiry")
    result = await submit_url("https://example.com/a", components, revive_expired=True)
    assert result.revived is True
    article = components.meta.get_article(aid)
    assert article is not None and article.status == "pending"
    # REQ-103: clear interpretation on revive.
    assert article.interpretation_summary is None


async def test_submit_excluded_supersedes_expired(components) -> None:
    """REQ-302: excluded > expired precedence."""
    aid = "a" * 32
    _seed_pending(components, aid, "https://example.com/a")
    components.meta.set_interpretation(
        aid,
        interpretation_summary="s",
        quality="concrete",
        shelf_life_days=0,
        interpreted_at=int(time.time()) - 100,
    )
    transition(components, aid, "expired", "expiry")
    components.meta.add_exclusion("https://example.com/a", "operator")
    from loose_feeds.domain.submit import SubmitExcludedError

    with pytest.raises(SubmitExcludedError):
        await submit_url("https://example.com/a", components, revive_expired=True)


# --- illegal-transition guard --------------------------------------------


def test_pending_to_expired_by_non_expiry_actor_is_illegal(components) -> None:
    aid = "a" * 32
    _seed_pending(components, aid, "https://t/a")
    with pytest.raises(IllegalTransitionError):
        transition(components, aid, "expired", "user")


# --- TASK-609 exhaustive sweep negatives ---------------------------------


async def test_expiry_sweep_leaves_recommended_past_deadline_untouched(
    components: Components,
) -> None:
    """A row that was judged-finite as pending and then transitioned to
    `recommended` BEFORE the sweep tick must not be expired by the sweep
    (status='pending' guard in `list_expiry_candidates`)."""
    aid = "a" * 32
    _seed_pending(components, aid, "https://t/a")
    components.meta.set_interpretation(
        aid,
        interpretation_summary="s",
        quality="concrete",
        shelf_life_days=0,
        interpreted_at=int(time.time()) - 100,
    )
    transition(components, aid, "recommended", "recommender")
    job = make_expiry_job(components)
    await job()
    article = components.meta.get_article(aid)
    assert article is not None and article.status == "recommended"


# --- TASK-610 stale-state tolerance --------------------------------------


async def test_expiry_sweep_tolerates_concurrent_transition(
    components: Components, monkeypatch: pytest.MonkeyPatch
) -> None:
    """RISK-002: a row that leaves `pending` between `list_expiry_candidates`
    and the `transition` UPDATE is observed via `StaleStateError`. The sweep
    logs and continues — it MUST NOT raise out of the job."""
    aid0 = "0" * 32
    aid1 = "1" * 32
    for aid in (aid0, aid1):
        _seed_pending(components, aid, f"https://t/{aid}")
        components.meta.set_interpretation(
            aid,
            interpretation_summary="s",
            quality="concrete",
            shelf_life_days=0,
            interpreted_at=int(time.time()) - 100,
        )

    # Inject a race: pluck `aid0` out of `pending` after the sweep's SELECT
    # but before its `transition`. We do this by monkeypatching
    # `state_machine.transition` to flip the status to `recommended` on the
    # first call (which targets `aid0`) before delegating to the real
    # implementation — `transition` will then see the wrong from-state and
    # raise `StaleStateError` from inside the guarded UPDATE.
    from loose_feeds.domain import state_machine

    real_transition = state_machine.transition
    called: list[str] = []

    def racing_transition(comps, article_id, *args, **kwargs):  # type: ignore[no-untyped-def]
        called.append(article_id)
        if article_id == aid0:
            # Flip the row out from under the sweep's snapshot.
            comps.meta.conn.execute(
                "UPDATE articles SET status='recommended' WHERE id = ?", (aid0,)
            )
            comps.meta.conn.commit()
        return real_transition(comps, article_id, *args, **kwargs)

    monkeypatch.setattr("loose_feeds.scheduler.expiry.transition", racing_transition)

    job = make_expiry_job(components)
    await job()  # must not raise
    # `aid0` survived under `recommended`; `aid1` transitioned to `expired`.
    assert components.meta.get_article(aid0).status == "recommended"
    assert components.meta.get_article(aid1).status == "expired"
    assert called == [aid0, aid1]


# --- TASK-606b deadline shift on re-judgement ----------------------------


async def test_rejudgement_shifts_expiry_deadline(components: Components) -> None:
    """RISK-003: re-judging an already-judged pending row with a longer
    `shelf_life_days` removes it from `list_expiry_candidates`; a shorter
    `shelf_life_days` brings a previously-out-of-window row into the
    candidate set."""
    now = int(time.time())
    aid = "a" * 32
    _seed_pending(components, aid, "https://t/a")
    # Initial: judged-finite with deadline already past.
    components.meta.set_interpretation(
        aid,
        interpretation_summary="s1",
        quality="concrete",
        shelf_life_days=0,
        interpreted_at=now - 100,
    )
    assert {a.id for a in components.meta.list_expiry_candidates(now)} == {aid}

    # Re-judge with a long shelf life that pushes the deadline well into
    # the future. Row leaves the candidate set without ever being swept.
    components.meta.set_interpretation(
        aid,
        interpretation_summary="s2",
        quality="systematic",
        shelf_life_days=365,
        interpreted_at=now,
    )
    assert components.meta.list_expiry_candidates(now) == []

    # Now re-judge to a tighter window so the deadline lapses immediately
    # against `now`. Row re-enters the candidate set.
    components.meta.set_interpretation(
        aid,
        interpretation_summary="s3",
        quality="surface",
        shelf_life_days=0,
        interpreted_at=now - 1,
    )
    assert {a.id for a in components.meta.list_expiry_candidates(now)} == {aid}


# --- TASK-621 end-to-end audit chain -------------------------------------


def test_audit_chain_for_insert_judge_expire_revive(components: Components) -> None:
    """PAT-1500 mechanical coverage: the four-step lifecycle (insert →
    set_interpretation → expire → revive) yields four `articles_audit`
    rows whose state-pairs match the REQ-400 forensic recipe in order."""
    aid = "a" * 32
    now = int(time.time())
    # Step 1: insert (pending).
    components.meta.insert_article(id=aid, canonical_url="https://t/a", status="pending", title="t")
    # Step 2: judge.
    components.meta.set_interpretation(
        aid,
        interpretation_summary="s",
        quality="concrete",
        shelf_life_days=0,
        interpreted_at=now - 100,
    )
    # Step 3: expire via sweep edge.
    transition(components, aid, "expired", "expiry")
    # Step 4: user revive.
    transition(components, aid, "pending", "user")

    rows = components.meta.conn.execute(
        "SELECT op, old_row, new_row FROM articles_audit WHERE article_id = ? ORDER BY id ASC",
        (aid,),
    ).fetchall()
    assert len(rows) == 4

    import json

    # Row 1: INSERT, pending — full-snapshot shape (REQ-004).
    assert rows[0]["op"] == "INSERT"
    new_row_1 = json.loads(rows[0]["new_row"])
    assert new_row_1["status"] == "pending"
    assert new_row_1["interpreted_at"] is None

    # Row 2: UPDATE — interpretation setter (status unchanged → absent in
    # diff; interpreted_at advances from NULL to non-NULL → present on both
    # sides). REQ-400 recipe match.
    assert rows[1]["op"] == "UPDATE"
    old_row_2 = json.loads(rows[1]["old_row"])
    new_row_2 = json.loads(rows[1]["new_row"])
    assert "status" not in old_row_2 and "status" not in new_row_2
    assert old_row_2["interpreted_at"] is None
    assert new_row_2["interpreted_at"] is not None

    # Row 3: UPDATE — expiry sweep (pending → expired); status changed so
    # both sides carry the status key.
    assert rows[2]["op"] == "UPDATE"
    old_row_3 = json.loads(rows[2]["old_row"])
    new_row_3 = json.loads(rows[2]["new_row"])
    assert old_row_3["status"] == "pending"
    assert new_row_3["status"] == "expired"

    # Row 4: UPDATE — user revive of expired (expired → pending, all four
    # interpretation columns cleared from set values to NULL → present in
    # diff with new values being None).
    assert rows[3]["op"] == "UPDATE"
    old_row_4 = json.loads(rows[3]["old_row"])
    new_row_4 = json.loads(rows[3]["new_row"])
    assert old_row_4["status"] == "expired"
    assert new_row_4["status"] == "pending"
    for col in (
        "interpretation_summary",
        "quality",
        "shelf_life_days",
        "interpreted_at",
    ):
        assert new_row_4[col] is None, f"revive failed to clear {col}"


# --- TASK-613 submit race -------------------------------------------------


async def test_submit_revive_expired_race(components: Components) -> None:
    """Two callers attempt `submit_url(revive_expired=True)` for the same
    canonical URL. `_attempt_revive` survives the race: one observes
    `revived=True`; the other observes idempotent success with
    `revived=False` (it re-reads the row, sees `pending` already, returns).
    """
    aid = "a" * 32
    url = "https://example.com/a"
    _seed_pending(components, aid, url)
    components.meta.set_interpretation(
        aid,
        interpretation_summary="s",
        quality="concrete",
        shelf_life_days=0,
        interpreted_at=int(time.time()) - 100,
    )
    transition(components, aid, "expired", "expiry")

    # Run two concurrent revive submits.
    a, b = await asyncio.gather(
        submit_url(url, components, revive_expired=True),
        submit_url(url, components, revive_expired=True),
    )
    revived_flags = sorted([a.revived, b.revived])
    assert revived_flags == [False, True], f"expected exactly one winner; got {revived_flags!r}"
    # Both calls return the same row.
    assert a.article_id == b.article_id == aid
    article = components.meta.get_article(aid)
    assert article is not None and article.status == "pending"


# --- TASK-611 Status="expired" round-trip through read surfaces ----------


def test_get_user_history_accepts_expired_and_surfaces_interpretation(
    components: Components,
) -> None:
    """REQ-100 / TASK-309: `get_user_history(status="expired")` accepts the
    widened Literal AND `_history_item` carries the four interpretation
    fields so the expired-row context is preserved for the read surface."""
    from loose_feeds.mcp.server import get_user_history_impl

    aid = "a" * 32
    now = int(time.time())
    _seed_pending(components, aid, "https://t/a")
    components.meta.set_interpretation(
        aid,
        interpretation_summary="hello",
        quality="systematic",
        shelf_life_days=7,
        interpreted_at=now - 100,
    )
    transition(components, aid, "expired", "expiry")

    rows = get_user_history_impl(components, "expired", limit=10)
    assert len(rows) == 1
    item = rows[0]
    assert item["status"] == "expired"
    assert item["interpretation_summary"] == "hello"
    assert item["quality"] == "systematic"
    assert item["shelf_life_days"] == 7
    assert item["interpreted_at"] == now - 100


def test_http_get_articles_accepts_expired_status_query(
    components: Components, tmp_path: Path
) -> None:
    """The HTTP `GET /api/articles?status=expired` route's `Status` Literal
    must round-trip the widened value. This pins the public-schema widening
    (REQ-100: Status is a public schema, narrowing it widens HTTP input)."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from loose_feeds.api.routes_articles import router
    from loose_feeds.api.state import AppState, get_state
    from loose_feeds.config.settings import AppSettings

    aid = "a" * 32
    _seed_pending(components, aid, "https://t/a")
    components.meta.set_interpretation(
        aid,
        interpretation_summary="s",
        quality="concrete",
        shelf_life_days=0,
        interpreted_at=int(time.time()) - 100,
    )
    transition(components, aid, "expired", "expiry")

    app = FastAPI()
    app.include_router(router)
    state = AppState(components=components, settings=AppSettings(_env_file=None))
    app.dependency_overrides[get_state] = lambda: state
    with TestClient(app) as client:
        resp = client.get("/api/articles", params={"status": "expired", "limit": 10})
    assert resp.status_code == 200, resp.text
    payload = resp.json()
    assert [row["id"] for row in payload] == [aid]
    assert payload[0]["status"] == "expired"
