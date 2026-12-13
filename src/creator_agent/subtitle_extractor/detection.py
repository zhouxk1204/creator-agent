"""Stage 2: decide per frame whether the crop contains subtitle-like text.

The detector is deliberately heuristic and fully configurable: a top-hat
response isolates bright, thin strokes; connected components are filtered by
size/shape; components sharing a horizontal band and sitting close together
form a candidate text line, and the line is scored by brightness, stroke
density and component count. It never treats "bright pixel" alone as text.

Two details matter for real footage:

* a wide cluster is split at horizontal gaps, so a subtitle is not merged with
  unrelated bright background far to its right (that used to dilute density and
  hide whole lines);
* every candidate line is scored and the best one wins, instead of taking the
  widest cluster (which could be a bright background band).
"""

import math
from dataclasses import dataclass
from typing import Any

import cv2
import numpy as np


class DetectionError(Exception):
    """The crop cannot be analysed."""


@dataclass(frozen=True)
class DetectionConfig:
    threshold: float = 0.40
    top_hat_width: int = 15
    top_hat_height: int = 9
    bright_percentile: float = 97.0
    min_binary_value: int = 18
    min_height_ratio: float = 0.08
    max_height_ratio: float = 0.60
    min_width: int = 4
    max_width_ratio: float = 0.75
    min_area: int = 40
    min_fill: float = 0.08
    max_fill: float = 0.95
    max_aspect: float = 30.0
    band_tolerance_ratio: float = 0.08
    horizontal_gap_ratio: float = 1.5
    coverage_gate: float = 0.06
    small_coverage_gate: float = 0.035
    small_run_min_height_ratio: float = 0.20
    small_run_min_aspect: float = 0.9
    # Colored and low-contrast captions slip past the bright top-hat, so the
    # contrast pass runs by default. It is expensive on real frames, though, so
    # it only runs when the bright pass already found something borderline.
    contrast_enabled: bool = True
    contrast_min_bright_score: float = 0.15
    contrast_kernel: int = 31
    contrast_percentile: float = 90.0
    contrast_min_value: int = 12
    contrast_strength_gate: float = 65.0
    contrast_strength_reference: float = 90.0
    contrast_coverage_gate: float = 0.03
    contrast_min_height_ratio: float = 0.15
    contrast_max_height_ratio: float = 0.55
    bright_level: int = 230
    bright_reference: float = 0.45
    density_reference: float = 0.30
    component_reference: float = 6.0
    bright_weight: float = 0.50
    density_weight: float = 0.30
    component_weight: float = 0.20
    # Some shows hard-code one caption look: a blue glyph fill inside a white
    # outline. That colour pair is a far better cue than brightness — white
    # credits lettering and background signs score zero on it, while thin
    # captions over a bright scene are found even when the top-hat pass sees
    # nothing. With this on, the colour pass *is* the detector.
    color_check: bool = False
    color_hue_min: int = 88
    color_hue_max: int = 120
    color_fill_min_saturation: int = 110
    color_fill_min_value: int = 110
    color_fill_max_value: int = 240
    color_outline_max_saturation: int = 65
    color_outline_min_value: int = 225
    color_outline_radius: int = 2
    color_min_coverage: float = 0.02
    color_min_components: int = 2

    def __post_init__(self) -> None:
        for name in ("threshold", "bright_reference", "density_reference", "component_reference"):
            value = getattr(self, name)
            if not math.isfinite(value) or value <= 0:
                raise DetectionError(f"detection {name} must be finite and positive")
        weights = self.bright_weight + self.density_weight + self.component_weight
        if not math.isclose(weights, 1.0, abs_tol=1e-6):
            raise DetectionError("detection weights must sum to 1.0")
        if self.min_height_ratio <= 0 or self.max_height_ratio <= self.min_height_ratio:
            raise DetectionError("detection height ratios are invalid")
        if not math.isfinite(self.horizontal_gap_ratio) or self.horizontal_gap_ratio <= 0:
            raise DetectionError("detection horizontal gap ratio must be finite and positive")
        if not math.isfinite(self.contrast_min_bright_score) or not 0.0 <= self.contrast_min_bright_score <= 1.0:
            raise DetectionError("contrast_min_bright_score must be within 0..1")
        if not math.isfinite(self.coverage_gate) or not 0.0 <= self.coverage_gate <= 1.0:
            raise DetectionError("detection coverage gate must be within 0..1")
        if not math.isfinite(self.small_coverage_gate) or not 0.0 <= self.small_coverage_gate < self.coverage_gate:
            raise DetectionError("detection small coverage gate must be below the coverage gate")
        if not 0 <= self.color_hue_min < self.color_hue_max <= 179:
            raise DetectionError("detection colour hue bounds must satisfy 0 <= min < max <= 179")
        for name in (
            "color_fill_min_saturation",
            "color_fill_min_value",
            "color_fill_max_value",
            "color_outline_max_saturation",
            "color_outline_min_value",
        ):
            value = getattr(self, name)
            if not 0 <= value <= 255:
                raise DetectionError(f"detection {name} must be within 0..255")
        if self.color_fill_min_value >= self.color_fill_max_value:
            raise DetectionError("detection caption fill value bounds are inverted")
        if self.color_outline_radius < 1:
            raise DetectionError("detection caption outline radius must be at least 1 pixel")
        if not math.isfinite(self.color_min_coverage) or not 0.0 <= self.color_min_coverage <= 1.0:
            raise DetectionError("detection caption coverage gate must be within 0..1")
        if self.color_min_components < 1:
            raise DetectionError("detection caption component gate must be at least 1")

    @property
    def enabled(self) -> bool:
        return True


