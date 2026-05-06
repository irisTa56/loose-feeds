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
    logging.basicConfig(level=logging.INFO)
    settings = AppSettings()
    app = create_app(settings=settings)
    uvicorn.run(app, host=settings.host, port=settings.port)


if __name__ == "__main__":
    main()
