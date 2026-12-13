"""Exercise subtitle detection, grouping, OCR orchestration and SRT generation."""

import json
import logging
from fractions import Fraction
from pathlib import Path
from types import SimpleNamespace

import cv2
import numpy as np
import pytest
from PIL import Image
from typer.testing import CliRunner

from creator_agent.subtitle_extractor import analysis, cli
from creator_agent.subtitle_extractor.analysis import AnalysisResult, analyze_video
from creator_agent.subtitle_extractor.crop import CropConfig, CropRegion
from creator_agent.subtitle_extractor.detection import (
    DetectionConfig,
    DetectionError,
    detect_subtitle,
    mask_iou,
    sharpness,
)
from creator_agent.subtitle_extractor.extraction import (
    ExtractedGroup,
    ExtractionConfig,
    ExtractionError,
    SubtitleExtractor,
    caption_similarity,
    clean_caption,
    is_meaningful_text,
    normalize_caption,
)
from creator_agent.subtitle_extractor.grouping import GroupingConfig, GroupTracker, SubtitleGroup
from creator_agent.subtitle_extractor.ocr import OcrReading, _parse_pipeline_results, normalize_language
from creator_agent.subtitle_extractor.ocr_audit import audit_text
from creator_agent.subtitle_extractor.reprocess import analyze_crops
from creator_agent.subtitle_extractor.srt import SrtCue, build_srt, format_timestamp
from creator_agent.subtitle_extractor.timeline import VideoAnalysisError

FRAME_SIZE = (480, 270)
CROP_CONFIG = CropConfig(region=CropRegion(5, 72, 95, 97))


def make_frame(text: str | None = None) -> Image.Image:
    image = np.full((FRAME_SIZE[1], FRAME_SIZE[0], 3), 30, np.uint8)
    cv2.rectangle(image, (0, FRAME_SIZE[1] - 70), (FRAME_SIZE[0], FRAME_SIZE[1]), (90, 120, 90), -1)
    if text:
        cv2.putText(
            image,
            text,
            (60, FRAME_SIZE[1] - 20),
            cv2.FONT_HERSHEY_SIMPLEX,
            1.1,
            (255, 255, 255),
            3,
            cv2.LINE_AA,
        )
    return Image.fromarray(cv2.cvtColor(image, cv2.COLOR_BGR2RGB))


def crop_of(frame: Image.Image) -> np.ndarray:
    rgb = np.asarray(frame.convert("RGB"))
    return cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR)[194:262, 24:456]


def test_detector_finds_text_and_rejects_blank_background():
    text = detect_subtitle(crop_of(make_frame("AAAAA")))
    blank = detect_subtitle(crop_of(make_frame()))
    assert text.has_subtitle and text.mask is not None
    assert text.score >= 0.7 and text.components >= 1
    assert not blank.has_subtitle and blank.mask is None and blank.score < 0.2
    assert text.bbox is not None and text.bbox[2] > 0 and text.bbox[3] > 0


def test_detector_threshold_is_configurable():
    crop = crop_of(make_frame("AAAAA"))
    strict = DetectionConfig(threshold=0.99)
    assert not detect_subtitle(crop, strict).has_subtitle


def make_caption_frame(fill: tuple[int, int, int], outline: tuple[int, int, int]) -> Image.Image:
    """One line of glyphs with a distinct fill and outline colour."""
    image = np.full((FRAME_SIZE[1], FRAME_SIZE[0], 3), 40, np.uint8)
    for thickness, colour in ((6, outline), (2, fill)):
        cv2.putText(
            image, "A A A A", (60, FRAME_SIZE[1] - 30), cv2.FONT_HERSHEY_SIMPLEX, 1.2, colour, thickness, cv2.LINE_AA
        )
    return Image.fromarray(cv2.cvtColor(image, cv2.COLOR_BGR2RGB))


def test_colour_check_reads_blue_glyphs_inside_a_white_outline():
    # BGR: blue fill (the doraemon batch look) inside a white outline.
    crop = crop_of(make_caption_frame(fill=(196, 140, 40), outline=(255, 255, 255)))
    coloured = detect_subtitle(crop, DetectionConfig(color_check=True))
    assert coloured.has_subtitle and coloured.mask is not None
    assert not detect_subtitle(crop_of(make_frame()), DetectionConfig(color_check=True)).has_subtitle


def test_colour_check_rejects_bright_text_without_the_caption_colours():
    # White credits lettering on a bright band: the brightness pass accepts it,
    # the caption colour pair does not, and no bbox survives for a rescue.
    crop = crop_of(make_frame("AAAAA"))
    bright = detect_subtitle(crop, DetectionConfig(color_check=False))
    coloured = detect_subtitle(crop, DetectionConfig(color_check=True))
    assert bright.has_subtitle
    assert not coloured.has_subtitle
    assert coloured.bbox is None and coloured.mask is None and coloured.score == 0.0


def test_colour_check_bounds_are_validated():
    with pytest.raises(DetectionError, match="hue"):
        DetectionConfig(color_hue_min=120, color_hue_max=100)
    with pytest.raises(DetectionError, match="inverted"):
        DetectionConfig(color_fill_min_value=250, color_fill_max_value=200)
    with pytest.raises(DetectionError, match="radius"):
        DetectionConfig(color_outline_radius=0)


def test_detection_weights_must_sum_to_one():
    with pytest.raises(DetectionError, match="weights"):
        DetectionConfig(bright_weight=0.8, density_weight=0.5, component_weight=0.2)
    with pytest.raises(DetectionError, match="threshold"):
        DetectionConfig(threshold=0)


def test_mask_iou_scales_between_disjoint_and_identical():
    first = detect_subtitle(crop_of(make_frame("AAAAA"))).mask
    second = detect_subtitle(crop_of(make_frame("BBBBB"))).mask
    assert first is not None and second is not None
    assert mask_iou(first, first) == 1.0
    assert mask_iou(first, second) < 0.5
    assert mask_iou(first, np.zeros_like(first)) == 0.0


