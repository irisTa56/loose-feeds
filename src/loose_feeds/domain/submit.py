import logging
import sqlite3
import time
from dataclasses import dataclass
from urllib.parse import urlsplit

import httpx

from loose_feeds.config.sites import load_sites
from loose_feeds.domain.components import Components
from loose_feeds.domain.state_machine import (
    IllegalTransitionError,
    transition,
)
from loose_feeds.domain.url import canonicalize
from loose_feeds.ingest.browser import (
    BrowserFetchError,
    fetch_and_extract_via_browser,
)
from loose_feeds.ingest.extract import fetch_and_extract
from loose_feeds.ingest.pipeline import article_id_for
from loose_feeds.store.sqlite import StaleStateError

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class SubmitResult:
    article_id: str
    canonical_url: str
    created: bool
    # True iff this call transitioned a previously-`rejected` row back to
    # `pending` via the `revive_rejected=True` opt-in. Distinct from
    # `created` (which means a *new* row was inserted): a revive returns
    # `created=False, revived=True`, a no-op against pending /
    # recommended / interested returns `created=False, revived=False`,
    # and a fresh insert returns `created=True, revived=False`.
    revived: bool = False


class SubmitError(Exception):
    """Raised when content cannot be fetched / embedded for submission."""


class SubmitRejectedError(SubmitError):
    """Raised when an existing row for the same canonical URL is `rejected`
    and the caller did not opt into revival.

    The submit-as-revive contract: a user pasting a URL is the strongest
    available signal of "this is on-domain" (PAT-002 untrusted-paste
    semantics intersect with explicit user intent here). Silently
    swallowing a re-submit of a rejected URL would discard that signal;
    refusing with a distinct error gives the caller a chance to opt in
    via `revive_rejected=True`.

    The exception carries `article_id` and `reject_reason` so the
    boundary layers (HTTP 409 body, HTMX confirm prompt) can render the
    prior rejection context without a second round-trip.
    """

    def __init__(self, article_id: str, reject_reason: str | None) -> None:
        super().__init__(
            f"article {article_id!r} exists with status='rejected' "
            f"(reject_reason={reject_reason!r}); pass revive_rejected=True to revive"
        )
        self.article_id = article_id
        self.reject_reason = reject_reason


class SubmitExpiredError(SubmitError):
    """Raised when an existing row for the same canonical URL is `expired`
    and the caller did not opt into revival.

    Symmetric with `SubmitRejectedError` (REQ-300). Carries `article_id`
    and `expired_at` (sourced from `existing.updated_at`; the precise
    moment is recoverable from `articles_audit`) so the boundary layers
    can render the prior expiry context.
    """

    def __init__(self, article_id: str, expired_at: int | None) -> None:
        super().__init__(
            f"article {article_id!r} exists with status='expired' "
            f"(expired_at={expired_at!r}); pass revive_expired=True to revive"
        )
        self.article_id = article_id
        self.expired_at = expired_at


class SubmitExcludedError(SubmitError):
    """Raised when the URL's canonical form is in `excluded_urls` (REQ-410).

    Distinct from a transient fetch/embed failure: the operator explicitly
    marked this URL as excluded, so overriding requires explicit Unexclude.
    HTTP maps to 409; MCP raises `ValueError`.
    """


class SubmitInvalidURLError(SubmitError):
    """Raised when the input URL is not a usable http(s) URL.

    Only the FastAPI JSON route pre-validates via pydantic `HttpUrl`; the
    HTMX form route and the MCP `submit_url` tool both accept a bare
    `str`. Routing the shape check through `submit_url` itself keeps the
    contract honored regardless of the caller (PAT-002 — submit semantics
    belong in the domain function, not at each boundary). Distinct
    `SubmitError` subclass so boundaries can map shape errors to a
    different code / message than transient fetch failures.
    """


def _validate_url_shape(url: str) -> None:
    """Reject inputs that are not http(s) URLs with a hostname.

    Mirrors the constraints pydantic's `HttpUrl` enforces at the API
    boundary, so the MCP and HTMX entry points get the same guarantee.
    """
    parts = urlsplit(url.strip())
    if parts.scheme not in ("http", "https"):
        raise SubmitInvalidURLError(f"invalid URL (scheme must be http or https): {url}")
    if not parts.hostname:
        raise SubmitInvalidURLError(f"invalid URL (missing host): {url}")


