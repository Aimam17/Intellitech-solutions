"""Duplicate detection by event, transcript similarity and perceptual hash."""

from __future__ import annotations

import io
import re


def _shingles(text: str, k: int = 3) -> set[tuple[str, ...]]:
    words = re.findall(r"[a-z0-9']+", text.lower())
    if len(words) < k:
        return {tuple(words)} if words else set()
    return {tuple(words[i:i + k]) for i in range(len(words) - k + 1)}


def transcript_similarity(a: str, b: str) -> float:
    sa, sb = _shingles(a), _shingles(b)
    if not sa or not sb:
        return 0.0
    return len(sa & sb) / len(sa | sb)


def phash_png(png: bytes) -> str:
    import imagehash
    from PIL import Image

    return str(imagehash.phash(Image.open(io.BytesIO(png))))


def phash_distance(a: str, b: str) -> int:
    return bin(int(a, 16) ^ int(b, 16)).count("1")


def is_near_duplicate(text_a: str, text_b: str, hash_a: str | None = None, hash_b: str | None = None,
                      text_threshold: float = 0.6, hash_threshold: int = 10) -> bool:
    if transcript_similarity(text_a, text_b) >= text_threshold:
        return True
    return bool(hash_a and hash_b and phash_distance(hash_a, hash_b) <= hash_threshold)
