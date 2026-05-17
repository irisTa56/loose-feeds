import logging
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class SiteConfig:
    """A registered site, backed by either an RSS feed or an HTML index scrape.

    Exactly one of (`feed_url`) / (`index_url` + `article_url_pattern`) must
    be populated; the loader enforces the mutual exclusion (REQ-304). The
    `kind` property is the authoritative dispatch hook used by the ingest
    pipeline (TASK-316).
    """

    id: str
    name: str
    feed_url: str = ""
    index_url: str = ""
    article_url_pattern: str = ""
    css_selectors: list[str] = field(default_factory=list)
    half_life_days: int = 14
    per_pass_limit: int | None = 20
    # REQ-310: cap on entries returned per pass from a scrape index page.
    # REQ-310: scrape-side bound on index-page entries per pass. The
    # dataclass default is `None` (the "field is irrelevant" state used on
    # feed-backed sites where `fetch_scrape` is never called). The loader
    # and `SiteEntryInput` populate `20` for scrape-backed sites — direct
    # construction of a `SiteConfig(feed_url=...)` from tests therefore
    # leaves the field at `None`, matching what `load_sites` would produce
    # for a feed row. `None` on a scrape site is the explicit unlimited
    # sentinel (reachable only via direct construction).
    max_index_entries: int | None = None
    # REQ-901: opt-in flag routing the site's fetches through Playwright
    # instead of httpx. Orthogonal to feed-vs-scrape (REQ-304); the dispatch
    # contract in `ingest/pipeline.py` consults this independently of `kind`.
    requires_browser: bool = False

    @property
    def kind(self) -> Literal["feed", "scrape"]:
        return "scrape" if self.article_url_pattern else "feed"


def _positive_int_from(raw: object, *, field_name: str) -> int | None:
    """Parse an optional positive integer from a TOML scalar.

    Shared by `per_pass_limit` and `max_index_entries`: both reject
    non-positive values at the loader boundary so a hand-edited
    `sites.toml` cannot bypass the API-level `ge=1` constraint. Values
    < 1 are degenerate (`per_pass_limit=0` would persist 1 NEW per pass
    via the loop's `>= cap` arithmetic; `max_index_entries=0` would
    bypass the `if cap is not None` arm and read as "no cap" — both
    surprising). Fail fast at the loader rather than silently materialize
    a misleading cap.
    """
    if raw is None:
        return None
    if isinstance(raw, bool) or not isinstance(raw, int | str):
        raise ValueError(f"{field_name} must be an int or null, got {raw!r}")
    value = int(raw)
    if value < 1:
        raise ValueError(f"{field_name} must be >= 1, got {value}")
    return value


def _require_bool(raw: object, *, field_name: str) -> bool:
    """Parse a boolean from a TOML scalar, refusing soft truthy values.

    `None` defaults to `False` so absence in TOML maps cleanly to the
    pre-flag behavior (REQ-901). A string `"true"` / `"false"` is rejected
    rather than coerced — the only safe answer to a hand-edit like
    `requires_browser = "yes"` is to fail fast, because silent coercion
    would leave the operator unable to tell why ingest still uses httpx.
    """
    if raw is None:
        return False
    if not isinstance(raw, bool):
        raise ValueError(f"{field_name} must be a bool, got {raw!r}")
    return raw


def load_sites(path: str | Path) -> list[SiteConfig]:
    p = Path(path)
    try:
        raw = p.read_bytes()
    except FileNotFoundError:
        logger.error("sites.toml not found at %s", p)
        return []
    except OSError as exc:
        logger.error("failed to read sites.toml at %s: %s", p, exc)
        return []

    try:
        data = tomllib.loads(raw.decode("utf-8"))
    except (tomllib.TOMLDecodeError, UnicodeDecodeError) as exc:
        logger.error("failed to parse sites.toml at %s: %s", p, exc)
        return []

    entries = data.get("site", [])
    if not isinstance(entries, list):
        logger.error("sites.toml: top-level [[site]] must be an array of tables")
        return []

    sites: list[SiteConfig] = []
    for entry in entries:
        if not isinstance(entry, dict):
            logger.error("sites.toml: skipping non-table site entry: %r", entry)
            continue
        try:
            feed_url = str(entry.get("feed_url") or "")
            index_url = str(entry.get("index_url") or "")
            pattern = str(entry.get("article_url_pattern") or "")
            # REQ-304: exactly one backing must be configured.
            if not feed_url and not pattern:
                logger.error(
                    "sites.toml: skipping entry %r: needs either feed_url or article_url_pattern",
                    entry,
                )
                continue
            if feed_url and pattern:
                logger.error(
                    "sites.toml: skipping entry %r: feed_url and "
                    "article_url_pattern are mutually exclusive",
                    entry,
                )
                continue
            if pattern and not index_url:
                logger.error(
                    "sites.toml: skipping entry %r: article_url_pattern requires index_url",
                    entry,
                )
                continue
            sites.append(
                SiteConfig(
                    id=str(entry["id"]),
                    name=str(entry["name"]),
                    feed_url=feed_url,
                    index_url=index_url,
                    article_url_pattern=pattern,
                    css_selectors=list(entry.get("css_selectors", []) or []),
                    half_life_days=int(entry.get("half_life_days", 14)),
                    per_pass_limit=_positive_int_from(
                        entry.get("per_pass_limit", 20), field_name="per_pass_limit"
                    ),
                    # REQ-310: scrape-only field. Feed rows ignore any
                    # `max_index_entries` value in TOML (silently dropped,
                    # matching the loader's treatment of other unknown
                    # keys) — the field has no effect on the RSS path, so
                    # persisting it on a feed row would be a stored UI
                    # lie. Scrape rows default to 20 when absent so a
                    # freshly-registered site is bounded out of the box.
                    max_index_entries=(
                        _positive_int_from(
                            entry.get("max_index_entries", 20),
                            field_name="max_index_entries",
                        )
                        if pattern
                        else None
                    ),
                    requires_browser=_require_bool(
                        entry.get("requires_browser", False),
                        field_name="requires_browser",
                    ),
                )
            )
        except (KeyError, TypeError, ValueError) as exc:
            logger.error("sites.toml: skipping invalid entry %r: %s", entry, exc)
            continue
    return sites
