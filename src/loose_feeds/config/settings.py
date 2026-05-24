from pathlib import Path

from pydantic import Field, PositiveInt, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


def _default_data_dir() -> Path:
    return Path.home() / "Library" / "Application Support" / "loose-feeds"


# Outbound headers for every httpx.AsyncClient the app constructs (FastAPI
# default-components in api/app.py, MCP entry in mcp/server.py, and the
# `run_ingest` fallback client in ingest/pipeline.py). Single dict rather
# than a bare User-Agent string so the three construction sites stay in
# lockstep when a future header tweak is needed (e.g., Accept-Language for
# WAFs that score on it).
#
# The default httpx UA (`python-httpx/X.Y`) is on Cloudflare's bot
# blocklist — sites like hacks.mozilla.org return 403 to it even for
# public RSS endpoints. A *browser-shaped* UA is worse, not better:
# Cloudflare reads it as "this client can solve a JS challenge" and serves
# Turnstile, which httpx cannot solve (e.g. www.w3.org/blog/feed/ returns
# 403 cf-mitigated=challenge to a Chrome UA but 200 to this one). The
# `Mozilla/5.0 (compatible; <agent>; +<url>)` shape is the long-standing
# convention for feed readers and crawlers and is what both sites accept.
DEFAULT_HTTP_HEADERS: dict[str, str] = {
    "User-Agent": (
        "Mozilla/5.0 (compatible; loose-feeds/0.1; +https://github.com/irisTa56/loose-feeds)"
    ),
}


class AppSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="LOOSE_FEEDS_",
        # `.env` is read RELATIVE TO THE PROCESS CWD at startup, not relative
        # to this file or the package. Implications:
        #   - `uv run loose-feeds` (or any invocation from the repo root):
        #     CWD == repo → `.env` is read.
        #   - systemd / launchd units: CWD defaults to `/`. Set env vars in
        #     the unit definition rather than relying on `.env`.
        # The file is gitignored; `.env.example` at the repo root documents
        # the available keys. Process-environment values take precedence
        # over `.env` (pydantic-settings default), so a single knob can be
        # overridden via shell without rewriting the file.
        env_file=".env",
        extra="ignore",
    )

    data_dir: Path = Field(default_factory=_default_data_dir)
    host: str = "127.0.0.1"
    port: int = 8765
    ingest_interval_sec: int = 1800
    # Cadence of the expiry sweep job (REQ-106). Cadence does not bound
    # semantics — an item is "expired" the second its
    # `interpreted_at + shelf_life_days * 86400` deadline passes; the
    # sweep just makes that observable on the next tick.
    expiry_sweep_interval_sec: int = 3600
    # Per-request HTTP timeout for outbound fetches (RSS feeds, article
    # bodies, submit-flow URLs). Single source of truth — every
    # `httpx.AsyncClient` constructed at an entry point reads this value
    # so an operator override propagates to both transports
    # (FastAPI default-components and the `run_ingest` fallback client).
    # See docs/operations.md "Tuning knobs" for the operational signal
    # that warrants tuning.
    http_timeout_sec: float = 30.0
    # Disable in dev when running uvicorn --reload (the reloader spawns the
    # app in both supervisor and worker, so the scheduler would start twice
    # and trigger duplicate ingest jobs). RISK-004 in plan/feature-mvp-1.md.
    scheduler_enabled: bool = True
    voyage_api_key: SecretStr | None = None
    voyage_embed_model: str = "voyage-4"
    # voyage-4 returns 1024-dim vectors natively. The model is Matryoshka-trained
    # to also serve 256/512/2048 via truncation, but 1024 is the native untruncated
    # dim and the default the SDK returns when output_dimension is omitted.
    voyage_embed_dim: int = 1024
    sites_toml_path: Path | None = None
    # Drop feed entries whose source-side `published_at` is older than this
    # window. Applies only to entries that carry a parseable date — undated
    # entries pass through unchanged so feeds that legitimately omit dates
    # are not silently filtered. `None` disables the filter (default). The
    # motivating case is feeds like Hugo's `index.xml` for an undated docs
    # site, which emits `pubDate: Mon, 01 Jan 0001 00:00:00 +0000` for every
    # page and would otherwise pollute the pending queue on every pass.
    # `PositiveInt` rejects `0` at config load — "drop every dated entry"
    # has no operational meaning and would only mask the
    # `if max_article_age_days` truthiness footgun at the use sites.
    max_article_age_days: PositiveInt | None = None
    # Optional TLS. Both must be set together — uvicorn requires the pair.
    # Motivating case: Claude Desktop's Custom Connector refuses plain HTTP,
    # so the mounted `/mcp/` endpoint has to be served over HTTPS even on
    # loopback. Pair with a locally-trusted cert from `mkcert 127.0.0.1
    # localhost` (`mkcert -install` puts the root CA in the OS trust store).
    ssl_keyfile: Path | None = None
    ssl_certfile: Path | None = None

    @property
    def resolved_sites_toml_path(self) -> Path:
        if self.sites_toml_path is not None:
            return self.sites_toml_path
        return self.data_dir / "sites.toml"
