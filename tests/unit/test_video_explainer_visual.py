from pathlib import Path
from unittest.mock import Mock

import pytest

from creator_agent.video_explainer.visual import analyze_batch, character_profiles, map_dialogues, sampled_shots


def frame(n):
    return {"id": f"F{n:04d}", "time_ms": (n - 1) * 500, "end_ms": n * 500, "image": f"snap-{n}.jpg"}


def person(label="NEW1", appearance="蓝外套", bbox=None):
    return {
        "character_id": label,
        "appearance": appearance,
        "bbox": [0, 20, 900, 1000] if bbox is None else bbox,
        "action": "站立",
        "expression": "无法判断",
    }


def obs(n, *people):
    return {"id": f"F{n:04d}", "scene": "窗边", "scene_change": False, "people": list(people)}


def run(frames, response, profiles=()):
    return analyze_batch(frames, Path("jpg"), list(profiles), Mock(return_value=response))


def test_batch_order_labels_and_continuity(tmp_path):
    frames = [frame(8), frame(9), frame(10)]  # Filename sort would put snap-10 first.
    response = {"observations": [obs(8, person("NEW2")), obs(9), obs(10, person("NEW1"), person("NEW2"))]}
    response["observations"][1]["scene_change"] = True
    complete = Mock(return_value=response)
    first = analyze_batch(frames, tmp_path, [], complete)
    complete.assert_called_once()
    system, payload, images = complete.call_args.args
    assert "JSON" in system and "画外" in system and "NEW1" in system
    assert payload == {"frames": [{k: f[k] for k in ("id", "time_ms", "end_ms")} for f in frames], "profiles": []}
    assert images == [tmp_path / f"snap-{n}.jpg" for n in (8, 9, 10)]
    assert first == [obs(8, person("C001")), obs(9) | {"scene_change": True}, obs(10, person("C002"), person("C001"))]
    assert response["observations"][0]["people"][0]["character_id"] == "NEW2"

    # One old character reappears, another stays offscreen, and NEW1 now means a newcomer.
    profiles = character_profiles(first)
    second = run([frame(11)], {"observations": [obs(11, person("C001"), person("NEW1"))]}, profiles)
    assert second == [obs(11, person("C001"), person("C003"))]
    assert [p["sighting_count"] for p in character_profiles(first + second)] == [3, 1, 1]


def test_profiles_trace_descriptors_to_representative_frames():
    observations = [
        obs(1, person("C002", "眼镜", [0, 0, 30, 30])),
        obs(2, person("C002", "眼镜；背包")),
        obs(3, person("C002", "眼镜")),
        obs(4),
        obs(5, person("C002", "眼镜")),
    ]
    assert character_profiles(observations) == [
        {
            "id": "C002",
            "descriptors": ["眼镜", "眼镜；背包"],
            "sighting_count": 4,
            "first_frame_id": "F0001",
            "last_frame_id": "F0005",
            "representative_frame_ids": ["F0003", "F0002"],
        }
    ]


def test_compact_context_and_sparse_profile_ids():
    profile = {"id": "C999", "descriptors": ["甲" * 300] * 10, "frame_ids": list(range(400))}
    complete = Mock(return_value={"observations": [obs(1, person())]})
    assert analyze_batch([frame(1)], Path("jpg"), [profile], complete) == [obs(1, person("C1000"))]
    sent = complete.call_args.args[1]["profiles"]
    assert sent == [{"id": "C999", "descriptors": ["甲" * 120] * 3}]
    assert len(profile["descriptors"][0]) == 300


def test_no_frames_or_no_people():
    complete = Mock()
    assert analyze_batch([], Path("jpg"), [], complete) == []
    complete.assert_not_called()
    assert character_profiles([obs(1), obs(2)]) == []


@pytest.mark.parametrize("ids", [[], [1], [2, 1], [1, 1], [1, 3], [1, 2, 3]])
def test_requires_exact_frame_ids_and_order(ids):
    with pytest.raises(ValueError, match="frame IDs"):
        run([frame(1), frame(2)], {"observations": [obs(n) for n in ids]})


@pytest.mark.parametrize(
    "bad",
    [
        [],
        {"observations": "F0001"},
        {"frames": [obs(1)]},
        {"observations": [obs(1)], "summary": "unrequested"},
        {"observations": [obs(1) | {"scene_change": "false"}]},
        {"observations": [obs(1) | {"scene": " \t"}]},
        {"observations": [obs(1) | {"people": None}]},
        {"observations": [obs(1, person() | {"speaker": True})]},
        {"observations": [obs(1, {k: v for k, v in person().items() if k != "expression"})]},
    ],
)
def test_invalid_model_schema(bad):
    with pytest.raises(ValueError):
        run([frame(1)], bad)


@pytest.mark.parametrize(
    "box",
    [[0, 1, 2], [-1, 0, 1000, 1000], [0, 0, 20, 1001], [20, 0, 10, 10], [0, 5, 5, 5], [False, 1, 2, 3], ["0", 1, 2, 3]],
)
def test_invalid_bbox(box):
    with pytest.raises(ValueError, match="bbox"):
        run([frame(1)], {"observations": [obs(1, person(bbox=box))]})


@pytest.mark.parametrize("labels", [["C001"], ["NEW1", "C001"], ["甲"], ["NEW0"], ["NEW1", "NEW1"]])
def test_unknown_or_duplicate_character_labels(labels):
    with pytest.raises(ValueError, match="character|label"):
        run([frame(1)], {"observations": [obs(1, *(person(label) for label in labels))]})


def test_rejects_ambiguous_input_before_provider_call():
    complete = Mock()
    with pytest.raises(ValueError, match="duplicate input frame"):
        analyze_batch([frame(1), frame(1)], Path("jpg"), [], complete)
    profile = {"id": "C001", "descriptors": ["眼镜"]}
    with pytest.raises(ValueError, match="duplicate profile"):
        analyze_batch([frame(1)], Path("jpg"), [profile, profile], complete)
    complete.assert_not_called()


def test_dialogue_overlap_and_candidates_are_not_speakers():
    frames = [frame(1), frame(2), frame(4)]  # 1000–1500 is a gap, F0004 has no observation.
    observations = [obs(2, person("C002"), person("C001")), obs(1, person("C001"))]
    intervals = [(123, 124), (499, 501), (500, 1000), (1000, 1500), (836, 836), (1700, 1850), (2000, 2200)]
    cues = [{"id": f"D{i:04d}", "start_ms": a, "end_ms": b, "text": "台词"} for i, (a, b) in enumerate(intervals, 1)]
    expected = [
        (["F0001"], ["C001"]),
        (["F0001", "F0002"], ["C001", "C002"]),
        (["F0002"], ["C002", "C001"]),
        ([], []),
        ([], []),
        (["F0004"], []),
        ([], []),
    ]
    observations[0]["scene_change"] = True
    shots = sampled_shots(frames, observations)
    assert [(s["id"], s["start_ms"], s["end_ms"]) for s in shots] == [
        ("S0001", 0, 500),
        ("S0002", 500, 1000),
        ("S0003", 1500, 2000),
    ]
    shot_ids = [["S0001"], ["S0001", "S0002"], ["S0002"], [], [], ["S0003"], []]
    assert map_dialogues(cues, frames, observations, shots) == [
        cue | {"frame_ids": fids, "shot_ids": sids, "character_ids": cids, "speaker": "unknown"}
        for cue, (fids, cids), sids in zip(cues, expected, shot_ids, strict=True)
    ]
