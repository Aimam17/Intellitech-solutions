"""Narrated story video and 9:16 promo clips, assembled with FFmpeg.

Each page becomes a motion-illustration segment (slow zoom or pan over the approved artwork) lasting as long as its
narration plus a short pause. Segments are concatenated; licensed music (if any) is mixed quietly under the voice;
captions come from the narration's word timings and ship as a soft subtitle track plus a WebVTT sidecar. Promo
clips take the opening pages, burn the text in (social feeds play muted) and end on a title card.
"""

from __future__ import annotations

import io
import json
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter, ImageFont

from ebookflow.render import Rendered, font_path

FPS = 25
PAUSE_S = 0.6


class VideoError(Exception):
    pass


@dataclass
class Segment:
    page: int
    image_png: bytes
    text: str
    audio: bytes
    audio_ext: str
    duration_s: float
    words: list[dict]
    motion: str = "zoom_in"


def _ffmpeg() -> str:
    exe = shutil.which("ffmpeg")
    if not exe:
        raise VideoError("ffmpeg is not installed")
    return exe


def _run(args: list[str], timeout: int = 900) -> None:
    out = subprocess.run([_ffmpeg(), "-hide_banner", "-loglevel", "error", "-y", *args],  # noqa: S603
                         capture_output=True, text=True, timeout=timeout)
    if out.returncode != 0:
        raise VideoError(f"ffmpeg failed: {out.stderr.strip()[-800:]}")


def probe(path: Path) -> dict:
    exe = shutil.which("ffprobe")
    if not exe:
        raise VideoError("ffprobe is not installed")
    out = subprocess.run([exe, "-v", "error", "-show_streams", "-show_format", "-of", "json", str(path)],  # noqa: S603
                         capture_output=True, text=True, timeout=120)
    return json.loads(out.stdout or "{}")


