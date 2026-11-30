"""OpenCLIP ViT-B-16 image/text embeddings. Weights download to /data/models/clip."""

from __future__ import annotations

import logging
import threading

import numpy as np
from PIL import Image

from ..config import settings
from . import pick_device

log = logging.getLogger("pet_tagger.embedder")


class Embedder:
    def __init__(self) -> None:
        self._model = None
        self._preprocess = None
        self._tokenizer = None
        self._lock = threading.Lock()
        self.device = "cpu"

    def load(self) -> None:
        with self._lock:
            if self._model is not None:
                return
            import open_clip

            self.device = pick_device(settings.device)
            cache = settings.models_dir / "clip"
            cache.mkdir(parents=True, exist_ok=True)
            log.info("Loading OpenCLIP %s/%s (downloads to %s on first run)",
                     settings.clip_model, settings.clip_pretrained, cache)
            model, _, preprocess = open_clip.create_model_and_transforms(
                settings.clip_model, pretrained=settings.clip_pretrained,
                cache_dir=str(cache), device=self.device,
            )
            model.eval()
            self._model = model
            self._preprocess = preprocess
            self._tokenizer = open_clip.get_tokenizer(settings.clip_model)
            log.info("OpenCLIP ready on %s", self.device)

    def embed_images(self, images: list[Image.Image], batch_size: int = 32) -> np.ndarray:
        self.load()
        import torch

        outs = []
        with self._lock, torch.no_grad():
            for i in range(0, len(images), batch_size):
                batch = torch.stack([self._preprocess(im.convert("RGB")) for im in images[i:i + batch_size]])
                feats = self._model.encode_image(batch.to(self.device)).float()
                feats = feats / feats.norm(dim=-1, keepdim=True)
                outs.append(feats.cpu().numpy())
        return np.concatenate(outs).astype(np.float32) if outs else np.zeros((0, 512), np.float32)

    def embed_texts(self, texts: list[str]) -> np.ndarray:
        self.load()
        import torch

        with self._lock, torch.no_grad():
            tokens = self._tokenizer(texts).to(self.device)
            feats = self._model.encode_text(tokens).float()
            feats = feats / feats.norm(dim=-1, keepdim=True)
        return feats.cpu().numpy().astype(np.float32)


embedder = Embedder()
