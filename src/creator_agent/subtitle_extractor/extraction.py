"""Stages 2-5 orchestration: detection, grouping, per-group OCR and SRT output."""

import difflib
import json
import logging
import math
import re
import shutil
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import cv2
import numpy as np
from PIL import Image

from creator_agent.subtitle_extractor.detection import (
    DetectionConfig,
    FrameDetection,
    detect_subtitle,
    sharpness,
)
from creator_agent.subtitle_extractor.grouping import (
    Band,
    GroupingConfig,
    GroupTracker,
    Style,
    SubtitleGroup,
)
from creator_agent.subtitle_extractor.ocr import OcrCache, OcrEngine, OcrReading
from creator_agent.subtitle_extractor.ocr_audit import audit_text
from creator_agent.subtitle_extractor.srt import SrtCue, build_srt

_TEXT_CHARACTER = re.compile("[0-9A-Za-z\u00c0-\u024f\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af]")
_CJK_TEXT = re.compile("[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af]")
# A caption always carries at least one letter; digits alone are a timer or a watermark.
_LETTER_TEXT = re.compile("[A-Za-z\u00c0-\u024f\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af]")


def normalize_caption(text: str) -> str:
    """Fold width, case, spacing and punctuation so repeated lines compare equal."""
    folded = unicodedata.normalize("NFKC", text).casefold()
    return re.sub(r"\W+", "", folded)


def caption_similarity(left: str, right: str) -> float:
    """Compare two OCR strings after normalisation; 1.0 means identical."""
    a, b = normalize_caption(left), normalize_caption(right)
    if not a or not b:
        return 0.0
    return difflib.SequenceMatcher(None, a, b).ratio()


def text_containment(left: str, right: str) -> float:
    """How much of the shorter line reappears inside the longer one.

    Fragments of one caption often come back with a piece missing or with
    background letters glued to the front ("LHHTJH贴纸啊光"). Only the CJK part
    is compared in that case, because the glued letters are noise, not text.
    """
    a, b = normalize_caption(left), normalize_caption(right)
    cjk_a = "".join(_CJK_TEXT.findall(a))
    cjk_b = "".join(_CJK_TEXT.findall(b))
    if len(cjk_a) >= 2 and len(cjk_b) >= 2:
        a, b = cjk_a, cjk_b
    if not a or not b:
        return 0.0
    short, long = (a, b) if len(a) <= len(b) else (b, a)
    matched = sum(block.size for block in difflib.SequenceMatcher(None, short, long).get_matching_blocks())
    return matched / len(short)


_CJK_SPACE = re.compile(r"([\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff])\s+([\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff])")
_TRAILING_PUNCT = re.compile(r"\s*[.,;:!?]+\s*$")


def clean_caption(text: str) -> str:
    """Tidy OCR output without changing its wording."""
    text = text.strip()
    while _CJK_SPACE.search(text):
        text = _CJK_SPACE.sub(r"\1\2", text)
    trailing = _TRAILING_PUNCT.search(text)
    if trailing is not None and len(trailing.group().strip()) == 1 and is_meaningful_text(text):
        text = text[: trailing.start()]
    return text.strip()


def is_meaningful_text(text: str) -> bool:
    """Reject OCR noise such as ``((`` or stray punctuation."""
    return bool(_TEXT_CHARACTER.search(text))


class ExtractionError(Exception):
    """The extraction stage cannot continue."""


