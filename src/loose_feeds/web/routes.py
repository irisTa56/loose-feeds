import html
import time
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import quote

import httpx
from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from pydantic import ValidationError

from loose_feeds.api.sites import NEEDS_JS_MESSAGE, NO_ARTICLE_CLUSTERS_MESSAGE, map_site_error
from loose_feeds.api.state import AppState, get_state
from loose_feeds.api.transitions import apply_transition
from loose_feeds.config.sites import SiteConfig
from loose_feeds.domain.anchors import (
    AnchorExistsError,
    AnchorLimitExceededError,
    AnchorNotFoundError,
    AnchorTextEmptyError,
    create_anchor,
    delete_anchor,
)
from loose_feeds.domain.delete import (
    ArticleNotFoundError,
    OrphanVectorError,
    WrongStatusForDeleteError,
    delete_pending_article,
)
from loose_feeds.domain.discover import (
    DiscoveryError,
    DiscoveryRejection,
    UnreachableURLError,
    discover_site,
)
from loose_feeds.domain.failures import (
    exclude_url,
    list_exclusion_records,
    list_failure_records,
    retry_failure,
    unexclude_url,
)
from loose_feeds.domain.health import compute_health
from loose_feeds.domain.re_extract import (
    ArticleNotFoundError as ReExtractArticleNotFoundError,
)
from loose_feeds.domain.re_extract import (
    BrowserFetchError,
    ReExtractEmptyError,
    re_extract,
)
from loose_feeds.domain.reject_reason import USER_NOT_INTERESTED
from loose_feeds.domain.sites import (
    SiteAlreadyExistsError,
    SiteEntryInput,
    SiteNotFoundError,
    SitePatchInput,
    SitePatchShapeError,
    add_site,
    delete_site,
    list_sites,
    update_site,
)
from loose_feeds.domain.state_machine import Status
from loose_feeds.domain.submit import (
    SubmitError,
    SubmitExcludedError,
    SubmitInvalidURLError,
    SubmitRejectedError,
    submit_url,
)
from loose_feeds.store.sqlite import Anchor, Article

# Resolved relative to this module so the path stays correct under both
# editable installs and wheel installs (templates ship as package data).
_TEMPLATES_DIR = Path(__file__).resolve().parent / "templates"
templates = Jinja2Templates(directory=str(_TEMPLATES_DIR))

router = APIRouter()

# UI button label -> target state. Single source of truth so the template and
# the action handler agree, and adding/removing actions is a one-line edit.
ACTIONS: dict[str, Status] = {
    "interested": "interested",
    "rejected": "rejected",
}

_STATUS_DISPLAY_ORDER: tuple[Status, ...] = (
    "pending",
    "recommended",
    "interested",
    "rejected",
    "expired",
)


@router.get("/", response_class=HTMLResponse)
def index(
    request: Request,
    state: Annotated[AppState, Depends(get_state)],
) -> HTMLResponse:
    articles = state.components.meta.list_by_status("recommended")
    return templates.TemplateResponse(
        request,
        "cards.html",
        {"articles": articles},
    )


@router.post("/ui/articles/{article_id}/{action}")
def ui_action(
    article_id: str,
    action: str,
    state: Annotated[AppState, Depends(get_state)],
) -> Response:
    target = ACTIONS.get(action)
    if target is None:
        raise HTTPException(status_code=404, detail=f"unknown action {action!r}")
    apply_transition(
        state.components,
        article_id,
        target,
        "user",
        reject_reason=USER_NOT_INTERESTED if target == "rejected" else None,
    )
    # HTMX hx-swap="outerHTML" replaces the card with this empty body.
    return Response(status_code=200, content="")


PendingOrder = Literal["asc", "desc"]
# Vocabulary deliberately matches `SiteSort` on /sites for cross-page
# consistency (the operator flagged consistency as a goal). Default is
# `registered_asc` to mirror /sites; the catch-all "(no site)" always
# renders last regardless of this axis.
PendingGroupSort = Literal["registered_asc", "registered_desc", "name_asc"]
_UNGROUPED_LABEL = "(no site)"


