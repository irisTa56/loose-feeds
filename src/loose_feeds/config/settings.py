from pathlib import Path
from typing import Literal

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

EmbedderName = Literal["ruri-v3-310m", "google-text-embedding-004"]


def _default_data_dir() -> Path:
    return Path.home() / "Library" / "Application Support" / "loose-feeds"


class AppSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="LOOSE_FEEDS_",
        env_file=None,
        extra="ignore",
    )

    data_dir: Path = Field(default_factory=_default_data_dir)
    host: str = "127.0.0.1"
    port: int = 8765
    ingest_interval_sec: int = 1800
    embedder: EmbedderName = "ruri-v3-310m"
    sites_toml_path: Path | None = None

    @property
    def resolved_sites_toml_path(self) -> Path:
        if self.sites_toml_path is not None:
            return self.sites_toml_path
        return self.data_dir / "sites.toml"