def _still(png: bytes, w: int, h: int, caption: str | None = None, title_card: str | None = None) -> Image.Image:
    """Artwork fitted to the frame over a blurred fill of itself; optional burned-in caption or title card."""
    art = Image.open(io.BytesIO(png)).convert("RGB")
    bg = art.copy()
    scale = max(w / bg.width, h / bg.height)
    bg = bg.resize((round(bg.width * scale), round(bg.height * scale))).filter(ImageFilter.GaussianBlur(24))
    bg = bg.crop(((bg.width - w) // 2, (bg.height - h) // 2, (bg.width - w) // 2 + w, (bg.height - h) // 2 + h))
    fit = min(w / art.width, h / art.height)
    fg = art.resize((max(1, round(art.width * fit)), max(1, round(art.height * fit))), Image.LANCZOS)
    bg.paste(fg, ((w - fg.width) // 2, (h - fg.height) // 2))
    if caption or title_card:
        d = ImageDraw.Draw(bg)
        size = max(18, w // 18)
        font = ImageFont.truetype(font_path(bold=True), size)
        text = title_card or caption
        lines, cur = [], ""
        for word in text.split():
            trial = f"{cur} {word}".strip()
            if d.textlength(trial, font=font) <= w * 0.86:
                cur = trial
            else:
                lines.append(cur)
                cur = word
        lines.append(cur)
        block_h = len(lines) * size * 1.25
        top = h * (0.4 if title_card else 0.74) - block_h / 2
        d.rectangle([0, top - size * 0.4, w, top + block_h + size * 0.3], fill=(0, 0, 0))
        for i, line in enumerate(lines):
            d.text(((w - d.textlength(line, font=font)) / 2, top + i * size * 1.25), line, font=font,
                   fill=(255, 255, 255))
    return bg


def _motion_filter(motion: str, frames: int, w: int, h: int) -> str:
    d = max(1, frames - 1)
    zoom = {"zoom_in": f"1+0.12*on/{d}", "zoom_out": f"1.12-0.12*on/{d}"}.get(motion, "1.1")
    if motion == "pan_left":
        x = f"(iw-iw/zoom)*(1-on/{d})"
    elif motion == "pan_right":
        x = f"(iw-iw/zoom)*on/{d}"
    else:
        x = "iw/2-(iw/zoom/2)"
    return (f"scale={w * 2}:{h * 2},zoompan=z='{zoom}':x='{x}':y='ih/2-(ih/zoom/2)':d={frames}:s={w}x{h}:fps={FPS},"
            "format=yuv420p")


def _segment(tmp: Path, seg: Segment, idx: int, w: int, h: int, caption: bool) -> tuple[Path, float]:
    still = tmp / f"still{idx:03d}.png"
    _still(seg.image_png, w, h, caption=seg.text if caption else None).save(still)
    audio = tmp / f"voice{idx:03d}{seg.audio_ext}"
    audio.write_bytes(seg.audio)
    duration = round(seg.duration_s + PAUSE_S, 3)
    frames = max(1, round(duration * FPS))
    out = tmp / f"seg{idx:03d}.mp4"
    _run(["-i", str(still), "-i", str(audio), "-filter_complex",
          f"[0:v]{_motion_filter(seg.motion, frames, w, h)}[v];[1:a]aresample=44100,apad[a]",
          "-map", "[v]", "-map", "[a]", "-frames:v", str(frames), "-t", f"{frames / FPS:.3f}",
          "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-c:a", "aac", "-b:a", "128k", "-ac", "2",
          str(out)])
    return out, frames / FPS


def _ts(t: float, sep: str) -> str:
    h, rem = divmod(max(0.0, t), 3600)
    m, s = divmod(rem, 60)
    return f"{int(h):02d}:{int(m):02d}:{int(s):02d}{sep}{int(round((s - int(s)) * 1000)):03d}"


def captions(segments: list[Segment], offsets: list[float], max_words: int = 7) -> list[dict]:
    cues = []
    for seg, off in zip(segments, offsets, strict=True):
        words = seg.words or [{"word": w, "start": 0, "end": seg.duration_s} for w in seg.text.split()]
        for i in range(0, len(words), max_words):
            chunk = words[i:i + max_words]
            cues.append({"start": round(off + chunk[0]["start"], 3), "end": round(off + chunk[-1]["end"], 3),
                         "text": " ".join(w["word"] for w in chunk)})
    return cues


def to_srt(cues: list[dict]) -> str:
    return "\n".join(f"{i}\n{_ts(c['start'], ',')} --> {_ts(c['end'], ',')}\n{c['text']}\n"
                     for i, c in enumerate(cues, start=1))


def to_vtt(cues: list[dict]) -> str:
    return "WEBVTT\n\n" + "\n".join(f"{_ts(c['start'], '.')} --> {_ts(c['end'], '.')}\n{c['text']}\n" for c in cues)


def _concat(tmp: Path, parts: list[Path], out: Path, reencode: bool = False, duration: float | None = None) -> None:
    listing = tmp / f"{out.stem}-list.txt"
    listing.write_text("".join(f"file '{p.name}'\n" for p in parts))
    codecs = (["-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-r", str(FPS), "-c:a", "aac", "-b:a", "128k",
               "-ar", "44100", "-ac", "2", "-movflags", "+faststart"] if reencode else ["-c", "copy"])
    if reencode and duration:  # pad audio with silence to the known length, then cut both streams there exactly
        codecs += ["-af", f"apad=whole_dur={duration:.3f}", "-t", f"{duration:.3f}"]
    _run(["-f", "concat", "-safe", "0", "-i", str(listing), *codecs, str(out)])


def render_story_video(segments: list[Segment], *, width: int = 1920, height: int = 1080,
                       music: bytes | None = None, music_ext: str = ".mp3") -> tuple[Rendered, str]:
    """Returns the MP4 (with a soft English subtitle track) and the WebVTT captions."""
    with tempfile.TemporaryDirectory() as d:
        tmp = Path(d)
        parts, offsets, t = [], [], 0.0
        for i, seg in enumerate(segments):
            path, dur = _segment(tmp, seg, i, width, height, caption=False)
            parts.append(path)
            offsets.append(t)
            t += dur
        joined = tmp / "joined.mp4"
        _concat(tmp, parts, joined)
        cues = captions(segments, offsets)
        srt = tmp / "captions.srt"
        srt.write_text(to_srt(cues))
        out = tmp / "story.mp4"
        inputs = ["-i", str(joined), "-i", str(srt)]
        if music:
            track = tmp / f"music{music_ext}"
            track.write_bytes(music)
            inputs += ["-stream_loop", "-1", "-i", str(track)]
            mix = ["-filter_complex", "[2:a]volume=0.12[m];[0:a][m]amix=inputs=2:duration=first:normalize=0[a]",
                   "-map", "0:v", "-map", "[a]", "-map", "1:s"]
        else:
            mix = ["-map", "0:v", "-map", "0:a", "-map", "1:s"]
        _run([*inputs, *mix, "-c:v", "copy", "-c:a", "aac", "-b:a", "160k", "-c:s", "mov_text",
              "-metadata:s:s:0", "language=eng", "-movflags", "+faststart", str(out)])
        info = probe(out)
        data = out.read_bytes()
    validation = validate_video(info, width, height, expect_subtitles=True, expected_s=t)
    return Rendered(data, "video/mp4", ".mp4", validation, {"duration_s": round(t, 2), "cues": len(cues)}), to_vtt(cues)


def render_promo(segments: list[Segment], title: str, *, width: int = 1080, height: int = 1920,
                 max_seconds: float = 30, min_seconds: float = 15, end_card_png: bytes | None = None) -> Rendered:
    """Vertical promo: opening pages with burned-in text, ending on a title card. 15-30 seconds."""
    with tempfile.TemporaryDirectory() as d:
        tmp = Path(d)
        parts, total = [], 0.0
        end_card_s = 3.0
        for i, seg in enumerate(segments):
            if total + seg.duration_s + PAUSE_S + end_card_s > max_seconds and total >= min_seconds - end_card_s:
                break
            path, dur = _segment(tmp, seg, i, width, height, caption=True)
            parts.append(path)
            total += dur
            if total + end_card_s >= max_seconds:
                break
        card = tmp / "card.png"
        _still(end_card_png or segments[0].image_png, width, height, title_card=f"{title} — available now").save(card)
        card_mp4 = tmp / "card.mp4"
        frames = round(end_card_s * FPS)
        _run(["-loop", "1", "-framerate", str(FPS), "-t", str(end_card_s), "-i", str(card),
              "-f", "lavfi", "-t", str(end_card_s), "-i", "anullsrc=r=44100:cl=stereo",  # silence of exact length
              "-vf", f"scale={width}:{height},format=yuv420p", "-frames:v", str(frames),
              "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-c:a", "aac", "-b:a", "128k", "-ac", "2",
              str(card_mp4)])
        parts.append(card_mp4)
        total += end_card_s
        out = tmp / "promo.mp4"
        _concat(tmp, parts, out, reencode=True, duration=total)  # the title card comes from another source: re-time on join
        info = probe(out)
        data = out.read_bytes()
    validation = validate_video(info, width, height, expect_subtitles=False, expected_s=total)
    if not min_seconds - 0.5 <= total <= max_seconds + 0.5:
        validation["warnings"].append(f"promo is {total:.1f}s (target {min_seconds:.0f}-{max_seconds:.0f}s)")
    return Rendered(data, "video/mp4", ".mp4", validation, {"duration_s": round(total, 2), "pages": len(parts) - 1})


def validate_video(info: dict, width: int, height: int, *, expect_subtitles: bool, expected_s: float) -> dict:
    errors, warnings = [], []
    streams = info.get("streams", [])
    video = next((s for s in streams if s.get("codec_type") == "video"), None)
    audio = next((s for s in streams if s.get("codec_type") == "audio"), None)
    if video is None:
        errors.append("no video stream")
    elif (video.get("width"), video.get("height")) != (width, height):
        errors.append(f"video is {video.get('width')}x{video.get('height')}, expected {width}x{height}")
    if audio is None:
        errors.append("no audio stream")
    if expect_subtitles and not any(s.get("codec_type") == "subtitle" for s in streams):
        errors.append("no caption track")
    duration = float(info.get("format", {}).get("duration", 0) or 0)
    if abs(duration - expected_s) > 1.0:
        errors.append(f"duration {duration:.1f}s differs from the narration timeline {expected_s:.1f}s (audio/video sync)")
    if video is not None and audio is not None:
        vd, ad = float(video.get("duration", duration) or duration), float(audio.get("duration", duration) or duration)
        if abs(vd - ad) > 0.5:
            errors.append(f"audio ({ad:.1f}s) and video ({vd:.1f}s) lengths differ")
    return {"ok": not errors, "errors": errors, "warnings": warnings, "tool": "ffprobe", "duration_s": round(duration, 2)}