def test_sharpness_prefers_crisp_text_over_blurred_text():
    sharp = crop_of(make_frame("AAAAA"))
    blurred = cv2.GaussianBlur(sharp, (15, 15), 0)
    mask = detect_subtitle(sharp).mask
    assert sharpness(sharp, mask) > sharpness(blurred, mask)


def test_grouping_merges_identical_masks_and_splits_changed_text():
    first = detect_subtitle(crop_of(make_frame("AAAAA"))).mask
    second = detect_subtitle(crop_of(make_frame("BBBBB"))).mask
    events = []
    tracker = GroupTracker(GroupingConfig(), events.append)
    tracker.add(0, first, Image.new("RGB", (20, 10)), 1.0)
    tracker.add(1, first, Image.new("RGB", (20, 10)), 2.0)
    tracker.add(2, second, Image.new("RGB", (20, 10)), 3.0)
    tracker.add(3, second, Image.new("RGB", (20, 10)), 4.0)
    tracker.finish()
    assert [(event.start_frame, event.end_frame, event.frame_count) for event in events] == [(0, 1, 2), (2, 3, 2)]
    assert events[0].selected_frames == [0, 1]


def test_grouping_tolerates_short_detection_gaps():
    first = detect_subtitle(crop_of(make_frame("AAAAA"))).mask
    events = []
    tracker = GroupTracker(GroupingConfig(max_missing_frames=2), events.append)
    tracker.add(0, first, Image.new("RGB", (20, 10)), 1.0)
    tracker.skip(1)
    tracker.skip(2)
    tracker.add(3, first, Image.new("RGB", (20, 10)), 2.0)
    tracker.skip(4)
    tracker.skip(5)
    tracker.finish()
    assert len(events) == 1
    assert (events[0].start_frame, events[0].end_frame, events[0].frame_count) == (0, 3, 2)


def test_grouping_closes_after_too_many_missing_frames():
    first = detect_subtitle(crop_of(make_frame("AAAAA"))).mask
    events = []
    tracker = GroupTracker(GroupingConfig(max_missing_frames=1), events.append)
    tracker.add(0, first, Image.new("RGB", (20, 10)), 1.0)
    tracker.add(1, first, Image.new("RGB", (20, 10)), 2.0)
    tracker.skip(2)
    tracker.skip(3)
    assert len(events) == 1
    assert (events[0].start_frame, events[0].end_frame) == (0, 1)


def test_grouping_drops_groups_below_minimum_length():
    first = detect_subtitle(crop_of(make_frame("AAAAA"))).mask
    events = []
    tracker = GroupTracker(GroupingConfig(max_missing_frames=0, min_group_frames=3), events.append)
    tracker.add(0, first, Image.new("RGB", (20, 10)), 1.0)
    tracker.skip(1)
    assert events == []


@pytest.mark.parametrize("value", [0, -0.1, 1.5, float("nan")])
def test_grouping_rejects_invalid_threshold(value):
    with pytest.raises(Exception, match="similarity"):
        GroupingConfig(similarity_threshold=value)


def test_format_timestamp_and_negative_rejection():
    assert format_timestamp(0) == "00:00:00,000"
    assert format_timestamp(1.2345) == "00:00:01,234"
    assert format_timestamp(3661.999) == "01:01:01,999"
    with pytest.raises(Exception, match="negative"):
        format_timestamp(-0.5)


def test_build_srt_orders_cues_and_clamps_overlaps():
    cues = [SrtCue(0.2, 0.9, "second", 2), SrtCue(0.0, 0.3, "first", 1)]
    text = build_srt(cues)
    assert text.startswith("1\n00:00:00,000 --> 00:00:00,200\nfirst\n")
    assert "2\n00:00:00,200 --> 00:00:00,900\nsecond\n" in text
    assert build_srt([SrtCue(1.0, 1.0, "zero", 1)]).startswith("1\n00:00:01,000 --> 00:00:01,040")


def test_ocr_reading_parsing_and_language_aliases():
    reading = _parse_pipeline_results([{"rec_texts": ["你好", ""], "rec_scores": [0.9, 0.1]}], "fake")
    assert reading.text == "你好" and reading.confidence == pytest.approx(0.9) and reading.box_count == 1
    assert normalize_language("ja") == "japan"
    assert normalize_language("zh") == "ch"
    assert normalize_language("JAPAN") == "japan"


class FakeFrame:
    def __init__(self, pts, image, duration=40, *, time_base=Fraction(1, 1000)):
        self.pts = pts
        self.duration = duration
        self.time_base = time_base
        self.width, self.height = image.size
        self.is_corrupt = False
        self._image = image

    def to_image(self):
        return self._image


class FakeContainer:
    def __init__(self, frames):
        self.frames = frames
        self.duration = 4000
        self.stream = SimpleNamespace(
            time_base=Fraction(1, 1000),
            average_rate=Fraction(25),
            start_time=0,
            duration=4,
            frames=len(frames),
            codec_context=SimpleNamespace(width=FRAME_SIZE[0], height=FRAME_SIZE[1], name="fake_codec"),
            index=0,
        )
        self.streams = SimpleNamespace(video=[self.stream])

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return None

    def decode(self, stream):
        yield from self.frames


class FakeEngine:
    name = "fake"

    def __init__(self, readings):
        self.readings = list(readings)
        self.calls = []
        self.regions = []

    def read(self, image, *, region=None):
        self.calls.append(np.asarray(image.convert("RGB")).copy())
        self.regions.append(region)
        reading = self.readings.pop(0)
        if isinstance(reading, Exception):
            raise reading
        return reading


def build_container(texts):
    frames = []
    for index, text in enumerate(texts):
        frames.append(FakeFrame(index * 40, make_frame(text)))
    return FakeContainer(frames)


