"""Image generation and narration adapters.

Fakes produce real files (PNG illustrations drawn with Pillow, WAV narration of the right length with word timings),
so the book and video pipelines run end to end without paid APIs.
"""

from __future__ import annotations

import base64
import hashlib
import io
import math
import struct
import wave
from abc import ABC, abstractmethod
from dataclasses import dataclass, field

import httpx


@dataclass
class GeneratedImage:
    png: bytes
    width: int
    height: int
    provider: str
    model: str
    cost_usd: float
    license_ref: str


@dataclass
class Narration:
    audio: bytes
    mime_type: str
    ext: str
    duration_s: float
    words: list[dict] = field(default_factory=list)  # [{word, start, end}]
    provider: str = ""
    model: str = ""
    voice: str = ""
    cost_usd: float = 0.0
    license_ref: str = ""


def _hex_to_rgb(h: str, default=(120, 160, 200)) -> tuple[int, int, int]:
    try:
        h = h.lstrip("#")
        return int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)
    except (ValueError, IndexError):
        return default


class ImageProvider(ABC):
    name = "base"

    @abstractmethod
    def generate(self, prompt: str, *, size: int = 1024, references: list[bytes] | None = None,
                 palette: list[str] | None = None, characters: list[dict] | None = None) -> GeneratedImage: ...


