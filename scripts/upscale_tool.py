"""Upscale explicit story videos into their materials directory.

The third-party Real-ESRGAN engine and model remain in their existing locations.
Each input is processed sequentially in its own disposable workspace. A completed
video is first encoded as ``<name>_<label>.part.mp4`` and atomically promoted to
``<name>_<label>.mp4``, where the label is the resolution the output really has
(720p source -> 2K, 1080p source -> 4K); frame directories and partial output are
removed after every video, including failures.
"""

from __future__ import annotations

import argparse
import fnmatch
import json
import os
import re
import shutil
import subprocess
import sys
import time
from collections.abc import Callable
from fractions import Fraction
from pathlib import Path

from live_logging import LiveLog, install_interrupt_handler, progress_bar, run_logged
from upscale_batch import BATCH_SIZES, BATCH_UNSUPPORTED

REALESRGAN_DIR = Path(r"C:\to4k\Real-ESRGAN")
PYTHON_EXE = Path(sys.executable)
FFMPEG_EXE = REALESRGAN_DIR / "ffmpeg.exe"
INFERENCE_SCRIPT = REALESRGAN_DIR / "inference_realesrgan.py"
BATCH_SCRIPT = Path(__file__).resolve().with_name("upscale_batch.py")
MODEL_PATH = REALESRGAN_DIR / "weights/2x_AniScale2S_Compact_i8_60K.pth"
VIDEO_EXTS = {".mp4", ".mkv", ".mov", ".avi"}
OUTSCALE = 2.0

# Probe the upscale env's torch so a silent CPU fallback (far too slow) is caught
# before the multi-hour run starts. Runs in a subprocess to keep torch out of this one.
GPU_PROBE = (
    "import json, sys\n"
    "try:\n"
    "    import torch\n"
    "except Exception as exc:\n"
    "    print(json.dumps({'error': f'{type(exc).__name__}: {exc}'}))\n"
    "    sys.exit(0)\n"
    "d = {'torch': torch.__version__, 'available': torch.cuda.is_available(), 'count': torch.cuda.device_count()}\n"
    "if d['available'] and d['count']:\n"
    "    d['name'] = torch.cuda.get_device_name(0)\n"
    "print(json.dumps(d))\n"
)


def log(message: str, log_file: Path) -> None:
    LiveLog(log_file, "upscale").event(message)


def run(
    command: list[object],
    log_file: Path,
    cwd: Path | None = None,
    *,
    progress: Callable[[], str] | None = None,
    output_filter: Callable[[str], bool] | None = None,
) -> None:
    args = [str(part) for part in command]
    rc = run_logged(
        args, LiveLog(log_file, "upscale"), cwd=cwd, progress=progress, quiet=True, output_filter=output_filter
    )
    if rc:
        raise subprocess.CalledProcessError(rc, args)


def _frames(directory: Path, pattern: str) -> int:
    # scandir reuses directory-entry metadata instead of stat-ing every JPG
    # at each refresh, which matters for videos with tens of thousands of frames.
    with os.scandir(directory) as entries:
        return sum(entry.is_file() and fnmatch.fnmatchcase(entry.name, pattern) for entry in entries)


def video_info(video: Path) -> dict:
    """Read header metadata without decoding the entire source video.

    ffprobe is preferred, but the Real-ESRGAN bundle only ships ffmpeg, so the
    ``ffmpeg -i`` banner is parsed when no ffprobe binary is available.
    """
    candidate = FFMPEG_EXE.with_name("ffprobe" + FFMPEG_EXE.suffix)
    probe = str(candidate) if candidate.is_file() else shutil.which("ffprobe")
    info = _probe_ffprobe(probe, video) if probe else {}
    return info or _probe_ffmpeg_banner(video)


def _positive_float(value) -> float | None:
    try:
        number = float(value)
    except (ValueError, TypeError):
        return None
    return number if number > 0 else None