@pytest.fixture
def input_path(tmp_path):
    path = tmp_path / "episode.mp4"
    path.write_bytes(b"not a real video; the decoder is mocked")
    return path


@pytest.fixture
def install_decoder(monkeypatch):
    def install(texts):
        container = build_container(texts)
        monkeypatch.setattr(
            analysis, "_load_av", lambda: SimpleNamespace(open=lambda path: container, time_base=1000000)
        )
        return container

    return install


def test_extraction_produces_groups_srt_and_debug_outputs(input_path, tmp_path, install_decoder):
    install_decoder(["AAAAA", "AAAAA", "AAAAA", None, None, "BBBBB", "BBBBB", None])
    output = tmp_path / "task"
    engine = FakeEngine([OcrReading("AAAAA", 0.99, "fake", 1)] * 3 + [OcrReading("BBBBB", 0.98, "fake", 1)] * 2)
    analyze_video(
        input_path,
        output_dir=output,
        save_frames=False,
        crop_config=CROP_CONFIG,
        extraction_config=ExtractionConfig(confidence_threshold=0.9, min_cue_duration=0.05),
        ocr_engine=engine,
    )
    # Group OCR plus the per-edge probes that verify the cue bounds.
    assert len(engine.calls) >= 5
    # Group frames are read through the detected subtitle band, so a sign in
    # the same crop cannot be glued onto the caption.
    assert any(region is not None for region in engine.regions)
    srt = (output / "result.srt").read_text(encoding="utf-8")
    assert srt == ("1\n00:00:00,000 --> 00:00:00,120\nAAAAA\n\n2\n00:00:00,200 --> 00:00:00,280\nBBBBB\n")
    groups = json.loads((output / "groups" / "groups.json").read_text(encoding="utf-8"))
    assert [group["status"] for group in groups] == ["ok", "ok"]
    assert groups[0]["start_frame"] == 0 and groups[0]["end_frame"] == 2
    assert groups[1]["start_frame"] == 5 and groups[1]["end_frame"] == 6
    result_json = json.loads((output / "result.json").read_text(encoding="utf-8"))
    assert result_json["summary"]["groups"] == 2 and result_json["ocr_engine"] == "fake"
    assert result_json["summary"]["detected_frames"] == 5
    # Slim output: no detection/, no debug/, no per-group OCR files.
    assert not (output / "detection").exists()
    assert not (output / "debug").exists()
    assert not (output / "ocr" / "group_0001.json").exists()
    assert [candidate["frame_index"] for candidate in groups[0]["ocr"]] == [0, 1, 2]
    assert (output / "groups" / "group_0001" / "frame_000000.png").is_file()
    assert read_json(output / "video_info.json")["extraction"]["groups"] == 2
    assert read_json(output / "task_status.json")["status"] == "completed"


def test_crops_reuse_reruns_stages_two_to_five_without_decoding(input_path, tmp_path, install_decoder):
    install_decoder(["AAAAA", "AAAAA", "AAAAA", None, "BBBBB", "BBBBB"])
    first = tmp_path / "first"
    analyze_video(
        input_path,
        output_dir=first,
        save_frames=False,
        crop_config=CROP_CONFIG,
        extraction_config=ExtractionConfig(min_cue_duration=0.05),
        ocr_engine=FakeEngine([OcrReading("AAAAA", 0.99, "fake", 1)] * 3 + [OcrReading("BBBBB", 0.98, "fake", 1)] * 2),
    )

    reused = tmp_path / "reused"
    engine = FakeEngine([OcrReading("AAAAA", 0.99, "fake", 1)] * 3 + [OcrReading("BBBBB", 0.98, "fake", 1)] * 2)
    analyze_crops(
        first,
        output_dir=reused,
        extraction_config=ExtractionConfig(confidence_threshold=0.9, min_cue_duration=0.05),
        ocr_engine=engine,
    )

    srt = (reused / "result.srt").read_text(encoding="utf-8")
    assert srt.startswith("1\n00:00:00,000 --> 00:00:00,120\nAAAAA\n")
    assert "BBBBB" in srt
    status = read_json(reused / "task_status.json")
    assert status["status"] == "completed" and status["decoded_frames"] == 6
    assert read_json(reused / "video_info.json")["crops_source"] == str(first.resolve())
    assert len(json.loads((reused / "groups" / "groups.json").read_text(encoding="utf-8"))) == 2
    assert not (reused / "detection").exists()


def read_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def test_low_confidence_triggers_fallback_frame(input_path, tmp_path, install_decoder):
    install_decoder(["AAAAA"] * 4)
    output = tmp_path / "task"
    engine = FakeEngine(
        [OcrReading("AAA", 0.4, "fake", 1), OcrReading("AAAAA", 0.95, "fake", 1), OcrReading("AAAAA", 0.95, "fake", 1)]
    )
    analyze_video(
        input_path,
        output_dir=output,
        save_frames=False,
        crop_config=CROP_CONFIG,
        extraction_config=ExtractionConfig(confidence_threshold=0.9, fallback_frames=2),
        ocr_engine=engine,
    )
    assert len(engine.calls) >= 3  # group vote plus edge probes
    group = json.loads((output / "groups" / "groups.json").read_text(encoding="utf-8"))[0]
    assert group["status"] == "ok" and group["text"] == "AAAAA"


def test_ocr_error_is_recorded_without_failing_the_task(input_path, tmp_path, install_decoder):
    install_decoder(["AAAAA"] * 4)
    output = tmp_path / "task"
    engine = FakeEngine([RuntimeError("engine crashed")])
    analyze_video(
        input_path,
        output_dir=output,
        save_frames=False,
        crop_config=CROP_CONFIG,
        extraction_config=ExtractionConfig(fallback_frames=0),
        ocr_engine=engine,
    )
    groups = json.loads((output / "groups" / "groups.json").read_text(encoding="utf-8"))
    # Groups that OCR to nothing are not published at all.
    assert groups == []
    assert (output / "result.srt").read_text(encoding="utf-8") == ""
    assert read_json(output / "task_status.json")["status"] == "completed"
    assert read_json(output / "result.json")["summary"]["ocr_failures"] == 1


