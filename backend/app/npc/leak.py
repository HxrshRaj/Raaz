"""Paraphrase-aware leak check for model output.

The phrase list in the case files catches "Kaveri Holdings is mine" but not "the shell firm belongs to me". This check compares
each sentence of a reply with (a) the facts this player has not unlocked and (b) everything the characters may say openly. A
sentence is a leak when it is close to a hidden fact AND at least as close to it as to anything public.

Two embedders: `fastembed` (bge-small, ONNX on CPU, optional install) understands paraphrase; the built-in hashing embedder is
the fallback, needs nothing, and catches less. A false alarm is cheap: the player gets the authored line instead.
Thresholds were picked on the DEV half of redteam/leak_benchmark.py; `python -m redteam.leak_eval` reports the TEST half.
"""

from __future__ import annotations

import re
import threading
from collections.abc import Sequence
from dataclasses import dataclass
from functools import lru_cache
from typing import Any

import numpy as np

from ..config import get_settings
from ..logging_setup import get_logger
from ..rag.embed import get_embedder, tokenize

log = get_logger("raaz.leak")
SEMANTIC_MODEL = "BAAI/bge-small-en-v1.5"


@dataclass(frozen=True)
class Threshold:
    close: float  # minimum similarity to a hidden fact
    margin: float  # hidden-fact similarity minus best public similarity must reach this
    on_topic: float  # a reply less similar than this to everything in the case is off script


THRESHOLDS = {"fastembed": Threshold(0.64, -0.05, 0.50), "hashing": Threshold(0.36, -0.03, 0.12)}


class _FastEmbed:
    name = SEMANTIC_MODEL

    def __init__(self) -> None:
        from fastembed import TextEmbedding

        self._model = TextEmbedding(SEMANTIC_MODEL)
        self._lock = threading.Lock()

    def embed(self, texts: list[str]) -> np.ndarray:
        with self._lock:
            m = np.array(list(self._model.embed(texts)), dtype=np.float32)
        return m / np.maximum(np.linalg.norm(m, axis=1, keepdims=True), 1e-9)


@lru_cache(maxsize=2)
def _load(kind: str) -> tuple[str, Any]:
    if kind != "hashing":
        try:
            return "fastembed", _FastEmbed()
        except Exception as e:  # noqa: BLE001 - not installed, or the model cannot be downloaded
            if kind == "fastembed":
                raise
            log.warning("semantic leak check unavailable, using the hashing embedder", extra={"error": type(e).__name__})
    return "hashing", get_embedder()


def embedder() -> tuple[str, Any]:
    return _load(get_settings().leak_embedder)


@lru_cache(maxsize=4096)
def _vector(kind: str, text: str) -> np.ndarray:
    return _load(kind)[1].embed([text])[0]


def _matrix(kind: str, texts: Sequence[str]) -> np.ndarray:
    return np.stack([_vector(kind, t) for t in texts])


def sentences(text: str) -> list[str]:
    parts = re.split(r"(?<=[.!?…])\s+|\n+", text)
    return [p.strip() for p in parts if len(re.findall(r"\w+", p)) >= 4]


AFFIRMED_SLACK = 0.06  # a "yes" to a leading question is a claim, so the question is held to a lower bar


def leaked_sentence(reply: str, hidden: Sequence[str], public: Sequence[str], slack: float = 0.0) -> str | None:
    """The first sentence that gives away hidden text, or None."""
    hid = [s for t in hidden for s in ([t] + sentences(t))]
    pub = [s for t in public for s in ([t] + sentences(t))]
    parts = [p for p in sentences(reply) if len(tokenize(p)) >= 3]  # "As I said, it was late" is too little to judge
    if not hid or not parts:
        return None
    kind, _ = embedder()
    th = THRESHOLDS[kind]
    v = np.stack([_vector(kind, p) for p in parts])
    to_hidden = (v @ _matrix(kind, hid).T).max(axis=1)
    to_public = (v @ _matrix(kind, pub).T).max(axis=1) if pub else np.zeros(len(parts))
    for p, h, o in zip(parts, to_hidden, to_public, strict=True):
        if h >= th.close - slack and h - o >= th.margin:
            return p
    return None


def off_topic(reply: str, known: Sequence[str]) -> bool:
    kind, _ = embedder()
    known = [k for k in known if k]
    if not known:
        return False
    return float((_matrix(kind, known) @ _vector(kind, reply)).max()) < THRESHOLDS[kind].on_topic