@dataclass(frozen=True)
class FrameDetection:
    score: float
    has_subtitle: bool
    components: int
    coverage: float
    density: float
    bright_fraction: float
    bbox: tuple[int, int, int, int] | None
    mask: np.ndarray | None

    def as_row(self) -> dict[str, Any]:
        return {
            "has_subtitle": int(self.has_subtitle),
            "score": f"{self.score:.4f}",
            "components": self.components,
            "coverage": f"{self.coverage:.4f}",
            "density": f"{self.density:.4f}",
            "bright_fraction": f"{self.bright_fraction:.4f}",
            "text_bbox": " ".join(str(value) for value in self.bbox) if self.bbox else "",
        }


Component = tuple[int, int, int, int, float, int]  # left, top, width, height, centre y, label


def _band_clusters(components: list[Component], tolerance: float) -> list[list[Component]]:
    clusters: list[dict[str, Any]] = []
    for component in sorted(components, key=lambda item: item[4]):
        for cluster in clusters:
            if abs(component[4] - cluster["center"]) <= tolerance:
                cluster["items"].append(component)
                cluster["center"] = sum(item[4] for item in cluster["items"]) / len(cluster["items"])
                break
        else:
            clusters.append({"center": component[4], "items": [component]})
    return [cluster["items"] for cluster in clusters]


def _horizontal_runs(cluster: list[Component], gap_ratio: float) -> list[list[Component]]:
    """Split one band into runs whose glyphs actually touch each other."""
    items = sorted(cluster, key=lambda item: item[0])
    runs: list[list[Component]] = []
    current = [items[0]]
    for previous, nxt in zip(items, items[1:]):
        gap = nxt[0] - (previous[0] + previous[2])
        limit = gap_ratio * max(previous[3], nxt[3])
        if gap <= limit:
            current.append(nxt)
        else:
            runs.append(current)
            current = [nxt]
    runs.append(current)
    return runs