def _probe_ffprobe(probe: str, video: Path) -> dict:
    try:
        result = subprocess.run(
            [
                probe,
                "-v",
                "error",
                "-select_streams",
                "v:0",
                "-show_entries",
                "stream=codec_name,width,height,avg_frame_rate,r_frame_rate,nb_frames,duration:format=duration",
                "-of",
                "json",
                str(video),
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
            check=False,
        )
        if result.returncode:
            return {}
        data = json.loads(result.stdout)
        stream = data["streams"][0]
        fps = None
        for key in ("avg_frame_rate", "r_frame_rate"):
            try:
                value = float(Fraction(stream.get(key, "0")))
                if value > 0:
                    fps = value
                    break
            except (ValueError, ZeroDivisionError, TypeError):
                pass
        duration = 0.0
        for value in (stream.get("duration"), data.get("format", {}).get("duration")):
            try:
                duration = float(value)
                if duration > 0:
                    break
            except (ValueError, TypeError):
                continue
        raw_frames = stream.get("nb_frames")
        frames = int(raw_frames) if raw_frames and str(raw_frames).isdigit() else None
        estimated = not frames and bool(fps and duration > 0)
        if estimated:
            frames = round(fps * duration)
        return {
            "width": stream.get("width"),
            "height": stream.get("height"),
            "codec": stream.get("codec_name"),
            "fps": fps,
            "duration": duration,
            "frames": frames,
            "estimated": estimated,
        }
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, IndexError, TypeError, OverflowError):
        return {}


_BANNER_DURATION = re.compile(r"Duration:\s*(\d+):(\d{2}):(\d{2}(?:\.\d+)?)")
_BANNER_VIDEO = re.compile(r": Video: ([A-Za-z0-9_]+)")
_BANNER_SIZE = re.compile(r"(\d{2,5})x(\d{2,5})")
_BANNER_FPS = re.compile(r"(\d+(?:\.\d+)?)\s+(?:fps|tbr)")


def parse_ffmpeg_banner(text: str) -> dict:
    """Extract one video stream's metadata from an ``ffmpeg -i`` banner (stderr)."""
    line = next((value for value in text.splitlines() if _BANNER_VIDEO.search(value)), "")
    stream = _BANNER_VIDEO.search(line)
    size = _BANNER_SIZE.search(line)
    if stream is None or size is None:
        return {}
    duration = 0.0
    duration_match = _BANNER_DURATION.search(text)
    if duration_match:
        hours, minutes, seconds = duration_match.groups()
        duration = int(hours) * 3600 + int(minutes) * 60 + float(seconds)
    fps_match = _BANNER_FPS.search(line)
    fps = _positive_float(fps_match.group(1)) if fps_match else None
    frames = round(fps * duration) if fps and duration > 0 else None
    return {
        "width": int(size.group(1)),
        "height": int(size.group(2)),
        "codec": stream.group(1),
        "fps": fps,
        "duration": duration,
        "frames": frames,
        "estimated": bool(frames),
    }