@dataclass(frozen=True)
class ExtractionConfig:
    detection: DetectionConfig = field(default_factory=DetectionConfig)
    grouping: GroupingConfig = field(default_factory=GroupingConfig)
    ocr_enabled: bool = True
    confidence_threshold: float = 0.85
    # Expected script of the captions; drives the "strange character" audit.
    ocr_language: str = "japan"
    fallback_frames: int = 2
    min_text_length: int = 1
    merge_gap: float = 0.8
    merge_similarity: float = 0.8
    low_confidence_floor: float = 0.6
    low_confidence_min_duration: float = 0.2
    min_cue_duration: float = 0.2
    short_cue_max_chars: int = 2
    short_cue_min_duration: float = 0.05
    rescue_enabled: bool = True
    rescue_min_score: float = 0.15
    rescue_min_confidence: float = 0.85
    rescue_max_chars: int = 8
    rescue_min_height_ratio: float = 0.12
    rescue_padding: int = 6
    rescue_stroke_difference: int = 45
    rescue_score: float = 0.45
    span_tolerance: float = 0.12
    span_max_frames: int = 45
    span_max_gap: int = 6
    fragment_containment: float = 0.9
    fragment_width_ratio: float = 2.0
    probe_containment: float = 0.6
    probe_gap: int = 2
    # Keep only captions whose text sits where most captions sit. A sign or a
    # channel logo is a one-off group; real subtitles share position, height
    # and stroke brightness with hundreds of other groups, so cluster-mates are
    # safe and outliers can be dropped without losing dialogue.
    style_filter: bool = True
    style_x_tolerance: float = 0.12
    style_y_tolerance: float = 0.12
    style_height_tolerance: float = 1.5
    style_luma_tolerance: float = 70.0
    style_cluster_share: float = 0.25

    def __post_init__(self) -> None:
        if not math.isfinite(self.confidence_threshold) or not 0.0 <= self.confidence_threshold <= 1.0:
            raise ExtractionError("OCR confidence threshold must be within 0..1")
        if not self.ocr_language.strip():
            raise ExtractionError("OCR language cannot be empty")
        if self.fallback_frames < 0:
            raise ExtractionError("OCR fallback frame count cannot be negative")
        if self.min_text_length < 1:
            raise ExtractionError("minimum text length must be at least 1")
        if not math.isfinite(self.merge_gap) or self.merge_gap < 0:
            raise ExtractionError("caption merge gap must be a finite, non-negative number of seconds")
        if not math.isfinite(self.merge_similarity) or not 0.0 < self.merge_similarity <= 1.0:
            raise ExtractionError("caption merge similarity must be within (0, 1]")
        if not math.isfinite(self.low_confidence_floor) or not 0.0 <= self.low_confidence_floor <= 1.0:
            raise ExtractionError("low-confidence floor must be within 0..1")
        if not math.isfinite(self.low_confidence_min_duration) or self.low_confidence_min_duration < 0:
            raise ExtractionError("low-confidence minimum duration must be finite and non-negative")
        if not math.isfinite(self.min_cue_duration) or self.min_cue_duration < 0:
            raise ExtractionError("minimum cue duration must be finite and non-negative")
        if not math.isfinite(self.span_tolerance) or not 0.0 < self.span_tolerance < 1.0:
            raise ExtractionError("span coverage tolerance must be within 0..1")
        if self.span_max_frames < 0:
            raise ExtractionError("span extension limit cannot be negative")
        if self.span_max_gap < 0:
            raise ExtractionError("span gap allowance cannot be negative")
        if not math.isfinite(self.fragment_containment) or not 0.0 < self.fragment_containment <= 1.0:
            raise ExtractionError("fragment containment must be within 0..1")
        if not math.isfinite(self.fragment_width_ratio) or self.fragment_width_ratio < 1.0:
            raise ExtractionError("fragment width ratio must be at least 1.0")
        if not math.isfinite(self.probe_containment) or not 0.0 < self.probe_containment <= 1.0:
            raise ExtractionError("probe containment must be within 0..1")
        if self.probe_gap < 0:
            raise ExtractionError("probe gap must not be negative")
        for name in ("style_x_tolerance", "style_y_tolerance", "style_cluster_share"):
            value = getattr(self, name)
            if not math.isfinite(value) or not 0.0 <= value <= 1.0:
                raise ExtractionError(f"{name} must be within 0..1")
        if not math.isfinite(self.style_height_tolerance) or self.style_height_tolerance < 1.0:
            raise ExtractionError("style_height_tolerance must be at least 1.0")
        if not math.isfinite(self.style_luma_tolerance) or self.style_luma_tolerance < 0:
            raise ExtractionError("style_luma_tolerance must be finite and non-negative")

    def as_dict(self) -> dict[str, Any]:
        return {
            "detection_threshold": self.detection.threshold,
            "similarity_threshold": self.grouping.similarity_threshold,
            "max_missing_frames": self.grouping.max_missing_frames,
            "min_group_frames": self.grouping.min_group_frames,
            "ocr_enabled": self.ocr_enabled,
            "confidence_threshold": self.confidence_threshold,
            "ocr_language": self.ocr_language,
            "fallback_frames": self.fallback_frames,
            "min_text_length": self.min_text_length,
            "merge_gap": self.merge_gap,
            "merge_similarity": self.merge_similarity,
            "low_confidence_floor": self.low_confidence_floor,
            "low_confidence_min_duration": self.low_confidence_min_duration,
            "min_cue_duration": self.min_cue_duration,
            "span_tolerance": self.span_tolerance,
            "span_max_frames": self.span_max_frames,
            "span_max_gap": self.span_max_gap,
            "fragment_containment": self.fragment_containment,
            "fragment_width_ratio": self.fragment_width_ratio,
            "probe_containment": self.probe_containment,
            "probe_gap": self.probe_gap,
            "style_filter": self.style_filter,
            "style_x_tolerance": self.style_x_tolerance,
            "style_y_tolerance": self.style_y_tolerance,
            "style_height_tolerance": self.style_height_tolerance,
            "style_luma_tolerance": self.style_luma_tolerance,
            "style_cluster_share": self.style_cluster_share,
        }


@dataclass
class ExtractedGroup:
    group_id: int
    group: SubtitleGroup
    text: str
    confidence: float
    engine: str
    status: str
    folder: str
    ocr_calls: int
    start_time: float = 0.0
    end_time: float = 0.0
    in_srt: bool = True
    readings: list[dict[str, Any]] = field(default_factory=list)
    style: Style | None = None
    style_ok: bool = True

    @property
    def duration(self) -> float:
        return max(0.0, self.end_time - self.start_time)

    def as_dict(self) -> dict[str, Any]:
        return {
            "group_id": self.group_id,
            "start_frame": self.group.start_frame,
            "end_frame": self.group.end_frame,
            "frame_count": self.group.frame_count,
            "missing_frames": self.group.missing_frames,
            "start_pts": round(self.start_time, 6),
            "end_pts": round(self.end_time, 6),
            "duration": round(self.duration, 6),
            "selected_frames": self.group.selected_frames,
            "text": self.text or None,
            "confidence": round(self.confidence, 4) if self.text else None,
            "status": self.status,
            "in_srt": self.in_srt,
            "style": (
                {
                    "x_center": round(self.style[0], 4),
                    "y_center": round(self.style[1], 4),
                    "height": round(self.style[2], 4),
                    "luma": round(self.style[3], 1),
                }
                if self.style is not None
                else None
            ),
            "style_ok": self.style_ok,
            "ocr_engine": self.engine,
            "folder": self.folder,
            # Per-candidate OCR results live here instead of a file per group.
            "ocr": self.readings,
        }


