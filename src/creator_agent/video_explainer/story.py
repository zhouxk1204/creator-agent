"""Text-only story stages. Models select evidence; only source records supply times."""

import hashlib
import json
import re
from collections.abc import Callable, Iterator
from pathlib import Path

Complete = Callable[[str, dict, list[Path]], dict]
_PROMPTS = Path(__file__).with_name("prompts")
_WINDOW_MS = 30_000
# Budget the actual compact JSON, not just the frame count: crowded frames cost more.
_EVENT_BYTES = 6_000
_NARRATION_BYTES = 8_000  # also includes event summaries and their ID lists


def _pick(row: dict, *keys: str) -> dict:
    return {k: row[k] for k in keys if k in row}


def _index(rows: list[dict], label: str) -> dict[str, dict]:
    result = {}
    for row in rows:
        key = row.get("id")
        if not isinstance(key, str) or not key.strip() or key in result:
            raise ValueError(f"{label}: invalid or duplicate id {key!r}")
        result[key] = row
    return result


def _timeline(row: dict) -> tuple:
    return row["start_ms"], row["end_ms"], row["id"]


def _interval(row: dict, start_key: str) -> tuple[int, int]:
    start, end = row[start_key], row["end_ms"]
    if type(start) is not int or type(end) is not int or end <= start:
        raise ValueError(f"{row['id']}: expected a positive interval in integer milliseconds")
    return max(0, start), end


def _source_rows(frames: list[dict], observations: list[dict], dialogues: list[dict]) -> list[dict]:
    frame_times = {key: _interval(row, "time_ms") for key, row in _index(frames, "frames").items()}
    duration = max((end for _, end in frame_times.values()), default=0)
    if not frame_times and (observations or dialogues):
        raise ValueError("frames required to determine video duration")
    rows = []
    for key, obs in _index(observations, "observations").items():
        if key not in frame_times:
            raise ValueError(f"observation has no source frame: {key}")
        start, end = frame_times[key]
        people = [_pick(p, "character_id", "appearance", "action", "expression") for p in obs.get("people", [])]
        scene = obs.get("scene", "")
        if start < end and (scene or people):
            rows.append(
                {
                    "kind": "frame",
                    "id": key,
                    "start_ms": start,
                    "end_ms": end,
                    "scene": scene,
                    "scene_change": obs.get("scene_change", False),
                    "people": people,
                }
            )
    for key, dialogue in _index(dialogues, "dialogues").items():
        if key in frame_times:
            raise ValueError(f"dialogue id collides with a frame: {key}")
        start, end = _interval(dialogue, "start_ms")
        end = min(end, duration)
        text = dialogue["text"].strip()
        if start < end and text:
            rows.append(
                {
                    "kind": "dialogue",
                    "id": key,
                    "start_ms": start,
                    "end_ms": end,
                    "text": text,
                    "frame_ids": dialogue.get("frame_ids", []),
                    "character_ids": dialogue.get("character_ids", []),
                    **_pick(dialogue, "speaker", "speaker_id"),
                }
            )
    return rows


_CAST_RULES = (
    "\n\n本片人物名单见 cast，某一时刻在场的人见 present。正文只能使用这两处出现的称呼："
    "禁止输出 C001、F0001 这类内部编号；禁止使用名单以外的姓名（名单外的路人只写“路人”）；"
    "同一角色全篇用同一个称呼，哆啦A梦不要写成机器猫、叮当。"
)


def _active_names(cast: dict, start_ms: int, end_ms: int) -> list[str]:
    names: list[str] = []
    for span in cast.get("timeline", []):
        if span["start_ms"] < end_ms and start_ms < span["end_ms"]:
            names.extend(n for n in span["names"] if n not in names)
    return names


def _cast_block(cast: dict | None, start_ms: int, end_ms: int) -> dict:
    if not cast:
        return {}
    return {"cast": cast.get("characters", []), "present": _active_names(cast, start_ms, end_ms)}


def _anonymise(people: list[dict]) -> list[dict]:
    """A cast list replaces the editor IDs: keep the description, drop the label."""
    return [{k: v for k, v in p.items() if k != "character_id"} for p in people]


