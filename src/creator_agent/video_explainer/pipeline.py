"""Six inspectable stages, independent from the creator sync state machine."""

from collections.abc import Callable
from enum import StrEnum
from pathlib import Path
from tempfile import TemporaryDirectory

from .checkpoints import cached, file_hash, signature, write_json, write_text
from .client import Config
from .media import extract_frames, parse_subtitles
from .story import build_events, generate_narration
from .visual import analyze_batch, character_profiles, map_dialogues, sampled_shots

PROMPTS = Path(__file__).with_name("prompts")


class Stage(StrEnum):
    frames = "frames"
    visual = "visual"
    characters = "characters"
    dialogues = "dialogues"
    events = "events"
    narration = "narration"


def _frames(video: Path, directory: Path, force: bool, report: Callable) -> dict:
    digest = file_hash(video)
    key = signature("1fps-v1", video.name, digest)
    index = directory / "frames.json"
    manifest = None if force else cached(index, key)
    if (
        manifest
        and manifest["frames"]
        and all(
            f["image"] == f"{digest[:16]}/F{i:04d}.jpg"
            and (directory / f["image"]).is_file()
            and file_hash(directory / f["image"]) == f["sha256"]
            for i, f in enumerate(manifest["frames"], 1)
        )
    ):
        report(f"复用 {len(manifest['frames'])} 张已校验的图片")
        return manifest

    directory.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=directory) as tmp:
        manifest = extract_frames(video, Path(tmp))
        images = directory / digest[:16]
        images.mkdir(exist_ok=True)
        for frame in manifest["frames"]:
            image = Path(tmp) / frame["image"]
            frame["sha256"] = file_hash(image)
            image.replace(images / image.name)
            frame["image"] = f"{images.name}/{image.name}"
    manifest.update(cache_key=key, source_file=video.name, source_sha256=digest)
    write_json(index, manifest)
    return manifest


def _observations(manifest, directory, path, config, complete, force, report):
    frames = manifest["frames"]
    key = signature(
        manifest,
        config.vision.model_dump(mode="json"),
        config.batch_size,
        file_hash(PROMPTS / "visual_analysis.txt"),
        file_hash(PROMPTS / "character_matching.txt"),
    )
    data = None if force else cached(path, key)
    if data is None:
        data = {"cache_key": key, "model": config.vision.model, "observations": []}
        write_json(path, data)
    observations = data["observations"]
    if [o["id"] for o in observations] != [f["id"] for f in frames[: len(observations)]]:
        raise ValueError(f"{path} 的帧 ID 与输入不符；请用 --from-stage visual 重做")
    report(f"已完成 {len(observations)}/{len(frames)} 帧")
    for start in range(len(observations), len(frames), config.batch_size):
        batch = frames[start : start + config.batch_size]
        report(f"分析 {batch[0]['id']} 至 {batch[-1]['id']}")
        prev_scene = observations[-1]["scene"] if observations else None
        observations.extend(analyze_batch(batch, directory, character_profiles(observations), complete, prev_scene))
        write_json(path, data)
    return observations


def _rows(path, field, key, build, force, report):
    data = None if force else cached(path, key)
    if data is not None:
        report(f"复用 {path.name}")
        return data[field]
    rows = build()
    write_json(path, {"cache_key": key, field: rows})
    return rows


def run(
    video: Path,
    subtitle: Path,
    output: Path,
    config: Config,
    vision: Callable,
    text: Callable,
    *,
    from_stage: Stage | None = None,
    through: Stage = Stage.narration,
    cast: dict | None = None,
    report: Callable[[str], None] = print,
) -> Path:
    stages = list(Stage)
    if from_stage and stages.index(from_stage) > stages.index(through):
        raise ValueError("--from-stage 不能晚于 --through")
    for source in (video, subtitle):
        if not source.is_file():
            raise ValueError(f"找不到输入文件：{source}")

    paths = {
        Stage.frames: output / "01_frames/frames.json",
        Stage.visual: output / "02_visual_analysis/observations.json",
        Stage.characters: output / "03_characters/characters.json",
        Stage.dialogues: output / "04_dialogues/dialogues.json",
        Stage.events: output / "05_events/events.json",
        Stage.narration: output / "06_narration/narration.json",
    }
    status = {"video": video.name, "subtitle": subtitle.name, "through": through.value, "status": "running"}
    prompt_config = config.text.model_dump(mode="json")
    for stage in stages:
        path = paths[stage]
        force = from_stage is not None and stages.index(stage) >= stages.index(from_stage)
        report(f"[{stage}] {path}")
        status["stage"] = stage.value
        write_json(output / "run.json", status)
        try:
            match stage:
                case Stage.frames:
                    cues = parse_subtitles(subtitle)
                    write_json(
                        paths[Stage.dialogues].with_name("subtitles.json"), {"file": subtitle.name, "cues": cues}
                    )
                    manifest = _frames(video, path.parent, force, report)
                    frames = manifest["frames"]
                case Stage.visual:
                    observations = _observations(
                        manifest, paths[Stage.frames].parent, path, config, vision, force, report
                    )
                    shots = sampled_shots(frames, observations)
                    write_json(path.with_name("shots.json"), {"shots": shots})
                case Stage.characters:
                    profiles = _rows(
                        path,
                        "characters",
                        signature(observations),
                        lambda: character_profiles(observations),
                        force,
                        report,
                    )
                case Stage.dialogues:
                    dialogues = _rows(
                        path,
                        "dialogues",
                        signature(cues, frames, observations, shots),
                        lambda: map_dialogues(cues, frames, observations, shots),
                        force,
                        report,
                    )
                case Stage.events:
                    events = _rows(
                        path,
                        "events",
                        signature(
                            frames,
                            observations,
                            profiles,
                            dialogues,
                            prompt_config,
                            file_hash(PROMPTS / "event_analysis.txt"),
                            cast,
                        ),
                        lambda: build_events(
                            frames, observations, profiles, dialogues, text, cast, path.with_name("windows.jsonl")
                        ),
                        force,
                        report,
                    )
                    if not events:
                        raise ValueError("没有可引用的事件。请核对画面和字幕，再用 --from-stage events 重试。")
                case Stage.narration:
                    lines = _rows(
                        path,
                        "lines",
                        signature(events, prompt_config, file_hash(PROMPTS / "narration.txt"), cast),
                        lambda: generate_narration(events, text, cast, path.with_name("windows.jsonl")),
                        force,
                        report,
                    )
                    write_text(path.with_suffix(".txt"), "".join(f"{row['text']}\n" for row in lines))
                    if not lines:
                        raise ValueError("文本模型没有生成有依据的解说。请核对事件，再用 --from-stage narration 重试。")
        except Exception as exc:
            write_json(output / "run.json", {**status, "status": "failed", "error": str(exc)})
            raise
        if stage == through:
            break
    write_json(output / "run.json", {**status, "status": "complete"})
    return paths[through]
