"""ML pieces: YOLO detector, OpenCLIP embedder, per-pet classifier."""

from __future__ import annotations


def pick_device(pref: str) -> str:
    if pref and pref != "auto":
        return pref
    try:
        import torch

        return "cuda" if torch.cuda.is_available() else "cpu"
    except Exception:  # pragma: no cover
        return "cpu"