def _remove_tree(path: Path) -> None:
    """Delete a task subfolder, retrying because Windows keeps brief locks.

    Antivirus and the image encoder can hold a handle for a moment right after a
    PNG is written; a single ``rmtree`` then leaves an empty group folder behind.
    """
    for _ in range(3):
        if not path.exists():
            return
        for child in path.iterdir():
            try:
                child.unlink()
            except OSError:
                pass
        try:
            path.rmdir()
        except OSError:
            pass
        if not path.exists():
            return
    shutil.rmtree(path, ignore_errors=True)


def rescue_detection(
    image: Image.Image,
    bgr: np.ndarray,
    detection: FrameDetection,
    engine: OcrEngine,
    config: ExtractionConfig,
    *,
    reader: Callable[[Image.Image], OcrReading] | None = None,
) -> tuple[FrameDetection, OcrReading] | None:
    """Second chance for a borderline frame: read the candidate box with OCR.

    Coloured captions over a similarly bright background score too low for the
    brightness detector, yet the recogniser still reads them cleanly. Rather
    than lowering the detection threshold (which lets background texture in),
    OCR the candidate box and promote the frame only when the read is short,
    confident and looks like caption glyphs.
    """
    if not config.rescue_enabled or detection.has_subtitle or detection.bbox is None:
        return None
    if detection.score < config.rescue_min_score:
        return None
    left, top, box_width, box_height = detection.bbox
    height, width = bgr.shape[:2]
    if box_height / height < config.rescue_min_height_ratio:
        return None
    try:
        # Read the whole band, not the candidate box: the brightness detector
        # often boxes one stroke of a coloured glyph, while the recogniser needs
        # the full line to return anything.
        reading = reader(image) if reader is not None else engine.read(image)
    except Exception:  # a rescue attempt must never abort the run
        return None
    text = clean_caption(reading.text)
    flattened = normalize_caption(text)
    if (
        not text
        or not is_meaningful_text(text)
        or len(text) > config.rescue_max_chars
        or reading.confidence < config.rescue_min_confidence
        or not _TEXT_CHARACTER.search(text)
        # "儿儿": a background shape read twice as the same glyph.
        or (len(flattened) > 1 and len(set(flattened)) <= 1)
    ):
        return None

    background = cv2.medianBlur(bgr, 31)
    difference = np.max(np.abs(bgr.astype(np.int16) - background.astype(np.int16)), axis=2)
    strokes = (difference >= config.rescue_stroke_difference).astype(np.uint8) * 255
    strokes = cv2.morphologyEx(strokes, cv2.MORPH_OPEN, np.ones((2, 2), np.uint8))
    # Keep only the vertical band the detector pointed at, so background
    # elsewhere in the crop cannot shift the grouping similarity.
    mask = np.zeros((height, width), dtype=np.uint8)
    band_top = max(0, top - config.rescue_padding)
    band_bottom = min(height, top + box_height + config.rescue_padding)
    mask[band_top:band_bottom] = strokes[band_top:band_bottom]
    if np.count_nonzero(mask) < 30:
        return None

    promoted = FrameDetection(
        score=round(max(detection.score, config.rescue_score), 4),
        has_subtitle=True,
        components=detection.components,
        coverage=detection.coverage,
        density=detection.density,
        bright_fraction=detection.bright_fraction,
        bbox=detection.bbox,
        mask=mask,
    )
    return promoted, reading


def is_srt_worthy(text: str, status: str, confidence: float, duration: float, config: ExtractionConfig) -> bool:
    """Decide whether one recognised group belongs in the SRT."""
    if not text or status not in {"ok", "low_confidence"}:
        return False
    minimum = config.min_cue_duration
    if len(normalize_caption(text)) <= config.short_cue_max_chars:
        # "嗯" / "哦?" only live for a handful of frames; a blob of background
        # text does not survive the vote, so a short hold is still a caption.
        minimum = min(minimum, config.short_cue_min_duration)
    if duration < minimum:
        return False
    if not _LETTER_TEXT.search(text):
        # "111", "0000": a number with no letter in it is a timer or watermark.
        return False
    if not _CJK_TEXT.search(text) and len(normalize_caption(text)) < 3:
        # "0", "Y", "CLe": one or two latin/digit glyphs are almost always a
        # piece of background, not a caption.
        return False
    if status == "ok":
        return True
    return (
        confidence >= config.low_confidence_floor
        and duration >= config.low_confidence_min_duration
        and len(text.strip()) >= 2
        # "儿儿": the same glyph twice is a background shape read as text.
        and len(set(normalize_caption(text))) > 1
    )


