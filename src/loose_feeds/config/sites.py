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

    @property
    def kind(self) -> Literal["feed", "scrape"]:
        return "scrape" if self.article_url_pattern else "feed"


def _per_pass_limit_from(raw: object) -> int | None:
    """Parse `per_pass_limit` from a TOML scalar.

    Mirrors `SiteEntryInput.per_pass_limit`'s `ge=1` constraint at the
    loader boundary so a hand-edited `sites.toml` cannot bypass the
    API-level guard. Values < 1 are degenerate (per_pass_limit=0 / -1
    persist 1 NEW per pass, which is not what the operator meant if they
    typed a non-positive number); fail fast rather than silently produce
    a misleading cap.
    """
    if raw is None:
        return None
    if isinstance(raw, bool) or not isinstance(raw, int | str):
        raise ValueError(f"per_pass_limit must be an int or null, got {raw!r}")
    value = int(raw)
    if value < 1:
        raise ValueError(f"per_pass_limit must be >= 1, got {value}")
    return value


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
                    per_pass_limit=_per_pass_limit_from(entry.get("per_pass_limit", 20)),
                )
            )
        except (KeyError, TypeError, ValueError) as exc:
            logger.error("sites.toml: skipping invalid entry %r: %s", entry, exc)
            continue
    return sites
