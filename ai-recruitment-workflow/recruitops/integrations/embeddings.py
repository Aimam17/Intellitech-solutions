"""Text embeddings for semantic talent-pool search (stored with pgvector).

Only a candidate's redacted skills summary is embedded: no name, contact details, address, dates or protected-trait
lines (redact.py runs first). Voyage embeddings are normalized, so cosine similarity is the dot product.
"""

from __future__ import annotations

import hashlib
import math
from abc import ABC, abstractmethod

import httpx

from recruitops.models import EMBEDDING_DIM


class Embeddings(ABC):
    model = "base"

    @abstractmethod
    def embed(self, texts: list[str], input_type: str) -> list[list[float]]: ...


class FakeEmbeddings(Embeddings):
    """Deterministic bag-of-words vectors: related texts share words, so they land close together."""

    model = "fake-bow"

    def embed(self, texts, input_type):
        out = []
        for t in texts:
            v = [0.0] * EMBEDDING_DIM
            for word in t.lower().replace(",", " ").replace(".", " ").split():
                if len(word) > 2:
                    v[int(hashlib.sha256(word.encode()).hexdigest(), 16) % EMBEDDING_DIM] += 1.0
            n = math.sqrt(sum(x * x for x in v)) or 1.0
            out.append([x / n for x in v])
        return out


class VoyageEmbeddings(Embeddings):
    url = "https://api.voyageai.com/v1/embeddings"

    def __init__(self, api_key: str, model: str = "voyage-4", client: httpx.Client | None = None):
        self.model = model
        self.http = client or httpx.Client(timeout=30, headers={"Authorization": f"Bearer {api_key}"})

    def embed(self, texts, input_type):
        r = self.http.post(self.url, json={"input": texts, "model": self.model, "input_type": input_type,
                                           "output_dimension": EMBEDDING_DIM})
        r.raise_for_status()
        return [d["embedding"] for d in sorted(r.json()["data"], key=lambda d: d["index"])]


def cosine(a: list[float], b: list[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b, strict=False))
    na, nb = math.sqrt(sum(x * x for x in a)), math.sqrt(sum(y * y for y in b))
    return dot / (na * nb) if na and nb else 0.0
