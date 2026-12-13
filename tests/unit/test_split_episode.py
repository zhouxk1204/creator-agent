import json
from pathlib import Path
from unittest.mock import MagicMock, call, patch

import cv2
import numpy as np
import pytest

from scripts import split_episode


def _episodes():
    # The second story's title card starts at 00:12:39 (759 seconds).
    return [
        {"name": "938_1", "start": 60.0, "end": 759.0},
        {"name": "938_2", "start": 759.0, "end": 1500.0},
    ]


def test_first_story_end_is_at_least_two_minutes_before_next_card():
    episodes = _episodes()
    cap = MagicMock()

    with (
        patch.object(split_episode, "open_capture", return_value=cap),
        patch.object(split_episode, "find_black_run_end", side_effect=[6300, None]) as find_black,
    ):
        split_episode.adjust_episode_ends(Path("938.mp4"), 10.0, episodes)

    # For a 00:12:39 card, the search ends at 00:10:39. It starts at 00:09:00
    # (the earliest healthy 8-minute story end), so neither mid-story black
    # frames nor transitions at 00:11:00 or later can become story #1's end.
    assert find_black.call_args_list[0] == call(cap, 10.0, 540.0, 639.0)
    assert episodes[0]["end"] == 630.0  # 00:10:30
    assert episodes[0]["end_frame"] == 6300
    cap.release.assert_called_once_with()


def test_first_story_does_not_fall_back_to_black_near_next_card():
    episodes = _episodes()
    cap = MagicMock()

    with (
        patch.object(split_episode, "open_capture", return_value=cap),
        patch.object(split_episode, "find_black_run_end", return_value=None),
    ):
        split_episode.adjust_episode_ends(Path("938.mp4"), 10.0, episodes)

    assert episodes[0]["end"] == 759.0
    assert "end_frame" not in episodes[0]
    issues = split_episode.split_anomalies([object(), object()], episodes)
    assert any("尾帧数量异常" in issue for issue in issues)
    cap.release.assert_called_once_with()


def _end_refs():
    ref = np.full(split_episode.SIG_SIZE[::-1], 200, np.uint8)
    return [("end1.jpg", ref), ("end2.jpg", ref)]


def test_reference_card_beats_the_black_frame():
    """The card that follows the story marks its real end, so its time decides
    the cut even when a black run exists: black can also be a short flash INSIDE
    the story (an 11:14 flash in a story that really ends at 11:49)."""
    episodes = _episodes()
    cap = MagicMock()
    hits = [
        split_episode.EndRefResult(hit_frame=7325, hit_sim=0.9884),
        split_episode.EndRefResult(hit_frame=13699, hit_sim=0.9851),
    ]

    with (
        patch.object(split_episode, "open_capture", return_value=cap),
        patch.object(split_episode, "find_black_run_end") as find_black,
        patch.object(split_episode, "find_end_ref_frame", side_effect=hits) as find_ref,
    ):
        split_episode.adjust_episode_ends(Path("938.mp4"), 10.0, episodes, end_refs=_end_refs())

    # story #1 owns end1.jpg, story #2 end2.jpg; the scan is the story tail
    # (never the whole 8~12 minute body) and ends at the plain boundary.
    assert find_ref.call_args_list[0][0][2:4] == (759.0 - split_episode.END_REF_SEARCH_BACK, 759.0)
    assert find_ref.call_args_list[1][0][2:4] == (1500.0 - split_episode.END_REF_SEARCH_BACK, 1500.0)
    find_black.assert_not_called()
    # the cut goes ON the card's first frame, so the frame before it (the story's
    # real last picture) ends the episode; the similarity is recorded with it
    assert episodes[0]["end"] == 732.5
    assert episodes[0]["end_frame"] == 7325
    assert episodes[0]["end_source"] == "ref"
    assert episodes[0]["end_ref"] == "end1.jpg"
    assert episodes[0]["end_sim"] == 0.9884
    assert episodes[1]["end"] == 1369.9
    assert episodes[1]["end_ref"] == "end2.jpg"


