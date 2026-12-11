from __future__ import annotations

import json
import subprocess
import sys
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import cv2
import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))

import upscale_batch as batch  # noqa: E402
import upscale_tool as tool  # noqa: E402


@pytest.fixture
def setup(tmp_path, monkeypatch):
    output = tmp_path / "素材 output !"
    output.mkdir()
    videos = [output / f"941_{index}.mp4" for index in (1, 2)]
    for video in videos:
        video.write_bytes(b"original")
    monkeypatch.setattr(tool, "check_setup", lambda: None)
    monkeypatch.setattr(tool, "gpu_info", lambda: {"available": True, "count": 1})
    monkeypatch.delenv("UPSCALE_BATCH_SIZE", raising=False)
    monkeypatch.setattr(
        tool,
        "video_info",
        lambda video: {
            "width": 1920,
            "height": 1080,
            "fps": 30.0,
            "duration": 1 / 30,
            "frames": 1,
            "codec": "h264",
            "estimated": False,
        },
    )
    return output, videos


def fake_commands(monkeypatch, output, *, failure_stage=None):
    calls = []

    def run(command, log_file, cwd=None, **kwargs):
        calls.append(command)
        stage = (len(calls) - 1) % 3 + 1
        if stage == 1:
            frame = Path(command[-1]).with_name("frame_000001.jpg")
            if "941_2" in str(frame):
                assert not (output / ".upscale_tmp/941_1").exists()
                assert not (output / "941_1_4K.part.mp4").exists()
            frame.write_bytes(b"original frame")
        elif stage == 2:
            (Path(command[command.index("-o") + 1]) / "frame_000001_out.jpg").write_bytes(b"upscaled frame")
        else:
            Path(command[-1]).write_bytes(b"upscaled video")
        if failure_stage == stage:
            raise subprocess.CalledProcessError(1, command)

    monkeypatch.setattr(tool, "run", run)
    return calls


def test_only_explicit_videos_are_upscaled_and_cleaned_before_the_next(setup, monkeypatch):
    output, videos = setup
    unrelated = output / "old_3.mp4"
    unrelated.write_bytes(b"not part of this run")
    calls = fake_commands(monkeypatch, output)
    assert tool.main([*(str(video) for video in videos), "--output-dir", str(output)]) == 0
    assert len(calls) == 6
    assert (output / "941_1_4K.mp4").read_bytes() == b"upscaled video"
    assert (output / "941_2_4K.mp4").read_bytes() == b"upscaled video"
    assert not (output / "old_3_4K.mp4").exists()
    assert not (output / ".upscale_tmp").exists()
    assert not list(output.glob("*.part.mp4"))
    assert all(video.read_bytes() == b"original" for video in videos)
    assert (output / "run_log.txt").is_file()
    assert str(output) in str(calls[0][-1])


@pytest.mark.parametrize("failure_stage", [1, 2, 3])
def test_failure_removes_frames_and_partial_video_without_replacing_existing(setup, monkeypatch, failure_stage):
    output, videos = setup
    complete = output / "941_1_4K.mp4"
    complete.write_bytes(b"previous good output")
    fake_commands(monkeypatch, output, failure_stage=failure_stage)
    assert tool.main([str(videos[0]), "--output-dir", str(output), "--force"]) == 1
    assert complete.read_bytes() == b"previous good output"
    assert not (output / ".upscale_tmp").exists()
    assert not list(output.glob("*.part.mp4"))
    assert videos[0].read_bytes() == b"original"


def test_empty_output_is_regenerated_instead_of_skipped(setup, monkeypatch):
    output, videos = setup
    (output / "941_1_4K.mp4").touch()
    fake_commands(monkeypatch, output)
    assert tool.main([str(videos[0]), "--output-dir", str(output)]) == 0
    assert (output / "941_1_4K.mp4").read_bytes() == b"upscaled video"
    assert not (output / ".upscale_tmp").exists()


