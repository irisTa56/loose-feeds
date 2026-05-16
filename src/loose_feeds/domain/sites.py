"""CRUD operations on the `sites.toml` backend (REQ-002 / REQ-003 / REQ-004).

The same atomic-write helper is reused by `add_site` and `delete_site` so
both paths leave the file either fully old or fully new. `add_site` appends a
new `[[site]]` block by raw-text emission to preserve human comments;
`delete_site` re-serializes via `tomllib` parse and is permitted to drop a
comment that lives adjacent to the removed block (NFR-002 — the asymmetry
is owned there and not re-stated by either function).
"""

from __future__ import annotations

import os
import re
import tomllib
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, ValidationInfo, field_validator, model_validator
from pydantic_core import Url

from loose_feeds.config.sites import SiteConfig, load_sites
from loose_feeds.domain.components import Components
from loose_feeds.domain.url import canonicalize

_ID_PATTERN = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")


class SiteAlreadyExistsError(Exception):
    """Raised when `id` or canonicalized `feed_url` collides with an existing entry."""


class SiteNotFoundError(Exception):
    """Raised when `delete_site` is asked for an id that is not present."""


class SitesConfigError(Exception):
    """Raised when `sites.toml` path is not configured on the components bundle."""


def _validate_http_url(v: str, label: str) -> str:
    try:
        parsed = Url(v)
    except ValueError as exc:
        raise ValueError(f"invalid {label}: {exc}") from exc
    if parsed.scheme not in ("http", "https"):
        raise ValueError(f"{label} must use http or https scheme")
    if not parsed.host:
        raise ValueError(f"{label} must include a host")
    return canonicalize(v)


class SiteEntryInput(BaseModel):
    """User-supplied site definition validated before persistence (REQ-002).

    Two shapes are accepted (REQ-304): feed-backed (`feed_url` set) or
    scrape-backed (`index_url` + `article_url_pattern` set). The shape is
    enforced by `_validate_shape`; per-field URL canonicalization runs in
    field validators so re-validation (e.g., if `validate_assignment` is
    later enabled) stays consistent.

    `per_pass_limit` is `int` only at this boundary: TOML cannot represent
    `null`, so accepting `None` through the API would silently round-trip
    to the loader default on the next read (REQ-305 retains `None` as the
    in-memory "unlimited" semantic on `SiteConfig`, reachable via direct
    construction; the persistence layer does not surface it).
    """

    id: str
    name: str = Field(min_length=1, max_length=120)
    feed_url: str = ""
    index_url: str = ""
    article_url_pattern: str = ""
    half_life_days: int = 14
    per_pass_limit: int = Field(default=20, ge=1)

    @field_validator("id")
    @classmethod
    def _validate_id(cls, v: str) -> str:
        if not _ID_PATTERN.match(v):
            raise ValueError(
                "id must match ^[a-z0-9][a-z0-9-]{0,31}$ (lowercase alnum + dashes, "
                "starts with alnum, 1..32 chars)"
            )
        return v

    @field_validator("feed_url", "index_url")
    @classmethod
    def _canonicalize_url_field(cls, v: str, info: ValidationInfo) -> str:
        # Empty is the "absent" sentinel — `_validate_shape` decides whether
        # absence is legal for the chosen shape. Non-empty values are
        # canonicalized so duplicate-detection in `add_site` collapses
        # `?utm_*` / trailing-slash variants before persistence (PAT-004).
        if not v:
            return v
        return _validate_http_url(v, info.field_name or "url")

    @field_validator("article_url_pattern")
    @classmethod
    def _validate_pattern(cls, v: str) -> str:
        if not v:
            return v
        try:
            re.compile(v)
        except re.error as exc:
            raise ValueError(f"invalid article_url_pattern: {exc}") from exc
        return v

    @model_validator(mode="after")
    def _validate_shape(self) -> SiteEntryInput:
        has_feed = bool(self.feed_url)
        has_scrape = bool(self.article_url_pattern)
        if has_feed == has_scrape:
            raise ValueError("exactly one of feed_url or article_url_pattern must be set")
        if has_scrape and not self.index_url:
            raise ValueError("index_url is required when article_url_pattern is set")
        # Reject `index_url` on the feed-backed shape: `_render_block` would
        # silently drop it on persistence, so the field would round-trip to
        # an empty string on the next read and the operator's input would
        # vanish without any error. Better to reject up front.
        if has_feed and self.index_url:
            raise ValueError("index_url must be empty when feed_url is set")
        return self


