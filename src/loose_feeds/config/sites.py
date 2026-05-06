import logging
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class SiteConfig:
    id: str
    name: str
    feed_url: str
    css_selectors: list[str] = field(default_factory=list)
    half_life_days: int = 14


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
            sites.append(
                SiteConfig(
                    id=str(entry["id"]),
                    name=str(entry["name"]),
                    feed_url=str(entry["feed_url"]),
                    css_selectors=list(entry.get("css_selectors", []) or []),
                    half_life_days=int(entry.get("half_life_days", 14)),
                )
            )
        except (KeyError, TypeError, ValueError) as exc:
            logger.error("sites.toml: skipping invalid entry %r: %s", entry, exc)
            continue
    return sites