def test_existing_output_skip_cleans_stale_temporary_files(setup, monkeypatch):
    output, videos = setup
    (output / "941_1_4K.mp4").write_bytes(b"done")
    (output / "941_1_4K.part.mp4").write_bytes(b"partial")
    frames = output / ".upscale_tmp/941_1/in_frames"
    frames.mkdir(parents=True)
    (frames / "old.jpg").write_bytes(b"frame")
    run = Mock()
    monkeypatch.setattr(tool, "run", run)
    assert tool.main([str(videos[0]), "--output-dir", str(output)]) == 0
    run.assert_not_called()
    assert not (output / ".upscale_tmp").exists()
    assert not list(output.glob("*.part.mp4"))


def test_one_failed_video_does_not_block_the_second(setup, monkeypatch):
    output, videos = setup
    calls = fake_commands(monkeypatch, output)
    real_run = tool.run

    def fail_first(command, log_file, cwd=None, **kwargs):
        if command[-1] == output / "941_1_4K.part.mp4":
            real_run(command, log_file, cwd, **kwargs)
            raise subprocess.CalledProcessError(1, command)
        real_run(command, log_file, cwd, **kwargs)

    monkeypatch.setattr(tool, "run", fail_first)
    assert tool.main([*(str(video) for video in videos), "--output-dir", str(output)]) == 1
    assert len(calls) == 6
    assert not (output / "941_1_4K.mp4").exists()
    assert (output / "941_2_4K.mp4").read_bytes() == b"upscaled video"
    assert not (output / ".upscale_tmp").exists()


def test_missing_explicit_input_fails_without_processing_the_directory(setup, monkeypatch):
    output, videos = setup
    run = Mock()
    monkeypatch.setattr(tool, "run", run)
    assert tool.main([str(videos[0]), str(output / "941_3.mp4"), "--output-dir", str(output)]) == 1
    run.assert_not_called()


def test_custom_work_directory_preserves_unrelated_contents(setup, monkeypatch, tmp_path):
    output, videos = setup
    work = tmp_path / "work"
    work.mkdir()
    unrelated = work / "keep.txt"
    unrelated.write_text("keep", encoding="utf-8")
    fake_commands(monkeypatch, output)
    assert tool.main([str(videos[0]), "--output-dir", str(output), "--work-dir", str(work)]) == 0
    assert set(work.iterdir()) == {unrelated}


def test_frame_directory_creation_failure_still_cleans_workspace(setup, monkeypatch):
    output, videos = setup
    original = Path.mkdir

    def mkdir(path, *args, **kwargs):
        if path.name == "out_frames":
            raise OSError("disk full")
        original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "mkdir", mkdir)
    assert tool.main([str(videos[0]), "--output-dir", str(output)]) == 1
    assert not (output / ".upscale_tmp").exists()


@pytest.mark.parametrize("stage", [1, 2, 3])
def test_interrupt_then_resume_skips_finished_video_and_restarts_frames(setup, monkeypatch, stage):
    output, videos = setup
    complete = output / "941_1_4K.mp4"
    complete.write_bytes(b"completed video")
    calls = fake_commands(monkeypatch, output)
    fake_run = tool.run

    def interrupt(command, log_file, cwd=None, **kwargs):
        fake_run(command, log_file, cwd, **kwargs)
        if len(calls) == stage:
            raise KeyboardInterrupt

    monkeypatch.setattr(tool, "run", interrupt)
    argv = [*(str(video) for video in videos), "--output-dir", str(output)]
    assert tool.main(argv) == 130
    assert complete.read_bytes() == b"completed video"
    assert not (output / "941_2_4K.mp4").exists()
    assert not (output / ".upscale_tmp").exists()
    assert not list(output.glob("*.part.mp4"))

    # Also simulate debris from closing the terminal without a graceful interrupt.
    frames = output / ".upscale_tmp/941_2/out_frames"
    frames.mkdir(parents=True)
    (frames / "stale.jpg").write_bytes(b"unfinished frame")
    (output / "941_2_4K.part.mp4").write_bytes(b"unfinished encoding")
    resumed = fake_commands(monkeypatch, output)
    fake_run = tool.run

    def restart(command, log_file, cwd=None, **kwargs):
        if not resumed:
            assert "941_2" in str(command[-1])
            assert "in_frames" in str(command[-1])
            assert not (frames / "stale.jpg").exists()
            assert not (output / "941_2_4K.part.mp4").exists()
        fake_run(command, log_file, cwd, **kwargs)

    monkeypatch.setattr(tool, "run", restart)
    assert tool.main(argv) == 0
    assert len(resumed) == 3
    assert complete.read_bytes() == b"completed video"
    assert (output / "941_2_4K.mp4").read_bytes() == b"upscaled video"
    assert all(video.read_bytes() == b"original" for video in videos)
    text = (output / "run_log.txt").read_text(encoding="utf-8")
    assert text.count("Real-ESRGAN RUN START") == 2
    assert "[INTERRUPTED]" in text
    assert "[SKIP]" in text


