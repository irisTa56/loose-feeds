# Loose Feeds

Personal recommendation layer for RSS / scraped articles. Loose Feeds:

- ingests articles from RSS and direct scraping;
- embeds them locally and persists vectors + metadata for an external recommender agent to score via MCP;
- shows recommended cards in an HTMX UI with two signal buttons (*Interested* / *Not interested*) that feed back to the recommender as positive / negative signals;
- accepts user-submitted URLs (HTTP `POST /api/articles` and the MCP `submit_url` tool), inserting them as `pending` so they flow through the same recommender pass.

Downstream readers and agents subscribe to recommended articles via the HTTP / MCP surfaces and own their own read / saved state — Loose Feeds is not a reading queue.

The authoritative spec is [`docs/prd.md`](docs/prd.md); feature- and refactor-specific design notes live under [`plan/`](plan/).

## Setup

Prerequisites:

- macOS (Apple Silicon).
- [`mise`](https://mise.jdx.dev/) for the Python / `uv` toolchain.
- A Voyage AI API key (see [Running locally](#running-locally)).
- Outbound HTTPS to `api.voyageai.com` so embedding calls succeed.

```sh
mise install            # installs Python 3.13 and uv pinned by mise.toml
uv sync                 # installs runtime + dev deps from uv.lock
mise run pre-commit     # lint, format, type-check, and tests
```

`mise run pre-commit` is the completion criterion for any change in this repo (CON-004 in the plan).

## Running locally

Embeddings go through the [Voyage AI](https://docs.voyageai.com/docs/embeddings) API, so a `VOYAGE_API_KEY` is required before the app can start.
Issue one from the [Voyage AI API key docs](https://docs.voyageai.com/docs/api-key-and-installation).
The free tier covers enough volume that personal PoC use is effectively zero cost.

```sh
export VOYAGE_API_KEY="..."   # or LOOSE_FEEDS_VOYAGE_API_KEY
uv run loose-feeds
```

**Privacy note.** Article bodies are sent to Voyage as embedding inputs.
RSS ingest pulls from the public web, so no PII is involved there.
The submit path (`POST /api/articles` and the MCP `submit_url` tool) sends user-chosen URLs through the same pipeline — consider this before submitting private URLs.

This starts the FastAPI app on `127.0.0.1:8765` (overridable with `LOOSE_FEEDS_HOST` / `LOOSE_FEEDS_PORT`) and registers the APScheduler ingest job.

Open <http://127.0.0.1:8765/> for the HTMX card stack.

The MCP surface is mounted inside the same FastAPI process at `http://127.0.0.1:8765/mcp` and speaks the FastMCP-default Streamable HTTP transport.
Wire it into an MCP-capable client (e.g. Claude Desktop Custom Connectors) by pointing the connector at that URL — no separate process to launch.
See [`plan/refactor-mcp-mount-fastapi-1.md`](plan/refactor-mcp-mount-fastapi-1.md) for the topology rationale.

The MCP tool surface is documented in [`docs/prd.md`](docs/prd.md) §5.4.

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

### Managing sites at runtime

`sites.toml` is still the on-disk backend, but sites can be added, listed, and removed without hand-editing it:

- Open <http://127.0.0.1:8765/sites> for an HTMX page that auto-discovers RSS / Atom feeds from a pasted site URL and persists the selected candidate.
- `GET /api/sites` / `POST /api/sites` / `DELETE /api/sites/{id}` for HTTP clients, plus `POST /api/sites/discover` for feed discovery.

Site management is intentionally HTTP-only — registering a site is a one-off human activity, not part of the MCP tool surface.

Write semantics (NFR-002):

- Writes are atomic — temp file plus `os.replace`.
- `POST /api/sites` appends a new `[[site]]` block as raw bytes, so human-edited comments and ordering in `sites.toml` survive.
- `DELETE /api/sites/{id}` re-serializes the remaining entries via `tomllib`, which may drop comments adjacent to the removed block.

The scheduler reloads `sites.toml` on every tick, so a newly added site is picked up by the next ingest pass without restarting the server.

The HTMX UI is unauthenticated and assumes the 127.0.0.1 / Tailscale deployment model (NFR-005).
If you reverse-proxy the port to a wider network, put auth in front of it — otherwise `POST /api/sites` and `DELETE /api/sites/{id}` are reachable without credentials.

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

## Resetting local state

The recommendation-only refactor narrowed the state machine — `pending → recommended | rejected` by the recommender, then `recommended → interested | rejected` by the user — and removed the older `stocked` / `read` / `archived` states.
There is no migration script: operators of pre-refactor deployments must wipe the local SQLite database and LanceDB directory before the first run on the new code (NFR-001 in [`plan/refactor-recommendation-only-1.md`](plan/refactor-recommendation-only-1.md)).

```sh
rm -rf "$HOME/Library/Application Support/loose-feeds/loose-feeds.db" \
       "$HOME/Library/Application Support/loose-feeds/vectors.lance"
```

Adjust the paths if `LOOSE_FEEDS_DATA_DIR` overrides the default.