def test_extraction_requires_an_active_crop(input_path, tmp_path, install_decoder):
    with pytest.raises(VideoAnalysisError, match="active crop region"):
        analyze_video(input_path, output_dir=tmp_path / "task", extraction_config=ExtractionConfig())


def test_extraction_without_engine_publishes_no_groups(input_path, tmp_path, install_decoder):
    install_decoder(["AAAAA"] * 3)
    output = tmp_path / "task"
    analyze_video(
        input_path,
        output_dir=output,
        save_frames=False,
        crop_config=CROP_CONFIG,
        extraction_config=ExtractionConfig(),
        ocr_engine=None,
    )
    # No OCR means no text: nothing to publish, but the task still completes.
    assert json.loads((output / "groups" / "groups.json").read_text(encoding="utf-8")) == []
    assert (output / "result.srt").read_text(encoding="utf-8") == ""


def test_extraction_config_validation():
    with pytest.raises(ExtractionError, match="confidence"):
        ExtractionConfig(confidence_threshold=1.5)
    with pytest.raises(ExtractionError, match="fallback"):
        ExtractionConfig(fallback_frames=-1)
    with pytest.raises(ExtractionError, match="merge gap"):
        ExtractionConfig(merge_gap=-0.1)


def make_extracted(group_id, text, start_time, end_time, confidence=0.9, status="ok"):
    return ExtractedGroup(
        group_id=group_id,
        group=SubtitleGroup(start_frame=group_id, end_frame=group_id + 1, frame_count=2, missing_frames=0),
        text=text,
        confidence=confidence,
        engine="fake",
        status=status,
        folder=f"group_{group_id:04d}",
        ocr_calls=1,
        start_time=start_time,
        end_time=end_time,
    )


def test_caption_normalisation_and_noise_rejection():
    assert normalize_caption("你好，世界！") == normalize_caption("你好 世界")
    assert is_meaningful_text("不管什么时候看")
    assert is_meaningful_text("hello")
    assert not is_meaningful_text("((")
    assert not is_meaningful_text("…。")


def test_identical_captions_merge_across_group_breaks(tmp_path):
    extractor = SubtitleExtractor(
        tmp_path,
        ExtractionConfig(),
        frame_width=FRAME_SIZE[0],
        frame_height=FRAME_SIZE[1],
        logger=logging.Logger("test"),
        engine=None,
        input_path=tmp_path / "episode.mp4",
    )
    extractor._groups = [
        make_extracted(1, "好可爱", 0.0, 0.5),
        make_extracted(2, "好可爱！", 0.55, 1.0),
        make_extracted(3, "走了", 3.0, 3.5),
    ]
    extractor._merge_groups()
    assert [item.text for item in extractor._groups] == ["好可爱", "走了"]
    assert extractor._groups[0].start_time == 0.0 and extractor._groups[0].end_time == 1.0
    assert extractor._merged_count == 1
    extractor._release()


def test_distant_or_different_captions_stay_separate(tmp_path):
    extractor = SubtitleExtractor(
        tmp_path,
        ExtractionConfig(),
        frame_width=FRAME_SIZE[0],
        frame_height=FRAME_SIZE[1],
        logger=logging.Logger("test"),
        engine=None,
        input_path=tmp_path / "episode.mp4",
    )
    extractor._groups = [
        make_extracted(1, "好可爱", 0.0, 0.5),
        make_extracted(2, "好可爱", 2.0, 2.5),
        make_extracted(3, "走了", 2.6, 3.0),
    ]
    extractor._merge_groups()
    assert len(extractor._groups) == 3 and extractor._merged_count == 0
    extractor._release()


def test_clean_caption_tidies_ocr_spacing_and_punctuation():
    assert clean_caption("  什么啊 不就是只鸟吗 ") == "什么啊不就是只鸟吗"
    assert clean_caption("啊.") == "啊"
    assert clean_caption("不需要100个铜锣烧...") == "不需要100个铜锣烧..."
    assert clean_caption("哆啦A梦 加油") == "哆啦A梦加油"
    assert caption_similarity("00光把直升机吸引过来了", "光把直升机吸引过来了") >= 0.8
    assert caption_similarity("等等", "等等我的点心") < 0.8


def test_junk_prefixed_variant_merges_into_the_clean_caption(tmp_path):
    extractor = SubtitleExtractor(
        tmp_path,
        ExtractionConfig(),
        frame_width=FRAME_SIZE[0],
        frame_height=FRAME_SIZE[1],
        logger=logging.Logger("test"),
        engine=None,
        input_path=tmp_path / "episode.mp4",
    )
    extractor._groups = [
        make_extracted(1, "光把直升机吸引过来了", 606.0, 606.3, confidence=1.0),
        make_extracted(2, "00光把直升机吸引过来了", 606.3, 606.4, confidence=0.93),
    ]
    extractor._merge_groups()
    assert len(extractor._groups) == 1
    group = extractor._groups[0]
    assert group.text == "光把直升机吸引过来了" and group.confidence == 1.0
    assert group.start_time == 606.0 and group.end_time == 606.4
    extractor._release()


def test_cues_shorter_than_the_floor_are_dropped(tmp_path):
    extractor = SubtitleExtractor(
        tmp_path,
        ExtractionConfig(),
        frame_width=FRAME_SIZE[0],
        frame_height=FRAME_SIZE[1],
        logger=logging.Logger("test"),
        engine=None,
        input_path=tmp_path / "episode.mp4",
    )
    # A one- or two-glyph line may flash for a couple of frames, so the floor
    # only guards longer lines.
    assert not extractor._is_srt_worthy(make_extracted(1, "好痛啊", 1.0, 1.1, confidence=0.99))
    assert extractor._is_srt_worthy(make_extracted(2, "好痛啊", 1.0, 1.4, confidence=0.99))
    extractor._release()


