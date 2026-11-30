"""One-vs-rest logistic regression over CLIP crop embeddings.

For each pet: positives = that pet's refs, negatives = every other pet's refs plus
"Not my pets". predict() returns P(pet) for every crop and every pet.

When a pet has refs but there is nothing to contrast against (one pet, no
negatives), we fall back to cosine similarity with its refs, squashed into 0..1.
That works, but adding "Not my pets" makes the scores far more trustworthy.
"""

from __future__ import annotations

import logging
import threading

import numpy as np
from sklearn.linear_model import LogisticRegression

from .. import db

log = logging.getLogger("pet_tagger.classifier")

LR_C = 10.0  # unit-norm CLIP vectors need weak regularisation to give confident probabilities


def similarity_score(sim: np.ndarray, center: float = 0.80, sharpness: float = 25.0) -> np.ndarray:
    return 1.0 / (1.0 + np.exp(-(sim - center) * sharpness))


class PetClassifier:
    def __init__(self) -> None:
        self.pet_ids: list[int] = []
        self._models: dict[int, LogisticRegression] = {}
        self._fallback: dict[int, np.ndarray] = {}  # pet_id -> ref matrix
        self.version = ""

    @property
    def empty(self) -> bool:
        return not self.pet_ids

    def has_pet(self, pet_id: int) -> bool:
        return pet_id in self.pet_ids

    def fit(self, data: list[tuple[str, int | None, np.ndarray]]) -> "PetClassifier":
        """data: (kind, pet_id, embedding). For pet P the positives are P's refs; the negatives are
        other pets' refs, global negatives (pet_id None) and P's own "not this pet" negatives.
        Another pet's "not that pet" negatives are ignored for P (they might well be P)."""
        kinds = np.array([k for k, _, _ in data])
        pets = np.array([-1 if p is None else p for _, p, _ in data])
        X = np.stack([v for _, _, v in data]) if data else np.zeros((0, 512), np.float32)
        is_ref = kinds == "ref"
        self.pet_ids = sorted({int(p) for p in pets[is_ref]})
        for pid in self.pet_ids:
            pos = is_ref & (pets == pid)
            neg = (is_ref & (pets != pid)) | ((kinds == "neg") & ((pets == -1) | (pets == pid)))
            use = pos | neg
            if pos.any() and neg.any():
                m = LogisticRegression(C=LR_C, class_weight="balanced", max_iter=5000)
                m.fit(X[use], pos[use].astype(int))
                self._models[pid] = m
            else:
                self._fallback[pid] = X[pos]
        log.info("Trained classifier: %d pets (%d LR, %d similarity fallback), %d samples",
                 len(self.pet_ids), len(self._models), len(self._fallback), len(data))
        return self

    def predict(self, X: np.ndarray) -> np.ndarray:
        """(n_crops, n_pets) probabilities, columns in self.pet_ids order."""
        X = np.atleast_2d(X)
        out = np.zeros((X.shape[0], len(self.pet_ids)), np.float32)
        for j, pid in enumerate(self.pet_ids):
            if pid in self._models:
                out[:, j] = self._models[pid].predict_proba(X)[:, 1]
            else:
                refs = self._fallback[pid]
                out[:, j] = similarity_score((X @ refs.T).max(axis=1))
        return out

    def pet_scores(self, X: np.ndarray, pet_id: int) -> np.ndarray:
        if pet_id not in self.pet_ids:
            return np.zeros(np.atleast_2d(X).shape[0], np.float32)
        return self.predict(X)[:, self.pet_ids.index(pet_id)]


_lock = threading.Lock()
_current = PetClassifier()


def get_classifier() -> PetClassifier:
    """Return a classifier trained on the current refs/negatives (retrains only when they change)."""
    global _current
    version = db.samples_version()
    with _lock:
        if _current.version != version:
            clf = PetClassifier().fit(db.training_data())
            clf.version = version
            _current = clf
        return _current
