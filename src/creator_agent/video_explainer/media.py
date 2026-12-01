"""Local media evidence for the video explainer. No legacy tool imports or CLI state."""

from __future__ import annotations

import json
import math
import os
import re
import subprocess
from fractions import Fraction
from pathlib import Path

import cv2
import numpy as np

from creator_agent.asr.audio_extractor import find_ffmpeg
from creator_agent.asr.boundary_check import find_ffprobe
from creator_agent.translate.corrector import SubtitleCorrectionError, parse_strict_srt

_MAX_EDGE = 960


def _run(cmd: list[str], *, cwd: Path | None = None) -> str:
    try:
        proc = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    except OSError as exc:
        raise RuntimeError(f"Cannot execute {cmd[0]}: {exc}") from exc
    if proc.returncode:
        raise RuntimeError(f"{Path(cmd[0]).name} failed (exit {proc.returncode}): {proc.stderr.strip()[-1000:]}")
    return proc.stdout


def _packet_end(probe: list[str], video: Path) -> int:
    """Matroska often has no stream duration; container duration may include other tracks."""
    output = _run([*probe, "-show_entries", "packet=pts,duration", "-of", "csv=p=0", str(video)])
    # Packets can arrive in decode order; the last packet need not be the last displayed.
    pts, duration = max(
        (line.split(",", 2)[:2] for line in output.splitlines() if line.strip()), key=lambda pair: int(pair[0])
    )
    if int(duration) <= 0:
        raise ValueError("last video packet has no positive duration")
    return int(pts) + int(duration)


def _video_info(ffprobe: str, video: Path) -> dict:
    probe = [ffprobe, "-v", "error", "-select_streams", "V:0"]  # exclude attached cover art
    entries = (
        "stream=width,height,avg_frame_rate,r_frame_rate,start_pts,duration_ts,time_base:format=start_time,duration"
    )
    try:
        data = json.loads(_run([*probe, "-show_entries", entries, "-of", "json", str(video)]))
        streams = data["streams"]
        if not streams:
            raise ValueError("no video stream")
        stream = streams[0]
        width, height = int(stream["width"]), int(stream["height"])
        clock = Fraction(stream["time_base"])
        if min(width, height, clock) <= 0:
            raise ValueError("non-positive dimensions or time base")
        fps = next(
            (
                rate
                for key in ("avg_frame_rate", "r_frame_rate")
                if stream.get(key) not in (None, "0/0", "N/A") and (rate := Fraction(stream[key])) > 0
            ),
            None,
        )
        if fps is None:
            raise ValueError("missing positive video frame rate")
        # Match ffmpeg -copyts -start_at_zero: remove the container's origin, not
        # the video stream's origin (audio and video can start at different times).
        origin = round(Fraction(data["format"].get("start_time", "0")) / clock)
        if "duration_ts" in stream:
            if int(stream["duration_ts"]) <= 0:
                raise ValueError("invalid video stream duration")
            end = int(stream.get("start_pts", origin)) + int(stream["duration_ts"])
        else:
            end = _packet_end(probe, video)
        duration_ms = math.ceil((end - origin) * clock * 1000)
        if duration_ms <= 0:
            raise ValueError("no positive video duration on the playback timeline")
        info = {"duration_ms": duration_ms, "fps": float(fps), "width": width, "height": height}
        if data["format"].get("duration") not in (None, "N/A"):
            info["format_duration_ms"] = round(Fraction(data["format"]["duration"]) * 1000)
        return info
    except (KeyError, IndexError, TypeError, ValueError, ArithmeticError) as exc:
        raise RuntimeError(f"Invalid video metadata for {video}: {exc}") from exc


def _validate_jpeg(path: Path) -> None:
    # Path.read_bytes + imdecode also works with Unicode paths on Windows.
    data = path.read_bytes()
    if data.startswith(b"\xff\xd8") and data.endswith(b"\xff\xd9"):
        img = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR)
        if img is not None and max(img.shape[:2]) <= _MAX_EDGE:
            return
    raise RuntimeError(f"Invalid or oversized JPEG: {path}")


