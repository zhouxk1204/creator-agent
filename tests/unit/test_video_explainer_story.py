import json
from pathlib import Path

import pytest

from creator_agent.video_explainer.story import build_events, generate_narration


def frame(i, start, end):
    return {"id": f"F{i:04d}", "time_ms": start, "end_ms": end, "image": Path(f"{i}.jpg")}


def observation(i, scene, people=()):
    return {"id": f"F{i:04d}", "scene": scene, "scene_change": i > 1, "people": list(people)}


def event(summary, frame_ids=(), dialogue_ids=()):
    return {"summary": summary, "frame_ids": list(frame_ids), "dialogue_ids": list(dialogue_ids)}


def sentence(text, event_ids, frame_ids=(), dialogue_ids=()):
    return {
        "text": text,
        "event_ids": list(event_ids),
        "frame_ids": list(frame_ids),
        "dialogue_ids": list(dialogue_ids),
    }


def answer(**response):
    return lambda system, payload, images: response


def test_cross_shot_event_and_narrower_sentences_in_native_chronology():
    # Neither upstream iteration order nor model output order should dictate the timeline.
    frames = [frame(3, 4500, 5100), frame(1, 450, 1200), frame(2, 1200, 4500)]
    person = {
        "character_id": "C001",
        "appearance": "红衣",
        "bbox": [0, 0, 1, 1],
        "action": "开门",
        "expression": "微笑",
    }
    observations = [observation(2, "门外", [person]), observation(3, "空镜"), observation(1, "门内")]
    profiles = [
        {"id": "C001", "descriptors": ["红衣"], "representative_frame_ids": ["F0002"]},
        {"id": "C002", "descriptors": ["蓝衣"]},
    ]
    dialogues = [
        {
            "id": "D0001",
            "start_ms": -200,
            "end_ms": 600,
            "text": "谁在敲门？",
            "frame_ids": ["F0001"],
            "character_ids": [],
            "speaker": "unknown",
        },
        {
            "id": "D0002",
            "start_ms": 4990,
            "end_ms": 9000,
            "text": "请进。",
            "frame_ids": ["F0003"],
            "character_ids": [],
            "speaker": "unknown",
        },
    ]

    def analyze(system, payload, images):
        assert "事件" in system and images == []
        assert payload["profiles"] == [{"id": "C001", "descriptors": ["红衣"]}]
        assert [r["id"] for r in payload["frames"]] == ["F0001", "F0002", "F0003"]
        assert "image" not in payload["frames"][0] and "bbox" not in payload["frames"][1]["people"][0]
        return {
            "events": [
                event("有人邀请进门", dialogue_ids=["D0002"]),
                event("传来询问，随后门开了", ["F0002", "F0001"], ["D0001"]),
            ]
        }

    events = build_events(frames, observations, profiles, dialogues, analyze)
    assert [(r["id"], r["start_ms"], r["end_ms"]) for r in events] == [("E0001", 0, 4500), ("E0002", 4990, 5100)]
    assert events[0]["frame_ids"] == ["F0001", "F0002"]
    assert events[1]["dialogue_ids"] == ["D0002"]

    def narrate(system, payload, images):
        assert "解说" in system and images == []
        assert [r["id"] for r in payload["evidence"]] == ["D0001", "F0001", "F0002", "D0002"]
        return {
            "sentences": [
                sentence("红衣人打开门，接着传来一声请进。", ["E0002", "E0001"], ["F0002"], ["D0002"]),
                sentence("有人问是谁在敲门。", ["E0001"], dialogue_ids=["D0001"]),
            ]
        }

    assert generate_narration(events, narrate) == [
        {
            "id": "N0001",
            "start_ms": 0,
            "end_ms": 600,
            **sentence("有人问是谁在敲门。", ["E0001"], dialogue_ids=["D0001"]),
        },
        {
            "id": "N0002",
            "start_ms": 1200,
            "end_ms": 5100,
            **sentence("红衣人打开门，接着传来一声请进。", ["E0001", "E0002"], ["F0002"], ["D0002"]),
        },
    ]


