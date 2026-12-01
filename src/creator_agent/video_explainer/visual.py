"""Frame-grounded visual observations, persistent character IDs and dialogue evidence."""

import re
from collections import Counter, defaultdict
from collections.abc import Callable
from pathlib import Path
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator

_PROMPTS = Path(__file__).with_name("prompts")
_MAX_DESCRIPTORS = 3
_PROMPT_DESCRIPTOR_CHARS = 120
_STABLE_ID = re.compile(r"C(?:00[1-9]|0[1-9][0-9]|[1-9][0-9]{2,})")
_LOCAL_ID = re.compile(r"NEW[1-9][0-9]*")
_Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
_Coord = Annotated[int, Field(ge=0, le=1000)]


class _ModelResponse(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")


class _Person(_ModelResponse):
    character_id: str
    appearance: _Text
    bbox: Annotated[list[_Coord], Field(min_length=4, max_length=4)]
    action: _Text
    expression: _Text

    @field_validator("bbox")
    @classmethod
    def _nonempty_box(cls, box: list[int]) -> list[int]:
        left, top, right, bottom = box
        if left >= right or top >= bottom:
            raise ValueError("bbox must have positive width and height")
        return box


class _Observation(_ModelResponse):
    id: str
    scene: _Text
    scene_change: bool
    people: list[_Person]


class _Batch(_ModelResponse):
    observations: list[_Observation]


def _compact_profiles(profiles: list[dict]) -> dict[str, dict]:
    """Keep all prior IDs available without replaying their observation histories."""
    known = {}
    for profile in profiles:
        cid = profile["id"]
        if not _STABLE_ID.fullmatch(cid) or cid in known:
            raise ValueError(f"invalid or duplicate profile ID: {cid!r}")
        known[cid] = {
            "id": cid,
            "descriptors": [s[:_PROMPT_DESCRIPTOR_CHARS] for s in profile["descriptors"][:_MAX_DESCRIPTORS]],
        }
    return known


def analyze_batch(
    frames: list[dict],
    directory: Path,
    profiles: list[dict],
    complete: Callable[[str, dict, list[Path]], dict],
    previous_scene: str | None = None,
) -> list[dict]:
    """Analyze images in supplied order; allocate IDs only from validated visible detections."""
    if not frames:
        return []
    expected = [f["id"] for f in frames]
    if len(set(expected)) != len(expected):
        raise ValueError("duplicate input frame IDs")
    images = []
    for frame in frames:
        image = Path(frame["image"])
        if image.is_absolute() or ".." in image.parts:
            raise ValueError(f"frame image must be relative to its directory: {image}")
        images.append(directory / image)

    known = _compact_profiles(profiles)
    payload = {
        "frames": [{key: f[key] for key in ("id", "time_ms", "end_ms", "source_time_ms") if key in f} for f in frames],
        "profiles": list(known.values()),
    }
    if previous_scene:
        payload["previous_scene"] = previous_scene
    system = "\n".join(
        (_PROMPTS / name).read_text(encoding="utf-8") for name in ("visual_analysis.txt", "character_matching.txt")
    )
    batch = _Batch.model_validate(complete(system, payload, images))
    if [obs.id for obs in batch.observations] != expected:
        raise ValueError("response frame IDs must match input frame IDs exactly, in order")

    next_id = max((int(cid[1:]) for cid in known), default=0) + 1
    local = {}
    for obs in batch.observations:
        seen = set()
        for person in obs.people:
            label = person.character_id
            if label in seen:
                raise ValueError(f"duplicate character {label!r} in frame {obs.id}")
            seen.add(label)
            if label not in known:
                if not _LOCAL_ID.fullmatch(label):
                    raise ValueError(f"{obs.id}: {label!r} is neither a supplied profile ID nor a NEW label")
                if label not in local:
                    local[label] = f"C{next_id:03d}"
                    next_id += 1
                person.character_id = local[label]
    return [obs.model_dump() for obs in batch.observations]


def character_profiles(observations: list[dict]) -> list[dict]:
    """Summarize normalized observations from *all* processed batches in frame order."""
    sightings: dict[str, list[tuple[str, str, int]]] = defaultdict(list)
    for obs in observations:
        for person in obs["people"]:
            cid = person["character_id"]
            if not _STABLE_ID.fullmatch(cid):
                raise ValueError(f"expected a stable character ID, got {cid!r}")
            left, top, right, bottom = person["bbox"]
            sightings[cid].append((obs["id"], person["appearance"], (right - left) * (bottom - top)))

    profiles = []
    for cid, rows in sightings.items():
        counts = Counter(appearance for _, appearance, _ in rows)
        descriptors = [appearance for appearance, _ in counts.most_common(_MAX_DESCRIPTORS)]
        # Ground each descriptor in the frame where that sighting occupies the most pixels
        # proportionally; ties select the earlier frame. No invented composite appearance.
        representatives = [max((r for r in rows if r[1] == desc), key=lambda r: r[2])[0] for desc in descriptors]
        profiles.append(
            {
                "id": cid,
                "descriptors": descriptors,
                "sighting_count": len(rows),
                "first_frame_id": rows[0][0],
                "last_frame_id": rows[-1][0],
                "representative_frame_ids": representatives,
            }
        )
    return profiles


def sampled_shots(frames: list[dict], observations: list[dict]) -> list[dict]:
    changes = {obs["id"] for obs in observations if obs["scene_change"]}
    shots = []
    for frame in frames:
        if not shots or frame["id"] in changes or frame["time_ms"] != shots[-1]["end_ms"]:
            shots.append({"id": f"S{len(shots) + 1:04d}", "start_ms": frame["time_ms"], "frame_ids": []})
        shots[-1]["end_ms"] = frame["end_ms"]
        shots[-1]["frame_ids"].append(frame["id"])
    return shots


def map_dialogues(cues: list[dict], frames: list[dict], observations: list[dict], shots: list[dict]) -> list[dict]:
    """Attach overlapping frame and shot evidence, not speaker attributions, to each cue."""
    shot_for = {fid: shot["id"] for shot in shots for fid in shot["frame_ids"]}
    visible = {obs["id"]: [p["character_id"] for p in obs["people"]] for obs in observations}
    mapped = []
    for cue in cues:
        start, end = cue["start_ms"], cue["end_ms"]
        frame_ids = [f["id"] for f in frames if max(start, f["time_ms"]) < min(end, f["end_ms"])]
        character_ids = list(dict.fromkeys(cid for fid in frame_ids for cid in visible.get(fid, [])))
        mapped.append(
            {
                "id": cue["id"],
                "start_ms": start,
                "end_ms": end,
                "text": cue["text"],
                "frame_ids": frame_ids,
                "shot_ids": list(dict.fromkeys(shot_for[fid] for fid in frame_ids)),
                "character_ids": character_ids,
                "speaker": "unknown",
            }
        )
    return mapped