def test_weak_short_fragments_are_kept_out_of_the_srt(tmp_path):
    extractor = SubtitleExtractor(
        tmp_path,
        ExtractionConfig(),
        frame_width=FRAME_SIZE[0],
        frame_height=FRAME_SIZE[1],
        logger=logging.Logger("test"),
        engine=None,
        input_path=Path("episode.mp4"),
    )
    strong = make_extracted(1, "啊？", 0.0, 0.4, confidence=0.94)
    weak = make_extracted(2, "红", 1.0, 1.1, confidence=0.52, status="low_confidence")
    short = make_extracted(3, "om", 2.0, 2.07, confidence=0.69, status="low_confidence")
    decent = make_extracted(4, "谢谢惠顾", 3.0, 3.4, confidence=0.75, status="low_confidence")
    assert [extractor._is_srt_worthy(item) for item in (strong, weak, short, decent)] == [
        True,
        False,
        False,
        True,
    ]


def test_a_number_without_a_letter_is_not_a_caption(tmp_path):
    """A timer or watermark reads as "111" / "0000" and must not become a cue."""
    extractor = SubtitleExtractor(
        tmp_path,
        ExtractionConfig(),
        frame_width=FRAME_SIZE[0],
        frame_height=FRAME_SIZE[1],
        logger=logging.Logger("test"),
        engine=None,
        input_path=Path("episode.mp4"),
    )
    digits = make_extracted(1, "111", 0.0, 0.6, confidence=0.99)
    zeros = make_extracted(2, "0000", 1.0, 1.6, confidence=0.99)
    caption = make_extracted(3, "0点啦", 2.0, 2.6, confidence=0.99)

    assert [extractor._is_srt_worthy(item) for item in (digits, zeros, caption)] == [False, False, True]
    extractor._release()


def test_unreadable_ocr_text_is_not_written_to_srt(input_path, tmp_path, install_decoder):
    install_decoder(["AAAAA", "AAAAA"])
    output = tmp_path / "task"
    engine = FakeEngine([OcrReading("((", 0.99, "fake", 1)])
    analyze_video(
        input_path,
        output_dir=output,
        save_frames=False,
        crop_config=CROP_CONFIG,
        extraction_config=ExtractionConfig(),
        ocr_engine=engine,
    )
    groups = json.loads((output / "groups" / "groups.json").read_text(encoding="utf-8"))
    assert groups == []
    assert (output / "result.srt").read_text(encoding="utf-8") == ""


def test_cli_runs_ocr_and_reports_srt(tmp_path, monkeypatch):
    input_path = tmp_path / "episode.mp4"
    input_path.write_bytes(b"mock")
    calls = []
    engine_calls = []

    def fake_engine(name, language, device="auto", *, renderings=(), retry_confidence=0.6):
        engine_calls.append((name, language))
        return FakeEngine([])

    def fake_analyze(path, **kwargs):
        calls.append(kwargs)
        return AnalysisResult(
            tmp_path,
            {
                "frame_count": 8,
                "frame_rate_mode": "CFR",
                "anomaly_counts": {},
                "crop": {
                    "crop_count": 8,
                    "resolved_pixels": {"width": 432, "height": 68},
                    "output_width": 432,
                    "output_height": 68,
                    "variants": [],
                },
                "extraction": {
                    "groups": 2,
                    "groups_with_text": 2,
                    "detected_frames": 5,
                    "processed_frames": 8,
                    "ocr_calls": 2,
                },
            },
        )

    monkeypatch.setattr(cli, "create_ocr_engine", fake_engine)
    monkeypatch.setattr(cli, "analyze_video", fake_analyze)
    result = CliRunner().invoke(
        cli.app,
        ["--input", str(input_path), "--ocr-language", "ja", "--detection-threshold", "0.5"],
    )
    assert result.exit_code == 0, result.output
    assert engine_calls == [("auto", "ja")]
    extraction = calls[0]["extraction_config"]
    assert extraction is not None and extraction.detection.threshold == 0.5
    assert isinstance(calls[0]["ocr_engine"], FakeEngine)
    assert "Stages 2-5 completed: 2 groups" in result.output
    assert "result.srt" in result.output


@pytest.mark.parametrize(
    "args,message",
    [
        (["--detection-threshold", "0"], "within (0, 1]"),
        (["--similarity-threshold", "1.5"], "within (0, 1]"),
        (["--ocr-confidence-threshold", "2"], "within (0, 1]"),
        (["--max-missing-frames", "-1"], "negative"),
        (["--min-group-frames", "0"], "at least 1"),
        (["--ocr-language", " "], "cannot be empty"),
        (["--ocr-renderings", "bogus"], "unknown ocr rendering"),
        (["--ocr-retry-confidence", "2"], "within 0..1"),
        (["--no-crop"], "needs an active crop region"),
    ],
)
def test_cli_rejects_invalid_extraction_arguments(tmp_path, args, message):
    input_path = tmp_path / "episode.mp4"
    input_path.write_bytes(b"mock")
    result = CliRunner().invoke(cli.app, ["--input", str(input_path), *args])
    assert result.exit_code == 2
    assert message.lower() in result.output.lower()


def test_cli_no_ocr_skips_extraction(tmp_path, monkeypatch):
    input_path = tmp_path / "episode.mp4"
    input_path.write_bytes(b"mock")
    calls = []

    def fake_analyze(path, **kwargs):
        calls.append(kwargs)
        return AnalysisResult(
            tmp_path,
            {
                "frame_count": 2,
                "frame_rate_mode": "CFR",
                "anomaly_counts": {},
            },
        )

    monkeypatch.setattr(cli, "analyze_video", fake_analyze)
    result = CliRunner().invoke(cli.app, ["--input", str(input_path), "--no-ocr"])
    assert result.exit_code == 0, result.output
    assert calls[0]["extraction_config"] is None
    assert calls[0]["ocr_engine"] is None
    assert "Stages 2-5" not in result.output