@pytest.mark.parametrize(
    ("bad", "error"),
    [
        (event("看窗外", ["F9999"]), "F9999"),
        (event("传来声音", dialogue_ids=["D0001"]), "D0001"),
        (event("无证据"), "at least one"),
        (event(" ", ["F0001"]), "summary must be nonempty"),
        ({**event("空地", ["F0001"]), "start_ms": 0}, "expected only"),
        ({**event("空地"), "frame_ids": "F0001"}, "array of IDs"),
    ],
)
def test_event_rejects_unsupported_model_rows(bad, error):
    outside = {"id": "D0001", "start_ms": 1200, "end_ms": 2000, "text": "外面"}
    with pytest.raises(ValueError, match=error):
        build_events([frame(1, 0, 1000)], [observation(1, "空地")], [], [outside], answer(events=[bad]))


@pytest.mark.parametrize(
    ("bad", "error"),
    [
        (sentence("天亮了。", ["E0999"], ["F0001"]), "E0999"),
        (sentence("天亮了。", [], ["F0001"]), "at least one event"),
        (sentence("天亮了。", ["E0001"], ["F0002"]), "F0002"),  # real frame, wrong event
        (sentence("天亮了。", ["E0001", "E0002"], ["F0001"]), "each cited event"),
        (sentence("天亮了。", ["E0001"]), "at least one frame or dialogue"),
        (sentence("天亮了。下雨了。", ["E0001"], ["F0001"]), "one narration sentence"),
        ({**sentence("天亮了。", ["E0001"], ["F0001"]), "end_ms": 3000}, "expected only"),
    ],
)
def test_sentence_requires_evidence_of_the_cited_events(bad, error):
    events = build_events(
        [frame(1, 0, 1000), frame(2, 1000, 2000)],
        [observation(1, "天亮"), observation(2, "下雨")],
        [],
        [],
        answer(events=[event("天亮", ["F0001"]), event("下雨", ["F0002"])]),
    )
    with pytest.raises(ValueError, match=error):
        generate_narration(events, answer(sentences=[bad]))


def test_abstention_and_malformed_output_never_produce_fallback_text():
    frames, observations = [frame(1, 0, 1000)], [observation(1, "荒地")]
    assert build_events(frames, observations, [], [], answer(events=[])) == []
    assert generate_narration([], lambda *_: pytest.fail("empty input should not call a model")) == []
    with pytest.raises(ValueError, match="events array"):
        build_events(frames, observations, [], [], answer(error="模型不可用"))
    events = build_events(frames, observations, [], [], answer(events=[event("荒地", ["F0001"])]))
    assert generate_narration(events, answer(sentences=[])) == []


def test_three_minute_clip_uses_bounded_local_evidence_in_both_stages():
    frames = [frame(i + 1, i * 1000, (i + 1) * 1000) for i in range(180)]
    observations = [observation(i + 1, "风吹过树。" * 15) for i in range(180)]
    event_batches, narration_batches = [], []

    def complete(system, payload, images):
        assert images == []
        is_event = "frames" in payload
        serial = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        assert len(serial) <= (6000 if is_event else 8000)
        rows = payload["frames" if is_event else "events"]
        assert rows[-1]["start_ms"] - rows[0]["start_ms"] < 30_000
        ids = [r["id"] for r in rows]
        if is_event:
            event_batches.append(ids)
            return {"events": [event("风吹过树", [i]) for i in ids]}
        narration_batches.append(ids)
        return {"sentences": [sentence("树被风吹动。", [r["id"]], r["frame_ids"]) for r in rows]}

    events = build_events(frames, observations, [], [], complete)
    sentences = generate_narration(events, complete)
    assert len(event_batches) > 6 and len(narration_batches) > 6
    assert [s["start_ms"] for s in sentences] == [f["time_ms"] for f in frames]
    assert [s["frame_ids"] for s in sentences] == [[f["id"]] for f in frames]


def test_model_cannot_reference_next_temporal_window():
    with pytest.raises(ValueError, match="F0002"):
        build_events(
            [frame(1, 0, 500), frame(2, 50_000, 51_000)],
            [observation(1, "晴"), observation(2, "雨")],
            [],
            [],
            answer(events=[event("下雨", ["F0002"])]),
        )
