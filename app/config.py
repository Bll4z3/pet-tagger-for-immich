"""Settings, read once from environment variables."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path


def _float(name: str, default: float) -> float:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError:
        raise SystemExit(f"Config error: {name}={raw!r} is not a number")


def _int(name: str, default: int) -> int:
    return int(_float(name, default))


@dataclass(frozen=True)
class Settings:
    immich_url: str = field(default_factory=lambda: os.getenv("IMMICH_URL", "http://immich-server:2283").rstrip("/"))
    immich_external_url: str = field(default_factory=lambda: os.getenv("IMMICH_EXTERNAL_URL", "").rstrip("/"))
    immich_api_key: str = field(default_factory=lambda: os.getenv("IMMICH_API_KEY", "").strip())
    poll_interval: int = field(default_factory=lambda: _int("POLL_INTERVAL", 3600))
    threshold: float = field(default_factory=lambda: _float("THRESHOLD", 0.8))
    low_conf_threshold: float = field(default_factory=lambda: _float("LOW_CONF_THRESHOLD", 0.5))
    yolo_conf: float = field(default_factory=lambda: _float("YOLO_CONF", 0.25))
    tag_name: str = field(default_factory=lambda: os.getenv("TAG_NAME", "").strip())
    data_dir: Path = field(default_factory=lambda: Path(os.getenv("DATA_DIR", "/data")))
    yolo_model: str = field(default_factory=lambda: os.getenv("YOLO_MODEL", "yolov8s.pt"))
    clip_model: str = field(default_factory=lambda: os.getenv("CLIP_MODEL", "ViT-B-16"))
    clip_pretrained: str = field(default_factory=lambda: os.getenv("CLIP_PRETRAINED", "laion2b_s34b_b88k"))
    device: str = field(default_factory=lambda: os.getenv("DEVICE", "auto"))

    @property
    def browser_immich_url(self) -> str:
        """Base URL used for links opened in the user's browser."""
        return self.immich_external_url or self.immich_url

    @property
    def models_dir(self) -> Path:
        return self.data_dir / "models"

    @property
    def crops_dir(self) -> Path:
        return self.data_dir / "crops"

    @property
    def db_path(self) -> Path:
        return self.data_dir / "pet_tagger.db"

    def ensure_dirs(self) -> None:
        for d in (self.data_dir, self.models_dir, self.crops_dir):
            d.mkdir(parents=True, exist_ok=True)


settings = Settings()