@router.get("/pending", response_class=HTMLResponse)
def pending_page(
    request: Request,
    state: Annotated[AppState, Depends(get_state)],
    order: PendingOrder = "desc",
    group_sort: PendingGroupSort = "registered_asc",
    submit_ok: str | None = None,
    submit_error: str | None = None,
    submit_revive_url: str | None = None,
    submit_revive_reason: str | None = None,
) -> HTMLResponse:
    """Operator-facing list of pending articles, grouped by source site (REQ-001/002/003).

    Grouping rule: `source_id` matching a current `site.id` lands the row in
    that site's group; any other value (`None`, or a `submit_url` row's
    free-form `source_hint`, or a row from a site that has since been
    deleted) falls into the catch-all group.

    Two orthogonal sort axes:
    - `order` (REQ-004): row order within each group by `articles.created_at`.
    - `group_sort` (REQ-005): order of the site groups themselves.
      Vocabulary mirrors `SiteSort` on /sites: `registered_asc` (default,
      `sites.toml` order), `registered_desc` (reverse TOML), `name_asc`
      (alphabetical by display name). Empty groups are dropped in every
      case. The catch-all "(no site)" always appears last regardless of
      `group_sort` so its position is stable as the operator flips the
      toggle (it has no comparable "name" for alphabetical ordering and is
      always the lowest-priority bucket).
    """
    rows = state.components.meta.list_by_status("pending")
    if order == "desc":
        rows = list(reversed(rows))
    sites = list_sites(state.components)
    site_name_by_id = {s.id: s.name for s in sites}
    buckets: dict[str, list[Article]] = {s.id: [] for s in sites}
    ungrouped: list[Article] = []
    for r in rows:
        if r.source_id is not None and r.source_id in buckets:
            buckets[r.source_id].append(r)
        else:
            ungrouped.append(r)
    if group_sort == "name_asc":
        # casefold beats lower() for non-ASCII titles; matches the precedent
        # `sites_page` set for its own `name_asc` sort axis.
        ordered_sites = sorted(sites, key=lambda s: s.name.casefold())
    elif group_sort == "registered_desc":
        ordered_sites = list(reversed(sites))
    else:  # registered_asc
        ordered_sites = sites
    # `is_catchall` flag drives the template's `<details>` default-open state
    # for the "(no site)" bucket: that group is the submit_url-noise hot spot
    # operators routinely attack, so collapsing it by default would put a
    # mandatory click on the dominant workflow. Named-site groups stay
    # default-collapsed (the page-wide motivation for `<details>` at all).
    groups: list[tuple[str, list[dict[str, object]], bool]] = []
    for s in ordered_sites:
        site_rows = buckets[s.id]
        if site_rows:
            groups.append((site_name_by_id[s.id], [_pending_entry(a) for a in site_rows], False))
    if ungrouped:
        groups.append((_UNGROUPED_LABEL, [_pending_entry(a) for a in ungrouped], True))
    return templates.TemplateResponse(
        request,
        "pending.html",
        {
            "groups": groups,
            "order": order,
            "group_sort": group_sort,
            "total_count": len(rows),
            "submit_ok": submit_ok,
            "submit_error": submit_error,
            "submit_revive_url": submit_revive_url,
            "submit_revive_reason": submit_revive_reason,
        },
    )


@router.post("/ui/pending/submit")
async def ui_pending_submit(
    state: Annotated[AppState, Depends(get_state)],
    url: Annotated[str, Form()],
    revive_rejected: Annotated[bool, Form()] = False,
) -> RedirectResponse:
    """UI surface for `submit_url` (PAT-002). Mirrors `POST /api/articles`
    for operators working from /pending without a JSON client. Errors
    flow back as query-string flash messages on the redirect target
    (303 to convert POST -> GET) so a refresh after the redirect does
    not re-submit.

    The four `SubmitError` subclasses are mapped to distinct flash
    surfaces that line up with the JSON route's status-code split
    (422 / 409 / 409-revive / 502) so an operator reading the page
    knows whether the fix is on their side (invalid input, excluded
    URL, revive opt-in) or on the network / target site (fetch / embed
    failure).

    `revive_rejected=true` opt-in is the second click of the
    revive-confirm two-step: a fresh submit of a rejected URL surfaces
    `SubmitRejectedError` and routes through `_submit_redirect(revive=...)`
    to render a confirm form; the operator confirms; that confirm form
    posts back here with `revive_rejected=on`.
    """
    try:
        result = await submit_url(
            url,
            state.components,
            source_hint="ui",
            http_timeout_sec=state.settings.http_timeout_sec,
            revive_rejected=revive_rejected,
        )
    except SubmitInvalidURLError as exc:
        return _submit_redirect(error=f"Invalid URL: {exc}")
    except SubmitExcludedError as exc:
        return _submit_redirect(error=f"URL is excluded: {exc}")
    except SubmitRejectedError as exc:
        # Surface a confirm prompt rather than a flat error so the
        # operator can revive in one click. The URL is carried back so
        # the confirm form has it pre-filled — flashing only the error
        # would force the operator to re-paste.
        return _submit_redirect(revive_url=url, revive_reason=exc.reject_reason or "")
    except SubmitError as exc:
        return _submit_redirect(error=f"Submit failed: {exc}")
    if result.revived:
        msg = "Revived back to pending."
    elif result.created:
        msg = "Submitted."
    else:
        msg = "Already in library."
    return _submit_redirect(ok=msg)