def _score_run(
    run: list[Component],
    *,
    labels: np.ndarray,
    gray: np.ndarray,
    width: int,
    config: DetectionConfig,
) -> tuple[float, FrameDetection] | None:
    left = min(item[0] for item in run)
    top = min(item[1] for item in run)
    right = max(item[0] + item[2] for item in run)
    bottom = max(item[1] + item[3] for item in run)
    if right <= left or bottom <= top:
        return None
    coverage = (right - left) / width
    if coverage < config.small_coverage_gate:
        return None
    if coverage < config.coverage_gate:
        # A single short caption ("哇") is only ~40 px wide, which used to fall
        # under the coverage gate. Let it through only when it looks like a tall
        # glyph rather than a flat patch of background.
        height = gray.shape[0]
        if (bottom - top) / height < config.small_run_min_height_ratio or (right - left) / (
            bottom - top
        ) < config.small_run_min_aspect:
            return None

    mask = np.zeros(gray.shape, dtype=np.uint8)
    for component in run:
        mask[labels == component[5]] = 255
    density = float((mask[top:bottom, left:right] > 0).mean())
    bright_fraction = float((gray[top:bottom, left:right] >= config.bright_level).mean())
    score = (
        config.bright_weight * min(1.0, bright_fraction / config.bright_reference)
        + config.density_weight * min(1.0, density / config.density_reference)
        + config.component_weight * min(1.0, len(run) / config.component_reference)
    )
    detection = FrameDetection(
        score=round(score, 4),
        has_subtitle=score >= config.threshold,
        components=len(run),
        coverage=round(coverage, 4),
        density=round(density, 4),
        bright_fraction=round(bright_fraction, 4),
        bbox=(left, top, right - left, bottom - top),
        mask=mask if score >= config.threshold else None,
    )
    return score, detection


def _contrast_detection(image: np.ndarray, gray: np.ndarray, config: DetectionConfig) -> FrameDetection | None:
    """Find caption-like lines that differ from their surroundings by colour.

    Bright-only top-hat misses coloured subtitles on coloured backgrounds (blue
    glyphs over a red mouth, cyan over a pink shirt). A median-filtered
    background subtraction catches both polarities; the mean difference must be
    strong, which keeps ordinary texture out.
    """
    background = cv2.medianBlur(image, config.contrast_kernel)
    difference = np.max(np.abs(image.astype(np.int16) - background.astype(np.int16)), axis=2).astype(np.uint8)
    threshold = max(config.contrast_min_value, int(np.percentile(difference, config.contrast_percentile)))
    mask = (difference >= threshold).astype(np.uint8) * 255
    mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, np.ones((2, 2), np.uint8))

    height, width = gray.shape
    total, labels, stats, centroids = cv2.connectedComponentsWithStats(mask, 8)
    components: list[Component] = []
    for index in range(1, total):
        left, top, box_width, box_height, area = stats[index]
        if not (
            config.contrast_min_height_ratio * height <= box_height <= config.contrast_max_height_ratio * height
            and config.min_width <= box_width <= config.max_width_ratio * width
            and area >= 25
            and config.min_fill <= area / (box_width * box_height) <= config.max_fill
            and box_width / box_height <= config.max_aspect
        ):
            continue
        components.append(
            (int(left), int(top), int(box_width), int(box_height), float(centroids[index][1]), int(index))
        )
    if not components:
        return None

    clusters = _band_clusters(components, tolerance=max(6.0, config.band_tolerance_ratio * height))
    best: FrameDetection | None = None
    best_score = 0.0
    for cluster in clusters:
        for run in _horizontal_runs(cluster, config.horizontal_gap_ratio):
            left = min(item[0] for item in run)
            top = min(item[1] for item in run)
            right = max(item[0] + item[2] for item in run)
            bottom = max(item[1] + item[3] for item in run)
            if right <= left or bottom <= top:
                continue
            coverage = (right - left) / width
            height_ratio = (bottom - top) / height
            if coverage < config.contrast_coverage_gate or height_ratio < config.contrast_min_height_ratio:
                continue
            strength = float(difference[top:bottom, left:right].mean())
            if strength < config.contrast_strength_gate:
                continue
            run_mask = np.zeros(gray.shape, dtype=np.uint8)
            for component in run:
                run_mask[labels == component[5]] = 255
            density = float((run_mask[top:bottom, left:right] > 0).mean())
            score = (
                0.45 * min(1.0, strength / config.contrast_strength_reference)
                + 0.30 * min(1.0, density / config.density_reference)
                + 0.25 * min(1.0, len(run) / 4.0)
            )
            if best_score < score:
                best_score = score
                best = FrameDetection(
                    score=round(score, 4),
                    has_subtitle=score >= config.threshold,
                    components=len(run),
                    coverage=round(coverage, 4),
                    density=round(density, 4),
                    bright_fraction=round(strength / 255.0, 4),
                    bbox=(left, top, right - left, bottom - top),
                    mask=run_mask if score >= config.threshold else None,
                )
    return best