def _event_payload(rows: list[dict], profiles: list[dict], cast: dict | None = None) -> dict:
    frames = [r for r in rows if r["kind"] == "frame"]
    available = {r["id"] for r in frames}
    dialogues = [
        {**r, "frame_ids": [key for key in r["frame_ids"] if key in available]} for r in rows if r["kind"] == "dialogue"
    ]
    characters = {p.get("character_id") for f in frames for p in f["people"]}
    characters.update(c for d in dialogues for c in d["character_ids"])
    if cast:
        frames = [{**f, "people": _anonymise(f["people"])} for f in frames]
        dialogues = [{k: v for k, v in d.items() if k != "character_ids"} for d in dialogues]
        return {
            "frames": frames,
            "dialogues": dialogues,
            **_cast_block(cast, rows[0]["start_ms"], max(r["end_ms"] for r in rows)),
        }
    return {"frames": frames, "dialogues": dialogues, "profiles": [p for p in profiles if p["id"] in characters]}


def _narration_payload(rows: list[dict], cast: dict | None = None) -> dict:
    events = [{k: v for k, v in r.items() if k != "evidence"} for r in rows]
    evidence = {source["id"]: source for r in rows for source in r["evidence"]}
    if cast:
        # The cast block already says who is on screen; the editor IDs would only leak into the script.
        evidence = {
            key: (
                {**source, "people": _anonymise(source["people"])}
                if source["kind"] == "frame"
                else {k: v for k, v in source.items() if k != "character_ids"}
            )
            for key, source in evidence.items()
        }
    return {
        "events": events,
        "evidence": sorted(evidence.values(), key=_timeline),
        **_cast_block(cast, rows[0]["start_ms"], max(r["end_ms"] for r in rows)),
    }


def _windows(rows: list[dict], make_payload: Callable, budget: int) -> Iterator[dict]:
    def size(payload: dict) -> int:
        return len(json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))

    batch = []
    for row in sorted(rows, key=_timeline):
        if batch and (
            row["start_ms"] - batch[0]["start_ms"] >= _WINDOW_MS or size(make_payload([*batch, row])) > budget
        ):
            yield make_payload(batch)
            batch = []
        if not batch and size(make_payload([row])) > budget:
            raise ValueError(f"{row['id']}: one record exceeds the {budget}-byte story context budget")
        batch.append(row)
    if batch:
        yield make_payload(batch)


def _window_key(stage: str, payload: dict) -> str:
    blob = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return f"{stage}:{hashlib.sha256(blob).hexdigest()[:32]}"


def _load_windows(progress: Path | None) -> dict[str, list[dict]]:
    """One bad window must not throw away the windows already finished."""
    done: dict[str, list[dict]] = {}
    if progress and progress.is_file():
        for line in progress.read_text(encoding="utf-8").splitlines():
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict) and isinstance(row.get("rows"), list) and isinstance(row.get("key"), str):
                done[row["key"]] = row["rows"]
    return done


def _save_window(progress: Path | None, key: str, rows: list[dict]) -> None:
    if not progress:
        return
    progress.parent.mkdir(parents=True, exist_ok=True)
    with progress.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps({"key": key, "rows": rows}, ensure_ascii=False) + "\n")


def _model_rows(complete: Complete, prompt: str, payload: dict, key: str, fields: set[str]) -> Iterator[dict]:
    response = complete(prompt, payload, [])
    if not isinstance(response, dict) or response.keys() != {key} or not isinstance(response[key], list):
        raise ValueError(f"story model: expected a JSON object with only a {key} array")
    for i, row in enumerate(response[key]):
        if not isinstance(row, dict) or row.keys() != fields:
            raise ValueError(
                f"{key}[{i}]: expected only {sorted(fields)}, got {list(row) if isinstance(row, dict) else row!r}"
            )
        yield row


def _refs(row: dict, key: str, allowed: set[str]) -> list[str]:
    refs = row[key]
    if not isinstance(refs, list) or not all(isinstance(ref, str) for ref in refs):
        raise ValueError(f"{key}: expected an array of IDs")
    if unknown := set(refs) - allowed:
        raise ValueError(f"{key}: unsupported references {sorted(unknown)}")
    if len(set(refs)) != len(refs):
        raise ValueError(f"{key}: duplicate references")
    return refs


def _ground(row: dict, evidence: list[dict]) -> tuple[dict, list[dict]]:
    frame_ids = _refs(row, "frame_ids", {r["id"] for r in evidence if r["kind"] == "frame"})
    dialogue_ids = _refs(row, "dialogue_ids", {r["id"] for r in evidence if r["kind"] == "dialogue"})
    wanted = set(frame_ids + dialogue_ids)
    if not wanted:
        raise ValueError("story model: at least one frame or dialogue reference is required")
    sources = sorted((r for r in evidence if r["id"] in wanted), key=_timeline)
    return {
        "start_ms": sources[0]["start_ms"],
        "end_ms": max(r["end_ms"] for r in sources),
        "frame_ids": [r["id"] for r in sources if r["kind"] == "frame"],
        "dialogue_ids": [r["id"] for r in sources if r["kind"] == "dialogue"],
    }, sources