def _probe_ffmpeg_banner(video: Path) -> dict:
    try:
        result = subprocess.run(
            [FFMPEG_EXE, "-hide_banner", "-nostdin", "-i", str(video)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
            check=False,
        )
        return parse_ffmpeg_banner(getattr(result, "stderr", "") or "")
    except (OSError, subprocess.SubprocessError, ValueError):
        return {}


def _extraction_progress(directory: Path, total: int | None, frame_label: str) -> str:
    done = _frames(directory, "frame_*.jpg")
    return f"[EXTRACT] {progress_bar(done, total)} {done}/{frame_label} frames"


def _inference_output(line: str) -> bool:
    """Hide the engine's one-line-per-image chatter, but preserve diagnostics."""
    return re.fullmatch(r"\s*(?:Testing \d+ frame_\d+|Tile \d+/\d+)\s*", line) is None


class EncoderProgress:
    def __init__(self, total: int, output: Path):
        self.total = total
        self.output = output
        self.frames = 0

    def output_line(self, line: str) -> bool:
        key, separator, value = line.strip().partition("=")
        if separator and key == "frame":
            try:
                self.frames = max(self.frames, int(value))
            except ValueError:
                pass
            return False
        return not (
            separator
            and (
                key
                in {
                    "fps",
                    "bitrate",
                    "total_size",
                    "out_time_us",
                    "out_time_ms",
                    "out_time",
                    "dup_frames",
                    "drop_frames",
                    "speed",
                    "progress",
                }
                or re.fullmatch(r"stream_\d+_\d+_q", key)
            )
        )

    def status(self) -> str:
        size = self.output.stat().st_size / 1024 / 1024 if self.output.is_file() else 0
        return (
            f"[ENCODE] {progress_bar(self.frames, self.total)} {self.frames}/{self.total} frames; output={size:.1f} MiB"
        )


def _inference_progress(directory: Path, total: int, started: float) -> str:
    done = _frames(directory, "frame_*_out.jpg")
    elapsed = max(time.monotonic() - started, 0.001)
    rate = done / elapsed
    eta = f"{max(total - done, 0) / rate:.0f}s" if rate else "unknown"
    percent = done * 100 / total if total else 0
    return (
        f"[INFERENCE] {progress_bar(done, total)} {done}/{total} frames ({percent:.1f}%); "
        f"{rate:.2f} frames/s; ETA={eta}"
    )


def check_setup() -> None:
    required = (
        ("upscale Python", PYTHON_EXE),
        ("Real-ESRGAN inference script", INFERENCE_SCRIPT),
        ("Real-ESRGAN model", MODEL_PATH),
        ("ffmpeg", FFMPEG_EXE),
    )
    missing = [f"{label}: {path}" for label, path in required if not path.is_file()]
    if missing:
        raise RuntimeError("Missing upscale dependency:\n" + "\n".join(missing))


def gpu_info() -> dict:
    """Query the upscale env's CUDA state; Real-ESRGAN must run on the GPU."""
    try:
        result = subprocess.run(
            [PYTHON_EXE, "-c", GPU_PROBE],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
            check=False,
        )
        if result.returncode == 0 and result.stdout.strip():
            for line in reversed(result.stdout.splitlines()):
                line = line.strip()
                if line.startswith("{"):
                    return json.loads(line)
        return {"error": (result.stderr or result.stdout or "GPU probe failed").strip()[:500]}
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        return {"error": f"{type(exc).__name__}: {exc}"}


def gpu_label(info: dict) -> str:
    if info.get("error"):
        return f"unavailable ({info['error']})"
    if info.get("available"):
        name = info.get("name") or f"{info.get('count', 0)} device(s)"
        return f"CUDA device 0 = {name}; torch={info.get('torch', '?')}"
    return f"CUDA unavailable; torch={info.get('torch', '?')}"


def _clean_workspace(workspace: Path, work_root: Path) -> None:
    if workspace.exists():
        shutil.rmtree(workspace)
    try:
        work_root.rmdir()
    except OSError:
        pass


def resolution_label(height: int | None) -> str:
    """Name the output by the resolution it actually has, not by a fixed label."""
    if not height or height <= 0:
        return "upscaled"
    if height >= 4320:
        return "8K"
    if height >= 2160:
        return "4K"
    if height >= 1440:
        return "2K"
    if height >= 1080:
        return "1080p"
    return f"{height}p"


def output_path(video: Path, output_dir: Path, info: dict | None = None) -> Path:
    """Output file named after the upscaled height (720p -> <name>_2K.mp4)."""
    info = video_info(video) if info is None else info
    height = info.get("height")
    target = round(height * OUTSCALE) if isinstance(height, int) and height > 0 else None
    return output_dir / f"{video.stem}_{resolution_label(target)}.mp4"


def legacy_output(video: Path, output_dir: Path) -> Path:
    """Pre-resolution-naming runs always wrote _4K.mp4; still honour them as done."""
    return output_dir / f"{video.stem}_4K.mp4"


def is_complete(video: Path, output_dir: Path) -> bool:
    """Only final, nonempty outputs count; *.part.mp4 is never a checkpoint."""
    for output in (output_path(video, output_dir), legacy_output(video, output_dir)):
        if output.is_file() and output.stat().st_size > 0:
            return True
    return False


def verify_output(output: Path, frames: int, source: dict, log_file: Path) -> dict:
    """Compare the encoded result with the source so frame loss is visible."""
    meta = video_info(output)
    if not meta:
        log("[VERIFY] Encoded output metadata unavailable; frame count unchecked", log_file)
        return {}
    out_frames = meta.get("frames")
    duration = meta.get("duration") or 0.0
    log(
        f"[VERIFY] output={meta.get('width')}x{meta.get('height')}; "
        f"fps={(meta.get('fps') or 0):.3f}; frames={out_frames if out_frames else 'unknown'}; "
        f"duration={duration:.2f}s",
        log_file,
    )
    if out_frames and abs(out_frames - frames) > 2:
        log(f"[WARNING] Encoded frame count {out_frames} differs from {frames} upscaled frames", log_file)
    source_duration = source.get("duration") or 0.0
    if source_duration and duration and abs(duration - source_duration) > 0.2:
        log(
            f"[WARNING] Encoded duration {duration:.2f}s differs from source {source_duration:.2f}s",
            log_file,
        )
    return meta


def rename_to_actual_resolution(output: Path, meta: dict, log_file: Path) -> Path:
    """Correct the suffix when the encoder produced a different height than predicted."""
    height = meta.get("height")
    if not isinstance(height, int) or height <= 0:
        return output
    expected = f"_{resolution_label(height)}.mp4"
    if output.name.endswith(expected):
        return output
    stem = output.stem[: output.stem.rfind("_")] if "_" in output.stem else output.stem
    target = output.with_name(f"{stem}{expected}")
    try:
        os.replace(output, target)
    except OSError as exc:
        log(f"[WARNING] Cannot rename {output.name} to {target.name}: {exc}", log_file)
        return output
    log(f"[RENAME] {output.name} -> {target.name} (measured {height}p)", log_file)
    return target


def _run_inference(in_frames: Path, out_frames: Path, total: int, log_file: Path, batch_size: int) -> None:
    started = time.monotonic()
    args = [
        "-n",
        "realesr-animevideov3",
        "--model_path",
        MODEL_PATH,
        "-i",
        in_frames,
        "-o",
        out_frames,
        "--outscale",
        "2",
        "--tile",
        "0",
        "-g",
        "0",
    ]

    def infer(command: list[object]) -> None:
        run(
            command,
            log_file,
            cwd=REALESRGAN_DIR,
            progress=lambda: _inference_progress(out_frames, total, started),
            output_filter=_inference_output,
        )

    # The wrapper also instruments batch=1 (decode/infer/encode split, VRAM peak),
    # which makes it the baseline for every benchmark comparison.
    try:
        infer([PYTHON_EXE, BATCH_SCRIPT, batch_size, INFERENCE_SCRIPT, *args])
        return
    except subprocess.CalledProcessError as exc:
        if exc.returncode != BATCH_UNSUPPORTED:
            raise
        log("[WARNING] Using the original single-frame CUDA inference", log_file)
    infer([PYTHON_EXE, INFERENCE_SCRIPT, *args])


def upscale(
    video: Path,
    output_dir: Path,
    work_root: Path,
    log_file: Path,
    *,
    force: bool = False,
    batch_size: int = 1,
) -> bool:
    """Upscale one video and remove all of its temporary artifacts afterward."""
    info = video_info(video)
    output = output_path(video, output_dir, info)
    # Only a source whose height could not be probed needs the post-encode rename.
    planned_height = bool(info.get("height"))
    temp_output = output.with_name(f"{output.stem}.part.mp4")
    workspace = work_root / video.stem
    in_frames = workspace / "in_frames"
    out_frames = workspace / "out_frames"
    log(f"\n=== Processing: {video.name}; source={video.stat().st_size / 1024 / 1024:.1f} MiB ===", log_file)
    log(f"[PATHS] output={output}; temporary workspace={workspace}", log_file)

    if is_complete(video, output_dir) and not force:
        _clean_workspace(workspace, work_root)
        temp_output.unlink(missing_ok=True)
        found = output if output.is_file() else legacy_output(video, output_dir)
        log(f"[SKIP] Output already exists: {found}", log_file)
        return False

    source_frames = info.get("frames")
    frame_label = ("~" if info.get("estimated") else "") + str(source_frames) if source_frames else "unknown"
    fps_label = f"{info['fps']:.3f}" if info.get("fps") else "unknown"
    duration_label = f"{info['duration']:.2f}s" if info.get("duration") else "unknown"
    log(
        f"[VIDEO INFO] resolution={info.get('width') or '?'}x{info.get('height') or '?'}; "
        f"codec={info.get('codec') or 'unknown'}; FPS={fps_label}; duration={duration_label}; frames={frame_label}",
        log_file,
    )
    _clean_workspace(workspace, work_root)
    try:
        temp_output.unlink(missing_ok=True)
        in_frames.mkdir(parents=True)
        out_frames.mkdir(parents=True)
        log("[STAGE 1/3] Extracting source frames with CUDA ffmpeg", log_file)
        run(
            [
                FFMPEG_EXE,
                "-hide_banner",
                "-loglevel",
                "warning",
                "-nostats",
                "-y",
                "-hwaccel",
                "cuda",
                "-i",
                video,
                "-q:v",
                "2",
                in_frames / "frame_%06d.jpg",
            ],
            log_file,
            progress=lambda: _extraction_progress(in_frames, source_frames, frame_label),
        )
        total = _frames(in_frames, "frame_*.jpg")
        if not total:
            raise RuntimeError("ffmpeg extracted no frames")
        # Encode at the source rate; forcing 30 fps changed both the output
        # duration and the audio/video sync whenever the source was 24/25 fps.
        fps = info.get("fps") or 30.0
        log(
            f"[EXTRACT DONE] {total} frames @ {fps:.3f} fps; "
            f"[STAGE 2/3] Real-ESRGAN 2x inference (CUDA device 0; batch={batch_size})",
            log_file,
        )
        _run_inference(in_frames, out_frames, total, log_file, batch_size)
        completed = _frames(out_frames, "frame_*_out.jpg")
        if completed != total:
            raise RuntimeError(f"Incomplete upscaled frames: {completed}/{total}")
        log(f"[INFERENCE DONE] {completed}/{total} frames; [STAGE 3/3] Encoding video and source audio", log_file)
        encoder = EncoderProgress(total, temp_output)
        run(
            [
                FFMPEG_EXE,
                "-hide_banner",
                "-loglevel",
                "warning",
                "-nostats",
                "-progress",
                "pipe:1",
                "-y",
                "-framerate",
                f"{fps:.6f}",
                "-i",
                out_frames / "frame_%06d_out.jpg",
                "-i",
                video,
                "-map",
                "0:v:0",
                "-map",
                "1:a:0",
                "-c:v",
                "h264_nvenc",
                "-preset",
                "slow",
                "-rc:v",
                "vbr_hq",
                "-cq:v",
                "19",
                "-b:v",
                "0",
                "-pix_fmt",
                "yuv420p",
                temp_output,
            ],
            log_file,
            progress=encoder.status,
            output_filter=encoder.output_line,
        )
        if not temp_output.is_file() or temp_output.stat().st_size == 0:
            raise RuntimeError("Encoder produced no video; completed output was not replaced")
        os.replace(temp_output, output)
        meta = verify_output(output, total, info, log_file)
        if not planned_height:
            output = rename_to_actual_resolution(output, meta, log_file)
        log(f"[SUCCESS] {output}; size={output.stat().st_size / 1024 / 1024:.1f} MiB", log_file)
        return True
    finally:
        _clean_workspace(workspace, work_root)
        temp_output.unlink(missing_ok=True)
        log(f"[CLEANUP] Removed temporary frames and partial output for {video.name}; source video retained", log_file)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Upscale explicit videos into one output directory")
    parser.add_argument("videos", nargs="+", type=Path, help="video files to upscale, in processing order")
    parser.add_argument(
        "--output-dir", type=Path, required=True, help="directory for <name>_<2K|4K|...>.mp4 and run_log.txt"
    )
    parser.add_argument("--work-dir", type=Path, help="temporary workspace (default: OUTPUT/.upscale_tmp)")
    parser.add_argument("--force", action="store_true", help="replace an existing completed output")
    parser.add_argument(
        "--batch-size",
        type=int,
        choices=BATCH_SIZES,
        default=os.environ.get("UPSCALE_BATCH_SIZE", "").strip() or "8",
        help="CUDA frames per batch (default: UPSCALE_BATCH_SIZE or 8, measured best on a 16 GB card)",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    if args.batch_size not in BATCH_SIZES:
        parser.error("UPSCALE_BATCH_SIZE must be one of " + ", ".join(str(size) for size in BATCH_SIZES))
    output_dir = args.output_dir.expanduser().resolve()
    output_dir.mkdir(parents=True, exist_ok=True)
    work_root = (args.work_dir or output_dir / ".upscale_tmp").expanduser().resolve()
    log_file = output_dir / "run_log.txt"
    log("===== Real-ESRGAN RUN START (append log, resume completed videos) =====", log_file)

    videos = [video.expanduser().resolve() for video in args.videos]
    invalid = [video for video in videos if not video.is_file() or video.suffix.lower() not in VIDEO_EXTS]
    if invalid:
        for video in invalid:
            log(f"[ERROR] Input video missing or unsupported: {video}", log_file)
        return 1

    if args.force or any(not is_complete(video, output_dir) for video in videos):
        try:
            check_setup()
        except RuntimeError as exc:
            log(f"[ERROR] {exc}", log_file)
            return 1
        log(
            "[UPSCALE INFO] engine=Real-ESRGAN; model=realesr-animevideov3 (outscale=2); "
            "decode=ffmpeg -hwaccel cuda; encode=h264_nvenc",
            log_file,
        )
        gpu = gpu_info()
        log(f"[GPU] {gpu_label(gpu)}", log_file)
        if gpu.get("error") or not gpu.get("available"):
            log(
                "[ERROR] Real-ESRGAN inference requires a working CUDA GPU; CPU fallback is far too slow. "
                "Fix the upscale env / NVIDIA driver, then rerun.",
                log_file,
            )
            return 1

    log(f"[INFO] Processing {len(videos)} explicit video(s)" + (" (--force)" if args.force else ""), log_file)
    failed: list[Path] = []
    done = 0
    for index, video in enumerate(videos, 1):
        log(f"[VIDEO {index}/{len(videos)}] {video.name}", log_file)
        try:
            if upscale(video, output_dir, work_root, log_file, force=args.force, batch_size=args.batch_size):
                done += 1
        except KeyboardInterrupt:
            log(
                f"[INTERRUPTED] {video.name} is unfinished; rerun the same bat to skip completed videos and retry it",
                log_file,
            )
            return 130
        except (OSError, RuntimeError, subprocess.CalledProcessError) as exc:
            failed.append(video)
            log(f"[ERROR] {video.name}: {exc}", log_file)

    if failed:
        log(f"\n===== FAILED: {len(failed)} of {len(videos)} videos =====", log_file)
        return 1

    log(f"\n===== ALL DONE ({done} upscaled, {len(videos) - done} already existed) =====", log_file)
    return 0


if __name__ == "__main__":
    install_interrupt_handler()
    sys.exit(main())