def test_all_completed_videos_skip_without_gpu_dependencies(setup, monkeypatch):
    output, videos = setup
    for video in videos:
        (output / f"{video.stem}_4K.mp4").write_bytes(b"complete")
    check = Mock(side_effect=RuntimeError("GPU unavailable"))
    monkeypatch.setattr(tool, "check_setup", check)
    run = Mock()
    monkeypatch.setattr(tool, "run", run)
    assert tool.main([*(str(video) for video in videos), "--output-dir", str(output)]) == 0
    check.assert_not_called()
    run.assert_not_called()


@pytest.mark.parametrize("missing_stage", [1, 2, 3])
def test_success_exit_without_complete_artifacts_is_not_a_checkpoint(setup, monkeypatch, missing_stage):
    output, videos = setup
    previous = output / "941_1_4K.mp4"
    previous.write_bytes(b"previous good output")
    calls = fake_commands(monkeypatch, output)
    fake_run = tool.run

    def missing(command, log_file, cwd=None, **kwargs):
        fake_run(command, log_file, cwd, **kwargs)
        if len(calls) == missing_stage:
            if missing_stage == 1:
                Path(command[-1]).with_name("frame_000001.jpg").unlink()
            elif missing_stage == 2:
                (Path(command[command.index("-o") + 1]) / "frame_000001_out.jpg").unlink()
            else:
                Path(command[-1]).write_bytes(b"")

    monkeypatch.setattr(tool, "run", missing)
    assert tool.main([str(videos[0]), "--output-dir", str(output), "--force"]) == 1
    assert previous.read_bytes() == b"previous good output"
    assert not (output / ".upscale_tmp").exists()
    assert not list(output.glob("*.part.mp4"))


def test_inference_progress_uses_actual_output_frame_count(tmp_path, monkeypatch):
    for index in range(3):
        (tmp_path / f"frame_{index:06d}_out.jpg").write_bytes(b"frame")
    (tmp_path / "unrelated.jpg").write_bytes(b"other")
    (tmp_path / "frame_999999_out.jpg").mkdir()
    monkeypatch.setattr(tool.time, "monotonic", lambda: 12)
    status = tool._inference_progress(tmp_path, 123451, 10)
    assert "3/123451 frames" in status
    assert "1.50 frames/s" in status and "ETA=" in status
    assert "[----------------]" in status


def test_ffmpeg_banner_provides_metadata_when_ffprobe_is_missing(tmp_path, monkeypatch):
    monkeypatch.setattr(tool, "FFMPEG_EXE", tmp_path / "ffmpeg.exe")
    monkeypatch.setattr(tool.shutil, "which", lambda name: None)
    banner = (
        "Input #0, mov,mp4,m4a,3gp,3g2,mj2, from 'source.mp4':\n"
        "  Duration: 00:00:15.07, start: 0.000000, bitrate: 1526 kb/s\n"
        "  Stream #0:0[0x1](und): Video: h264 (High) (avc1 / 0x31637661), yuv420p, "
        "1280x720 [SAR 1:1 DAR 16:9], 1393 kb/s, 24 fps, 24 tbr, 12288 tbn\n"
        "  Stream #0:1[0x2](und): Audio: aac (LC), 44100 Hz, stereo, fltp, 128 kb/s\n"
    )
    monkeypatch.setattr(tool.subprocess, "run", Mock(return_value=SimpleNamespace(returncode=0, stderr=banner)))
    info = tool.video_info(tmp_path / "source.mp4")
    assert (info["width"], info["height"], info["codec"]) == (1280, 720, "h264")
    assert info["fps"] == 24.0
    assert info["duration"] == pytest.approx(15.07)
    assert info["frames"] == 362 and info["estimated"]