def test_default_task_dir_follows_doraemon_materials(tmp_path):
    from creator_agent.subtitle_extractor import paths

    materials = tmp_path / "doraemon_943"
    materials.mkdir()
    (tmp_path / "logs").mkdir()
    (tmp_path / "logs" / ".last_doraemon_materials").write_text(f"{materials}\n", encoding="utf-8")
    work = tmp_path / "work"
    work.mkdir()

    assert paths.materials_root(work) == materials
    assert paths.default_task_dir("demo", work) == materials / "demo_srt"
    assert paths.default_output_root(work) == materials


def test_missing_or_stale_marker_falls_back_to_repo_output(tmp_path, monkeypatch):
    from creator_agent.subtitle_extractor import paths

    monkeypatch.setattr(paths, "REPO_ROOT", tmp_path / "no_repo")
    (tmp_path / "logs").mkdir()
    (tmp_path / "work").mkdir()
    # Recorded folder no longer exists -> treat as no marker at all.
    (tmp_path / "logs" / ".last_doraemon_materials").write_text(f"{tmp_path / 'gone'}\n", encoding="utf-8-sig")
    assert paths.materials_root(tmp_path / "work") is None
    assert paths.default_output_root(tmp_path / "work") == Path.cwd() / "output"


class _CpuOnlyPaddle:
    class device:  # noqa: N801 - mirrors the paddle API
        @staticmethod
        def is_compiled_with_cuda():
            return False


def test_resolve_device_prefers_cpu_without_cuda():
    from creator_agent.subtitle_extractor.ocr import OcrError, _resolve_device

    assert _resolve_device("auto", _CpuOnlyPaddle()) == "cpu"
    assert _resolve_device("cpu", _CpuOnlyPaddle()) == "cpu"
    with pytest.raises(OcrError, match="no CUDA device"):
        _resolve_device("gpu", _CpuOnlyPaddle())
    with pytest.raises(OcrError, match="Unknown OCR device"):
        _resolve_device("tpu", _CpuOnlyPaddle())


def test_default_task_dir_finds_the_repo_marker_for_inputs_outside_the_repo(tmp_path, monkeypatch):
    """Video files sit on the Desktop, so the marker must be found from the repo too."""
    from creator_agent.subtitle_extractor import paths

    repo = tmp_path / "repo"
    (repo / "logs").mkdir(parents=True)
    materials = tmp_path / "Desktop" / "doraemon_944"
    materials.mkdir(parents=True)
    (repo / "logs" / ".last_doraemon_materials").write_text(str(materials), encoding="utf-8")
    monkeypatch.setattr(paths, "REPO_ROOT", repo)

    outside = tmp_path / "Desktop" / "doraemon_944"
    assert paths.default_task_dir("944_1_ocr", outside) == materials / "944_1_ocr_srt"


def _snap_extractor(tmp_path, coverage, config=None):
    extractor = SubtitleExtractor(
        tmp_path,
        config or ExtractionConfig(),
        frame_width=FRAME_SIZE[0],
        frame_height=FRAME_SIZE[1],
        logger=logging.Logger("test"),
        engine=None,
        input_path=tmp_path / "episode.mp4",
    )
    extractor._frame_coverage = coverage
    return extractor


def test_span_snapping_extends_a_cue_over_dropped_fragments(tmp_path):
    """A dropped fragment on either side still shows this line, so it belongs in the cue."""
    coverage = {}
    for frame in range(100, 130):
        coverage[frame] = 0.52
    for frame in range(130, 140):
        coverage[frame] = 0.52  # same caption, detection passed, OCR found nothing
    extractor = _snap_extractor(tmp_path, coverage)
    item = make_extracted(1, "等一下下", 3.3, 4.0)
    item.group = SubtitleGroup(start_frame=104, end_frame=108, frame_count=5, missing_frames=0)
    extractor._groups = [item]
    times = [(frame / 30, 1 / 30) for frame in range(200)]
    extractor._snap_spans_to_frames(times)

    assert item.group.start_frame == 100
    assert item.group.end_frame == 139
    assert item.start_time == pytest.approx(100 / 30)
    assert item.end_time == pytest.approx(140 / 30)
    assert item.group.frame_count == 40
    extractor._release()


def test_span_snapping_stops_at_a_caption_of_another_width(tmp_path):
    coverage = {frame: 0.52 for frame in range(100, 110)}
    coverage.update({frame: 0.22 for frame in range(110, 130)})  # a short line, different cue
    extractor = _snap_extractor(tmp_path, coverage)
    first = make_extracted(1, "等一下下", 0.0, 0.2)
    first.group = SubtitleGroup(start_frame=104, end_frame=106, frame_count=3, missing_frames=0)
    second = make_extracted(2, "嗯", 3.7, 4.3)
    second.group = SubtitleGroup(start_frame=112, end_frame=126, frame_count=15, missing_frames=0)
    extractor._groups = [first, second]
    times = [(frame / 30, 1 / 30) for frame in range(200)]
    extractor._snap_spans_to_frames(times)

    assert first.group.start_frame == 100 and first.group.end_frame == 109
    assert second.group.start_frame == 110 and second.group.end_frame == 129
    extractor._release()


def test_span_snapping_needs_evidence_to_grow(tmp_path):
    """Blank frames on both sides mean the cue already covers the whole caption."""
    coverage = {frame: 0.5 for frame in range(110, 120)}
    extractor = _snap_extractor(tmp_path, coverage)
    item = make_extracted(1, "谢谢", 0.0, 0.3)
    item.group = SubtitleGroup(start_frame=110, end_frame=119, frame_count=10, missing_frames=0)
    extractor._groups = [item]
    times = [(frame / 30, 1 / 30) for frame in range(200)]
    original = (item.start_time, item.end_time)
    extractor._snap_spans_to_frames(times)

    assert item.group.start_frame == 110 and item.group.end_frame == 119
    assert (item.start_time, item.end_time) == original
    extractor._release()


