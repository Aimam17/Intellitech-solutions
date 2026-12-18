"""The heavy work of production, runnable in the main worker (CPU) or by a GPU agent.

Inputs and outputs are plain JSON so the same function runs locally or on a rented GPU pod.
"""

from __future__ import annotations

from pathlib import Path

from clipflow.engines import dedupe, rendering


def run_render(src_path: str, inputs: dict, work_dir: str, *, ffmpeg: str = "ffmpeg", ffprobe: str = "ffprobe",
               font: str = "DejaVu Sans", face_model: str | None = None, encoder: str = "libx264") -> dict:
    """Render + QC + fingerprint. Returns paths of the outputs and a JSON-safe result."""
    out = str(Path(work_dir) / inputs["out_name"])
    info = rendering.render(src_path, out, inputs["start"], inputs["end"], segments=inputs.get("segments") or [],
                            title=inputs.get("title"), layout=inputs.get("layout", "crop"), font=font, ffmpeg=ffmpeg,
                            ffprobe=ffprobe, work_dir=work_dir, face_model=face_model, encoder=encoder)
    duration = inputs["end"] - inputs["start"]
    qc = rendering.quality_check(out, duration, info["captions"], max_s=inputs.get("max_s"), min_s=inputs.get("min_s"),
                                 ffmpeg=ffmpeg, ffprobe=ffprobe)
    from clipflow.integrations.storage import sha256_file

    phash = dedupe.phash_png(rendering.keyframe_png(out, min(2.0, duration / 2), ffmpeg))
    return {"out_path": out, "ass_path": info["ass"],
            "result": {"qc": qc, "info": {k: v for k, v in info.items() if k != "ass"}, "sha256": sha256_file(out),
                       "phash": phash, "encoder": encoder}}


def run_transcribe(src_path: str, inputs: dict, model_size: str = "large-v3-turbo") -> dict:
    from clipflow.engines.transcription import FasterWhisperTranscriber

    return {"segments": FasterWhisperTranscriber(model_size, device="auto").transcribe(src_path)}