def test_black_frame_is_the_fallback_when_the_reference_misses():
    episodes = _episodes()
    cap = MagicMock()
    miss = split_episode.EndRefResult(best_frame=9000, best_sim=0.94)

    with (
        patch.object(split_episode, "open_capture", return_value=cap),
        patch.object(split_episode, "find_black_run_end", side_effect=[6300, 12000]),
        patch.object(split_episode, "find_end_ref_frame", return_value=miss),
    ):
        split_episode.adjust_episode_ends(Path("938.mp4"), 10.0, episodes, end_refs=_end_refs())

    assert episodes[0]["end"] == 630.0
    assert episodes[0]["end_frame"] == 6300
    assert episodes[0]["end_source"] == "black"
    assert episodes[1]["end_frame"] == 12000
    assert episodes[1]["end_source"] == "black"


def test_end_ref_can_be_disabled():
    episodes = _episodes()
    cap = MagicMock()

    with (
        patch.object(split_episode, "open_capture", return_value=cap),
        patch.object(split_episode, "find_black_run_end", return_value=None),
        patch.object(split_episode, "find_end_ref_frame") as find_ref,
    ):
        split_episode.adjust_episode_ends(Path("938.mp4"), 10.0, episodes, end_refs=None)

    find_ref.assert_not_called()
    assert episodes[0]["end"] == 759.0


def test_packed_stories_use_card_adjacent_fallback():
    """When nothing sits two minutes before the card, the story end is the last
    black run before it that is followed by content (not the card transition-in)."""
    episodes = _episodes()
    cap = MagicMock()

    with (
        patch.object(split_episode, "open_capture", return_value=cap),
        patch.object(split_episode, "find_black_run_end", side_effect=[None, 6900, 12000]) as find_black,
    ):
        split_episode.adjust_episode_ends(Path("938.mp4"), 10.0, episodes)

    assert find_black.call_args_list[1] == call(cap, 10.0, 540.0, 759.0, gap_after=1.0)
    assert episodes[0]["end"] == 690.0
    assert episodes[0]["end_frame"] == 6900


class _FakeCap:
    """Sequential reader over prebuilt frames (f0 must be 0)."""

    def __init__(self, frames):
        self.frames = frames
        self.pos = 0

    def set(self, _prop, value):
        self.pos = int(value)
        return True

    def read(self):
        if self.pos >= len(self.frames):
            return False, None
        frame = self.frames[self.pos]
        self.pos += 1
        return True, frame


def _frames(spec):
    """spec: list of (count, kind) with kind in {"content", "black", "gray"}."""
    out = []
    rng = np.random.default_rng(7)
    for count, kind in spec:
        for _ in range(count):
            if kind == "content":
                out.append(rng.integers(0, 255, (72, 128, 3), dtype=np.uint8))
            elif kind == "black":
                out.append(np.zeros((72, 128, 3), np.uint8))
            else:  # flat off-black solid, same as 39-luma gray gaps
                out.append(np.full((72, 128, 3), 39, np.uint8))
    return out


def test_off_black_flat_solid_counts_as_black():
    frames = _frames([(60, "content"), (12, "gray"), (90, "content")])
    cap = _FakeCap(frames)
    end = split_episode.find_black_run_end(cap, 30.0, 0.0, len(frames) / 30.0 - 0.001)
    assert end == 60


def test_gap_after_rejects_black_that_runs_into_the_next_card():
    frames = _frames([(60, "content"), (12, "gray"), (90, "content"), (45, "black")])
    fps = 30.0
    t1 = len(frames) / fps - 0.001
    # the trailing black touches the window edge (= the next card) -> rejected
    assert split_episode.find_black_run_end(_FakeCap(frames), fps, 0.0, t1, gap_after=1.0) == 60
    assert split_episode.find_black_run_end(_FakeCap(frames), fps, 0.0, t1) == 162


def _card_frames(count, level=200):
    return [np.full((72, 128, 3), level, np.uint8) for _ in range(count)]


def test_end_ref_returns_the_first_frame_of_the_hand_over_card():
    card = _card_frames(120)
    frames = _frames([(60, "content")]) + card + _frames([(60, "content")])
    ref = split_episode._frame_sig(card[0])
    fps = 30.0
    assert split_episode.find_end_ref_frame(_FakeCap(frames), fps, 0.0, len(frames) / fps - 0.001, ref).hit_frame == 60