def _attempt_revive(components: Components, article_id: str, canonical_url: str) -> SubmitResult:
    """Drive the `rejected → pending` revive edge with race-tolerant semantics.

    The race surface is "two callers both observe `status="rejected"` and
    each call `state_machine.transition(..., "pending", "user")`":

    - First call wins, transitions the row to `pending`.
    - Second call's `transition()` re-reads the row at the now-current
      status and either:
      - finds `pending` → raises `IllegalTransitionError(pending, pending, user)`
        because there is no `pending → pending` edge;
      - finds something else (recommender re-rejected, user marked
        recommended → rejected concurrently, etc.) → raises
        `IllegalTransitionError(<other>, pending, user)`.
    - `StaleStateError` is the writer-level analogue when the row
      changes between `state_machine.transition`'s read and
      `transition_status`'s guarded UPDATE.

    User intent on revive is "I want this row to be in `pending`". If a
    concurrent winner already produced that state, the user's intent is
    satisfied — return idempotent success (`revived=False` because the
    edge was not driven by this call). If the row landed in any other
    status, the user's intent is no longer reachable from here and the
    boundary should surface that as a 409-class error; we raise
    `SubmitRejectedError` if the row is rejected again,
    `SubmitExpiredError` if it landed in `expired` (parallel revive path
    race), otherwise a generic `SubmitError` for `recommended` /
    `interested` (`SubmitError` family is the boundary-layer contract;
    HTTP maps to 502 / MCP to `ValueError`).

    Cross-flag race asymmetry (review C2): the caller's opt-in
    (`revive_rejected` vs `revive_expired`) is intentionally NOT threaded
    into the helper. If a `revive_rejected=True` call races into a row
    that flipped to `expired`, the helper raises `SubmitExpiredError` —
    asking the caller to re-confirm intent under the new flag — rather
    than silently treating "user opted into rejected-revival" as also
    consenting to "expired-revival". The symmetric case (a
    `revive_expired=True` call racing into `rejected`) raises
    `SubmitRejectedError` for the same reason. This is fail-safe: the
    boundary error names the new from-state explicitly so the caller
    decides whether to retry with the matching flag, instead of having
    a stale opt-in carry through a state transition the user did not
    see.
    """
    try:
        transition(components, article_id, "pending", "user")
    except (IllegalTransitionError, StaleStateError) as exc:
        # Re-read; the meaning of "what happened" depends on the row's
        # current status, not on which exception class fired.
        now = components.meta.get_article(article_id)
        if now is None:
            # Article concurrently deleted (only `delete_pending_article`
            # does this and it requires `status="pending"` — possible if
            # another caller revived then deleted). Raise generic; the
            # row is gone.
            raise SubmitError(f"article {article_id!r} concurrently deleted during revive") from exc
        if now.status == "pending":
            return SubmitResult(
                article_id=article_id,
                canonical_url=canonical_url,
                created=False,
                revived=False,
            )
        if now.status == "rejected":
            # Race outcome: someone revived then the recommender re-rejected.
            # Surface as the same boundary signal as a fresh revive refusal
            # so the caller can decide whether to retry with `revive_rejected`.
            raise SubmitRejectedError(article_id, now.reject_reason) from exc
        if now.status == "expired":
            # Race outcome on the parallel expired-revive path: a sweep
            # re-stamped the row between this revive's read and write.
            raise SubmitExpiredError(article_id, now.updated_at) from exc
        # `recommended` / `interested`: row moved past `pending` between
        # our read and write. The user's revive intent is structurally
        # stale at this point.
        raise SubmitError(
            f"article {article_id!r} concurrently transitioned to {now.status!r}; "
            "revive intent no longer applicable"
        ) from exc
    return SubmitResult(
        article_id=article_id,
        canonical_url=canonical_url,
        created=False,
        revived=True,
    )