def _submit_redirect(
    *,
    ok: str | None = None,
    error: str | None = None,
    revive_url: str | None = None,
    revive_reason: str | None = None,
) -> RedirectResponse:
    """Build the post-submit 303 with one of three flash surfaces.

    Exactly one of (`ok`, `error`, `revive_url`) is expected; the
    revive case carries both `revive_url` and `revive_reason` so the
    template can render the confirm form without a second round-trip.
    """
    if revive_url is not None:
        params = (
            f"submit_revive_url={_quote_flash(revive_url)}"
            f"&submit_revive_reason={_quote_flash(revive_reason or '')}"
        )
        return RedirectResponse(url=f"/pending?{params}", status_code=303)
    key, value = ("submit_ok", ok) if ok is not None else ("submit_error", error or "")
    return RedirectResponse(url=f"/pending?{key}={_quote_flash(value)}", status_code=303)


def _quote_flash(message: str) -> str:
    # `quote` with no safe chars so `&`/`=`/`?` in error text can't smuggle
    # extra query params. The template re-escapes for HTML on render.
    return quote(message, safe="")


def _pending_entry(
    article: Article,
    *,
    content_length: int | None = None,
    error_message: str | None = None,
) -> dict[str, object]:
    return {
        "article": article,
        "created_at_human": _format_ts(article.created_at),
        # TASK-922: surface body length so the re-extract success path
        # has something to render next to the row. `None` on initial
        # render (we don't pay a LanceDB roundtrip per row); the
        # re-extract handler fills it in on the swap-back HTML fragment.
        "content_length": content_length,
        # Inline error from the most recent action against this row
        # (e.g. re-extract failure). `None` on initial render and on
        # the success-path swap-back, so the error block stays out of
        # the DOM unless the operator's last action actually failed.
        # The row keeps its `id="pending-{id}"` and action buttons so
        # the operator can retry without reloading the page.
        "error_message": error_message,
    }


_DEGRADED_ROW_TEMPLATE = (
    '<div class="pending-row {variant_class}" role="status">'
    '<div class="pending-meta">{message_html}</div></div>'
)


def _stale_row(message_html: str) -> str:
    """Inline marker for a no-op delete (404 / 409): operator's view was
    stale. Visually distinct from `_failed_row` so operators do not learn
    to ignore the orange-warning color when it does mean a real partial
    failure."""
    return _DEGRADED_ROW_TEMPLATE.format(
        variant_class="pending-row-stale", message_html=message_html
    )


def _failed_row(message_html: str) -> str:
    """Inline marker for a real partial failure (orphan vector). Reserved
    for genuinely degraded system state — keeps the orange-warning signal
    load-bearing."""
    return _DEGRADED_ROW_TEMPLATE.format(
        variant_class="pending-row-degraded", message_html=message_html
    )


@router.post("/ui/pending/{article_id}/delete", response_class=HTMLResponse)
def ui_pending_delete(
    article_id: str,
    state: Annotated[AppState, Depends(get_state)],
) -> HTMLResponse:
    """Delete a pending article and exclude its URL (REQ-009).

    Every non-success branch returns an HTML fragment (not a JSON detail)
    so the htmx response-targets extension wired on `_pending_row.html`
    can swap it in place of the stale row. Without this, htmx 1.x's
    default skip-swap-on-error would leave the operator's click silently
    no-op'd — exactly the "log-only failure" pattern CLAUDE.md "Error
    handling lifecycle" memory warns against.

    Status codes are preserved (404 / 409 / 200-with-degraded) so the
    response is still semantically correct for non-HTMX callers and for
    test introspection.

    Any dynamic value interpolated into the fragments is passed through
    `html.escape` first. `actual_status` originates from a `TEXT NOT NULL`
    column with no CHECK constraint (see `store/migrations.py`), so a
    tampered DB row could in principle smuggle markup into the response
    body. Adding a schema-level CHECK is a separate concern; defense in
    depth at the formatting site is the cheap correct guard here.
    """
    try:
        delete_pending_article(state.components, article_id)
    except ArticleNotFoundError:
        return HTMLResponse(
            content=_stale_row(
                "Already deleted by another action. Reload the page to refresh the list."
            ),
            status_code=404,
        )
    except WrongStatusForDeleteError as exc:
        return HTMLResponse(
            content=_stale_row(
                f"Reclassified since this page loaded (now "
                f"<code>{html.escape(exc.actual_status)}</code>). "
                "Reload the page to refresh the list."
            ),
            status_code=409,
        )
    except OrphanVectorError as exc:
        # `exc.article_id` is constrained by `validate_article_id` (PAT-004)
        # before it can reach this branch — vector.delete validates and would
        # raise ValueError on a malformed id, which the domain layer wraps
        # but only after the SQLite step which also rejects bad ids. Escaping
        # anyway for symmetry / defense in depth.
        return HTMLResponse(
            content=_failed_row(
                f"Deleted, but vector cleanup failed (article id "
                f"<code>{html.escape(exc.article_id)}</code>). "
                "Reload the page to clear this notice; check server logs to reconcile."
            ),
            status_code=200,
        )
    return HTMLResponse(content="", status_code=200)