def _fitted(extractor, probes: dict[int, str], times):
    extractor._probe_cache = dict(probes)
    extractor._fit_spans_to_text(times)


def test_cue_edges_grow_over_frames_that_still_read_the_line(tmp_path):
    """The tracker drops frames a beat early; the crops still show the words."""
    extractor = _snap_extractor(tmp_path, {})
    item = make_extracted(1, "等一下下", 0.0, 0.0)
    item.group = SubtitleGroup(start_frame=104, end_frame=108, frame_count=5, missing_frames=0)
    extractor._groups = [item]
    times = [(frame / 30, 1 / 30) for frame in range(200)]
    probes = {frame: "等一下下" for frame in range(100, 113)}

    _fitted(extractor, probes, times)

    assert item.group.start_frame == 100
    assert item.group.end_frame == 112
    assert item.start_time == pytest.approx(100 / 30)
    assert item.end_time == pytest.approx(113 / 30)
    extractor._release()


def test_cue_edges_shrink_over_frames_that_read_nothing(tmp_path):
    """A mask can start a group before the glyphs appear, so the edges shrink too."""
    extractor = _snap_extractor(tmp_path, {})
    item = make_extracted(1, "谢谢", 0.0, 0.0)
    item.group = SubtitleGroup(start_frame=110, end_frame=119, frame_count=10, missing_frames=0)
    extractor._groups = [item]
    times = [(frame / 30, 1 / 30) for frame in range(200)]
    probes = {frame: "谢谢" for frame in range(113, 116)}

    _fitted(extractor, probes, times)

    assert item.group.start_frame == 113
    assert item.group.end_frame == 115
    assert item.start_time == pytest.approx(113 / 30)
    assert item.end_time == pytest.approx(116 / 30)
    extractor._release()


def test_a_cue_never_swallows_the_frames_of_the_next_line(tmp_path):
    extractor = _snap_extractor(tmp_path, {})
    first = make_extracted(1, "等一下下", 0.0, 0.0)
    first.group = SubtitleGroup(start_frame=100, end_frame=105, frame_count=6, missing_frames=0)
    second = make_extracted(2, "嗯", 0.0, 0.0)
    second.group = SubtitleGroup(start_frame=112, end_frame=118, frame_count=7, missing_frames=0)
    extractor._groups = [first, second]
    times = [(frame / 30, 1 / 30) for frame in range(200)]
    probes = {frame: "等一下下" for frame in range(95, 130)}

    _fitted(extractor, probes, times)

    assert first.group.end_frame < second.group.start_frame
    assert first.group.end_frame == 111
    # The next line keeps the frames it was given: they read as another caption.
    assert second.group.start_frame == 112 and second.group.end_frame == 118
    extractor._release()


def test_text_containment_tolerates_glued_background_letters():
    from creator_agent.subtitle_extractor.extraction import text_containment

    assert text_containment("贴纸啊", "LHHTJH贴纸啊光贴上去可不行") == 1.0
    assert text_containment("我不去", "我不去啊") == 1.0
    assert text_containment("是谁呢？", "我不去啊") < 0.5
    assert text_containment("嗯", "嗯完全听不懂") == 1.0
    assert text_containment("", "随便") == 0.0


def test_fragment_with_the_same_width_merges_into_the_line(tmp_path):
    coverage = {frame: 0.5 for frame in range(100, 160)}
    extractor = _snap_extractor(tmp_path, coverage)
    fragment = make_extracted(1, "LHHTJH贴纸啊光", 0.0, 0.1, confidence=0.4, status="low_confidence")
    fragment.group = SubtitleGroup(start_frame=100, end_frame=102, frame_count=3, missing_frames=0)
    line = make_extracted(2, "贴纸啊光贴上去可不行", 0.1, 2.0, confidence=0.98)
    line.group = SubtitleGroup(start_frame=103, end_frame=159, frame_count=57, missing_frames=0)
    extractor._groups = [fragment, line]
    extractor._absorb_fragments()

    assert len(extractor._groups) == 1
    assert extractor._groups[0].text == "贴纸啊光贴上去可不行"
    assert extractor._groups[0].group.start_frame == 100
    assert extractor._groups[0].group.end_frame == 159
    extractor._release()


def test_different_line_of_another_width_is_not_absorbed(tmp_path):
    coverage = {frame: 0.5 for frame in range(100, 110)}
    coverage.update({frame: 0.2 for frame in range(110, 130)})
    extractor = _snap_extractor(tmp_path, coverage)
    first = make_extracted(1, "嗯？", 0.0, 0.3)
    first.group = SubtitleGroup(start_frame=100, end_frame=109, frame_count=10, missing_frames=0)
    second = make_extracted(2, "嗯", 0.3, 0.9)
    second.group = SubtitleGroup(start_frame=110, end_frame=129, frame_count=20, missing_frames=0)
    extractor._groups = [first, second]
    extractor._absorb_fragments()

    assert [item.text for item in extractor._groups] == ["嗯？", "嗯"]
    extractor._release()


def test_contrast_pass_recovers_a_low_contrast_caption():
    crop = np.full((68, 432, 3), 40, np.uint8)
    cv2.putText(crop, "AAAAA", (60, 55), cv2.FONT_HERSHEY_SIMPLEX, 1.1, (200, 200, 200), 3, cv2.LINE_AA)
    bright_only = detect_subtitle(crop, DetectionConfig(contrast_enabled=False))
    default = detect_subtitle(crop)
    assert not bright_only.has_subtitle
    assert default.has_subtitle and default.mask is not None