class FakeImages(ImageProvider):
    """Draws a simple, consistent scene: background from the palette, each character as a coloured figure."""

    name = "fake"

    def generate(self, prompt, *, size=1024, references=None, palette=None, characters=None):
        from PIL import Image, ImageDraw

        digest = hashlib.sha256(prompt.encode()).digest()
        bg = _hex_to_rgb((palette or ["#E8E3D3"])[digest[0] % max(1, len(palette or [1]))], (232, 227, 211))
        img = Image.new("RGB", (size, size), bg)
        d = ImageDraw.Draw(img)
        # ground and sky bands
        d.rectangle([0, int(size * 0.7), size, size], fill=tuple(max(0, c - 40) for c in bg))
        d.ellipse([int(size * 0.75), int(size * 0.08), int(size * 0.9), int(size * 0.23)], fill=(250, 230, 150))
        for i, ch in enumerate(characters or [{"name": "figure", "bible": {}}]):
            color = _hex_to_rgb(((ch.get("bible") or {}).get("colors") or {}).get("primary", "#7799CC"))
            x = int(size * (0.25 + 0.3 * i)) % size
            r = int(size * 0.12)
            d.ellipse([x - r, int(size * 0.45) - r, x + r, int(size * 0.45) + r], fill=color)  # body
            d.ellipse([x - r // 2, int(size * 0.27) - r // 2, x + r // 2, int(size * 0.27) + r // 2], fill=color)  # head
            d.ellipse([x - r // 6, int(size * 0.26), x - r // 12, int(size * 0.27)], fill=(30, 30, 30))
            d.ellipse([x + r // 12, int(size * 0.26), x + r // 6, int(size * 0.27)], fill=(30, 30, 30))
        buf = io.BytesIO()
        img.save(buf, "PNG")
        return GeneratedImage(buf.getvalue(), size, size, "fake", "fake-illustrator", 0.0, "generated test image")


class OpenAIImages(ImageProvider):
    """OpenAI Images API. With reference images (character sheets) it uses the edits endpoint so characters stay
    consistent; otherwise generations. Output is PNG."""

    name = "openai"
    TERMS = "https://openai.com/policies/terms-of-use"

    def __init__(self, api_key: str, model: str, cost_usd: float, client: httpx.Client | None = None):
        self.api_key, self.model, self.cost = api_key, model, cost_usd
        self.http = client or httpx.Client(timeout=180)

    def generate(self, prompt, *, size=1024, references=None, palette=None, characters=None):
        headers = {"Authorization": f"Bearer {self.api_key}"}
        dims = f"{size}x{size}"
        if references:
            files = [("image[]", (f"ref{i}.png", data, "image/png")) for i, data in enumerate(references[:4])]
            r = self.http.post("https://api.openai.com/v1/images/edits", headers=headers, files=files,
                               data={"model": self.model, "prompt": prompt, "size": dims, "n": "1"})
        else:
            r = self.http.post("https://api.openai.com/v1/images/generations", headers=headers,
                               json={"model": self.model, "prompt": prompt, "size": dims, "n": 1})
        r.raise_for_status()
        png = base64.b64decode(r.json()["data"][0]["b64_json"])
        return GeneratedImage(png, size, size, "openai", self.model, self.cost, self.TERMS)


# ---------------------------------------------------------------------------------------------- narration
class TTSProvider(ABC):
    name = "base"

    @abstractmethod
    def speak(self, text: str) -> Narration: ...


def _word_timings(text: str, duration: float) -> list[dict]:
    tokens = text.split()
    if not tokens:
        return []
    weights = [len(t) + 2 for t in tokens]
    total = sum(weights)
    t, out = 0.25, []
    usable = max(0.1, duration - 0.5)
    for tok, w in zip(tokens, weights, strict=True):
        span = usable * w / total
        out.append({"word": tok, "start": round(t, 3), "end": round(t + span, 3)})
        t += span
    return out


class FakeTTS(TTSProvider):
    """Soft tone WAV at a narration pace (2.4 words per second) with evenly spread word timings."""

    name = "fake"

    def speak(self, text):
        n_words = max(1, len(text.split()))
        duration = round(n_words / 2.4 + 0.6, 2)
        rate = 16000
        frames = int(duration * rate)
        buf = io.BytesIO()
        with wave.open(buf, "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(rate)
            w.writeframes(b"".join(struct.pack("<h", int(600 * math.sin(2 * math.pi * 220 * i / rate)))
                                   for i in range(frames)))
        return Narration(buf.getvalue(), "audio/wav", ".wav", duration, _word_timings(text, duration),
                         "fake", "fake-voice", "test", 0.0, "generated test audio")


class ElevenLabsTTS(TTSProvider):
    """ElevenLabs text-to-speech with character timestamps (POST /v1/text-to-speech/{voice}/with-timestamps)."""

    name = "elevenlabs"
    TERMS = "https://elevenlabs.io/terms-of-use"

    def __init__(self, api_key: str, voice_id: str, model: str, cost_per_1k: float, client: httpx.Client | None = None):
        if not voice_id:
            raise RuntimeError("EBOOKFLOW_ELEVENLABS_VOICE_ID is required")
        self.api_key, self.voice, self.model, self.cost_per_1k = api_key, voice_id, model, cost_per_1k
        self.http = client or httpx.Client(timeout=120)

    def speak(self, text):
        r = self.http.post(f"https://api.elevenlabs.io/v1/text-to-speech/{self.voice}/with-timestamps",
                           params={"output_format": "mp3_44100_128"}, headers={"xi-api-key": self.api_key},
                           json={"text": text, "model_id": self.model})
        r.raise_for_status()
        body = r.json()
        audio = base64.b64decode(body["audio_base64"])
        align = body.get("alignment") or {}
        words = words_from_alignment(align.get("characters", []), align.get("character_start_times_seconds", []),
                                     align.get("character_end_times_seconds", []))
        duration = max((w["end"] for w in words), default=0.0) + 0.3
        return Narration(audio, "audio/mpeg", ".mp3", round(duration, 2), words, "elevenlabs", self.model, self.voice,
                         round(len(text) / 1000 * self.cost_per_1k, 5), self.TERMS)


def words_from_alignment(chars: list[str], starts: list[float], ends: list[float]) -> list[dict]:
    words, cur, s0, e0 = [], "", None, None
    for ch, s, e in zip(chars, starts, ends, strict=False):
        if ch.isspace():
            if cur:
                words.append({"word": cur, "start": round(s0, 3), "end": round(e0, 3)})
            cur, s0 = "", None
            continue
        if s0 is None:
            s0 = s
        cur += ch
        e0 = e
    if cur:
        words.append({"word": cur, "start": round(s0, 3), "end": round(e0, 3)})
    return words