def _re_extract_failure_response(
    request: Request,
    article_id: str,
    state: AppState,
    error_message: str,
    status_code: int,
) -> HTMLResponse:
    """Swap-back response that keeps the row identity (id + action buttons).

    The delete-side `_failed_row` template emits a `<div>` with no `id`,
    which is correct there because the article is gone — htmx swaps in
    the orange-warning fragment and the operator reloads to refresh.
    Re-extract is different: the article row still exists, the operator
    will likely want to retry, and the next page reload re-renders it
    anyway. Rendering the same `_pending_row.html` (carrying
    `error_message`) preserves `id="pending-{id}"` and the action
    buttons so a retry click hits the same swap target.

    The `status_code` is preserved (422 / 502) so non-htmx callers and
    test introspection see the semantically correct code; htmx's
    `hx-target-error` configuration on the form swaps the body in
    place regardless of class."""
    article = state.components.meta.get_article(article_id)
    if article is None:
        # Lost the row between the failure and the swap-back render —
        # treat as stale so the operator reloads.
        return HTMLResponse(
            content=_stale_row("Row vanished concurrently. Reload to refresh."),
            status_code=status_code,
        )
    return templates.TemplateResponse(
        request,
        "_pending_row.html",
        {"entry": _pending_entry(article, error_message=error_message)},
        status_code=status_code,
    )


@router.post("/ui/pending/{article_id}/re-extract", response_class=HTMLResponse)
async def ui_pending_re_extract(
    request: Request,
    article_id: str,
    state: Annotated[AppState, Depends(get_state)],
) -> HTMLResponse:
    """Re-extract a pending article and swap the row in place (TASK-922).

    Calls the same `re_extract` domain primitive the JSON route uses
    (PAT-002). Success replaces the row fragment with a fresh
    `_pending_row.html` rendering carrying the new `content_length`;
    failures re-render the same template with an inline error message
    so the row keeps its identity and action buttons (the operator
    can retry without reloading)."""
    try:
        result = await re_extract(
            article_id,
            components=state.components,
            http_timeout_sec=state.settings.http_timeout_sec,
        )
    except ReExtractArticleNotFoundError:
        return HTMLResponse(
            content=_stale_row(
                "Already removed by another action. Reload the page to refresh the list."
            ),
            status_code=404,
        )
    except ReExtractEmptyError:
        return _re_extract_failure_response(
            request,
            article_id,
            state,
            "Re-extract returned no body — likely a JS-rendered page (consider "
            "requires_browser) or a paginated article. Retry or reload.",
            status_code=422,
        )
    except BrowserFetchError as exc:
        return _re_extract_failure_response(
            request,
            article_id,
            state,
            f"Browser fetch failed: {exc}. Retry or check server logs.",
            status_code=502,
        )
    except httpx.HTTPError as exc:
        return _re_extract_failure_response(
            request,
            article_id,
            state,
            f"Fetch failed: {exc}. Retry or check server logs.",
            status_code=502,
        )

    # Success: render the row with the updated content_length so the
    # operator sees the diagnostic immediately. The article row in
    # SQLite is unchanged except for `fetched_at`/`updated_at`, so we
    # re-fetch to pick those up in the template.
    article = state.components.meta.get_article(article_id)
    if article is None:
        # Pathological: re-extract just succeeded against this id. A
        # disappearance here means a concurrent delete; treat as stale.
        return HTMLResponse(
            content=_stale_row(
                "Re-extracted, but the row vanished concurrently. Reload to refresh."
            ),
            status_code=200,
        )
    return templates.TemplateResponse(
        request,
        "_pending_row.html",
        {"entry": _pending_entry(article, content_length=result.content_length)},
    )