def test_pipeline_parser_filters_lines_outside_the_subtitle_band():
    result = [
        {
            "rec_texts": ["字幕", "招牌"],
            "rec_scores": [0.95, 0.9],
            "rec_boxes": np.array([[10, 10, 300, 40], [10, 200, 300, 230]], dtype=float),
        }
    ]
    reading = _parse_pipeline_results(result, "fake", region=(0, 60), image_height=270)
    assert reading.text == "字幕" and reading.box_count == 1


def test_pipeline_parser_keeps_the_line_nearest_the_band():
    result = [
        {
            "rec_texts": ["字幕", "招牌"],
            "rec_scores": [0.95, 0.9],
            "rec_boxes": np.array([[10, 10, 300, 40], [10, 200, 300, 230]], dtype=float),
        }
    ]
    reading = _parse_pipeline_results(result, "fake", region=(150, 160), image_height=270)
    assert reading.text == "招牌"


def test_pipeline_parser_cannot_filter_without_boxes():
    reading = _parse_pipeline_results(
        [{"rec_texts": ["A", "B"], "rec_scores": [0.9, 0.8]}], "fake", region=(0, 10), image_height=100
    )
    assert reading.text == "AB"


def test_style_filter_drops_a_one_off_sign_but_keeps_two_real_styles(tmp_path):
    extractor = SubtitleExtractor(
        tmp_path,
        ExtractionConfig(),
        frame_width=FRAME_SIZE[0],
        frame_height=FRAME_SIZE[1],
        logger=logging.Logger("test"),
        engine=None,
        input_path=tmp_path / "episode.mp4",
    )
    caption = (0.5, 0.5, 0.11, 235.0)
    narrator = (0.5, 0.32, 0.09, 210.0)
    sign = (0.95, 0.9, 0.04, 110.0)
    captions = [make_extracted(index + 1, f"台词{index}", index * 1.0, index * 1.0 + 0.6) for index in range(5)]
    narrations = [make_extracted(10 + index, f"旁白{index}", 10.0 + index, 10.6 + index) for index in range(4)]
    signs = [make_extracted(99, "招牌", 20.0, 20.6)]
    for item in captions:
        item.style = caption
    for item in narrations:
        item.style = narrator
    for item in signs:
        item.style = sign
    extractor._groups = [*captions, *narrations, *signs]
    extractor._apply_style_filter()

    assert all(item.style_ok for item in captions)
    assert all(item.style_ok for item in narrations)
    assert not signs[0].style_ok
    extractor._release()


def test_merge_keeps_band_and_style_evidence(tmp_path):
    extractor = SubtitleExtractor(
        tmp_path,
        ExtractionConfig(),
        frame_width=FRAME_SIZE[0],
        frame_height=FRAME_SIZE[1],
        logger=logging.Logger("test"),
        engine=None,
        input_path=tmp_path / "episode.mp4",
    )
    first = make_extracted(1, "好可爱", 0.0, 0.5)
    first.group = SubtitleGroup(
        start_frame=0,
        end_frame=0,
        frame_count=1,
        missing_frames=0,
        best_frames=[(0, Image.new("RGB", (4, 4)), 1.0)],
        bands={0: (10, 40)},
        styles={0: (0.5, 0.5, 0.1, 220.0)},
    )
    second = make_extracted(2, "好可爱！", 0.55, 1.0)
    second.group = SubtitleGroup(
        start_frame=1,
        end_frame=1,
        frame_count=1,
        missing_frames=0,
        best_frames=[(1, Image.new("RGB", (4, 4)), 1.0)],
        bands={1: (12, 42)},
        styles={1: (0.5, 0.5, 0.1, 218.0)},
    )
    extractor._groups = [first, second]
    extractor._merge_groups()

    assert len(extractor._groups) == 1
    merged = extractor._groups[0].group
    assert set(merged.bands) == {0, 1} and set(merged.styles) == {0, 1}
    assert extractor._groups[0].style is not None
    extractor._release()


def test_audit_flags_text_in_the_wrong_script_for_the_language():
    assert not audit_text("你好世界", "ch").suspect
    assert not audit_text("こんにちは", "japan").suspect
    kana_as_chinese = audit_text("こんにちは", "ch")
    assert kana_as_chinese.reasons == ("unexpected_chars",)
    assert "U+3053" in kana_as_chinese.characters


def test_audit_flags_glued_latin_garbage_and_private_use():
    assert "suspicious_latin_run" in audit_text("LHHTJH贴纸啊光", "ch").reasons
    private = audit_text(chr(0xE000) + "你好", "ch")
    assert private.reasons == ("private_use",) and private.characters == ("U+E000",)
    assert audit_text("换行\n", "ch").reasons == ("control_char",)
    assert not audit_text("ありがとう♪", "japan").suspect


def test_suspicious_ocr_is_written_to_a_file_and_the_log(input_path, tmp_path, install_decoder):
    install_decoder(["AAAAA", "AAAAA", "AAAAA"])
    output = tmp_path / "task"
    engine = FakeEngine([OcrReading("こんにちは", 0.99, "fake", 1)] * 20)
    analyze_video(
        input_path,
        output_dir=output,
        save_frames=False,
        crop_config=CROP_CONFIG,
        extraction_config=ExtractionConfig(ocr_language="ch", min_cue_duration=0.05),
        ocr_engine=engine,
    )

    suspects_path = output / "ocr_suspects.jsonl"
    assert suspects_path.is_file()
    suspects = [json.loads(line) for line in suspects_path.read_text(encoding="utf-8").splitlines()]
    assert suspects and all(entry["reasons"] == ["unexpected_chars"] for entry in suspects)
    assert "こんにちは" in suspects_path.read_text(encoding="utf-8")
    assert "Suspicious OCR text" in (output / "analysis.log").read_text(encoding="utf-8")
    summary = json.loads((output / "result.json").read_text(encoding="utf-8"))["summary"]
    assert summary["ocr_suspects"] == len(suspects)