def test_end_ref_reports_the_window_peak_when_it_misses():
    """A near miss (0.95 against a 0.96 threshold) must be reportable, so the
    log can tell it apart from "this card is nowhere in the window"."""
    content = _frames([(120, "content")])
    ref = split_episode._frame_sig(_card_frames(1)[0])
    fps = 30.0
    found = split_episode.find_end_ref_frame(_FakeCap(content), fps, 0.0, len(content) / fps - 0.001, ref)
    assert found.hit_frame is None
    assert found.best_frame is not None
    assert found.best_sim < split_episode.END_REF_MIN_SIM


def test_end_ref_ignores_a_single_matching_frame():
    """A lone frame that happens to look like the card must not become an end."""
    card = _card_frames(1)
    frames = _frames([(60, "content")]) + card + _frames([(60, "content")])
    ref = split_episode._frame_sig(card[0])
    fps = 30.0
    found = split_episode.find_end_ref_frame(_FakeCap(frames), fps, 0.0, len(frames) / fps - 0.001, ref)
    assert found.hit_frame is None


def test_end_ref_resumes_directly_after_a_rejected_match():
    """Rejecting a false hit must not shift the scan off by the frames it read
    while probing the hold, or the real card lands on the wrong index."""
    card = _card_frames(120)
    frames = _frames([(60, "content")]) + _card_frames(1) + _frames([(20, "content")]) + card
    ref = split_episode._frame_sig(card[0])
    fps = 30.0
    assert split_episode.find_end_ref_frame(_FakeCap(frames), fps, 0.0, len(frames) / fps - 0.001, ref).hit_frame == 81


def test_end_ref_respects_the_window():
    card = _card_frames(120)
    frames = _frames([(60, "content")]) + card
    ref = split_episode._frame_sig(card[0])
    fps = 30.0
    # window ends before the card starts -> nothing to find
    assert split_episode.find_end_ref_frame(_FakeCap(frames), fps, 0.0, 20 / fps, ref).hit_frame is None
    # same frames, full window -> the card's first frame
    assert split_episode.find_end_ref_frame(_FakeCap(frames), fps, 0.0, len(frames) / fps - 0.001, ref).hit_frame == 60


def test_load_end_refs_maps_end1_to_the_first_story(tmp_path):
    gray = np.full((72, 128), 200, np.uint8)
    for name in ("end1.jpg", "end2.jpg", "notes.txt"):
        path = tmp_path / name
        if name.endswith(".jpg"):
            ok, encoded = cv2.imencode(".jpg", gray)
            assert ok
            path.write_bytes(encoded.tobytes())
        else:
            path.write_text("not a reference", encoding="utf-8")

    refs = split_episode.load_end_refs(tmp_path)

    assert [name for name, _sig in refs] == ["end1.jpg", "end2.jpg"]
    assert all(sig.shape == split_episode.SIG_SIZE[::-1] for _name, sig in refs)


def test_title_line_survives_chaining_with_background_art():
    """Union-find chains title glyphs to art blobs of similar height; the line
    clustering must still recover the title baseline instead of dropping it."""
    glyph_h, glyph_y = 180, 60
    boxes = [(100 + 160 * i, glyph_y, 140, glyph_h) for i in range(8)]
    # art blobs of the same height, staggered down the frame so union-find
    # links them into one group together with the glyphs
    for k, y in enumerate((142, 224, 306, 388, 470), start=1):
        boxes.append((60 + 300 * k, y, 260, glyph_h))

    lines = split_episode._baseline_lines(boxes)
    h = 1080  # arbitrary frame height for normalization only
    title = [ln for ln in lines if abs(np.median([b[1] + b[3] / 2 for b in ln]) - (glyph_y + glyph_h / 2)) < 20]
    assert len(title) == 1
    assert len(title[0]) >= split_episode.TEXT_LINE_MIN
    assert np.median([b[3] for b in title[0]]) / h > 0  # sanity: heights carried through


def _title_line(**overrides):
    """A line measured off a real Doraemon title card (946's ぼくを、ぼくの先生に)."""
    stats = dict(cy=0.16, med_h=0.175, density=0.07, cx=0.50, x0=0.07, x1=0.93, contrast=107.0)
    stats.update(overrides)
    return split_episode.LineStats(**stats)