SiteSort = Literal["registered_asc", "registered_desc", "name_asc"]


@router.get("/sites", response_class=HTMLResponse)
def sites_page(
    request: Request,
    state: Annotated[AppState, Depends(get_state)],
    sort: SiteSort = "registered_asc",
) -> HTMLResponse:
    # `list_sites` returns sites in `sites.toml` order. Since `add_site`
    # appends and `update_site` rewrites the matching row in place, file
    # order == registration ascending — a contract the sort UX relies on
    # and `test_update_site_preserves_position` pins.
    sites = list_sites(state.components)
    if sort == "registered_desc":
        sites = list(reversed(sites))
    elif sort == "name_asc":
        sites = sorted(sites, key=lambda s: s.name.casefold())
    # REQ-407: count is read-only on page load. Cheap COUNT(*) (index exists)
    # — fine to recompute every render rather than caching.
    # Exclusions count is intentionally NOT surfaced on /sites: an excluded
    # URL is an operator-decided permanent action, not a state the operator
    # needs to be re-notified about. The badge was operator-flagged as noise.
    failures_count = len(list_failure_records(state.components))
    now = int(time.time())
    meta = state.components.meta
    rows = [{"site": s, "health": compute_health(meta.get_feed_state(s.id), now)} for s in sites]
    return templates.TemplateResponse(
        request,
        "sites.html",
        {
            "rows": rows,
            "failures_count": failures_count,
            "sort": sort,
        },
    )


def _format_ts(value: int | None) -> str:
    if value is None:
        return "—"
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(value))


@router.get("/sites/{site_id}/health-detail", response_class=HTMLResponse)
def sites_health_detail(
    site_id: str,
    request: Request,
    state: Annotated[AppState, Depends(get_state)],
) -> HTMLResponse:
    if not any(s.id == site_id for s in list_sites(state.components)):
        raise HTTPException(status_code=404, detail=f"unknown site {site_id!r}")
    feed_state = state.components.meta.get_feed_state(site_id)
    counts = state.components.meta.count_by_status_for_source(site_id)
    return templates.TemplateResponse(
        request,
        "_health_detail.html",
        {
            "site_id": site_id,
            "last_success_at": _format_ts(feed_state.last_success_at if feed_state else None),
            "consecutive_failures": (feed_state.consecutive_failures if feed_state else 0),
            "consecutive_empty_passes": (feed_state.consecutive_empty_passes if feed_state else 0),
            "last_new_article_at": _format_ts(
                feed_state.last_new_article_at if feed_state else None
            ),
            "last_entry_published_at": _format_ts(
                feed_state.last_entry_published_at if feed_state else None
            ),
            "status_counts": [(status, counts.get(status, 0)) for status in _STATUS_DISPLAY_ORDER],
        },
    )


@router.get("/failures", response_class=HTMLResponse)
def failures_page(
    request: Request,
    state: Annotated[AppState, Depends(get_state)],
) -> HTMLResponse:
    return templates.TemplateResponse(
        request,
        "failures.html",
        {
            "failures": list_failure_records(state.components),
            "exclusions": list_exclusion_records(state.components),
        },
    )


@router.post("/ui/failures/retry")
def ui_failure_retry(
    state: Annotated[AppState, Depends(get_state)],
    url: Annotated[str, Form()],
) -> Response:
    retry_failure(url, state.components)
    # Empty body + hx-swap="outerHTML" removes the row from the DOM.
    return Response(status_code=200, content="")


@router.post("/ui/failures/exclude")
def ui_failure_exclude(
    state: Annotated[AppState, Depends(get_state)],
    url: Annotated[str, Form()],
    reason: Annotated[str, Form()],
) -> Response:
    exclude_url(url, reason, state.components)
    # The failure row vanishes from the failures section; the new exclusion
    # appears in the exclusions section on the next /failures page load.
    # Cross-section DOM moves from a single response are awkward in HTMX
    # without out-of-band swap markers — opt for the simpler page-reload UX.
    return Response(status_code=200, content="")


@router.post("/ui/failures/unexclude")
def ui_failure_unexclude(
    state: Annotated[AppState, Depends(get_state)],
    url: Annotated[str, Form()],
) -> Response:
    unexclude_url(url, state.components)
    return Response(status_code=200, content="")


