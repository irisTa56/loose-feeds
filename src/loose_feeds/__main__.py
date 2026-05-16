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
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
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
