"""uvicorn entry point for the loose-feeds HTTP API.

Registered as the `loose-feeds` console script in `pyproject.toml`.
Startup advisory checks live in `loose_feeds.startup` and run inside the
FastAPI lifespan so resource teardown is guaranteed.
"""

from __future__ import annotations

import logging

import uvicorn

from loose_feeds.api.app import create_app
from loose_feeds.config.settings import AppSettings


def main() -> None:
    # CON-1604 enforcement lives in `PassRegistry._check_owner_pid` rather
    # than here. Earlier drafts of this entrypoint checked env vars
    # (`WEB_CONCURRENCY` etc.), but `uvicorn.run(app, ...)` with an app
    # object — the call shape below — ignores `WEB_CONCURRENCY` outright
    # (uvicorn only consults it when invoked with `--workers` and an
    # import string). So the env-var check would fire on a configuration
    # that did not actually multi-worker, and pass through `uvicorn
    # --workers N --factory` invocations that bypassed `main()`. The
    # PID-recorded-at-construction check in PassRegistry fires on any
    # forked child the moment it touches the registry, which is the
    # correctness boundary we actually care about.
    logging.basicConfig(
        level=logging.INFO,
        # ISO 8601 local time with millisecond precision. `datefmt` strips the
        # default `,uuu` millisecond suffix that `%(asctime)s` adds, so the
        # `.%(msecs)03d` in `format` puts it back with a `.` separator.
        format="%(asctime)s.%(msecs)03d %(levelname)s %(name)s: %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%S",
    )
    settings = AppSettings()
    app = create_app(settings=settings)
    # `log_config=None` makes uvicorn skip its own `logging.dictConfig` call so
    # the `uvicorn`, `uvicorn.error`, and `uvicorn.access` loggers inherit the
    # root formatter set above. Without this, uvicorn resets them to its own
    # timestamp-less formatters and per-request access logs lose the asctime
    # prefix — the visible majority of log output the user is reading.
    # `ssl_keyfile` / `ssl_certfile` are passed unconditionally — uvicorn
    # treats `None` as "no TLS", which matches the unset case. Pairing is
    # validated by uvicorn (cert without key, or vice versa, raises at
    # startup rather than silently degrading to HTTP).
    uvicorn.run(
        app,
        host=settings.host,
        port=settings.port,
        log_config=None,
        ssl_keyfile=settings.ssl_keyfile,
        ssl_certfile=settings.ssl_certfile,
    )


if __name__ == "__main__":
    main()
