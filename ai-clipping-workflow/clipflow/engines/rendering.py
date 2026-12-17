"""Rendering and QC with FFmpeg (proposal section 07).

9:16 export at 1080x1920, readable captions inside platform safe areas, a hook title, loudness normalized
to -14 LUFS, and either a face-tracked crop (talking-head / IRL) or a blurred-background fit (gameplay,
two-person podcasts) so nothing important is cut off.
"""

from __future__ import annotations

import json
import re
import statistics
import subprocess
from dataclasses import dataclass
from pathlib import Path

W, H = 1080, 1920
SAFE_BOTTOM = 560  # px kept clear of platform UI (captions sit above it)
SAFE_TOP = 230


@dataclass
class Probe:
    duration: float
    width: int
    height: int
    has_audio: bool


def probe(path: str, ffprobe: str = "ffprobe") -> Probe:
    out = subprocess.run([ffprobe, "-v", "error", "-print_format", "json", "-show_streams", "-show_format", path],
                         capture_output=True, text=True, timeout=120, check=True)
    data = json.loads(out.stdout)
    v = next((s for s in data["streams"] if s["codec_type"] == "video"), None)
    if v is None:
        raise ValueError("no video stream")
    return Probe(float(data["format"].get("duration", 0)), int(v["width"]), int(v["height"]),
                 any(s["codec_type"] == "audio" for s in data["streams"]))


def face_center_x(path: str, start: float, end: float, step_s: float = 1.0) -> float | None:
    """Median horizontal face position (0..1) across the interval, or None.

    Optional: any problem here (OpenCV missing, a build without the Haar model, a decode error) falls back to
    a centred crop rather than failing the render."""
    try:
        return _face_center_x(path, start, end, step_s)
    except Exception:  # noqa: BLE001 - face tracking must never break a render
        return None


def _face_center_x(path: str, start: float, end: float, step_s: float) -> float | None:
    try:
        import cv2
    except ImportError:
        return None
    data_dir = getattr(getattr(cv2, "data", None), "haarcascades", "")
    if not data_dir or not hasattr(cv2, "CascadeClassifier"):
        return None
    cascade = cv2.CascadeClassifier(data_dir + "haarcascade_frontalface_default.xml")
    if cascade.empty():
        return None
    cap = cv2.VideoCapture(path)
    xs, t = [], start
    try:
        while t <= end:
            cap.set(cv2.CAP_PROP_POS_MSEC, t * 1000)
            ok, frame = cap.read()
            if not ok:
                break
            gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
            faces = cascade.detectMultiScale(gray, scaleFactor=1.1, minNeighbors=6, minSize=(60, 60))
            if len(faces):
                x, _, w, _ = max(faces, key=lambda f: f[2] * f[3])
                xs.append((x + w / 2) / frame.shape[1])
            t += step_s
    finally:
        cap.release()
    return statistics.median(xs) if len(xs) >= 2 else None


# ------------------------------------------------------------------ captions
def _ass_time(t: float) -> str:
    t = max(0.0, t)
    h, rem = divmod(t, 3600)
    m, s = divmod(rem, 60)
    return f"{int(h)}:{int(m):02d}:{s:05.2f}"


def _ass_text(text: str) -> str:
    return text.replace("\\", "").replace("{", "(").replace("}", ")").replace("\n", " ")


