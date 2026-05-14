# Operations

Practical reference for running Loose Feeds as a launchd-resident service.

For setup and the HTTP / MCP entry points see [`README.md`](../README.md); for the architectural intent see [`docs/prd.md`](prd.md) and [`plan/feature-mvp-1.md`](../plan/feature-mvp-1.md).

## Data layout

Default `data_dir` is `~/Library/Application Support/loose-feeds`, override with `LOOSE_FEEDS_DATA_DIR`.

| Path | Purpose |
| --- | --- |
| `<data_dir>/sites.toml` | Feed list (operator-edited). Override path with `LOOSE_FEEDS_SITES_TOML_PATH`. |
| `<data_dir>/loose-feeds.db` | SQLite metadata: articles, history, feed ETag / Last-Modified state. |
| `<data_dir>/vectors.lance` | LanceDB directory holding embedding vectors. |

Both stores are created on first launch via [`src/loose_feeds/store/migrations.py`](../src/loose_feeds/store/migrations.py), which is also the authoritative location for forward-only schema changes (see [`plan/feature-schema-migration-infra-1.md`](../plan/feature-schema-migration-infra-1.md)).

The rebuild procedure below remains the recovery path for irrecoverable corruption or LanceDB schema changes that cannot be expressed as a SQLite migration; it is no longer how routine schema evolution is performed.

## Logs

[`scripts/install_launchd.py`](../scripts/install_launchd.py) writes:

- `$LOOSE_FEEDS_LOG_DIR/loose-feeds.out.log` (stdout — typically empty; the app does not print to stdout)
- `$LOOSE_FEEDS_LOG_DIR/loose-feeds.err.log` (stderr — Python's `logging.basicConfig` defaults here, so all INFO+ application logs and uvicorn output land in this file)

`LOOSE_FEEDS_LOG_DIR` defaults to `~/Library/Logs/loose-feeds/`.

Tail both files when diagnosing a crash loop:

```sh
tail -F ~/Library/Logs/loose-feeds/loose-feeds.{out,err}.log
```

Two warnings are emitted by the startup checks in [`src/loose_feeds/__main__.py`](../src/loose_feeds/__main__.py) and worth recognizing:

- `sites.toml not found at <path>` — operator has not created the feed list yet. The process keeps running; ingest is a no-op until the file exists (REQ-010).
- `found N pending article(s) with missing content` — a previous ingest crashed between the SQLite insert and content fetch. See "Recovery" below.

## Inspecting `sites.toml` parse errors

`load_sites` swallows TOML errors and logs them at `ERROR` level so a bad edit does not crash the resident process (CON-005).

Look for `failed to parse sites.toml` in the err log; the message includes the parse position.

To validate locally before reloading:

```sh
uv run python -c "from loose_feeds.config.sites import load_sites; \
  print(load_sites('<data_dir>/sites.toml'))"
```

An empty list with no error means the file parsed but contained no `[[site]]` entries.

## Triggering ingest manually

The scheduled job runs every `LOOSE_FEEDS_INGEST_INTERVAL_SEC` seconds (default 1800).

To force a run without waiting:

```sh
curl -XPOST http://127.0.0.1:8765/api/jobs/ingest
```

The endpoint returns `{"started": true}` immediately and runs the job in the background.

## Rebuild procedure

When a LanceDB schema change cannot be migrated in place, or one of the stores is corrupted past the point where the application can boot, rebuild from scratch:

```sh
LABEL="${LOOSE_FEEDS_LABEL:-local.loose-feeds}"
# `bootout` is allowed to fail when the agent is not currently loaded
# (e.g. on a clean machine or after a previous manual bootout).
launchctl bootout "gui/$(id -u)" "$HOME/Library/LaunchAgents/$LABEL.plist" || true
rm -rf "$HOME/Library/Application Support/loose-feeds/loose-feeds.db" \
       "$HOME/Library/Application Support/loose-feeds/vectors.lance"
launchctl bootstrap "gui/$(id -u)" "$HOME/Library/LaunchAgents/$LABEL.plist"
```

`sites.toml` is preserved.

The next scheduled (or manually triggered) ingest repopulates both stores.

History is lost — only run this when the in-place migration path is not viable.

## Reinstalling / removing the launchd agent

Re-running the installer reloads the agent in place:

```sh
scripts/install_launchd.py
```

To remove it entirely:

```sh
LABEL="${LOOSE_FEEDS_LABEL:-local.loose-feeds}"
launchctl bootout "gui/$(id -u)" "$HOME/Library/LaunchAgents/$LABEL.plist" || true
rm "$HOME/Library/LaunchAgents/$LABEL.plist"
```

## Troubleshooting

- **`launchctl bootstrap` complains the service is already loaded.** The installer calls `launchctl bootout` first and ignores its exit code, so this should not occur via the script. If you bootstrapped by hand, run `launchctl bootout "gui/$(id -u)" <plist>` once and retry.
- **The agent exits immediately and `KeepAlive` keeps restarting it.** Check `loose-feeds.err.log` for a Python traceback. The most common causes are a missing `uv` on the launchd-resolved `PATH` (the installer captures the calling shell's `PATH` into the plist) and a corrupt LanceDB directory after an interrupted write (rebuild as above).
- **`uv` path stops working after `mise upgrade`.** The installer resolves `uv` once via `shutil.which("uv")` and bakes the absolute path into the plist. If `uv` lives behind `mise` shims and a regeneration moves it, the agent will fail to spawn. Re-run `scripts/install_launchd.py` to refresh the bundled path.
- **Embedding calls fail at startup or during ingest.** Verify `VOYAGE_API_KEY` (or `LOOSE_FEEDS_VOYAGE_API_KEY`) is exported in the agent's environment — `build_embedder` raises `RuntimeError` mentioning `VOYAGE_API_KEY` when neither is set. A 401 / 403 from the upstream API means the key is wrong or revoked; reissue from the [Voyage AI API keys page](https://docs.voyageai.com/docs/api-key-and-installation). If calls time out, confirm outbound HTTPS to `api.voyageai.com` is allowed by the host's network policy.
