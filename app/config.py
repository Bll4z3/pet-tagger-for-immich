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


def _bool(name: str, default: bool) -> bool:
    raw = os.getenv(name, "").strip().lower()
    if not raw:
        return default
    if raw in ("1", "true", "yes", "on"):
        return True
    if raw in ("0", "false", "no", "off"):
        return False
    raise SystemExit(f"Config error: {name}={raw!r} should be true or false")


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
    # audit log / undo
    audit_retention_days: int = field(default_factory=lambda: _int("AUDIT_RETENTION_DAYS", 0))
    undo_adds_negative: bool = field(default_factory=lambda: _bool("UNDO_ADDS_NEGATIVE", True))
    # auto albums
    album_name_template: str = field(default_factory=lambda: os.getenv("ALBUM_NAME_TEMPLATE", "{name} 🐾"))
    all_pets_album: bool = field(default_factory=lambda: _bool("ALL_PETS_ALBUM", False))
    all_pets_album_name: str = field(default_factory=lambda: os.getenv("ALL_PETS_ALBUM_NAME", "All Pets 🐾"))
    album_cover: bool = field(default_factory=lambda: _bool("ALBUM_COVER", False))
    album_batch_size: int = field(default_factory=lambda: max(1, _int("ALBUM_BATCH_SIZE", 500)))
    # video
    include_videos: bool = field(default_factory=lambda: _bool("INCLUDE_VIDEOS", True))
    video_frames: int = field(default_factory=lambda: min(32, max(1, _int("VIDEO_FRAMES", 8))))
    video_max_duration_min: float = field(default_factory=lambda: _float("VIDEO_MAX_DURATION_MIN", 30))
    video_min_hits: int = field(default_factory=lambda: max(1, _int("VIDEO_MIN_HITS", 2)))
    video_workers: int = field(default_factory=lambda: max(1, _int("VIDEO_WORKERS", 1)))
    video_max_mb: int = field(default_factory=lambda: _int("VIDEO_MAX_MB", 4096))
    ffmpeg_path: str = field(default_factory=lambda: os.getenv("FFMPEG_PATH", "").strip())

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

    @property
    def frames_dir(self) -> Path:
        """Small JPEG frames sampled from videos (for review cards, hover previews and refs)."""
        return self.data_dir / "frames"

    @property
    def tmp_dir(self) -> Path:
        """Videos are streamed here, sampled, and deleted immediately."""
        return self.data_dir / "tmp"

    def ensure_dirs(self) -> None:
        for d in (self.data_dir, self.models_dir, self.crops_dir, self.frames_dir, self.tmp_dir):
            d.mkdir(parents=True, exist_ok=True)


settings = Settings()