def caption_chunks(segments: list[dict], start: float, end: float, max_words: int = 4) -> list[tuple[float, float, str]]:
    """Split transcript segments inside [start, end] into short timed chunks, relative to the clip start."""
    out = []
    for seg in segments:
        if seg["end"] <= start or seg["start"] >= end:
            continue
        s0, s1 = max(seg["start"], start), min(seg["end"], end)
        words = re.sub(r"\[[^\]]*\]", "", seg["text"]).split()
        if not words:
            continue
        n_chunks = max(1, -(-len(words) // max_words))
        dur = (s1 - s0) / n_chunks
        for i in range(n_chunks):
            chunk = " ".join(words[i * max_words:(i + 1) * max_words])
            out.append((s0 - start + i * dur, s0 - start + (i + 1) * dur, chunk))
    return out


def build_ass(chunks: list[tuple[float, float, str]], title: str | None, duration: float, font: str) -> str:
    header = f"""[Script Info]
ScriptType: v4.00+
PlayResX: {W}
PlayResY: {H}
WrapStyle: 0
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Caption,{font},84,&H00FFFFFF,&H00FFFFFF,&H00000000,&H64000000,-1,0,0,0,100,100,0,0,1,6,2,2,80,80,{SAFE_BOTTOM},1
Style: Hook,{font},64,&H0000E5FF,&H00FFFFFF,&H00000000,&HAA000000,-1,0,0,0,100,100,0,0,3,18,0,8,90,90,{SAFE_TOP},1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""  # noqa: E501
    lines = []
    if title:
        lines.append(f"Dialogue: 1,{_ass_time(0)},{_ass_time(min(duration, 4.5))},Hook,,0,0,0,,{_ass_text(title.upper())}")
    for a, b, text in chunks:
        lines.append(f"Dialogue: 0,{_ass_time(a)},{_ass_time(b)},Caption,,0,0,0,,{_ass_text(text)}")
    return header + "\n".join(lines) + "\n"


# ------------------------------------------------------------------ render
def _filter(src: Probe, layout: str, face_x: float | None, ass_path: str) -> str:
    ass = ass_path.replace("\\", "/").replace(":", "\\:").replace("'", "\\'")
    if layout == "crop" and src.width / src.height > W / H:
        cw = int(src.height * W / H) // 2 * 2
        cx = (face_x if face_x is not None else 0.5) * src.width
        x = int(max(0, min(src.width - cw, cx - cw / 2)))
        video = f"[0:v]crop={cw}:{src.height}:{x}:0,scale={W}:{H}:flags=lanczos,setsar=1"
    else:  # fit: whole frame on a blurred, filled background
        # background blurred at quarter size, then scaled up: same look, a fraction of the cost
        video = (f"[0:v]split=2[bg][fg];[bg]scale={W // 4}:{H // 4}:force_original_aspect_ratio=increase,"
                 f"crop={W // 4}:{H // 4},boxblur=6:2,eq=brightness=-0.08,scale={W}:{H}[bgb];"
                 f"[fg]scale={W}:-2:flags=lanczos[fgs];"
                 f"[bgb][fgs]overlay=(W-w)/2:(H-h)/2,setsar=1")
    return f"{video},subtitles='{ass}'[v]"


def render(source: str, out_path: str, start: float, end: float, *, segments: list[dict], title: str | None,
           layout: str = "crop", font: str = "DejaVu Sans", ffmpeg: str = "ffmpeg", ffprobe: str = "ffprobe",
           work_dir: str | None = None) -> dict:
    src = probe(source, ffprobe)
    end = min(end, src.duration)
    if end - start < 3:
        raise ValueError("interval too short to render")
    face_x = face_center_x(source, start, end) if layout == "crop" else None
    chunks = caption_chunks(segments, start, end)
    work = Path(work_dir or Path(out_path).parent)
    work.mkdir(parents=True, exist_ok=True)
    ass_path = str(work / (Path(out_path).stem + ".ass"))
    Path(ass_path).write_text(build_ass(chunks, title, end - start, font), encoding="utf-8")
    fc = _filter(src, layout, face_x, ass_path)
    cmd = [ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-ss", f"{start:.3f}", "-to", f"{end:.3f}", "-i", source,
           "-filter_complex", fc, "-map", "[v]"]
    if src.has_audio:
        cmd += ["-map", "0:a:0", "-af", "loudnorm=I=-14:TP=-1.5:LRA=11", "-c:a", "aac", "-b:a", "128k", "-ar", "48000"]
    cmd += ["-c:v", "libx264", "-preset", "veryfast", "-crf", "21", "-pix_fmt", "yuv420p", "-r", "30",
            "-movflags", "+faststart", out_path]
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=900)
    if res.returncode != 0:
        raise RuntimeError(f"ffmpeg failed: {res.stderr[-1500:]}")
    return {"face_x": face_x, "layout": layout if (layout != "crop" or src.width / src.height > W / H) else "fit",
            "captions": len(chunks), "ass": ass_path, "interval": [start, end]}


def keyframe_png(path: str, at: float, ffmpeg: str = "ffmpeg") -> bytes:
    res = subprocess.run([ffmpeg, "-hide_banner", "-loglevel", "error", "-ss", f"{at:.2f}", "-i", path, "-frames:v", "1",
                          "-f", "image2pipe", "-vcodec", "png", "-"], capture_output=True, timeout=60)
    if res.returncode != 0 or not res.stdout:
        raise RuntimeError("could not extract keyframe")
    return res.stdout


# ------------------------------------------------------------------ QC
def loudness_lufs(path: str, ffmpeg: str = "ffmpeg") -> float | None:
    res = subprocess.run([ffmpeg, "-hide_banner", "-nostats", "-i", path, "-vn", "-af", "ebur128", "-f", "null", "-"],
                         capture_output=True, text=True, timeout=300)
    m = re.findall(r"I:\s+(-?[\d.]+) LUFS", res.stderr)
    return float(m[-1]) if m else None


def black_ratio(path: str, duration: float, ffmpeg: str = "ffmpeg") -> float:
    res = subprocess.run([ffmpeg, "-hide_banner", "-nostats", "-i", path, "-vf", "blackdetect=d=0.5:pix_th=0.10",
                          "-an", "-f", "null", "-"], capture_output=True, text=True, timeout=300)
    black = sum(float(x) for x in re.findall(r"black_duration:([\d.]+)", res.stderr))
    return black / duration if duration else 0.0


def quality_check(path: str, expected_s: float, captions: int, *, max_s: float | None = None, min_s: float | None = None,
                  ffmpeg: str = "ffmpeg", ffprobe: str = "ffprobe") -> dict:
    p = probe(path, ffprobe)
    failures = []
    if (p.width, p.height) != (W, H):
        failures.append(f"resolution {p.width}x{p.height}, expected {W}x{H}")
    if abs(p.duration - expected_s) > 1.0:
        failures.append(f"duration {p.duration:.1f}s, expected {expected_s:.1f}s")
    if max_s and p.duration > max_s + 0.5:
        failures.append(f"longer than destination limit {max_s}s")
    if min_s and p.duration < min_s - 0.5:
        failures.append(f"shorter than required {min_s}s")
    if not p.has_audio:
        failures.append("no audio track")
    lufs = loudness_lufs(path, ffmpeg) if p.has_audio else None
    if lufs is not None and not (-17.5 <= lufs <= -11.0):
        failures.append(f"loudness {lufs} LUFS outside -17.5..-11")
    blk = black_ratio(path, p.duration, ffmpeg)
    if blk > 0.2:
        failures.append(f"{blk:.0%} black frames")
    if captions == 0:
        failures.append("no captions")
    return {"passed": not failures, "failures": failures, "duration_s": round(p.duration, 2), "width": p.width,
            "height": p.height, "lufs": lufs, "black_ratio": round(blk, 3), "captions": captions}
