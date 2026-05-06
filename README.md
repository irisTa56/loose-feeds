# Loose Feeds

Personal RSS / feed aggregator that ingests articles, embeds them locally, and exposes both an HTMX card UI and an MCP server so a recommender agent can triage what is worth reading.

The MVP scope and architectural choices are documented in [`docs/prd.md`](docs/prd.md) and [`plan/feature-mvp-1.md`](plan/feature-mvp-1.md).

## Setup

Prerequisites: macOS (Apple Silicon), [`mise`](https://mise.jdx.dev/), and the network access required to download the embedding model on first run.

```sh
mise install            # installs Python 3.13 and uv pinned by mise.toml
uv sync                 # installs runtime + dev deps from uv.lock
mise run pre-commit     # lint, format, type-check, and tests
```

`mise run pre-commit` is the completion criterion for any change in this repo (CON-004 in the plan).

## Configuration

Loose Feeds reads `sites.toml` from `<data_dir>/sites.toml` by default (`~/Library/Application Support/loose-feeds/sites.toml` on macOS).

All settings can be overridden via `LOOSE_FEEDS_*` environment variables — see [`src/loose_feeds/config/settings.py`](src/loose_feeds/config/settings.py).

Example `sites.toml`:

```toml
[[site]]
id = "example"
name = "Example Blog"
feed_url = "https://example.com/feed.xml"
```

A missing or malformed `sites.toml` is logged as a warning and the server keeps running (REQ-010).

## Running locally

```sh
uv run loose-feeds
```

This starts the FastAPI app on `127.0.0.1:8765` (overridable with `LOOSE_FEEDS_HOST` / `LOOSE_FEEDS_PORT`) and registers the APScheduler ingest job.

Open <http://127.0.0.1:8765/> for the HTMX card stack.

The MCP stdio server is a separate entry point:

```sh
uv run loose-feeds-mcp
```

This speaks JSON-RPC over stdio, so running it interactively just blocks on input. Wire it into an MCP-capable client by registering `uv run loose-feeds-mcp` as the launch command in the client's config.

The seven tools registered by the server are listed in [`plan/feature-mvp-1.md`](plan/feature-mvp-1.md) under TASK-038.

## launchd (resident background service)

[`scripts/install_launchd.py`](scripts/install_launchd.py) builds the agent's plist with `plistlib` (project path, log directory, and resolved `uv` location), writes it to `~/Library/LaunchAgents/<label>.plist`, and bootstraps it via `launchctl`.

The default label is `local.loose-feeds`; override with `LOOSE_FEEDS_LABEL`.

```sh
scripts/install_launchd.py
launchctl print "gui/$(id -u)/local.loose-feeds"
```

`RunAtLoad=true` and `KeepAlive=true` keep the service resident across re-logins.

Logs land in `~/Library/Logs/loose-feeds/` unless `LOOSE_FEEDS_LOG_DIR` is set.

Re-running the script reinstalls the agent, so it doubles as the upgrade path.

For data layout, log paths, and recovery procedures see [`docs/operations.md`](docs/operations.md).