def test_banner_without_a_video_stream_is_ignored():
    assert tool.parse_ffmpeg_banner("Input #0, bad file\n") == {}


@pytest.mark.parametrize("line", ["Testing 0 frame_000001", "Testing 1234 frame_001235", "Tile 1/4"])
def test_routine_inference_lines_are_hidden(line):
    assert tool._inference_output(line) is False


@pytest.mark.parametrize(
    "line",
    ["RuntimeError: CUDA out of memory", "Warning: image failed", "Testing 0 frame_000001 ERROR", "Error frame_000001"],
)
def test_inference_diagnostics_are_preserved(line):
    assert tool._inference_output(line) is True


def test_video_information_is_printed_before_frame_processing(setup, monkeypatch, capsys):
    output, videos = setup
    calls = fake_commands(monkeypatch, output)
    assert tool.main([str(videos[0]), "--output-dir", str(output)]) == 0
    text = capsys.readouterr().out
    assert text.index("[VIDEO INFO]") < text.index("[STAGE 1/3]")
    assert "resolution=1920x1080" in text and "FPS=30.000" in text and "frames=1" in text
    for command in (calls[0], calls[2]):
        assert "-nostats" in command and "-hide_banner" in command
        assert command[command.index("-loglevel") + 1] == "warning"
    assert "-progress" in calls[2] and "pipe:1" in calls[2]


def test_video_probe_reads_header_metadata_and_prefers_configured_ffprobe(tmp_path, monkeypatch):
    ffmpeg = tmp_path / "ffmpeg.exe"
    probe = tmp_path / "ffprobe.exe"
    probe.touch()
    monkeypatch.setattr(tool, "FFMPEG_EXE", ffmpeg)
    run = Mock(
        return_value=SimpleNamespace(
            returncode=0,
            stdout=json.dumps(
                {
                    "streams": [
                        {
                            "width": 1920,
                            "height": 1080,
                            "codec_name": "h264",
                            "avg_frame_rate": "30000/1001",
                            "nb_frames": "123451",
                            "duration": "4119.15",
                        }
                    ]
                }
            ),
        )
    )
    monkeypatch.setattr(tool.subprocess, "run", run)
    info = tool.video_info(tmp_path / "source.mp4")
    assert run.call_args.args[0][0] == str(probe)
    assert "-count_frames" not in run.call_args.args[0]
    assert info["frames"] == 123451 and not info["estimated"]
    assert info["fps"] == pytest.approx(29.97003)


def test_video_probe_marks_estimates_and_uses_format_duration(tmp_path, monkeypatch):
    monkeypatch.setattr(tool.shutil, "which", lambda name: "ffprobe")
    run = Mock(
        return_value=SimpleNamespace(
            returncode=0,
            stdout=json.dumps(
                {
                    "streams": [
                        {"avg_frame_rate": "0/0", "r_frame_rate": "30/1", "nb_frames": "N/A", "duration": "N/A"}
                    ],
                    "format": {"duration": "10"},
                }
            ),
        )
    )
    monkeypatch.setattr(tool.subprocess, "run", run)
    info = tool.video_info(tmp_path / "source.mp4")
    assert info["frames"] == 300 and info["estimated"]


@pytest.mark.parametrize(
    "result",
    [
        SimpleNamespace(returncode=1, stdout=""),
        SimpleNamespace(returncode=0, stdout="bad json"),
        SimpleNamespace(returncode=0, stdout='{"streams": []}'),
    ],
)
def test_bad_probe_data_does_not_block_frame_extraction(tmp_path, monkeypatch, result):
    monkeypatch.setattr(tool.shutil, "which", lambda name: "ffprobe")
    monkeypatch.setattr(tool.subprocess, "run", Mock(return_value=result))
    assert tool.video_info(tmp_path / "source.mp4") == {}