def extract_frames(video: Path, directory: Path) -> dict:
    """Sample the first non-cover video stream into a caller-owned, empty staging dir.

    One JPEG per [integer second, next second), including a partial last bin.
    ``time_ms``/``end_ms`` are coverage, *not* inferred image timestamps. Time
    zero is the container playback origin; coverage stops at the visual stream
    end (rounded up to a millisecond), not an audio-only tail. At each bin start
    select the last frame presented at or before it (first available image for
    a delayed video start). ``source_time_ms`` is that decoded input frame's
    playback PTS rounded to nearest ms; held images can repeat across bins.

    Requires ffprobe and ffmpeg with -stats_enc_pre (6+). No CFR assumption:
    ffmpeg reports the input/output PTS pair for each JPEG it actually encodes.
    Video dimensions and fps describe the input, not the scaled 1 Hz JPEGs.
    On error the caller discards the staging dir (which may contain partial output).
    """
    video = video.resolve(strict=True)
    if not directory.is_dir() or any(directory.iterdir()):
        raise ValueError(f"Expected an empty staging directory: {directory}")
    ffmpeg = find_ffmpeg(os.environ.get("FFMPEG_PATH", ""))
    ffprobe = os.environ.get("FFPROBE_PATH") or find_ffprobe(ffmpeg)
    info = _video_info(ffprobe, video)
    # With round=up a frame only becomes eligible at/after its input PTS;
    # unlike fps=1's default nearest rounding this also retains subsecond tails.
    scale = f"scale='min({_MAX_EDGE},iw)':'min({_MAX_EDGE},ih)':force_original_aspect_ratio=decrease"
    filters = f"fps=1:start_time=0:round=up,{scale}"
    stats = _run(
        [
            ffmpeg,
            "-v",
            "error",
            "-nostdin",
            "-n",
            "-xerror",
            "-copyts",
            "-start_at_zero",
            "-i",
            str(video),
            "-map",
            "0:V:0",
            "-vf",
            filters,
            "-fps_mode",
            "passthrough",
            "-q:v",
            "3",
            "-stats_enc_pre",
            "pipe:1",
            "-stats_enc_pre_fmt",
            "{pts} {tb} {ptsi} {tbi}",
            "F%04d.jpg",
        ],
        cwd=directory,  # keep '%' in the directory path out of the image2 numbering pattern
    ).splitlines()
    duration_ms = info["duration_ms"]
    count = (duration_ms + 999) // 1000
    files = sum(1 for _ in directory.iterdir())
    if len(stats) != count or files != count:
        raise RuntimeError(f"Expected {count} sampled JPEGs for {video}; got {files} files and {len(stats)} timestamps")
    frames = []
    previous_source = Fraction(0)
    for i, line in enumerate(stats):
        try:
            pts, tb, input_pts, input_tb = line.split()
            clock, input_clock = Fraction(tb), Fraction(input_tb)
            source_ms = int(input_pts) * input_clock * 1000
            if min(clock, input_clock) <= 0 or int(pts) * clock != i or not previous_source <= source_ms < duration_ms:
                raise ValueError("invalid input/output PTS pair")
            previous_source = source_ms
        except (ValueError, ArithmeticError) as exc:
            raise RuntimeError(f"Invalid FFmpeg timestamp mapping at sample {i}: {line!r}") from exc
        image = directory / f"F{i + 1:04d}.jpg"
        if not image.is_file():
            raise RuntimeError(f"Missing sampled JPEG: {image}")
        # fps=start_time=0 pads a delayed video with its first image. Never cite
        # those padded milliseconds as visual evidence before that image existed.
        start_ms = max(i * 1000, math.ceil(source_ms))
        end_ms = min((i + 1) * 1000, duration_ms)
        if start_ms >= end_ms:
            image.unlink()
            continue
        _validate_jpeg(image)
        frame_id = f"F{len(frames) + 1:04d}"
        if image.stem != frame_id:
            image = image.rename(directory / f"{frame_id}.jpg")
        frames.append(
            {
                "id": frame_id,
                "time_ms": start_ms,
                "end_ms": end_ms,
                "source_time_ms": round(source_ms),
                "image": image.name,
            }
        )
    return {"video": info, "frames": frames}


def parse_subtitles(path: Path) -> list[dict]:
    """Parse a UTF-8 SRT in file order. Overlapping dialogue is preserved.

    Like the package's strict SRT reader, require numbered, nonempty cues;
    never skip a malformed block or silently merge two cues into one body.
    """
    try:
        cues = parse_strict_srt(path)
    except SubtitleCorrectionError as exc:
        raise ValueError(str(exc)) from exc
    result = []
    for cue in cues:
        if any(int(t[3:5]) >= 60 or int(t[6:8]) >= 60 for t in (cue.start, cue.end)):
            raise ValueError(f"{path.name}: out-of-range timestamp at cue {cue.source_id}")
        if re.search(r"(?m)^\s*\d+:\d+:\d+[^\n]*-->", cue.text):
            raise ValueError(f"{path.name}: embedded timestamp in cue {cue.source_id} (missing blank separator?)")
        result.append({"id": f"D{cue.source_id:04d}", "start_ms": cue.start_ms, "end_ms": cue.end_ms, "text": cue.text})
    return result