def test_title_line_needs_big_text_in_the_top_band():
    """A still of characters in the yard clustered glyph-sized stroke-dense boxes
    around y=0.38 with a flat interior, and that is not a title card: the title
    must be BIG text at the TOP of the frame."""
    assert split_episode._is_title_line(_title_line())
    # mid-frame clutter: a held cel's art, not the card's title
    assert not split_episode._is_title_line(_title_line(cy=0.376))
    assert not split_episode._is_title_line(_title_line(cy=0.50))
    # a title is centred and stays off the frame edges
    assert not split_episode._is_title_line(_title_line(cx=0.30))
    assert not split_episode._is_title_line(_title_line(x0=0.0))
    assert not split_episode._is_title_line(_title_line(x1=1.0))
    # texture that only looks stroke-dense (foliage measures ~40) is not text
    assert not split_episode._is_title_line(_title_line(contrast=40.0))
    # corner logos / mini captions are too small to be a title
    assert not split_episode._is_title_line(_title_line(med_h=0.08))


def _flat_card(text_cy: float, size=(540, 960), text="ABC DEFG") -> np.ndarray:
    """Flat card with big dark-outlined white text centred at ``text_cy``."""
    frame = np.zeros((size[0], size[1], 3), np.uint8)
    frame[:] = (230, 200, 150)
    ramp = np.linspace(0, 40, size[0], dtype=np.uint8)[:, None, None]
    frame = np.clip(frame.astype(np.int16) + ramp, 0, 255).astype(np.uint8)
    scale, thick = 2.6, 6
    (tw, th), _base = cv2.getTextSize(text, cv2.FONT_HERSHEY_DUPLEX, scale, thick)
    x, y = (size[1] - tw) // 2, int(text_cy * size[0]) + th // 2
    cv2.putText(frame, text, (x, y), cv2.FONT_HERSHEY_DUPLEX, scale, (255, 255, 255), thick + 6, cv2.LINE_AA)
    cv2.putText(frame, text, (x, y), cv2.FONT_HERSHEY_DUPLEX, scale, (20, 20, 20), thick, cv2.LINE_AA)
    return frame


def test_has_title_text_accepts_a_card_whose_title_is_at_the_top():
    assert split_episode.has_title_text(_flat_card(0.16))


def test_has_title_text_rejects_the_same_text_when_it_sits_mid_frame():
    """Same glyphs, wrong place: a mid-frame title means this still is ordinary
    content (or an in-story caption), not the card that opens a story."""
    assert not split_episode.has_title_text(_flat_card(0.50))
    assert not split_episode.has_title_text(_flat_card(0.72))


# --- split memory: learned search windows ------------------------------------


def _memory_record(stem: str, card_starts: tuple[float, ...]) -> dict:
    """One remembered episode: cards every ``card_starts`` seconds."""
    return {
        "episode": stem,
        "source": f"{stem}.mp4",
        "fps": 30.0,
        "duration": 1500.0,
        "intro_discarded": True,
        "cards": [{"start": s, "end": s + 6.0} for s in card_starts],
        "episodes": [
            {"name": f"{stem}_{i + 1}", "start": s, "end": s + 600.0, "end_source": "ref"}
            for i, s in enumerate(card_starts)
        ],
    }


def _write_memory(memory_dir: Path, records: list[dict]) -> None:
    memory_dir.mkdir(parents=True, exist_ok=True)
    for record in records:
        (memory_dir / f"{record['episode']}.json").write_text(json.dumps(record), encoding="utf-8")


def test_cold_memory_falls_back_to_the_structural_defaults(tmp_path):
    prior = split_episode.load_split_prior(tmp_path / "memory")
    assert prior.samples == 0
    assert prior.first_card == split_episode.DEFAULT_FIRST_CARD
    assert prior.card_gap == split_episode.DEFAULT_CARD_GAP
    assert prior.card_target == split_episode.EXPECTED_TITLE_CARDS


def test_memory_learns_the_card_spacing_once_enough_episodes(tmp_path):
    """Six remembered episodes -> the windows come from what they measured."""
    memory = tmp_path / "memory"
    _write_memory(memory, [_memory_record(str(940 + i), (74.0 + 2 * i, 823.0 + 3 * i)) for i in range(6)])

    prior = split_episode.load_split_prior(memory)

    assert prior.samples == 6
    assert prior.card_target == 2
    assert prior.first_card == (74.0, 84.0)
    assert prior.card_gap == (pytest.approx(749.0), pytest.approx(754.0))