def _render_discover_error(
    request: Request,
    *,
    detail: str,
    status_code: int,
    retry_url: str,
    retryable: bool,
) -> HTMLResponse:
    """Render `_discovery_error.html` with optional Retry-with-browser CTA.

    Single helper for every discover failure fragment. The caller
    decides `retryable` per failure shape — `_retryable_for_exception`
    encodes the generic-exception case; `DiscoveryRejection` branches
    set it explicitly because the rejection shape carries the relevant
    signal (`needs_js` → True, `no_article_clusters` → False) more
    directly than the exception class would.

    Retry CTA visibility additionally requires the request to not have
    been a browser attempt itself — that suppression happens at the
    call site (callers pass `retryable=False` when `use_browser` was
    already True), not here, to keep the helper's signature focused
    on render input rather than dispatch state."""
    return templates.TemplateResponse(
        request,
        "_discovery_error.html",
        {
            "detail": detail,
            "retryable_with_browser": retryable,
            "retry_url": retry_url,
        },
        status_code=status_code,
    )


def _retryable_for_exception(exc: Exception, *, use_browser_attempted: bool) -> bool:
    """Decide whether a `DiscoveryError` shape is retry-worthy.

    `UnreachableURLError` (Cloudflare 403, transient transport
    failures Playwright sometimes pushes through via the rendered
    network stack) is the only generic-exception case where switching
    transport plausibly helps. `UnsafeURLError` and bare `DiscoveryError`
    indicate operator-side issues (private IP, malformed URL) that
    Playwright would refuse identically. Already-attempted browser
    requests suppress the CTA unconditionally to avoid an infinite
    Retry loop."""
    if use_browser_attempted:
        return False
    return isinstance(exc, UnreachableURLError)


@router.post("/ui/sites/discover", response_class=HTMLResponse)
async def ui_sites_discover(
    request: Request,
    state: Annotated[AppState, Depends(get_state)],
    url: Annotated[str, Form()],
    use_browser: Annotated[bool, Form()] = False,
) -> HTMLResponse:
    try:
        result = await discover_site(
            url,
            state.components,
            max_article_age_days=state.settings.max_article_age_days,
            use_browser=use_browser,
            http_timeout_sec=state.settings.http_timeout_sec,
        )
    except DiscoveryRejection as exc:
        # `DiscoveryRejection` subclasses `DiscoveryError`, so without this
        # branch the `_render_discover_error` fallback would map it via
        # `map_site_error` to 502. The JSON API in `api/sites.py` returns
        # 422 for `needs_js`; mirror that here so the HTMX surface conveys
        # the same actionable category (TASK-327). `no_article_clusters`
        # is the operator pointing at the wrong page (top-level menu
        # instead of article list); a browser retry would land in the
        # same cluster analysis and reject identically — CTA suppressed.
        if exc.reason == "needs_js":
            return _render_discover_error(
                request,
                detail=NEEDS_JS_MESSAGE,
                status_code=422,
                retry_url=url,
                retryable=not use_browser,
            )
        if exc.reason == "no_article_clusters":
            return _render_discover_error(
                request,
                detail=NO_ARTICLE_CLUSTERS_MESSAGE,
                status_code=422,
                retry_url=url,
                retryable=False,
            )
        http_exc = map_site_error(exc)
        return _render_discover_error(
            request,
            detail=http_exc.detail,
            status_code=http_exc.status_code,
            retry_url=url,
            retryable=_retryable_for_exception(exc, use_browser_attempted=use_browser),
        )
    except DiscoveryError as exc:
        http_exc = map_site_error(exc)
        return _render_discover_error(
            request,
            detail=http_exc.detail,
            status_code=http_exc.status_code,
            retry_url=url,
            retryable=_retryable_for_exception(exc, use_browser_attempted=use_browser),
        )
    return templates.TemplateResponse(
        request,
        "_candidates.html",
        {"source_url": result.source_url, "candidates": result.candidates},
    )