class SitePatchInput(BaseModel):
    """Editable subset of `SiteEntryInput` for in-place updates.

    Limited by design to fields that do not affect referential integrity
    (`articles.site_id` / `feeds.site_id` / `failed_entries`) and do not
    change ingest topology. Identity (`id`), backing kind (`feed_url` /
    `index_url` / `article_url_pattern`), and any url-shaped field are
    intentionally absent — changing them is semantically a "different site"
    and the operator's path for that is delete + re-add.

    `model_config = {"extra": "forbid"}` so a typo in the JSON body becomes
    a 422 instead of a silently-ignored field. All three fields are
    `Optional` to make PATCH semantics explicit: only fields present on the
    request are applied. The HTMX form always sends all three, so this
    matters mainly for the JSON API.
    """

    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(default=None, min_length=1, max_length=120)
    half_life_days: int | None = Field(default=None, ge=1)
    per_pass_limit: int | None = Field(default=None, ge=1)


def _require_path(components: Components) -> Path:
    if components.sites_toml_path is None:
        raise SitesConfigError("components.sites_toml_path is not configured")
    return Path(components.sites_toml_path)


def _atomic_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_bytes(data)
    os.replace(tmp, path)


def _escape_toml_string(s: str) -> str:
    return s.replace("\\", "\\\\").replace('"', '\\"')


def _render_toml_value(v: object) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, int):
        return str(v)
    if isinstance(v, str):
        return f'"{_escape_toml_string(v)}"'
    if isinstance(v, list):
        return "[" + ", ".join(_render_toml_value(x) for x in v) + "]"
    raise SitesConfigError(f"unsupported sites.toml value type: {type(v).__name__}")


def _render_block(entry: SiteEntryInput) -> str:
    lines = [
        "\n[[site]]\n",
        f'id = "{entry.id}"\n',
        f'name = "{_escape_toml_string(entry.name)}"\n',
    ]
    if entry.feed_url:
        lines.append(f'feed_url = "{entry.feed_url}"\n')
    else:
        lines.append(f'index_url = "{entry.index_url}"\n')
        lines.append(f'article_url_pattern = "{_escape_toml_string(entry.article_url_pattern)}"\n')
    lines.append(f"half_life_days = {int(entry.half_life_days)}\n")
    lines.append(f"per_pass_limit = {int(entry.per_pass_limit)}\n")
    return "".join(lines)


# Stable key order on rewrite: load-bearing keys first, then everything else
# in insertion order. Keeps human-eyeballable diffs readable when a delete
# rewrites the file.
_PREFERRED_KEYS = (
    "id",
    "name",
    "feed_url",
    "index_url",
    "article_url_pattern",
    "half_life_days",
    "per_pass_limit",
    "css_selectors",
)


def _render_entry_from_dict(entry: dict[str, object]) -> str:
    """Re-emit a single `[[site]]` block from a parsed dict.

    Unlike `_render_block`, this path is used during `delete_site` rewrite —
    it must preserve *every* field of surviving entries verbatim (including
    `css_selectors` and any operator-added keys) and must NOT canonicalize
    `feed_url`, otherwise an unrelated delete would mutate other rows.
    """
    for required in ("id", "name"):
        if required not in entry:
            raise SitesConfigError(
                f"sites.toml entry missing required field {required!r}: {entry!r}"
            )
    if not entry.get("feed_url") and not entry.get("article_url_pattern"):
        raise SitesConfigError(
            f"sites.toml entry missing feed_url or article_url_pattern: {entry!r}"
        )
    ordered_keys = [k for k in _PREFERRED_KEYS if k in entry]
    ordered_keys.extend(k for k in entry if k not in ordered_keys)
    lines = ["\n[[site]]\n"]
    for k in ordered_keys:
        lines.append(f"{k} = {_render_toml_value(entry[k])}\n")
    return "".join(lines)


def list_sites(components: Components) -> list[SiteConfig]:
    """Re-read `sites.toml` (REQ-004); no caching by design."""
    path = _require_path(components)
    return load_sites(path)


def add_site(entry: SiteEntryInput, components: Components) -> SiteConfig:
    """Append *entry* to `sites.toml`. Raises `SiteAlreadyExistsError` on dup.

    Preserves human-edited comments by appending raw bytes rather than
    re-serializing (NFR-002 / ALT-003).
    """
    path = _require_path(components)
    existing = load_sites(path) if path.exists() else []
    # For scrape sites, the uniqueness key is `index_url` (the URL the
    # ingest path polls). Feed sites continue to dedupe on `feed_url`.
    canon_url = canonicalize(entry.feed_url or entry.index_url)
    for s in existing:
        if s.id == entry.id:
            raise SiteAlreadyExistsError(f"site id {entry.id!r} already exists")
        s_url = s.feed_url or s.index_url
        if s_url and canonicalize(s_url) == canon_url:
            raise SiteAlreadyExistsError(f"url {canon_url!r} already registered as id {s.id!r}")

    if path.exists():
        prior = path.read_bytes()
        if prior and not prior.endswith(b"\n"):
            prior = prior + b"\n"
    else:
        prior = b""

    new_bytes = prior + _render_block(entry).encode("utf-8")
    _atomic_write(path, new_bytes)

    return SiteConfig(
        id=entry.id,
        name=entry.name,
        feed_url=entry.feed_url,
        index_url=entry.index_url,
        article_url_pattern=entry.article_url_pattern,
        css_selectors=[],
        half_life_days=entry.half_life_days,
        per_pass_limit=entry.per_pass_limit,
    )


