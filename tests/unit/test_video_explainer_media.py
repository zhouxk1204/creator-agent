from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import cv2
import numpy as np
import pytest

from creator_agent.video_explainer import media


@pytest.fixture
def ffmpeg() -> str:
    binary = shutil.which("ffmpeg")
    if not binary or not shutil.which("ffprobe"):
        pytest.skip("real media fixture requires FFmpeg and ffprobe")
    return binary


@pytest.mark.parametrize(
    ("nframes", "duration", "source_times"), [(53, 2211, [0, 959, 1960]), (1, 42, [0])], ids=["fractional-fps", "short"]
)
def test_fractional_cfr_and_partial_last_bin(tmp_path: Path, ffmpeg: str, nframes, duration, source_times):
    video = tmp_path / "画面 例.mp4"
    staging = tmp_path / "帧 %2d"
    staging.mkdir()
    subprocess.run(
        [
            ffmpeg,
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=s=64x48:r=24000/1001",
            "-frames:v",
            str(nframes),
            "-c:v",
            "mpeg4",
            str(video),
        ],
        check=True,
    )

    manifest = media.extract_frames(video, staging)
    assert manifest["video"]["fps"] == pytest.approx(24000 / 1001)
    assert (manifest["video"]["width"], manifest["video"]["height"]) == (64, 48)
    assert manifest["video"]["duration_ms"] == duration
    frames = manifest["frames"]
    assert [f["source_time_ms"] for f in frames] == source_times
    for i, frame in enumerate(frames):
        label = f"F{i + 1:04d}"
        assert frame == {
            "id": label,
            "image": f"{label}.jpg",
            "time_ms": i * 1000,
            "end_ms": min((i + 1) * 1000, duration),
            "source_time_ms": source_times[i],
        }
        data = (staging / frame["image"]).read_bytes()
        assert cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR).shape == (48, 64, 3)


def test_vfr_matches_displayed_image_not_nominal_fps_or_bin_timestamp(tmp_path: Path, ffmpeg: str):
    video = tmp_path / "ずれ.mkv"
    staging = tmp_path / "staging"
    staging.mkdir()
    # Four different gray levels at 0.0, 0.7, 2.2, 3.1 on the playback timeline.
    # Nonzero container PTS origin and Matroska (no stream.duration_ts); no frame
    # begins in [1,2), and the held 0.7s image is still on screen at 2s.
    filters = r"geq=lum='32+5*N':cb=128:cr=128,select='eq(n,0)+eq(n,7)+eq(n,22)+eq(n,31)'"
    subprocess.run(
        [
            ffmpeg,
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "nullsrc=s=1000x50:r=10:d=3.2",
            "-vf",
            filters,
            "-fps_mode",
            "vfr",
            "-c:v",
            "ffv1",
            "-output_ts_offset",
            "3.6",
            str(video),
        ],
        check=True,
    )

    result = media.extract_frames(video, staging)
    assert result["video"]["width"] == 1000
    assert result["video"]["duration_ms"] == 3200
    frames = result["frames"]
    assert [(f["time_ms"], f["end_ms"], f["source_time_ms"]) for f in frames] == [
        (0, 1000, 0),
        (1000, 2000, 700),
        (2000, 3000, 700),
        (3000, 3200, 2200),
    ]
    levels = []
    for frame in frames:
        data = (staging / frame["image"]).read_bytes()
        img = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR)
        assert img.shape == (48, 960, 3)
        levels.append(float(img.mean()))
    # Check actual pixels, not just what the manifest says was written.
    assert levels == pytest.approx([(32 + 5 * n - 16) * 255 / 219 for n in [0, 7, 7, 22]], abs=3)


def test_audio_does_not_shift_video_pts_or_extend_visual_evidence(tmp_path: Path, ffmpeg: str):
    video = tmp_path / "delayed.mkv"
    staging = tmp_path / "frames"
    staging.mkdir()
    subprocess.run(
        [
            ffmpeg,
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "anullsrc=d=5",
            "-itsoffset",
            "1.2",
            "-f",
            "lavfi",
            "-i",
            "color=s=32x32:d=1.4:r=10",
            "-c:v",
            "ffv1",
            "-c:a",
            "pcm_s16le",
            str(video),
        ],
        check=True,
    )
    result = media.extract_frames(video, staging)
    assert result["video"]["duration_ms"] == 2600
    assert result["video"]["format_duration_ms"] == 5000
    assert [(f["time_ms"], f["source_time_ms"]) for f in result["frames"]] == [(1200, 1200), (2000, 2000)]
    assert result["frames"][-1]["end_ms"] == 2600