def test_progress_denominator_is_extracted_frames_not_header_estimate(setup, monkeypatch):
    output, videos = setup
    monkeypatch.setattr(tool, "video_info", lambda video: {"frames": 123451, "estimated": True})
    fake_commands(monkeypatch, output)
    run = tool.run
    statuses = []

    def observe(command, log_file, cwd=None, **kwargs):
        run(command, log_file, cwd, **kwargs)
        statuses.append(kwargs["progress"]())

    monkeypatch.setattr(tool, "run", observe)
    assert tool.main([str(videos[0]), "--output-dir", str(output)]) == 0
    assert "1/~123451 frames" in statuses[0]
    assert "1/1 frames" in statuses[1]
    assert "123451" not in statuses[1]


def test_encoder_status_reads_ffmpeg_frames_and_retains_errors(tmp_path):
    output = tmp_path / "video.part.mp4"
    progress = tool.EncoderProgress(123451, output)
    assert progress.output_line("frame=1234") is False
    assert progress.output_line("out_time_us=10000") is False
    assert progress.output_line("stream_0_0_q=22.0") is False
    assert progress.output_line("progress=continue") is False
    assert progress.output_line("ERROR: encoder failed") is True
    assert "1234/123451 frames" in progress.status()
    assert progress.output_line("frame=N/A") is False
    assert progress.frames == 1234


def test_upscale_runner_uses_quiet_progress_without_changing_failure_codes(tmp_path, monkeypatch):
    run = Mock(return_value=7)
    monkeypatch.setattr(tool, "run_logged", run)

    def callback():
        return "[INFERENCE] 1/2 frames"

    with pytest.raises(subprocess.CalledProcessError) as error:
        tool.run(["local-tool"], tmp_path / "log.txt", progress=callback, output_filter=tool._inference_output)
    assert error.value.returncode == 7
    assert run.call_args.kwargs["quiet"] is True
    assert run.call_args.kwargs["progress"] is callback
    assert run.call_args.kwargs["output_filter"] is tool._inference_output


@pytest.mark.parametrize(
    ("environment", "option", "size"), [(None, None, 8), ("2", None, 2), ("4", "2", 2), ("4", "1", 1)]
)
def test_batch_flag_or_environment_selects_inference_script(setup, monkeypatch, environment, option, size):
    output, videos = setup
    if environment is not None:
        monkeypatch.setenv("UPSCALE_BATCH_SIZE", environment)
    calls = fake_commands(monkeypatch, output)
    args = [str(videos[0]), "--output-dir", str(output)]
    if option is not None:
        args.extend(["--batch-size", option])
    assert tool.main(args) == 0
    infer = calls[1]
    assert infer[1:4] == [tool.BATCH_SCRIPT, size, tool.INFERENCE_SCRIPT]
    assert infer[infer.index("--model_path") + 1] == tool.MODEL_PATH
    assert infer[infer.index("--outscale") + 1] == "2"


def test_unsupported_batch_reuses_original_inference_command(setup, monkeypatch):
    output, videos = setup
    calls = fake_commands(monkeypatch, output)
    run_legacy = tool.run
    attempted = []

    def run(command, *args, **kwargs):
        if command[1] == tool.BATCH_SCRIPT:
            attempted.append(command)
            raise subprocess.CalledProcessError(batch.BATCH_UNSUPPORTED, command)
        run_legacy(command, *args, **kwargs)

    monkeypatch.setattr(tool, "run", run)
    assert tool.main([str(videos[0]), "--output-dir", str(output), "--batch-size", "2"]) == 0
    assert len(attempted) == 1
    assert calls[1][1] == tool.INFERENCE_SCRIPT and calls[1][2:] == attempted[0][4:]


def test_invalid_batch_environment_fails_before_creating_outputs(tmp_path, monkeypatch):
    output = tmp_path / "output"
    monkeypatch.setenv("UPSCALE_BATCH_SIZE", "3")
    with pytest.raises(SystemExit) as exc:
        tool.main(["input.mp4", "--output-dir", str(output)])
    assert exc.value.code == 2
    assert not output.exists()


class FakeCudaOOMError(RuntimeError):
    pass