def _matched_site_requires_browser(url: str, components: Components) -> bool:
    """Look up the registered site (if any) for *url* and report its flag.

    REQ-910 / TASK-917: submit accepts arbitrary URLs (PAT-002), so a
    paste with no matching `sites.toml` row continues through the httpx
    path. Spinning up Playwright for every untrusted paste would defeat
    NFR-901 — only URLs whose host matches a flagged registered site go
    through the browser. Host match is exact + case-insensitive: a
    submit for `https://EXAMPLE.com/a` against a registered `example.com`
    site uses the browser path.

    `sites.toml` is re-read on every submit call by design — the file
    is rewritten by `add_site` / `delete_site`, and the submit path must
    pick up changes within the same process lifetime without a restart.
    Cost is one small TOML parse; submit is not on a hot path.
    """
    if components.sites_toml_path is None:
        return False
    host = (urlsplit(url).hostname or "").lower()
    if not host:
        return False
    for site in load_sites(components.sites_toml_path):
        for site_url in (site.feed_url, site.index_url):
            if not site_url:
                continue
            if (urlsplit(site_url).hostname or "").lower() == host:
                return site.requires_browser
    return False


# TODO(RISK-005): SSRF surface (httpx path only). `url` reaches httpx with
# no allow/deny list, so a caller on the loopback bind can still reach
# other localhost services (Redis, internal admin UIs, cloud metadata at
# 169.254.169.254). The browser dispatch path picked up via
# `_matched_site_requires_browser` is already protected by the
# `ingest/browser.py` allowlist (REQ-913); only the httpx fallback below
# is unguarded.
async def submit_url(
    url: str,
    components: Components,
    *,
    source_hint: str | None = None,
    http_timeout_sec: float = 30.0,
    revive_rejected: bool = False,
    revive_expired: bool = False,
) -> SubmitResult:
    """Synchronously fetch, embed, and persist a URL with status="pending"
    so user-submitted URLs flow through the same recommender pass as
    RSS-ingested ones (PAT-002). Re-submitting a known URL is a no-op that
    returns the existing article id — *except* when the existing row is
    `rejected`, in which case the call either raises `SubmitRejectedError`
    (default) or transitions the row back to `pending` via the
    state-machine revive edge if the caller passed `revive_rejected=True`.

    `revive_rejected` is opt-in by design: a user pasting a URL is a strong
    "on-domain" signal, but the implementing caller MUST explicitly consent
    to undoing a prior rejection — silent revival would mask the user's
    intent at the boundary layer and make accidental URL pastes destructive.

    `http_timeout_sec` is only consulted on the browser-dispatch branch
    (TASK-917). The httpx branch reads the timeout from `components.http_client`
    which is configured by the caller; defaulting to 30.0 matches the
    `AppSettings.http_timeout_sec` default so a caller that forgets to
    thread it does not silently shorten the browser-side budget.

    **Submit boundary contract**: every failure mode raises a
    `SubmitError` subclass (or its `SubmitInvalidURLError` /
    `SubmitExcludedError` / `SubmitRejectedError` siblings). State-machine
    races on the revive edge are caught here rather than allowed to leak
    out as `IllegalTransitionError` / `StaleStateError` — the boundary
    layers (HTTP / MCP / HTMX) all map `SubmitError` family to their
    structured errors, so leaking a state-machine exception would turn
    a concurrent revive into an HTTP 500 instead of a clean idempotent
    success or a structured 409. The `excluded > rejected` precedence
    on already-existing rows is deliberate: `excluded_urls` is the
    operator's "never touch this URL" decision and overrides revive
    intent. To revive an excluded-and-rejected URL the operator must
    unexclude first.
    """
    _validate_url_shape(url)
    canon = canonicalize(url)
    if components.meta.is_excluded(canon):
        # REQ-410: refuse before any HTTP / embed work so an excluded URL
        # cannot sneak in via the submit path. Distinct from `SubmitError`
        # so the boundary layers can map this to a different status.
        # Note: excluded supersedes rejected — if a row is both excluded
        # and has an article in `rejected` (operator excluded after
        # rejection via the failures UI), this branch fires and the
        # caller cannot reach the revive path. Pinned by
        # `test_submit_url_excluded_supersedes_rejected_revive`.
        raise SubmitExcludedError(f"URL is excluded: {url}")
    existing = components.meta.get_by_canonical_url(canon)
    if existing is not None:
        # REQ-403 stale-row hygiene: a URL that previously failed but landed
        # via some other path (different feed, manual submit) should not
        # leave a `failed_entries` row alive indefinitely.
        components.meta.clear_failure(canon)
        if existing.status == "rejected":
            # Revive edge or refuse. No body re-fetch / re-embed needed —
            # the existing row already has its body in LanceDB; revival
            # is purely a state-machine event.
            if not revive_rejected:
                raise SubmitRejectedError(existing.id, existing.reject_reason)
            return _attempt_revive(components, existing.id, canon)
        if existing.status == "expired":
            # Parallel to the rejected branch (REQ-300..REQ-302). The
            # `expired → pending` state-machine edge clears the four
            # interpretation columns inside the same UPDATE (REQ-103).
            if not revive_expired:
                raise SubmitExpiredError(existing.id, existing.updated_at)
            return _attempt_revive(components, existing.id, canon)
        # `pending` / `recommended` / `interested`: re-submit is a no-op
        # — the user's prior decision is preserved, and overwriting it
        # silently would be more surprising than the silent noop.
        return SubmitResult(article_id=existing.id, canonical_url=canon, created=False)

    # REQ-910: dispatch on the matched site's `requires_browser` flag.
    # Unmatched URLs continue through httpx (PAT-002 untrusted-paste
    # case). The two transports map their failure shape to `SubmitError`
    # identically — `BrowserFetchError` is the browser-side analog of
    # `httpx.HTTPError` and is wrapped the same way.
    use_browser = _matched_site_requires_browser(url, components)
    if use_browser:
        try:
            extracted = await fetch_and_extract_via_browser(
                url,
                components=components,
                http_timeout_sec=http_timeout_sec,
            )
        except BrowserFetchError as exc:
            raise SubmitError(f"browser fetch failed for {url}") from exc
    else:
        try:
            extracted = await fetch_and_extract(url, client=components.http_client)
        except httpx.HTTPError as exc:
            raise SubmitError(f"fetch failed for {url}") from exc
    # REQ-1404: emptiness check runs on the body, not the title — a row
    # with a usable body but no extractable title still inserts (with
    # `title=None`); an empty body always rejects, even when a title was
    # available.
    if not extracted.text.strip():
        raise SubmitError(f"no extractable content at {url}")

    try:
        [vec] = components.embedder.embed([extracted.text])
    except Exception as exc:  # noqa: BLE001
        raise SubmitError(f"embed failed for {url}") from exc

    aid = article_id_for(canon)
    fetched_at = int(time.time())
    # Failure-mode note (RISK-101): SQLite is written first, so a crash
    # between the two writes leaves a SQLite row with no LanceDB row. The
    # IntegrityError branch below returns the winner's id without confirming
    # the winner's body has landed in LanceDB — same orphan window as the
    # ingest pipeline, surface moved from SQLite NULL content to a missing
    # LanceDB row.
    try:
        components.meta.insert_article(
            id=aid,
            canonical_url=canon,
            status="pending",
            source_id=source_hint,
            title=extracted.title,
            fetched_at=fetched_at,
        )
    except sqlite3.IntegrityError:
        # Concurrent submit of the same canonical URL landed first. The prior
        # winner intends to upsert the vector next; if it died between the
        # SQLite insert and the LanceDB upsert (RISK-101 orphan window), the
        # startup orphan check repairs. Returning the winner's id here is
        # consistent with the contract: SQLite is authoritative for article
        # existence; LanceDB-side body availability can be degraded.
        existing = components.meta.get_by_canonical_url(canon)
        if existing is not None:
            # REQ-403: race-loser path is just as stale-row-sensitive as the
            # early-existing path above — clear before returning.
            components.meta.clear_failure(canon)
            return SubmitResult(article_id=existing.id, canonical_url=canon, created=False)
        raise

    components.vector.upsert(aid, vec, fetched_at, content=extracted.text)
    # REQ-403: a user-submitted URL that previously failed during scheduled
    # ingest must escape its prior failure record. Caller-side clear; do not
    # encapsulate inside `insert_article` (the IntegrityError race path would
    # abort a colocated DELETE).
    components.meta.clear_failure(canon)
    return SubmitResult(article_id=aid, canonical_url=canon, created=True)