def test_subtitles_preserve_bom_crlf_multiline_and_overlap(tmp_path: Path):
    source = tmp_path / "対話.srt"
    source.write_bytes(
        (
            "1\r\n00:00:00,010 --> 00:00:01,120\r\n上段\r\n下段\r\n\r\n2\r\n00:00:01.000 --> 00:00:02.050\r\nA --> B"
        ).encode("utf-8-sig")
    )
    assert media.parse_subtitles(source) == [
        {"id": "D0001", "start_ms": 10, "end_ms": 1120, "text": "上段\n下段"},
        {"id": "D0002", "start_ms": 1000, "end_ms": 2050, "text": "A --> B"},
    ]


@pytest.mark.parametrize(
    "invalid",
    [
        "",
        "1\n00:00:00,000 --> 00:00:01,000",
        "1\n00:00:01,000 --> 00:00:01,000\nzero",
        "1\n00:00:02,000 --> 00:00:01,000\nbackwards",
        "1\n00:60:00,000 --> 02:00:00,000\ninvalid minute",
        "1\n00:00:11,000 --> 00:00:60,000\ninvalid second",
        "1\n0 --> 1\ninvalid timestamp",
        "1\n00:00:00,000 --> 00:00:01,000\none\n\n2\nbad\nsecond",
        "1\n00:00:00,000 --> 00:00:01,000\none\n2\n00:00:01,000 --> 00:00:02,000\ntwo",
    ],
)
def test_invalid_subtitle_evidence_fails_whole_parse(tmp_path: Path, invalid: str):
    source = tmp_path / "broken.srt"
    source.write_text(invalid, encoding="utf-8")
    with pytest.raises(ValueError):
        media.parse_subtitles(source)


def test_missing_binaries_or_nonempty_destination(tmp_path: Path, monkeypatch):
    video = tmp_path / "not decoded.mp4"
    video.touch()
    staging = tmp_path / "frames"
    staging.mkdir()
    monkeypatch.setenv("PATH", "")
    monkeypatch.delenv("FFMPEG_PATH", raising=False)
    monkeypatch.delenv("FFPROBE_PATH", raising=False)
    with pytest.raises(RuntimeError, match="ffmpeg not found"):
        media.extract_frames(video, staging)
    monkeypatch.setenv("FFMPEG_PATH", str(tmp_path / "ffmpeg"))
    with pytest.raises(RuntimeError, match="ffprobe not found"):
        media.extract_frames(video, staging)
    (staging / "F0001.jpg").write_bytes(b"existing evidence")
    with pytest.raises(ValueError, match="empty staging"):
        media.extract_frames(video, staging)
    assert (staging / "F0001.jpg").read_bytes() == b"existing evidence"


@pytest.mark.parametrize("failure", ["no-stream", "bad-fps", "missing-image", "bad-image", "invalid-pts"])
def test_invalid_outputs_fail_instead_of_publishing_manifest(tmp_path: Path, monkeypatch, failure: str):
    video = tmp_path / "media.mp4"
    video.touch()
    staging = tmp_path / "frames"
    staging.mkdir()
    monkeypatch.setenv("FFMPEG_PATH", "ffmpeg")
    monkeypatch.setenv("FFPROBE_PATH", "ffprobe")

    def fake_run(cmd, *, cwd=None):
        if cmd[0] == "ffprobe":
            stream = {
                "width": 20,
                "height": 20,
                "time_base": "1/1000",
                "avg_frame_rate": "0/0" if failure == "bad-fps" else "24/1",
                "duration_ts": 150,
            }
            return json.dumps({"streams": [] if failure == "no-stream" else [stream], "format": {}})
        if failure != "missing-image":
            (cwd / "F0001.jpg").write_bytes(b"\xff\xd8corrupted JPEG data\xff\xd9")
        return "0 1/1 25 0/1" if failure == "invalid-pts" else "0 1/1 0 1/1000"

    monkeypatch.setattr(media, "_run", fake_run)
    errors = {
        "no-stream": "no video stream",
        "bad-fps": "frame rate",
        "missing-image": "Expected 1 sampled JPEG",
        "bad-image": "Invalid or oversized JPEG",
        "invalid-pts": "timestamp mapping",
    }
    with pytest.raises(RuntimeError, match=errors[failure]):
        media.extract_frames(video, staging)