def _scrub(text: str, payload: dict) -> str:
    """Last line of defence: a leaked C001/F0001 must never reach the script."""
    if not re.search(r"[CF]\d{3,4}", text):
        return text
    present = payload.get("present") or []
    replacement = present[0] if len(present) == 1 else ""
    text = re.sub(r"[CF]\d{3,4}", replacement, text)
    return re.sub(r"[\s，、]{2,}", "，", text).strip("，、 ")


def _text(row: dict, key: str) -> str:
    value = row[key]
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"story model: {key} must be nonempty text")
    return value.strip()


def _number(rows: list[dict], prefix: str) -> list[dict]:
    # Real source intervals can overlap. Sort, but never shift them just to avoid overlap.
    rows.sort(key=lambda r: (r["start_ms"], r["end_ms"]))
    return [{"id": f"{prefix}{i:04d}", **row} for i, row in enumerate(rows, 1)]


def build_events(
    frames: list[dict],
    observations: list[dict],
    profiles: list[dict],
    dialogues: list[dict],
    complete: Complete,
    cast: dict | None = None,
    progress: Path | None = None,
) -> list[dict]:
    """Analyze temporal windows of observations and dialogue, not one event per shot."""
    rows = _source_rows(frames, observations, dialogues)
    profiles_payload = [{"id": p["id"], "descriptors": p["descriptors"][:3]} for p in profiles]
    prompt = (_PROMPTS / "event_analysis.txt").read_text(encoding="utf-8")
    if cast:
        prompt += _CAST_RULES
    done = _load_windows(progress)
    events = []
    for payload in _windows(rows, lambda batch: _event_payload(batch, profiles_payload, cast), _EVENT_BYTES):
        key = _window_key("events", payload)
        if key in done:
            events.extend(done[key])
            continue
        evidence = payload["frames"] + payload["dialogues"]
        built = []
        for row in _model_rows(complete, prompt, payload, "events", {"summary", "frame_ids", "dialogue_ids"}):
            bounds, sources = _ground(row, evidence)
            built.append({"summary": _text(row, "summary"), **bounds, "evidence": sources})
        _save_window(progress, key, built)
        events.extend(built)
    return _number(events, "E")


def generate_narration(
    events: list[dict], complete: Complete, cast: dict | None = None, progress: Path | None = None
) -> list[dict]:
    """Write one source-timed sentence per record using only evidence of its cited events."""
    prompt = (_PROMPTS / "narration.txt").read_text(encoding="utf-8")
    if cast:
        prompt += _CAST_RULES
    done = _load_windows(progress)
    sentences = []
    for payload in _windows(events, lambda batch: _narration_payload(batch, cast), _NARRATION_BYTES):
        key = _window_key("sentences", payload)
        if key in done:
            sentences.extend(done[key])
            continue
        by_id = _index(payload["events"], "events")
        fields = {"text", "event_ids", "frame_ids", "dialogue_ids"}
        built = []
        for row in _model_rows(complete, prompt, payload, "sentences", fields):
            refs = _refs(row, "event_ids", set(by_id))
            if not refs:
                raise ValueError("event_ids: at least one event reference is required")
            event_sources = [set(by_id[e]["frame_ids"] + by_id[e]["dialogue_ids"]) for e in refs]
            allowed = set.union(*event_sources)
            bounds, sources = _ground(row, [r for r in payload["evidence"] if r["id"] in allowed])
            selected = {r["id"] for r in sources}
            if not all(selected & ids for ids in event_sources):
                raise ValueError("event_ids: each cited event must contribute evidence to the sentence")
            text = _scrub(_text(row, "text"), payload)
            if "\n" in text or re.search(r"[。！？!?]\s*[^。！？!?…\s”’」』]", text):
                raise ValueError("text: expected one narration sentence per record")
            built.append({"text": text, "event_ids": sorted(refs, key=lambda e: _timeline(by_id[e])), **bounds})
        _save_window(progress, key, built)
        sentences.extend(built)
    return _number(sentences, "N")