class FakeRealESRGANer:
    device = "cuda:0"
    tile_size = 0

    def __init__(self, capacity):
        self.capacity = capacity
        self.batches = []

    def model(self, tensor):
        self.batches.append(tensor.shape[0])
        if tensor.shape[0] > self.capacity:
            raise FakeCudaOOMError("mock CUDA OOM")
        return np.repeat(np.repeat(tensor, 2, axis=2), 2, axis=3)

    def process(self):
        self.output = self.model(self.img)

    def enhance(self, image, outscale):
        assert outscale == 2
        self.img = image.transpose(2, 0, 1)[None]
        self.process()
        return self.output[0].transpose(1, 2, 0), "RGB"


@pytest.fixture
def batch_inputs(tmp_path, monkeypatch):
    empty_cache = Mock()
    torch = SimpleNamespace(
        cuda=SimpleNamespace(
            current_stream=Mock(),
            stream=lambda _: nullcontext(),
            reset_peak_memory_stats=Mock(),
            max_memory_allocated=lambda _: 1024**2,
            max_memory_reserved=lambda _: 2 * 1024**2,
            mem_get_info=lambda _: (3 * 1024**3, 16 * 1024**3),
            empty_cache=empty_cache,
            OutOfMemoryError=FakeCudaOOMError,
        ),
        device=lambda _: SimpleNamespace(type="cuda"),
        no_grad=nullcontext,
        cat=lambda tensors, dim: np.concatenate(tensors, axis=dim),
    )
    monkeypatch.setitem(sys.modules, "torch", torch)
    source = tmp_path / "抽帧"
    output = tmp_path / "超分"
    source.mkdir()
    output.mkdir()
    for index in (5, 2, 1, 4, 3):
        ok, jpeg = cv2.imencode(".jpg", np.full((3, 5, 3), index * 20, dtype=np.uint8))
        assert ok
        (source / f"frame_{index:06d}.jpg").write_bytes(jpeg.tobytes())
    return source, output, empty_cache


