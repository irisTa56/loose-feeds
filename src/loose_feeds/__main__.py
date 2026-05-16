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
    uvicorn.run(app, host=settings.host, port=settings.port, log_config=None)


if __name__ == "__main__":
    main()
