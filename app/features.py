"""Asset → preview image → animal boxes → CLIP embeddings, all cached.

Boxes are normalised [x1, y1, x2, y2] in 0..1 relative to Immich's preview image,
so they can be mapped onto any size of the same photo.
"""

from __future__ import annotations

import hashlib
import io
import threading
from collections import OrderedDict

import numpy as np
from PIL import Image

from . import db
from .config import settings
from .immich import client
from .ml.detector import detector
from .ml.embedder import embedder

_PREVIEW_CACHE_SIZE = 48
_previews: "OrderedDict[str, Image.Image]" = OrderedDict()
_previews_lock = threading.Lock()


def load_preview(asset_id: str) -> Image.Image:
    with _previews_lock:
        img = _previews.get(asset_id)
        if img is not None:
            _previews.move_to_end(asset_id)
            return img
    if "@" in asset_id:  # a sampled video frame: "<asset_id>@<frame index>"
        real, idx = asset_id.split("@", 1)
        path = frame_path(real, int(idx))
        if not path.exists():
            raise FileNotFoundError(f"Frame {idx} of video {real} is not cached")
        img = Image.open(path)
    else:
        data = client.thumbnail(asset_id, "preview")
        img = Image.open(io.BytesIO(data))
    img.load()
    img = img.convert("RGB")
    with _previews_lock:
        _previews[asset_id] = img
        while len(_previews) > _PREVIEW_CACHE_SIZE:
            _previews.popitem(last=False)
    return img


def frame_path(asset_id: str, index: int):
    return settings.frames_dir / asset_id / f"{index}.jpg"


def frame_key(asset_id: str, frame: int | None) -> str:
    return f"{asset_id}@{frame}" if frame is not None else asset_id


def detect(asset_id: str) -> dict:
    """{width, height, boxes:[{box, conf, label}]} for the asset's preview. Cached in SQLite."""
    det = db.get_detection(asset_id)
    if det is None:
        img = load_preview(asset_id)
        boxes = detector.detect(img)
        db.put_detection(asset_id, img.width, img.height, boxes)
        det = {"width": img.width, "height": img.height, "boxes": boxes}
    return det


def crop(img: Image.Image, box: list[float], pad: float = 0.08, square: bool = False) -> Image.Image:
    w, h = img.size
    x1, y1, x2, y2 = box[0] * w, box[1] * h, box[2] * w, box[3] * h
    bw, bh = x2 - x1, y2 - y1
    x1, y1, x2, y2 = x1 - bw * pad, y1 - bh * pad, x2 + bw * pad, y2 + bh * pad
    if square:
        side = max(x2 - x1, y2 - y1)
        cx, cy = (x1 + x2) / 2, (y1 + y2) / 2
        x1, x2, y1, y2 = cx - side / 2, cx + side / 2, cy - side / 2, cy + side / 2
        # shift back inside the image where possible
        dx = max(0, -x1) - max(0, x2 - w)
        dy = max(0, -y1) - max(0, y2 - h)
        x1, x2, y1, y2 = x1 + dx, x2 + dx, y1 + dy, y2 + dy
    x1, y1 = max(0, int(x1)), max(0, int(y1))
    x2, y2 = min(w, int(round(x2))), min(h, int(round(y2)))
    if x2 - x1 < 2 or y2 - y1 < 2:
        return img
    return img.crop((x1, y1, x2, y2))


def embed_boxes(asset_id: str, boxes: list[list[float]]) -> list[np.ndarray]:
    """CLIP embeddings for each box (cached per asset+box)."""
    out: list[np.ndarray | None] = [db.get_embedding(asset_id, b) for b in boxes]
    missing = [i for i, v in enumerate(out) if v is None]
    if missing:
        img = load_preview(asset_id)
        vecs = embedder.embed_images([crop(img, boxes[i]) for i in missing])
        for i, v in zip(missing, vecs):
            db.put_embedding(asset_id, boxes[i], v)
            out[i] = v
    return out  # type: ignore[return-value]


def analyze(asset_id: str) -> tuple[dict, list[np.ndarray]]:
    det = detect(asset_id)
    boxes = [b["box"] for b in det["boxes"]]
    return det, (embed_boxes(asset_id, boxes) if boxes else [])


def crop_jpeg(asset_id: str, box: list[float], size: int = 256) -> bytes:
    """Square JPEG thumbnail of one animal, cached on disk."""
    key = hashlib.sha1(f"{asset_id}:{db.box_key(box)}:{size}".encode()).hexdigest()
    path = settings.crops_dir / f"{key}.jpg"
    if path.exists():
        return path.read_bytes()
    img = crop(load_preview(asset_id), box, pad=0.10, square=True)
    img.thumbnail((size, size), Image.LANCZOS)
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=85)
    data = buf.getvalue()
    path.write_bytes(data)
    return data


def box_to_pixels(det: dict, box: list[float]) -> dict:
    W, H = det["width"], det["height"]
    x1, y1 = int(round(box[0] * W)), int(round(box[1] * H))
    x2, y2 = int(round(box[2] * W)), int(round(box[3] * H))
    return {"image_width": W, "image_height": H, "x": x1, "y": y1,
            "width": max(1, x2 - x1), "height": max(1, y2 - y1)}


def iou(a: list[float], b: list[float]) -> float:
    ix = max(0.0, min(a[2], b[2]) - max(a[0], b[0]))
    iy = max(0.0, min(a[3], b[3]) - max(a[1], b[1]))
    inter = ix * iy
    union = (a[2] - a[0]) * (a[3] - a[1]) + (b[2] - b[0]) * (b[3] - b[1]) - inter
    return inter / union if union > 0 else 0.0
