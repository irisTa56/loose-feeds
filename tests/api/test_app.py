"""Lifespan + production-wiring tests for `create_app`.

`tests/api/test_routes.py` exercises the routing layer with a hand-built
`AppState` and so never runs `_build_default_components` or the lifespan's
scheduler/cleanup branch. Those paths only fail in production, which is the
worst place to discover a regression — these tests force them to run.
"""

from collections.abc import Iterator
from pathlib import Path

import pytest

from loose_feeds.api import app as app_module
from loose_feeds.api.app import create_app
from loose_feeds.config.settings import AppSettings
from tests.conftest import FakeEmbedder


@pytest.fixture
def fake_embedder_factory(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Avoid constructing a real ``VoyageEmbedder``.

    ``_build_default_components`` calls ``embedder.dim`` to size the Lance
    schema. The real factory would resolve ``VOYAGE_API_KEY`` from the
    environment, which is undesirable in tests. Swap in the deterministic
    FakeEmbedder so these tests stay hermetic.
    """
    monkeypatch.setattr(app_module, "build_embedder", lambda settings: FakeEmbedder())
    yield


async def test_lifespan_owns_components_when_built_from_settings(
    tmp_path: Path, fake_embedder_factory: None
) -> None:
    """`create_app(settings=...)` must build components AND clean them up.

    httpx.ASGITransport does NOT run the ASGI lifespan protocol, so we drive
    Starlette's `lifespan_context` directly. ResourceWarning is promoted to
    error in pyproject.toml, so a leaked AsyncClient or sqlite connection
    here would fail the test loudly.
    """
    settings = AppSettings(
        data_dir=tmp_path,
        sites_toml_path=tmp_path / "missing.toml",
        scheduler_enabled=False,
    )
    app = create_app(settings=settings)

    state = app.state.app_state
    assert state.settings is settings
    # Components were really built (not the test-fixture path).
    assert state.components.embedder is not None

    async with app.router.lifespan_context(app):
        # data_dir was created by `_build_default_components` during create_app.
        assert tmp_path.exists()
    # On exit the lifespan must close meta / vector / http_client.
    # If it didn't, the ResourceWarning -> error promotion would fail the test.


async def test_lifespan_starts_and_stops_scheduler(
    tmp_path: Path,
    fake_embedder_factory: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When scheduler_enabled=True the lifespan must start AND stop the job."""
    settings = AppSettings(
        data_dir=tmp_path,
        sites_toml_path=tmp_path / "missing.toml",
        scheduler_enabled=True,
        ingest_interval_sec=3600,
    )

    from loose_feeds.scheduler.runner import IngestScheduler as RealScheduler

    class TrackingScheduler(RealScheduler):
        def __init__(self, *args: object, **kwargs: object) -> None:
            super().__init__(*args, **kwargs)  # type: ignore[arg-type]
            self.started = False
            self.stopped = False
            instances.append(self)

        def start(self) -> None:
            self.started = True
            super().start()

        def shutdown(self) -> None:
            self.stopped = True
            super().shutdown()

    instances: list[TrackingScheduler] = []

    monkeypatch.setattr(app_module, "IngestScheduler", TrackingScheduler)

    app = create_app(settings=settings)
    async with app.router.lifespan_context(app):
        assert instances, "scheduler was never instantiated"
        assert instances[-1].started

    # After the lifespan exits, shutdown must have run.
    assert instances[-1].stopped