def test_a_single_episode_does_not_pin_the_search_to_its_own_timing(tmp_path):
    """One sample is noise: it is counted, but the known structure still rules
    the windows, so a shifted OP cannot hide card #1."""
    memory = tmp_path / "memory"
    _write_memory(memory, [_memory_record("946", (74.0, 823.0))])

    prior = split_episode.load_split_prior(memory)

    assert prior.samples == 1
    assert prior.card_target == 2
    assert prior.first_card == split_episode.DEFAULT_FIRST_CARD
    assert prior.card_gap == split_episode.DEFAULT_CARD_GAP


def test_corrupt_memory_files_are_ignored(tmp_path):
    memory = tmp_path / "memory"
    _write_memory(memory, [_memory_record("946", (74.0, 823.0))])
    (memory / "broken.json").write_text("not json", encoding="utf-8")
    (memory / "empty.json").write_text("{}", encoding="utf-8")

    assert [r["episode"] for r in split_episode.read_split_records(memory)] == ["946"]


def test_search_window_is_padded_clamped_and_has_a_width_floor():
    # a single remembered value is widened to the floor before the pad
    lo, hi = split_episode._search_window((700.0, 700.0), 1500.0)
    assert hi - lo == pytest.approx(split_episode.PRIOR_MIN_WINDOW + 2 * split_episode.PRIOR_PAD)
    # clamped to the video start
    lo, hi = split_episode._search_window((1.0, 200.0), 1500.0)
    assert lo == 0.0
    assert hi == pytest.approx(200.0 + split_episode.PRIOR_PAD)
    # entirely past the end -> nothing left to scan
    assert split_episode._search_window((1600.0, 1700.0), 1500.0) is None


def _healthy_result() -> dict:
    return {
        "source": "947.mp4",
        "fps": 30.0,
        "duration": 1500.0,
        "intro_discarded": True,
        "episodes": [
            {
                "name": "947_1",
                "start": 74.0,
                "end": 700.0,
                "end_source": "ref",
                "end_ref": "end1.jpg",
                "end_sim": 0.986,
                "end_frame": 21000,
            },
            {
                "name": "947_2",
                "start": 822.0,
                "end": 1369.0,
                "end_source": "ref",
                "end_ref": "end2.jpg",
                "end_sim": 0.981,
                "end_frame": 41070,
            },
        ],
        "title_cards": [
            {"start": 74.0, "end": 80.0, "abrupt_start": True, "abrupt_end": True, "has_title_text": True},
            {"start": 822.0, "end": 828.0, "abrupt_start": True, "abrupt_end": True, "has_title_text": True},
        ],
    }


def test_remember_split_records_the_episode_and_its_summary(tmp_path):
    memory = tmp_path / "memory"
    path = split_episode.remember_split(memory, _healthy_result())

    assert path == memory / "947.json"
    record = json.loads(path.read_text(encoding="utf-8"))
    assert [card["start"] for card in record["cards"]] == [74.0, 822.0]
    assert record["episodes"][1]["end_ref"] == "end2.jpg"
    summary = json.loads((memory / "patterns.json").read_text(encoding="utf-8"))
    assert summary["samples"] == 1
    assert summary["card_counts"] == {"2": 1}
    assert summary["episodes"] == ["947"]


def test_remember_split_refuses_a_split_with_an_unsnapped_end(tmp_path):
    """A story end nobody located is exactly what an operator would fix by hand,
    so it must not become prior knowledge for later episodes."""
    memory = tmp_path / "memory"
    result = _healthy_result()
    result["episodes"][0].pop("end_frame")

    assert split_episode.remember_split(memory, result) is None
    assert not (memory / "947.json").exists()


def test_remember_split_refuses_a_candidate_without_title_text(tmp_path):
    memory = tmp_path / "memory"
    result = _healthy_result()
    result["title_cards"][1]["has_title_text"] = False

    assert split_episode.remember_split(memory, result) is None
    assert not (memory / "947.json").exists()