def update_site(site_id: str, patch: SitePatchInput, components: Components) -> SiteConfig:
    """Apply *patch* to the matching `[[site]]` block. Raises `SiteNotFoundError`.

    Uses the same parse-rewrite path as `delete_site`: every survivor is
    re-emitted via `_render_entry_from_dict`, so non-edited fields
    (including `feed_url`, `css_selectors`, and any operator-added keys)
    round-trip verbatim. The target entry is mutated in-place inside the
    parsed dict before rewrite, which means a patched site's `feed_url` is
    NOT re-canonicalized either — preserving the same "delete must not
    rewrite siblings' URLs" guarantee for the patch path.

    Returns the post-update `SiteConfig` for the caller to render. Re-reads
    via `load_sites` rather than synthesizing to keep type / default
    handling consistent with cold reads (e.g., `per_pass_limit=None`
    semantic when an entry's value is `null` in TOML).
    """
    path = _require_path(components)
    if not path.exists():
        raise SiteNotFoundError(f"site {site_id!r} not found")

    raw = path.read_bytes()
    try:
        data = tomllib.loads(raw.decode("utf-8"))
    except (tomllib.TOMLDecodeError, UnicodeDecodeError) as exc:
        raise SitesConfigError(f"sites.toml unreadable: {exc}") from exc

    entries = data.get("site", []) or []
    target_index: int | None = None
    for i, e in enumerate(entries):
        if isinstance(e, dict) and e.get("id") == site_id:
            target_index = i
            break
    if target_index is None:
        raise SiteNotFoundError(f"site {site_id!r} not found")

    target = dict(entries[target_index])
    # Two layers: `exclude_unset` drops fields the caller did not specify,
    # and the explicit `is not None` guard turns an explicit `null` into a
    # no-op rather than a `_render_toml_value(None)` failure. The patch
    # model's URL-fields exclusion is the boundary that decides *what* can
    # be changed; this loop is the boundary that decides *how* the change
    # is applied (no nulls flow to the renderer).
    fields = patch.model_dump(exclude_unset=True)
    for key, value in fields.items():
        if value is None:
            continue
        target[key] = value
    entries[target_index] = target

    out = bytearray()
    for e in entries:
        if not isinstance(e, dict):
            raise SitesConfigError(f"sites.toml: non-table site entry blocks rewrite: {e!r}")
        out.extend(_render_entry_from_dict(e).encode("utf-8"))

    _atomic_write(path, bytes(out))

    for s in load_sites(path):
        if s.id == site_id:
            return s
    # Unreachable in practice: we just wrote the row. Surfacing as
    # `SitesConfigError` rather than asserting keeps the rewrite path's
    # error contract uniform if the loader ever rejects what we just wrote.
    raise SitesConfigError(f"site {site_id!r} disappeared after update")


def delete_site(site_id: str, components: Components) -> None:
    """Remove the matching `[[site]]` block. Raises `SiteNotFoundError`.

    Re-serializes via `tomllib` parse; adjacent comments may be lost (NFR-002).
    """
    path = _require_path(components)
    if not path.exists():
        raise SiteNotFoundError(f"site {site_id!r} not found")

    raw = path.read_bytes()
    try:
        data = tomllib.loads(raw.decode("utf-8"))
    except (tomllib.TOMLDecodeError, UnicodeDecodeError) as exc:
        raise SitesConfigError(f"sites.toml unreadable: {exc}") from exc

    entries = data.get("site", []) or []
    kept = [e for e in entries if not (isinstance(e, dict) and e.get("id") == site_id)]
    if len(kept) == len(entries):
        raise SiteNotFoundError(f"site {site_id!r} not found")

    # Re-emit every survivor with its original fields intact. Doing this
    # via `SiteEntryInput` would silently re-canonicalize `feed_url` on
    # every other row — `delete_site("a")` would mutate site "b"'s URL.
    # Malformed survivors are surfaced rather than silently dropped: the
    # rewrite is a full-file replacement, so dropping unknown content is
    # data loss that would happen *only* because of the delete.
    out = bytearray()
    for e in kept:
        if not isinstance(e, dict):
            raise SitesConfigError(f"sites.toml: non-table site entry blocks rewrite: {e!r}")
        out.extend(_render_entry_from_dict(e).encode("utf-8"))

    _atomic_write(path, bytes(out))
    # The `feeds` row is keyed by `site_id`, not by URL, so a delete-then-readd
    # with the same id would otherwise carry forward the prior site's
    # failure / staleness state.
    components.meta.delete_feed_state(site_id)
