"""Transcription adapters. ``provided`` uses a creator/partner transcript; ``faster_whisper`` runs locally."""

from __future__ import annotations

from abc import ABC, abstractmethod


class Transcriber(ABC):
    name = "base"

    @abstractmethod
    def transcribe(self, media_path: str, provided: list[dict] | None = None) -> list[dict]:
        """Return [{start, end, text, speaker?}] in seconds."""


class ProvidedTranscriber(Transcriber):
    name = "provided"

    def transcribe(self, media_path, provided=None):
        if not provided:
            raise ValueError("no transcript supplied; upload one or configure CLIPFLOW_TRANSCRIBER=faster_whisper")
        return sorted(({"start": float(s["start"]), "end": float(s["end"]), "text": str(s["text"]),
                        **({"speaker": s["speaker"]} if s.get("speaker") else {}),
                        **({"new_speaker": True} if s.get("new_speaker") else {})} for s in provided),
                      key=lambda s: s["start"])


class FasterWhisperTranscriber(Transcriber):
    """Local Whisper (GPU if available). Install the ``whisper`` extra."""

    name = "faster_whisper"

    def __init__(self, model_size: str = "small", device: str = "auto"):
        from faster_whisper import WhisperModel

        self.model = WhisperModel(model_size, device=device, compute_type="auto")

    def transcribe(self, media_path, provided=None):
        segments, _ = self.model.transcribe(media_path, vad_filter=True, word_timestamps=False)
        return [{"start": s.start, "end": s.end, "text": s.text.strip()} for s in segments]


def transcriber_for(name: str) -> Transcriber:
    if name == "faster_whisper":
        return FasterWhisperTranscriber()
    return ProvidedTranscriber()