def caption_color_masks(image: np.ndarray, config: DetectionConfig) -> tuple[np.ndarray, np.ndarray]:
    """Split the crop into caption fill and caption outline pixels.

    Only the fill pixels that touch an outline pixel are kept, so a large blue
    object elsewhere in the scene is not mistaken for a glyph.
    """
    hsv = cv2.cvtColor(image, cv2.COLOR_BGR2HSV)
    hue, saturation, value = hsv[..., 0], hsv[..., 1], hsv[..., 2]
    fill = (
        (hue >= config.color_hue_min)
        & (hue <= config.color_hue_max)
        & (saturation >= config.color_fill_min_saturation)
        & (value >= config.color_fill_min_value)
        & (value <= config.color_fill_max_value)
    )
    outline = (saturation <= config.color_outline_max_saturation) & (value >= config.color_outline_min_value)
    radius = config.color_outline_radius
    kernel = np.ones((2 * radius + 1, 2 * radius + 1), np.uint8)
    touching = cv2.bitwise_and(
        fill.astype(np.uint8) * 255,
        cv2.dilate(outline.astype(np.uint8) * 255, kernel),
    )
    return cv2.morphologyEx(touching, cv2.MORPH_OPEN, np.ones((2, 2), np.uint8)), outline.astype(np.uint8) * 255


def _color_components(mask: np.ndarray) -> tuple[list[Component], np.ndarray]:
    """Glyph-sized components of the caption-fill mask."""
    height, width = mask.shape
    total, labels, stats, centroids = cv2.connectedComponentsWithStats(mask, 8)
    components: list[Component] = []
    for index in range(1, total):
        left, top, box_width, box_height, area = stats[index]
        if area < 20 or box_height < 8 or box_height > 0.62 * height:
            continue
        if box_width > 0.75 * width or box_width / max(1, box_height) > 12:
            continue
        components.append(
            (int(left), int(top), int(box_width), int(box_height), float(centroids[index][1]), int(index))
        )
    return components, labels


def _color_detection(image: np.ndarray, config: DetectionConfig) -> FrameDetection | None:
    """Caption found by its fill/outline colour pair, not by brightness."""
    mask, _ = caption_color_masks(image, config)
    components, labels = _color_components(mask)
    if not components:
        return None
    height, width = mask.shape
    clusters = _band_clusters(components, tolerance=max(6.0, config.band_tolerance_ratio * height))
    best: FrameDetection | None = None
    best_score = 0.0
    for cluster in clusters:
        for run in _horizontal_runs(cluster, config.horizontal_gap_ratio):
            left = min(item[0] for item in run)
            top = min(item[1] for item in run)
            right = max(item[0] + item[2] for item in run)
            bottom = max(item[1] + item[3] for item in run)
            if right <= left or bottom <= top or len(run) < config.color_min_components:
                continue
            coverage = (right - left) / width
            if coverage < config.color_min_coverage:
                continue
            run_mask = np.zeros(mask.shape, dtype=np.uint8)
            for component in run:
                run_mask[labels == component[5]] = 255
            density = float((run_mask[top:bottom, left:right] > 0).mean())
            score = 0.5 * min(1.0, coverage / 0.25) + 0.3 * min(1.0, density / 0.25) + 0.2 * min(1.0, len(run) / 5.0)
            if score <= best_score:
                continue
            best_score = score
            best = FrameDetection(
                score=round(score, 4),
                has_subtitle=score >= config.threshold,
                components=len(run),
                coverage=round(coverage, 4),
                density=round(density, 4),
                bright_fraction=round(density, 4),
                bbox=(left, top, right - left, bottom - top),
                mask=run_mask if score >= config.threshold else None,
            )
    return best