class _FakeVideoCap:
    """Just enough of a VideoCapture for detect_title_cards' frame bookkeeping."""

    def __init__(self, fps: float = 30.0, frames: int = 45000):
        self._fps = fps
        self._frames = frames

    def isOpened(self) -> bool:  # noqa: N802 - mirrors cv2.VideoCapture
        return True

    def get(self, prop: int):
        if prop == cv2.CAP_PROP_FPS:
            return self._fps
        if prop == cv2.CAP_PROP_FRAME_COUNT:
            return self._frames
        return 0.0

    def release(self) -> None:
        pass


def _candidate(start: float, end: float) -> split_episode.Candidate:
    return split_episode.Candidate(
        start=start,
        end=end,
        duration=end - start,
        similarity=0.9995,
        abrupt_start=True,
        abrupt_end=True,
        ref_sig=np.zeros(split_episode.SIG_SIZE[::-1], np.uint8),
    )


def _planned_cards(
    monkeypatch, prior: split_episode.SplitPrior, responses: list[tuple[list, float]], frames: int = 45000
) -> list[tuple]:
    """Run detect_title_cards against scripted windows; returns the calls made."""
    calls: list[tuple] = []

    def fake_scan(cap, fps, t0, t1, interval, anchor_sim, min_duration, pad, text_filter, stop_when_found=False):
        calls.append((round(t0, 3), round(t1, 3), stop_when_found))
        return responses.pop(0)

    monkeypatch.setattr(split_episode, "_scan_cards", fake_scan)
    monkeypatch.setattr(split_episode, "open_capture", lambda video: _FakeVideoCap(frames=frames))
    split_episode.detect_title_cards(Path("947.mp4"), 0.5, 0.999, 5.0, 2.0, prior=prior)
    return calls


def test_detection_decodes_only_the_planned_windows(monkeypatch):
    """Two cards found in two windows: nothing else is decoded, and every
    window stops as soon as its card is complete."""
    prior = split_episode.SplitPrior(samples=8, card_target=2, first_card=(60.0, 90.0), card_gap=(700.0, 760.0))
    calls = _planned_cards(
        monkeypatch,
        prior,
        [([_candidate(74.0, 80.0)], 100.0), ([_candidate(822.0, 828.0)], 830.0)],
    )

    assert calls[0] == (0.0, 165.0, True)  # first-card window: floored, padded, clamped
    assert calls[1] == (714.0, 894.0, True)  # one story after card #1
    assert len(calls) == 2  # nothing fits after card #2, so no window is scheduled


def test_missing_card_falls_back_to_a_scan_of_the_remainder(monkeypatch):
    """When the prior is wrong the run must still find the episode's cards: the
    empty window triggers one scan from there to the end."""
    prior = split_episode.SplitPrior(samples=8, card_target=2, first_card=(60.0, 90.0), card_gap=(700.0, 760.0))
    calls = _planned_cards(
        monkeypatch,
        prior,
        [([_candidate(74.0, 80.0)], 100.0), ([], 860.0), ([_candidate(1100.0, 1106.0)], 1499.0)],
    )

    assert len(calls) == 3
    assert calls[2] == (714.0, 1500.0, False)  # fallback scans on to the video end


def test_an_empty_window_stops_once_the_expected_cards_are_in(monkeypatch):
    """A 2-card episode must not pay for a scan of the rest of the file just
    because the memory expects a card every story."""
    prior = split_episode.SplitPrior(samples=8, card_target=2, first_card=(60.0, 90.0), card_gap=(700.0, 760.0))
    calls = _planned_cards(
        monkeypatch,
        prior,
        [([_candidate(74.0, 80.0)], 100.0), ([_candidate(822.0, 828.0)], 830.0), ([], 1000.0)],
        frames=66000,  # a 36-minute video: a third window does fit inside it
    )

    assert len(calls) == 3
    assert calls[2][2] is True  # the third window was searched...
    # ...and it stopped there: no fallback scan of the rest of the file follows


def test_no_window_is_scheduled_where_no_story_could_fit():
    """A card late in the file cannot open a story of its own, so the prediction
    is dropped instead of decoding the tail."""
    prior = split_episode.SplitPrior(samples=8, first_card=(74.0, 74.0), card_gap=(749.0, 754.0))

    assert prior.next_card_window(74.0, 1499.0) is not None
    # 823 + 749 lands within 8 minutes of the end -> impossible
    assert prior.next_card_window(823.0, 1499.0) is None