def _band_and_style(bgr: np.ndarray, detection: FrameDetection) -> tuple[Band | None, Style | None]:
    """Where the line sits, how tall it is, and how bright its strokes are.

    The band narrows OCR to the tracked line; the style tuple lets the
    post-processing keep only the caption style that dominates the episode.
    """
    if detection.bbox is None:
        return None, None
    left, top, width, height = detection.bbox
    frame_height, frame_width = bgr.shape[:2]
    if frame_height <= 0 or frame_width <= 0 or width <= 0 or height <= 0:
        return None, None
    gray = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY)
    if detection.mask is not None and np.count_nonzero(detection.mask) > 0:
        luma = float(gray[detection.mask > 0].mean())
    else:
        region = gray[max(0, top) : min(frame_height, top + height), max(0, left) : min(frame_width, left + width)]
        if region.size == 0:
            return None, None
        luma = float(region.mean())
    band = (int(top), int(min(frame_height, top + height)))
    style = (
        (left + width / 2) / frame_width,
        (top + height / 2) / frame_height,
        height / frame_height,
        luma,
    )
    return band, style


def _median(values: list[float]) -> float:
    ordered = sorted(values)
    return ordered[len(ordered) // 2]


def _group_style(group: SubtitleGroup) -> Style | None:
    """Median style over the frames retained for OCR."""
    if not group.styles:
        return None
    styles = list(group.styles.values())
    return (
        _median([style[0] for style in styles]),
        _median([style[1] for style in styles]),
        _median([style[2] for style in styles]),
        _median([style[3] for style in styles]),
    )


def _style_matches(first: Style | None, second: Style | None, config: ExtractionConfig) -> bool:
    if first is None or second is None:
        return True
    x1, y1, height1, luma1 = first
    x2, y2, height2, luma2 = second
    if abs(x1 - x2) > config.style_x_tolerance or abs(y1 - y2) > config.style_y_tolerance:
        return False
    low, high = sorted((height1, height2))
    if low > 0 and high / low > config.style_height_tolerance:
        return False
    return abs(luma1 - luma2) <= config.style_luma_tolerance


def _vote_text(readings: list[tuple[int, OcrReading]]) -> tuple[str, float]:
    """Pick the caption that most frames agree on.

    A single OCR pass can misread a stroke or pick up a background artefact;
    three frames of the same line rarely fail the same way, so the largest
    agreement cluster wins and the best-scoring member supplies the wording.
    """
    usable = [
        (index, reading) for index, reading in readings if reading.text.strip() and is_meaningful_text(reading.text)
    ]
    if not usable:
        return "", 0.0
    clusters: list[list[tuple[int, OcrReading]]] = []
    for entry in usable:
        for cluster in clusters:
            if caption_similarity(cluster[0][1].text, entry[1].text) >= 0.7:
                cluster.append(entry)
                break
        else:
            clusters.append([entry])
    best = max(clusters, key=lambda cluster: (len(cluster), sum(item[1].confidence for item in cluster)))
    representative = max(best, key=lambda item: item[1].confidence)
    text = clean_caption(representative[1].text)
    confidence = representative[1].confidence
    if not text or not is_meaningful_text(text):
        return "", 0.0
    return text, confidence


class SubtitleExtractor:
    def __init__(
        self,
        output_dir: Path,
        config: ExtractionConfig,
        *,
        frame_width: int,
        frame_height: int,
        logger: logging.Logger,
        engine: OcrEngine | None,
        input_path: Path,
        probe_crops_dir: Path | None = None,
        ocr_cache: OcrCache | None = None,
    ) -> None:
        self.output_dir = output_dir
        self.config = config
        self.frame_width = frame_width
        self.frame_height = frame_height
        self.logger = logger
        self.engine = engine
        self.input_path = input_path
        self.ocr_cache = ocr_cache

        (output_dir / "groups").mkdir(parents=True, exist_ok=True)
        (output_dir / "ocr").mkdir(exist_ok=True)
        self._tracker = GroupTracker(config.grouping, self._close_group)
        self._groups: list[ExtractedGroup] = []
        self._next_group_id = 0
        self._detected_frames = 0
        self._frame_coverage: dict[int, float] = {}
        self._processed_frames = 0
        self._ocr_calls = 0
        self._ocr_failures = 0
        self._merged_count = 0
        self._suspects: list[dict[str, Any]] = []
        self._closed = False
        # Saved crops let the cue edges be verified frame by frame later on.
        candidates = [probe_crops_dir, output_dir / "crops", Path(input_path) / "crops"]
        self._probe_dirs = [folder for folder in candidates if folder is not None and folder.is_dir()]
        self._probe_cache: dict[int, str] = {}

    def _read(self, frame_index: int, image: Image.Image, region: tuple[int, int] | None = None) -> OcrReading:
        """OCR one frame, reusing a cached reading when the cache is warm."""
        if self.engine is None:
            raise ExtractionError("OCR engine is not configured")
        if self.ocr_cache is not None:
            cached = self.ocr_cache.get(frame_index, region)
            if cached is not None:
                return cached
        reading = self.engine.read(image, region=region)
        self._ocr_calls += 1
        if self.ocr_cache is not None:
            self.ocr_cache.put(frame_index, region, reading)
        return reading

    def observe(self, frame_index: int, image: Image.Image) -> None:
        self._processed_frames += 1
        bgr = cv2.cvtColor(np.asarray(image.convert("RGB")), cv2.COLOR_RGB2BGR)
        detection = detect_subtitle(bgr, self.config.detection)
        if not detection.has_subtitle and self.engine is not None:
            rescued = rescue_detection(
                image,
                bgr,
                detection,
                self.engine,
                self.config,
                reader=lambda probe: self._read(frame_index, probe),
            )
            if rescued is not None:
                detection, reading = rescued
                self.logger.debug(
                    "Rescued frame %d as %r (conf %.2f, score %.2f)",
                    frame_index,
                    reading.text,
                    reading.confidence,
                    detection.score,
                )
        sharp = sharpness(bgr, detection.mask) if detection.has_subtitle else 0.0
        if detection.has_subtitle:
            self._detected_frames += 1
            self._frame_coverage[frame_index] = detection.coverage
            band, style = _band_and_style(bgr, detection)
            self._tracker.add(frame_index, detection.mask, image, sharp, band=band, style=style)
        else:
            self._tracker.skip(frame_index)

    def _close_group(self, group: SubtitleGroup) -> None:
        self._next_group_id += 1
        group_id = self._next_group_id
        folder_name = f"group_{group_id:04d}"
        folder = self.output_dir / "groups" / folder_name
        folder.mkdir(parents=True, exist_ok=True)
        for index, image, _ in group.best_frames:
            image.save(folder / f"frame_{index:06d}.png")

        readings: list[dict[str, Any]] = []
        text, confidence, status, engine_name = "", 0.0, "ocr_disabled", self.engine.name if self.engine else "none"
        calls = 0
        if self.engine is not None:
            candidates = group.ocr_frames(1 + self.config.fallback_frames)
            bands = list(group.bands.values())
            region = (min(item[0] for item in bands), max(item[1] for item in bands)) if bands else None
            votes: list[tuple[int, OcrReading]] = []
            flagged: list[tuple[int, tuple[str, ...]]] = []
            failed = False
            for index, image, _ in candidates:
                calls += 1
                try:
                    reading = self._read(index, image, region)
                except Exception as exc:  # OCR failures must not abort the whole task
                    self._ocr_failures += 1
                    failed = True
                    self.logger.exception("OCR failed at frame %d", index)
                    readings.append({"frame_index": index, "error": str(exc)})
                    continue
                entry: dict[str, Any] = {"frame_index": index, **reading.as_dict()}
                audit = audit_text(reading.text, self.config.ocr_language)
                if audit.suspect:
                    entry["suspect"] = list(audit.reasons)
                    entry["suspect_chars"] = list(audit.characters)
                    flagged.append((index, audit.reasons))
                    self._suspects.append(
                        {
                            "group_id": group_id,
                            "frame_index": index,
                            "scope": "reading",
                            "text": reading.text,
                            "confidence": round(reading.confidence, 4),
                            "status": reading.status,
                            "render": reading.render,
                            "reasons": list(audit.reasons),
                            "characters": list(audit.characters),
                        }
                    )
                readings.append(entry)
                votes.append((index, reading))
            text, confidence = _vote_text(votes)
            if text and len(text.strip()) < self.config.min_text_length:
                text, confidence = "", 0.0
            if not text:
                status = "ocr_error" if failed and not votes else "no_text"
            else:
                status = "ok" if confidence >= self.config.confidence_threshold else "low_confidence"
            group_audit = audit_text(text, self.config.ocr_language)
            if group_audit.suspect and not flagged:
                self._suspects.append(
                    {
                        "group_id": group_id,
                        "frame_index": None,
                        "scope": "group",
                        "text": text,
                        "confidence": round(confidence, 4),
                        "status": status,
                        "render": None,
                        "reasons": list(group_audit.reasons),
                        "characters": list(group_audit.characters),
                    }
                )
                flagged.append((-1, group_audit.reasons))
            if flagged:
                detail = "; ".join(
                    ("voted text" if index < 0 else f"frame {index}") + f" [{', '.join(reasons)}]"
                    for index, reasons in flagged
                )
                self.logger.warning("Suspicious OCR text in group %04d: %r (%s)", group_id, text[:60], detail)
        if not text:
            # Empty groups stay in memory for merging bookkeeping but are not
            # published: no frame folder, no OCR detail, no entry in groups.json.
            _remove_tree(folder)
            folder_name = ""
        extracted = ExtractedGroup(
            group_id=group_id,
            group=group,
            text=text,
            confidence=confidence,
            engine=engine_name,
            status=status,
            folder=folder_name,
            ocr_calls=calls,
            readings=readings,
            style=_group_style(group),
        )
        self._groups.append(extracted)
        self.logger.debug(
            "Group %04d frames %d-%d (%d), status %s, text %r",
            group_id,
            group.start_frame,
            group.end_frame,
            group.frame_count,
            status,
            text[:40],
        )

    def finish(self, times: list[tuple[float, float]]) -> dict[str, Any]:
        if self._closed:
            raise ExtractionError("Extractor already finished")
        self._tracker.finish()
        if not times:
            raise ExtractionError("No frame timing available for subtitle groups")
        for item in self._groups:
            if item.group.end_frame >= len(times):
                raise ExtractionError(f"Group {item.group_id} points past the decoded frame count")
            item.start_time, item.end_time = self._cue_times(item.group, times)
        self._merge_groups()
        self._absorb_fragments()
        self._apply_style_filter()
        if self._probe_dirs and self.engine is not None:
            self._fit_spans_to_text(times)
        else:
            self._snap_spans_to_frames(times)
        for item in self._groups:
            item.in_srt = item.style_ok and self._is_srt_worthy(item)

        # Only groups that produced text are published; empty ones exist purely
        # for the grouping/merging bookkeeping above.
        published = [item for item in self._groups if item.text]
        groups_json = [item.as_dict() for item in published]
        (self.output_dir / "groups" / "groups.json").write_text(
            json.dumps(groups_json, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        self._write_frame_text(times)
        self._write_suspects()
        cues = [SrtCue(item.start_time, item.end_time, item.text, item.group_id) for item in published if item.in_srt]
        srt_text = build_srt(cues)
        (self.output_dir / "result.srt").write_text(srt_text, encoding="utf-8")
        summary = self.summary()
        result = {
            "stage": "stage5",
            "status": "completed",
            "input_path": str(self.input_path),
            "srt": "result.srt",
            "groups_file": "groups/groups.json",
            "ocr_suspects_file": "ocr_suspects.jsonl",
            "ocr_engine": self.engine.name if self.engine else None,
            "config": self.config.as_dict(),
            "summary": summary,
            "groups": groups_json,
        }
        (self.output_dir / "result.json").write_text(
            json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        self._prune_empty_group_folders(published)
        self._release()
        self._closed = True
        return summary

    def _prune_empty_group_folders(self, published: list[ExtractedGroup]) -> None:
        """Drop frame folders of groups that produced no text.

        The inline delete right after OCR can lose a race against a file handle;
        sweeping once at the end guarantees the folder tree matches groups.json.
        """
        keep = {item.folder for item in published if item.folder}
        groups_dir = self.output_dir / "groups"
        for folder in groups_dir.iterdir():
            if folder.is_dir() and folder.name.startswith("group_") and folder.name not in keep:
                _remove_tree(folder)

    def _write_frame_text(self, times: list[tuple[float, float]]) -> None:
        """Dump every frame that carries recognised text, one record per frame.

        Frames without text are omitted, so the file is a direct answer to
        "which frame holds which line" and can be diffed against another run.
        """
        records: list[dict[str, Any]] = []
        for item in self._groups:
            if not item.text or item.status not in {"ok", "low_confidence"}:
                continue
            missing = int(item.group.missing_frames or 0)
            last_frame = item.group.end_frame - missing
            for frame in range(item.group.start_frame, last_frame + 1):
                start = times[frame][0] if 0 <= frame < len(times) else 0.0
                records.append(
                    {
                        "frame": frame,
                        "time": round(start, 3),
                        "text": item.text,
                        "confidence": round(item.confidence, 4),
                        "group_id": item.group_id,
                        "in_srt": item.in_srt,
                    }
                )
        path = self.output_dir / "ocr" / "frames.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(records, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    def _is_srt_worthy(self, item: ExtractedGroup) -> bool:
        """Confident text always ships; weak or unreadably short fragments are dropped."""
        return is_srt_worthy(item.text, item.status, item.confidence, item.duration, self.config)

    @staticmethod
    def _cue_times(group: SubtitleGroup, times: list[tuple[float, float]]) -> tuple[float, float]:
        """Cue start/end from the first and last frame that shows the line."""
        start = max(0.0, times[group.start_frame][0])
        end_start, end_duration = times[group.end_frame]
        return start, max(start + 0.001, end_start + end_duration)

    def _band_width(self, group: SubtitleGroup) -> float:
        """Typical line width while the caption is on screen (0 when unknown)."""
        widths = [
            self._frame_coverage[frame]
            for frame in range(group.start_frame, group.end_frame + 1)
            if frame in self._frame_coverage
        ]
        if not widths:
            return 0.0
        return sorted(widths)[len(widths) // 2]

    def _apply_style_filter(self) -> None:
        """Keep the caption styles that dominate the episode.

        In-scene text (signs, labels, a channel logo) is usually a one-off
        group at a different position, height or brightness. Clustering by
        those features and counting *groups* (not frames) keeps a persistent
        watermark from outweighing hundreds of captions. Every cluster within
        ``style_cluster_share`` of the largest one survives, so a show that
        legitimately uses two subtitle styles keeps both.
        """
        config = self.config
        if not config.style_filter:
            return
        candidates = [
            item for item in self._groups if item.text and item.style is not None and self._is_srt_worthy(item)
        ]
        if len(candidates) < 2:
            return
        clusters: list[list[ExtractedGroup]] = []
        for item in sorted(candidates, key=lambda entry: entry.group.frame_count, reverse=True):
            for cluster in clusters:
                if _style_matches(item.style, cluster[0].style, config):
                    cluster.append(item)
                    break
            else:
                clusters.append([item])
        largest = max(len(cluster) for cluster in clusters)
        threshold = max(2, math.ceil(largest * config.style_cluster_share))
        kept = [cluster for cluster in clusters if len(cluster) >= threshold]
        if not kept:
            # Two captions of different styles: too little evidence to decide
            # which one is "the" subtitle, so keep both rather than empty the SRT.
            return
        keep = {id(item) for cluster in kept for item in cluster}
        for item in candidates:
            if id(item) not in keep:
                item.style_ok = False

    def _absorb_fragments(self) -> None:
        """Fold a fragment of a caption back into the line it belongs to.

        Detection flicker splits one caption into several groups, and a fragment
        that OCRs to a piece of the line then becomes its own cue. The subtitle
        looks like it flickers: a short cue, a hole, then the rest of the line.
        Same width plus one text containing the other means one caption, so the
        spans join and the better reading wins.
        """
        merged: list[ExtractedGroup] = []
        for item in self._groups:
            previous = merged[-1] if merged else None
            if (
                previous is not None
                and previous.text
                and item.text
                and item.group.start_frame - previous.group.end_frame - 1 <= self.config.span_max_gap
                and text_containment(previous.text, item.text) >= self.config.fragment_containment
                and self._same_band_width(previous, item)
            ):
                self._absorb(previous, item)
                self._merged_count += 1
                continue
            merged.append(item)
        self._groups = merged

    def _same_band_width(self, first: ExtractedGroup, second: ExtractedGroup) -> bool:
        """Reject only a wildly different line width.

        The reported coverage wobbles with whatever background strokes got into
        the detected run (0.07 vs 0.12 for the same caption), so this is a sanity
        band, not a measurement: the text containment carries the decision.
        """
        left, right = self._band_width(first.group), self._band_width(second.group)
        if left <= 0 or right <= 0:
            # No width evidence on one side: fall back to frame adjacency only.
            return True
        ratio = max(left, right) / min(left, right)
        return ratio <= self.config.fragment_width_ratio

    def _fit_spans_to_text(self, times: list[tuple[float, float]]) -> None:
        """Trim and stretch each cue until the frames themselves agree with it.

        The tracker sees a mask, not a caption: a mask stops matching a frame or
        two before the glyphs are gone, and a stray bright patch starts a group a
        frame or two before the glyphs appear. Believing the mask gives a cue that
        starts early and ends early. So the boundary is decided by reading the
        neighbouring crop: keep the frame while it still OCRs to this line, drop
        the frame while it does not.
        """
        published = [item for item in self._groups if item.text]
        claimed: set[int] = set()
        for item in published:
            claimed.update(range(item.group.start_frame, item.group.end_frame + 1))
        frame_count = len(times)
        # Style-rejected groups keep claiming their frames (the text is really
        # there) but no probe OCR is spent trimming entrances no one will see.
        for item in (entry for entry in published if entry.style_ok):
            group = item.group
            text = item.text
            first = self._first_matching(group.start_frame, group.end_frame, text, frame_count)
            last = self._last_matching(group.start_frame, group.end_frame, text, frame_count)
            start, end = group.start_frame, group.end_frame
            if first is not None:
                start = max(start, first)
            if last is not None:
                end = min(end, last)
            if start > end:
                continue
            start = self._walk_to_text(start, -1, text, claimed, frame_count)
            end = self._walk_to_text(end, 1, text, claimed, frame_count)
            if start == group.start_frame and end == group.end_frame:
                claimed.update(range(start, end + 1))
                continue
            claimed.update(range(start, end + 1))
            group.start_frame, group.end_frame = start, end
            group.frame_count = end - start + 1
            group.missing_frames = 0
            item.start_time, item.end_time = self._cue_times(group, times)

    def _first_matching(self, start: int, end: int, text: str, frame_count: int) -> int | None:
        stop = min(end, start + self.config.span_max_frames, frame_count - 1)
        for frame in range(start, stop + 1):
            if self._probe_matches(frame, text):
                return frame
        return None

    def _last_matching(self, start: int, end: int, text: str, frame_count: int) -> int | None:
        stop = max(start, end - self.config.span_max_frames)
        for frame in range(min(end, frame_count - 1), stop - 1, -1):
            if self._probe_matches(frame, text):
                return frame
        return None

    def _walk_to_text(self, origin: int, step: int, text: str, claimed: set[int], frame_count: int) -> int:
        """Step away from ``origin`` while the crops keep reading this line."""
        current = origin
        misses = 0
        for walked in range(1, self.config.span_max_frames + 1):
            frame = origin + step * walked
            if frame < 0 or frame >= frame_count or frame in claimed:
                break
            if self._probe_matches(frame, text):
                current = frame
                misses = 0
            else:
                misses += 1
                if misses > self.config.probe_gap:
                    break
        return current

    def _probe_matches(self, frame: int, text: str) -> bool:
        reading = self._probe_text(frame)
        if not reading:
            return False
        return text_containment(reading, text) >= self.config.probe_containment

    def _probe_text(self, frame: int) -> str:
        """OCR one saved crop; empty string when it cannot be read."""
        cached = self._probe_cache.get(frame)
        if cached is not None:
            return cached
        if self.engine is None:
            return ""
        for folder in self._probe_dirs:
            path = folder / f"{frame:06d}.png"
            if not path.is_file():
                continue
            try:
                with Image.open(path) as handle:
                    reading = self._read(frame, handle.convert("RGB"))
            except Exception:  # a probe frame must never abort the run
                self._ocr_failures += 1
                return ""
            text = clean_caption(reading.text)
            self._probe_cache[frame] = text
            return text
        return ""

    def _snap_spans_to_frames(self, times: list[tuple[float, float]]) -> None:
        """Stretch each cue over the frames that actually show its line.

        The tracker closes a group as soon as a mask stops matching, and the
        dropped fragment on either side usually keeps showing the same caption.
        The cue then starts a few frames late and the previous one ends a few
        frames early, which reads as "the subtitle comes and goes too early".
        A caption's width is steady while it is on screen, so a neighbouring
        frame whose detected line has the same width belongs to this cue.
        """
        published = [item for item in self._groups if item.text]
        claimed: set[int] = set()
        for item in published:
            claimed.update(range(item.group.start_frame, item.group.end_frame + 1))
        for item in published:
            group = item.group
            reference = self._band_width(group)
            if reference <= 0:
                continue
            start = self._extend_span(group.start_frame, -1, reference, claimed)
            end = self._extend_span(group.end_frame, 1, reference, claimed)
            if start == group.start_frame and end == group.end_frame:
                continue
            claimed.update(range(start, end + 1))
            group.start_frame, group.end_frame = start, end
            group.frame_count = end - start + 1
            group.missing_frames = 0
            item.start_time, item.end_time = self._cue_times(group, times)

    def _extend_span(self, origin: int, step: int, reference: float, claimed: set[int]) -> int:
        """Walk away from ``origin`` while frames keep showing a line this wide."""
        current = origin
        gap = 0
        for walked in range(1, self.config.span_max_frames + 1):
            frame = origin + step * walked
            if frame < 0 or frame in claimed:
                break
            width = self._frame_coverage.get(frame)
            if width is not None and abs(width - reference) <= self.config.span_tolerance * reference:
                current = frame
                gap = 0
            else:
                gap += 1
                if gap > self.config.span_max_gap:
                    break
        return current

    def _merge_groups(self) -> None:
        """Join neighbouring groups that OCR to the same line.

        Mask similarity splits a caption whenever the text animates or the
        background shifts, so the same line can arrive as a chain of short
        groups. Neighbouring groups with near-identical text and a short gap
        are one caption event; a junk-prefixed OCR variant merges back into the
        clean line it belongs to.

        The comparison skips unreadable groups in between: a couple of frames
        the detector missed must not cut one caption into two cues.
        """
        merged: list[ExtractedGroup] = []
        for item in self._groups:
            previous = next((entry for entry in reversed(merged) if entry.text), None)
            if (
                previous is not None
                and item.text
                and item.start_time - previous.end_time <= self.config.merge_gap
                and caption_similarity(previous.text, item.text) >= self.config.merge_similarity
            ):
                self._absorb(previous, item)
                self._merged_count += 1
                continue
            merged.append(item)
        self._groups = merged

    def _absorb(self, target: ExtractedGroup, other: ExtractedGroup) -> None:
        frames = sorted(
            [*target.group.best_frames, *other.group.best_frames],
            key=lambda entry: entry[0],
        )[: self.config.grouping.keep_frames]
        kept = {entry[0] for entry in frames}
        target.group = SubtitleGroup(
            start_frame=target.group.start_frame,
            end_frame=other.group.end_frame,
            frame_count=target.group.frame_count + other.group.frame_count,
            missing_frames=target.group.missing_frames + other.group.missing_frames,
            best_frames=frames,
            bands={frame: band for frame, band in {**target.group.bands, **other.group.bands}.items() if frame in kept},
            styles={
                frame: style for frame, style in {**target.group.styles, **other.group.styles}.items() if frame in kept
            },
        )
        target.end_time = max(target.end_time, other.end_time)
        target.style = _group_style(target.group)
        target.ocr_calls += other.ocr_calls
        target.readings.extend(other.readings)
        if other.confidence > target.confidence:
            # Junk-prefixed OCR variants score lower than the clean reading, so
            # the highest-confidence text wins instead of the longest one.
            target.text = other.text
            target.confidence = other.confidence
        if other.status == "ok" or target.status == "ok":
            target.status = "ok"
        elif other.status == "low_confidence":
            target.status = "low_confidence"

    def summary(self) -> dict[str, Any]:
        detected = [item for item in self._groups if item.status in {"ok", "low_confidence"}]
        return {
            "enabled": True,
            "detected_frames": self._detected_frames,
            "processed_frames": self._processed_frames,
            "detection_rate": (
                round(self._detected_frames / self._processed_frames, 4) if self._processed_frames else 0.0
            ),
            "groups": len(self._groups),
            "groups_with_text": len(detected),
            "style_rejected": sum(1 for item in self._groups if item.text and not item.style_ok),
            "srt_cues": sum(1 for item in self._groups if item.in_srt),
            "merged_groups": self._merged_count,
            "ocr_calls": self._ocr_calls,
            "ocr_failures": self._ocr_failures,
            "ocr_suspects": len(self._suspects),
            "ocr_device": getattr(self.engine, "summary", None) if self.engine else None,
            "ocr_cache": self.ocr_cache.summary() if self.ocr_cache is not None else None,
            "confidence_threshold": self.config.confidence_threshold,
            "srt": "result.srt",
        }

    def _write_suspects(self) -> None:
        """One JSONL record per suspicious OCR reading, for post-run triage."""
        path = self.output_dir / "ocr_suspects.jsonl"
        with path.open("w", encoding="utf-8") as handle:
            for entry in self._suspects:
                handle.write(json.dumps(entry, ensure_ascii=False) + "\n")

    def close(self, status: str) -> None:
        """Release partial data after a failure; never pretends the task succeeded."""
        if self._closed:
            return
        self._release()
        self._closed = True
        self._write_suspects()
        published = [item.as_dict() for item in self._groups if item.text]
        if published:
            (self.output_dir / "groups" / "groups.json").write_text(
                json.dumps({"status": status, "groups": published}, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )

    def _release(self) -> None:
        """Flush the OCR cache: re-runs then skip recognition for old frames."""
        if self.ocr_cache is not None:
            self.ocr_cache.flush()