@router.post("/ui/sites", response_class=HTMLResponse)
def ui_sites_add(
    request: Request,
    state: Annotated[AppState, Depends(get_state)],
    site_id: Annotated[str, Form(alias="id")],
    name: Annotated[str, Form()],
    feed_url: Annotated[str, Form()] = "",
    index_url: Annotated[str, Form()] = "",
    article_url_pattern: Annotated[str, Form()] = "",
) -> HTMLResponse:
    # The form posts either `feed_url` (RSS/Atom candidate) or
    # `index_url` + `article_url_pattern` (scrape candidate); `SiteEntryInput`
    # enforces that exactly one shape is populated.
    try:
        entry = SiteEntryInput(
            id=site_id,
            name=name,
            feed_url=feed_url,
            index_url=index_url,
            article_url_pattern=article_url_pattern,
        )
    except ValidationError as exc:
        # Surface validation errors inline so the operator can correct the
        # editable id / name fields without losing the discovery result.
        return templates.TemplateResponse(
            request,
            "_discovery_error.html",
            {"detail": f"invalid input: {exc.errors()[0]['msg']}"},
            status_code=422,
        )
    try:
        site = add_site(entry, state.components)
    except SiteAlreadyExistsError as exc:
        # Not a discover failure — retry-with-browser would not change a
        # duplicate-id outcome, so we render the same error template
        # without the Retry CTA.
        http_exc = map_site_error(exc)
        return templates.TemplateResponse(
            request,
            "_discovery_error.html",
            {"detail": http_exc.detail, "retryable_with_browser": False, "retry_url": ""},
            status_code=http_exc.status_code,
        )
    health = compute_health(state.components.meta.get_feed_state(site.id), int(time.time()))
    return templates.TemplateResponse(
        request,
        "_site_row.html",
        {"s": site, "health": health},
        status_code=201,
    )


def _anchor_entry(a: Anchor) -> dict[str, object]:
    return {
        "anchor": a,
        "created_at_human": time.strftime("%Y-%m-%d %H:%M", time.localtime(a.created_at)),
    }


def _render_anchors_section(
    request: Request,
    state: AppState,
    *,
    status_code: int = 200,
) -> HTMLResponse:
    """Render the `#anchors-section` fragment shared by GET / POST / DELETE.

    Re-rendering the whole section (rather than appending the new row or
    deleting just the row) keeps the empty-state marker in sync with the
    row count automatically — adding the first anchor removes "No anchors
    yet." and deleting the last anchor restores it, without any
    out-of-band swap juggling. Anchor counts are bounded to dozens
    (ASSUMPTION-702), so the extra `list_anchors()` per mutation is
    negligible.
    """
    anchors = state.components.meta.list_anchors()
    return templates.TemplateResponse(
        request,
        "_anchors_section.html",
        {"anchors": [_anchor_entry(a) for a in anchors]},
        status_code=status_code,
    )


@router.get("/anchors", response_class=HTMLResponse)
def anchors_page(
    request: Request,
    state: Annotated[AppState, Depends(get_state)],
) -> HTMLResponse:
    anchors = state.components.meta.list_anchors()
    return templates.TemplateResponse(
        request,
        "anchors.html",
        {"anchors": [_anchor_entry(a) for a in anchors]},
    )


@router.post("/ui/anchors", response_class=HTMLResponse)
def ui_anchors_add(
    request: Request,
    state: Annotated[AppState, Depends(get_state)],
    text: Annotated[str, Form()],
) -> HTMLResponse:
    try:
        create_anchor(state.components, text)
    except AnchorTextEmptyError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except AnchorLimitExceededError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except AnchorExistsError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return _render_anchors_section(request, state, status_code=201)


@router.delete("/ui/anchors/{anchor_id}", response_class=HTMLResponse)
def ui_anchors_delete(
    anchor_id: int,
    request: Request,
    state: Annotated[AppState, Depends(get_state)],
) -> HTMLResponse:
    try:
        delete_anchor(state.components, anchor_id)
    except AnchorNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return _render_anchors_section(request, state)


def _find_site(state: AppState, site_id: str) -> SiteConfig:
    """Locate a site by id or raise `SiteNotFoundError`.

    Raises the domain exception (not `HTTPException`) so callers route it
    through `map_site_error`, preserving the PAT-002 single-mapping-table
    invariant across every site surface.
    """
    for s in list_sites(state.components):
        if s.id == site_id:
            return s
    raise SiteNotFoundError(f"site {site_id!r} not found")


@router.get("/sites/{site_id}/edit", response_class=HTMLResponse)
def ui_sites_edit_form(
    site_id: str,
    request: Request,
    state: Annotated[AppState, Depends(get_state)],
) -> HTMLResponse:
    try:
        site = _find_site(state, site_id)
    except SiteNotFoundError as exc:
        raise map_site_error(exc) from exc
    return templates.TemplateResponse(request, "_site_edit_row.html", {"s": site})