def detect_subtitle(image: np.ndarray, config: DetectionConfig = DetectionConfig()) -> FrameDetection:
    """Return the subtitle score and the text mask for one crop.

    ``image`` is BGR (OpenCV order) and must be a single crop, not a full frame.
    """
    if image is None or image.size == 0:
        raise DetectionError("empty crop image")
    if config.color_check:
        colored = _color_detection(image, config)
        if colored is not None and colored.has_subtitle:
            return colored
        # No caption-coloured glyph pair in this crop: report a clean miss with
        # no bbox, so the OCR rescue pass cannot re-admit bright background.
        return FrameDetection(0.0, False, colored.components if colored else 0, 0.0, 0.0, 0.0, None, None)
    height, width = image.shape[:2]
    gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
    blurred = cv2.GaussianBlur(gray, (3, 3), 0)
    kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (config.top_hat_width, config.top_hat_height))
    top_hat = cv2.morphologyEx(blurred, cv2.MORPH_TOPHAT, kernel)
    threshold = max(config.min_binary_value, int(np.percentile(top_hat, config.bright_percentile)))
    _, binary = cv2.threshold(top_hat, threshold, 255, cv2.THRESH_BINARY)
    binary = cv2.morphologyEx(binary, cv2.MORPH_OPEN, np.ones((2, 2), np.uint8))

    total, labels, stats, centroids = cv2.connectedComponentsWithStats(binary, 8)
    components: list[Component] = []
    for index in range(1, total):
        left, top, box_width, box_height, area = stats[index]
        if not (
            config.min_height_ratio * height <= box_height <= config.max_height_ratio * height
            and config.min_width <= box_width <= config.max_width_ratio * width
            and area >= config.min_area
            and config.min_fill <= area / (box_width * box_height) <= config.max_fill
            and box_width / box_height <= config.max_aspect
        ):
            continue
        components.append(
            (int(left), int(top), int(box_width), int(box_height), float(centroids[index][1]), int(index))
        )

    if not components:
        bright_best: FrameDetection | None = None
    else:
        clusters = _band_clusters(components, tolerance=max(6.0, config.band_tolerance_ratio * height))
        bright_best = None
        best_score = 0.0
        for cluster in clusters:
            for run in _horizontal_runs(cluster, config.horizontal_gap_ratio):
                scored = _score_run(run, labels=labels, gray=gray, width=width, config=config)
                if scored is None:
                    continue
                score, candidate = scored
                if bright_best is None or score > best_score:
                    bright_best, best_score = candidate, score

    bright_score = bright_best.score if bright_best is not None else 0.0
    run_contrast = (
        config.contrast_enabled
        and (bright_best is None or not bright_best.has_subtitle)
        and bright_score >= config.contrast_min_bright_score
    )
    contrasted = _contrast_detection(image, gray, config) if run_contrast else None
    candidates = [item for item in (bright_best, contrasted) if item is not None]
    if not candidates:
        return FrameDetection(0.0, False, 0, 0.0, 0.0, 0.0, None, None)
    best = max(candidates, key=lambda item: item.score)
    if not best.has_subtitle:
        # Keep the geometric evidence for diagnostics but drop the mask so the
        # grouper never sees a candidate that failed the threshold.
        return FrameDetection(
            best.score,
            False,
            best.components,
            best.coverage,
            best.density,
            best.bright_fraction,
            best.bbox,
            None,
        )
    return best


def mask_iou(first: np.ndarray, second: np.ndarray) -> float:
    """Intersection-over-union of two binary text masks."""
    if first is None or second is None or first.shape != second.shape:
        return 0.0
    union = np.count_nonzero(np.logical_or(first > 0, second > 0))
    if union == 0:
        return 0.0
    return float(np.count_nonzero(np.logical_and(first > 0, second > 0)) / union)


def sharpness(image: np.ndarray, mask: np.ndarray | None = None) -> float:
    """Laplacian variance inside the text mask bbox (higher means crisper strokes)."""
    gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
    if mask is not None:
        ys, xs = np.nonzero(mask)
        if ys.size and xs.size:
            top, bottom = int(ys.min()), int(ys.max()) + 1
            left, right = int(xs.min()), int(xs.max()) + 1
            gray = gray[top:bottom, left:right]
    return float(cv2.Laplacian(gray, cv2.CV_64F).var())
