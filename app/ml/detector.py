"""YOLOv8 (COCO) animal detector. Weights download to /data/models on first use."""

from __future__ import annotations

import logging
import threading

from PIL import Image

from ..config import settings
from . import pick_device

log = logging.getLogger("pet_tagger.detector")

# COCO class ids that are animals
ANIMALS = {14: "bird", 15: "cat", 16: "dog", 17: "horse", 18: "sheep", 19: "cow",
           20: "elephant", 21: "bear", 22: "zebra", 23: "giraffe"}

MIN_SIDE = 0.04  # ignore boxes narrower/shorter than 4% of the image


class Detector:
    def __init__(self) -> None:
        self._model = None
        self._lock = threading.Lock()
        self.device = "cpu"

    def load(self) -> None:
        with self._lock:
            if self._model is not None:
                return
            from ultralytics import YOLO

            path = settings.models_dir / settings.yolo_model
            if not path.exists():
                log.info("Downloading %s to %s (first run only)", settings.yolo_model, path)
            # Ultralytics downloads known asset names straight to the given path.
            self._model = YOLO(str(path))
            self.device = pick_device(settings.device)
            log.info("YOLO ready on %s", self.device)

    def detect(self, img: Image.Image) -> list[dict]:
        """Return [{box: [x1,y1,x2,y2] normalised, conf, label}] for animals, best first."""
        self.load()
        w, h = img.size
        with self._lock:
            res = self._model.predict(
                img, conf=settings.yolo_conf, classes=list(ANIMALS), agnostic_nms=True,
                device=self.device, verbose=False,
            )[0]
        out = []
        for xyxy, conf, cls in zip(res.boxes.xyxy.tolist(), res.boxes.conf.tolist(), res.boxes.cls.tolist()):
            x1, y1, x2, y2 = xyxy
            box = [max(0.0, x1 / w), max(0.0, y1 / h), min(1.0, x2 / w), min(1.0, y2 / h)]
            if box[2] - box[0] < MIN_SIDE or box[3] - box[1] < MIN_SIDE:
                continue
            out.append({"box": [round(v, 4) for v in box], "conf": round(float(conf), 3),
                        "label": ANIMALS.get(int(cls), "animal")})
        out.sort(key=lambda d: d["conf"], reverse=True)
        return out


detector = Detector()