@router.get("/sites/{site_id}/row", response_class=HTMLResponse)
def ui_sites_row(
    site_id: str,
    request: Request,
    state: Annotated[AppState, Depends(get_state)],
) -> HTMLResponse:
    # Cancel button on the edit form swaps the form back to the read-only row.
    # Re-rendering here (vs. caching the original markup client-side) keeps the
    # row in sync with concurrent updates and avoids JS state.
    try:
        site = _find_site(state, site_id)
    except SiteNotFoundError as exc:
        raise map_site_error(exc) from exc
    health = compute_health(state.components.meta.get_feed_state(site_id), int(time.time()))
    return templates.TemplateResponse(
        request,
        "_site_row.html",
        {"s": site, "health": health},
    )


def _coerce_optional_int(value: str, field_name: str) -> int | None:
    """Treat an empty form input as 'omit this field from the patch'.

    Lets the operator open the edit form without being forced to re-confirm
    every field. Critically: when the underlying site has
    `per_pass_limit=None` (in-memory unlimited semantic, REQ-305), the
    template renders an empty input — without the omit-on-blank rule, the
    Save would silently coerce the value to whatever the input defaulted to
    and round-trip None → int on disk.
    """
    if value == "":
        return None
    try:
        return int(value)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=f"{field_name} must be an integer") from exc


@router.post("/ui/sites/{site_id}/edit", response_class=HTMLResponse)
def ui_sites_edit_submit(
    site_id: str,
    request: Request,
    state: Annotated[AppState, Depends(get_state)],
    name: Annotated[str, Form()],
    half_life_days: Annotated[str, Form()],
    per_pass_limit: Annotated[str, Form()] = "",
    max_index_entries: Annotated[str, Form()] = "",
) -> HTMLResponse:
    # Build the patch from only the fields the operator actually filled in.
    # Empty `per_pass_limit` (rendered when the on-disk value is `None`)
    # round-trips as "no change" rather than silently rewriting to an int.
    # `SitePatchInput`'s `update_site` loop drops `None` values, so passing
    # `None` for an unedited field is the supported "skip" signal.
    # `max_index_entries` follows the same omit-on-blank convention; feed
    # sites don't render the input at all (REQ-310), so the form simply
    # omits the field and the default "" → None → skip applies.
    half_life = _coerce_optional_int(half_life_days, "half_life_days")
    per_pass = _coerce_optional_int(per_pass_limit, "per_pass_limit")
    max_index = _coerce_optional_int(max_index_entries, "max_index_entries")
    try:
        patch = SitePatchInput(
            name=name,
            half_life_days=half_life,
            per_pass_limit=per_pass,
            max_index_entries=max_index,
        )
    except ValidationError as exc:
        # Re-render the edit form itself with an inline error so the
        # operator can correct the value without losing the row from the
        # DOM. The previous implementation returned `_discovery_error.html`
        # into the form's own `outerHTML` target, which (a) silently
        # vanished under htmx 1.x's default skip-swap-on-4xx, and (b)
        # destroyed the form entirely if the swap did fire. Returning the
        # form fragment + `hx-target-422="this"` on the form means the
        # error path is structurally indistinguishable from a normal
        # re-render — the form cannot disappear.
        try:
            site = _find_site(state, site_id)
        except SiteNotFoundError as nf:
            raise map_site_error(nf) from nf
        return templates.TemplateResponse(
            request,
            "_site_edit_row.html",
            {
                "s": site,
                "error": f"invalid input: {exc.errors()[0]['msg']}",
                "form_values": {
                    "name": name,
                    "half_life_days": half_life_days,
                    "per_pass_limit": per_pass_limit,
                    "max_index_entries": max_index_entries,
                },
            },
            status_code=422,
        )
    try:
        site = update_site(site_id, patch, state.components)
    except (SiteNotFoundError, SitePatchShapeError) as exc:
        # REQ-310: HTMX gates the `max_index_entries` input to scrape rows
        # via `_site_edit_row.html`, so this only fires for crafted
        # requests. Routed through `map_site_error` (PAT-002) to keep the
        # HTTP-status mapping single-sourced with the JSON API.
        raise map_site_error(exc) from exc
    health = compute_health(state.components.meta.get_feed_state(site.id), int(time.time()))
    return templates.TemplateResponse(
        request,
        "_site_row.html",
        {"s": site, "health": health},
    )


@router.post("/ui/sites/{site_id}/delete")
def ui_sites_delete(
    site_id: str,
    state: Annotated[AppState, Depends(get_state)],
) -> Response:
    try:
        delete_site(site_id, state.components)
    except SiteNotFoundError as exc:
        raise map_site_error(exc) from exc
    # `hx-swap="outerHTML"` on the delete button replaces the row with this
    # empty response, removing it from the DOM.
    return Response(status_code=200, content="")