@pytest.mark.parametrize(("requested", "per_frame_mb", "free_mb"), [(8, 460, 15500), (16, 1030, 6000), (2, 460, 400)])
def test_batch_size_is_clamped_to_the_measured_frame_cost(requested, per_frame_mb, free_mb):
    per_frame = per_frame_mb * 1024**2
    torch = SimpleNamespace(
        cuda=SimpleNamespace(
            reset_peak_memory_stats=Mock(),
            memory_allocated=lambda _: 0,
            max_memory_allocated=lambda _: per_frame,
            mem_get_info=lambda _: (free_mb * 1024**2, 16000 * 1024**2),
            empty_cache=Mock(),
        ),
        no_grad=nullcontext,
    )
    engine = SimpleNamespace(device="cuda:0", enhance=lambda image, outscale: image)
    limit, measured = batch._fit_batch(engine, "frame", requested, 2, torch)
    expected = max(1, min(requested, int((free_mb + per_frame_mb) * 1024**2 * 0.85 // per_frame)))
    assert limit == expected
    assert measured == pytest.approx(per_frame_mb)


def test_batch_size_stays_requested_without_vram_telemetry():
    torch = SimpleNamespace(cuda=SimpleNamespace(reset_peak_memory_stats=Mock()), no_grad=nullcontext)
    engine = SimpleNamespace(device="cuda:0", enhance=Mock())
    assert batch._fit_batch(engine, "frame", 8, 2, torch) == (8, 0.0)


@pytest.mark.parametrize(
    ("height", "label"), [(4320, "8K"), (2160, "4K"), (1440, "2K"), (1080, "1080p"), (720, "720p"), (None, "upscaled")]
)
def test_resolution_label_follows_the_real_output_height(height, label):
    assert tool.resolution_label(height) == label


def test_output_name_is_the_upscaled_resolution_not_a_fixed_4K(tmp_path, monkeypatch):
    monkeypatch.setattr(tool, "video_info", lambda video: {"width": 1280, "height": 720})
    assert tool.output_path(tmp_path / "941_1.mp4", tmp_path).name == "941_1_2K.mp4"
    monkeypatch.setattr(tool, "video_info", lambda video: {"width": 1920, "height": 1080})
    assert tool.output_path(tmp_path / "941_1.mp4", tmp_path).name == "941_1_4K.mp4"


def test_legacy_4K_output_still_counts_as_complete(tmp_path, monkeypatch):
    monkeypatch.setattr(tool, "video_info", lambda video: {"height": 720})
    legacy = tmp_path / "941_1_4K.mp4"
    legacy.write_bytes(b"old run")
    assert tool.is_complete(tmp_path / "941_1.mp4", tmp_path)
    legacy.write_bytes(b"")
    assert not tool.is_complete(tmp_path / "941_1.mp4", tmp_path)


def test_wrong_predicted_suffix_is_renamed_from_the_measured_height(tmp_path):
    log_file = tmp_path / "run_log.txt"
    output = tmp_path / "941_1_upscaled.mp4"
    output.write_bytes(b"video")
    renamed = tool.rename_to_actual_resolution(output, {"height": 1440}, log_file)
    assert renamed.name == "941_1_2K.mp4" and renamed.is_file() and not output.exists()
    assert "941_1_2K.mp4" in log_file.read_text(encoding="utf-8")


@pytest.mark.parametrize(
    ("limit", "batches", "retries"), [(4, [4, 1], 0), (2, [4, 2, 2, 1], 1), (1, [4, 2, 1, 1, 1, 1, 1], 2)]
)
def test_batched_inference_preserves_all_frames_and_retries_only_oom(
    batch_inputs, limit, batches, retries, monkeypatch, capsys
):
    source, output, empty_cache = batch_inputs
    engine = FakeRealESRGANer(limit)
    load_engine = Mock(return_value=engine)
    monkeypatch.setattr(batch, "_load_engine", load_engine)
    engine_args = ["-i", str(source), "-o", str(output), "-n", "realesr-animevideov3", "--outscale", "2"]
    assert batch.main(["4", "inference_realesrgan.py", *engine_args]) == 0
    load_engine.assert_called_once_with(Path("inference_realesrgan.py"), engine_args)
    assert engine.batches == batches
    assert empty_cache.call_count == retries
    images = sorted(output.glob("*.jpg"))
    assert [image.name for image in images] == [f"frame_{index:06d}_out.jpg" for index in range(1, 6)]
    for index, path in enumerate(images, 1):
        image = cv2.imdecode(np.frombuffer(path.read_bytes(), dtype=np.uint8), cv2.IMREAD_UNCHANGED)
        assert image.shape == (6, 10, 3) and np.all(image == index * 20)
    assert "[BATCH DONE] frames=5" in capsys.readouterr().out


def test_single_frame_oom_is_not_swallowed(batch_inputs):
    source, output, _ = batch_inputs
    with pytest.raises(FakeCudaOOMError):
        batch._upscale_frames(FakeRealESRGANer(0), source, output, 2, 2)
    assert not list(output.iterdir())


def test_unexpected_model_error_does_not_retry_or_write_frames(batch_inputs):
    source, output, empty_cache = batch_inputs
    engine = FakeRealESRGANer(4)
    engine.model = Mock(side_effect=RuntimeError("broken model"))
    with pytest.raises(RuntimeError, match="broken model"):
        batch._upscale_frames(engine, source, output, 4, 2)
    engine.model.assert_called_once()
    empty_cache.assert_not_called()
    assert not list(output.iterdir())


def test_engine_loader_uses_installed_cli_constructor_arguments(tmp_path):
    script = tmp_path / "inference_realesrgan.py"
    script.write_text(
        "import sys\n"
        "from types import SimpleNamespace\n"
        "def RealESRGANer(**options):\n"
        "    return SimpleNamespace(**options)\n"
        "def main():\n"
        "    RealESRGANer(model_path=sys.argv[1], half=True, gpu_id=0)\n"
        "    raise AssertionError('legacy frame loop ran')\n",
        encoding="utf-8",
    )
    engine = batch._load_engine(script, ["custom.pth"])
    assert (engine.model_path, engine.half, engine.gpu_id) == ("custom.pth", True, 0)
