"""Stage 4: read Japanese (or configured) text from the selected subtitle frame.

The engine is an interface, so the pipeline never depends on one OCR package.
PaddleOCR is the first implementation; new engines only need to provide
``name`` and ``read(image) -> OcrReading``.
"""

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

import cv2
import numpy as np
from PIL import Image

from creator_agent.subtitle_extractor.timeline import VideoAnalysisError

LANGUAGE_ALIASES = {
    "ja": "japan",
    "jp": "japan",
    "japanese": "japan",
    "zh": "ch",
    "chs": "ch",
    "chinese": "ch",
    "en": "en",
    "english": "en",
    "ko": "korean",
    "korean": "korean",
}
SUPPORTED_ENGINES = ("paddleocr",)


class OcrError(VideoAnalysisError):
    """The OCR engine is missing, misconfigured, or failed."""


@dataclass(frozen=True)
class OcrReading:
    text: str
    confidence: float
    engine: str
    box_count: int
    status: str = "ok"
    render: str = "color"

    def as_dict(self) -> dict[str, object]:
        return {
            "text": self.text,
            "confidence": round(self.confidence, 4),
            "engine": self.engine,
            "box_count": self.box_count,
            "status": self.status,
            "render": self.render,
        }


class OcrEngine(Protocol):
    name: str

    def read(self, image: Image.Image, *, region: tuple[int, int] | None = None) -> OcrReading: ...


RENDERING_NAMES = ("color", "gray", "invert", "clahe", "otsu")
DEFAULT_RENDERINGS = ("gray", "invert")

# One recognised text line: text, score, and its vertical extent in the crop.
Line = tuple[str, float, float | None, float | None]


def normalize_language(language: str) -> str:
    key = language.strip().lower()
    if not key:
        raise OcrError("OCR language cannot be empty")
    return LANGUAGE_ALIASES.get(key, key)


def _first_value(result: object, key: str) -> object | None:
    if isinstance(result, dict):
        return result.get(key)
    try:
        return result[key]
    except (KeyError, TypeError, IndexError):
        pass
    payload = getattr(result, "json", None)
    if isinstance(payload, dict):
        if key in payload:
            return payload[key]
        nested = payload.get("res")
        if isinstance(nested, dict):
            return nested.get(key)
    return None


def _y_range(box: object) -> tuple[float, float] | None:
    """Vertical extent of a box given as x1,y1,x2,y2 or as four corner points."""
    try:
        values = np.asarray(box, dtype=float)
    except (TypeError, ValueError):
        return None
    if values.ndim == 2 and values.shape[-1] == 4:
        ys = np.concatenate([values[:, 1], values[:, 3]])
        return float(ys.min()), float(ys.max())
    if values.ndim >= 2 and values.shape[-1] == 2:
        ys = values[..., 1]
        return float(ys.min()), float(ys.max())
    if values.ndim == 1 and values.size >= 4:
        return float(min(values[1], values[3])), float(max(values[1], values[3]))
    return None


def _pipeline_lines(result: object) -> list[Line]:
    texts = _first_value(result, "rec_texts") or []
    scores = _first_value(result, "rec_scores") or []
    boxes = _first_value(result, "rec_boxes")
    if boxes is None:
        boxes = _first_value(result, "rec_polys")
    if boxes is None:
        boxes = _first_value(result, "dt_polys")
    lines: list[Line] = []
    for position, (text, score) in enumerate(zip(texts, scores, strict=False)):
        text = str(text).strip()
        if not text:
            continue
        y_range = None
        if boxes is not None and position < len(boxes):  # type: ignore[arg-type]
            y_range = _y_range(boxes[position])  # type: ignore[index]
        lines.append((text, float(score), *(y_range or (None, None))))
    return lines


def _legacy_lines(results: object) -> list[Line]:
    """Parse the classic ``PaddleOCR.ocr`` list-of-lines format."""
    if not results:
        return []
    entries = results[0] if isinstance(results, (list, tuple)) and len(results) == 1 else results
    lines: list[Line] = []
    for entry in entries or []:
        try:
            quad, payload = entry
            text, score = payload
        except (TypeError, ValueError):
            continue
        text = str(text).strip()
        if not text:
            continue
        y_range = _y_range(quad)
        lines.append((text, float(score), *(y_range or (None, None))))
    return lines


def _select_lines(lines: list[Line], region: tuple[int, int] | None, height: int) -> list[Line]:
    """Keep only the line the subtitle band points at.

    The crop can hold a shop sign above or beside the caption; concatenating
    every recognised line glued that sign onto the caption. When the band
    filters everything out (the detector boxed only part of a glyph), keep the
    line nearest the band instead of forgetting the caption.
    """
    if region is None or len(lines) <= 1:
        return lines
    low, high = region
    pad = max(10, int(0.5 * max(1, high - low)), int(0.06 * max(1, height)))
    inside = [line for line in lines if line[2] is not None and low - pad <= (line[2] + line[3]) / 2 <= high + pad]
    if inside:
        return inside
    positioned = [line for line in lines if line[2] is not None]
    if not positioned:
        return lines
    center = (low + high) / 2
    return [min(positioned, key=lambda line: abs((line[2] + line[3]) / 2 - center))]


def _reading_from_lines(lines: list[Line], engine_name: str, render: str) -> OcrReading:
    if not lines:
        return OcrReading("", 0.0, engine_name, 0, "empty", render)
    scores = [line[1] for line in lines]
    return OcrReading(
        text="".join(line[0] for line in lines),
        confidence=sum(scores) / len(scores),
        engine=engine_name,
        box_count=len(lines),
        render=render,
    )


def _parse_pipeline_results(
    results: object,
    engine_name: str,
    region: tuple[int, int] | None = None,
    image_height: int | None = None,
) -> OcrReading:
    items = list(results) if results is not None else []
    if not items:
        return OcrReading("", 0.0, engine_name, 0, "empty")
    lines = _pipeline_lines(items[0])
    height = image_height or int(max((line[3] or 0 for line in lines), default=0) or 1)
    return _reading_from_lines(_select_lines(lines, region, height), engine_name, "color")


def _parse_legacy_results(
    results: object,
    engine_name: str,
    region: tuple[int, int] | None = None,
    image_height: int | None = None,
) -> OcrReading:
    if not results:
        return OcrReading("", 0.0, engine_name, 0, "empty")
    lines = _legacy_lines(results)
    height = image_height or int(max((line[3] or 0 for line in lines), default=0) or 1)
    return _reading_from_lines(_select_lines(lines, region, height), engine_name, "color")


def _render_image(bgr: np.ndarray, name: str) -> np.ndarray:
    if name == "gray":
        gray = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY)
        return cv2.cvtColor(gray, cv2.COLOR_GRAY2BGR)
    if name == "invert":
        return 255 - bgr
    if name == "clahe":
        gray = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY)
        enhanced = cv2.createCLAHE(clipLimit=2.0, tileGridSize=(8, 8)).apply(gray)
        return cv2.cvtColor(enhanced, cv2.COLOR_GRAY2BGR)
    if name == "otsu":
        gray = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY)
        _, binary = cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY | cv2.THRESH_OTSU)
        return cv2.cvtColor(binary, cv2.COLOR_GRAY2BGR)
    raise OcrError(f"Unknown OCR rendering: {name}. Supported: {', '.join(RENDERING_NAMES)}")


class PaddleOcrEngine:
    name = "paddleocr"

    def __init__(
        self,
        language: str = "japan",
        device: str = "auto",
        renderings: tuple[str, ...] = DEFAULT_RENDERINGS,
        retry_confidence: float = 0.6,
    ) -> None:
        self.language = normalize_language(language)
        unknown = [name for name in renderings if name not in RENDERING_NAMES]
        if unknown:
            raise OcrError(f"Unknown OCR rendering(s): {', '.join(unknown)}; choose from {', '.join(RENDERING_NAMES)}")
        self.renderings = tuple(name for name in renderings if name != "color")
        if not 0.0 <= retry_confidence <= 1.0:
            raise OcrError("OCR retry confidence must be within 0..1")
        self.retry_confidence = retry_confidence
        try:
            import paddle
            from paddleocr import PaddleOCR
        except ImportError as exc:
            raise OcrError(
                "PaddleOCR is not installed. Run: uv sync --extra subtitle-ocr (or use --no-ocr to skip recognition)."
            ) from exc
        # PaddlePaddle 3.x crashes on some CPUs when oneDNN optimisations are
        # enabled; disabling them keeps CPU inference stable at little cost.
        try:
            paddle.set_flags({"FLAGS_use_mkldnn": False})
        except Exception:  # pragma: no cover - flag support varies by build
            pass
        self.device = _resolve_device(device, paddle)
        self.summary = _device_summary(self.device, paddle)
        options = dict(
            lang=self.language,
            use_doc_orientation_classify=False,
            use_doc_unwarping=False,
            use_textline_orientation=False,
            enable_mkldnn=False,
        )
        if self.device != "cpu":
            options["device"] = self.device
        try:
            self._ocr = PaddleOCR(**options)
        except TypeError:
            self._ocr = PaddleOCR(lang=self.language)

    def read(self, image: Image.Image, *, region: tuple[int, int] | None = None) -> OcrReading:
        rgb = np.asarray(image.convert("RGB"))
        bgr = cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR)
        height = int(bgr.shape[0])
        best = self._read_bgr(bgr, region, height, "color")
        if best.status != "empty" and best.confidence >= self.retry_confidence:
            return best
        # A caption the recogniser cannot read on the colour crop often reads
        # cleanly once inverted or flattened to gray (dark glyphs, colour cast).
        for render in self.renderings:
            try:
                candidate = _render_image(bgr, render)
            except Exception:  # pragma: no cover - defensive
                continue
            reading = self._read_bgr(candidate, region, height, render)
            if reading.status == "empty":
                continue
            if best.status == "empty" or reading.confidence > best.confidence:
                best = reading
            if best.confidence >= self.retry_confidence:
                break
        return best

    def _read_bgr(self, bgr: np.ndarray, region: tuple[int, int] | None, height: int, render: str) -> OcrReading:
        if hasattr(self._ocr, "predict"):
            results = self._ocr.predict(bgr)
            lines = _pipeline_lines(results[0]) if results else []
        else:
            lines = _legacy_lines(self._ocr.ocr(bgr, cls=False))
        return _reading_from_lines(_select_lines(lines, region, height), self.name, render)


def _device_summary(device: str, paddle: object) -> str:
    """One-line description for the startup log: build, device, GPU name."""
    try:
        version = str(paddle.__version__)  # type: ignore[attr-defined]
    except Exception:  # pragma: no cover - defensive
        version = "?"
    cuda_build = "unknown"
    try:
        cuda_build = "yes" if paddle.device.is_compiled_with_cuda() else "no"  # type: ignore[attr-defined]
    except Exception:  # pragma: no cover - defensive
        pass
    if device != "cpu":
        try:
            name = paddle.device.cuda.get_device_name(0)  # type: ignore[attr-defined]
        except Exception:  # pragma: no cover - defensive
            name = "gpu"
        return f"gpu:0 ({name}) | paddle {version} | cuda build: {cuda_build}"
    return f"cpu | paddle {version} | cuda build: {cuda_build}"


def _resolve_device(requested: str, paddle: object) -> str:
    """Pick the inference device, falling back to CPU when CUDA is unavailable."""
    key = (requested or "auto").strip().lower()
    if key not in {"auto", "cpu", "gpu"}:
        raise OcrError(f"Unknown OCR device: {requested}. Supported: auto, cpu, gpu")
    if key == "cpu":
        return "cpu"
    try:
        has_cuda = bool(paddle.device.is_compiled_with_cuda())  # type: ignore[attr-defined]
        count = int(paddle.device.cuda.device_count()) if has_cuda else 0  # type: ignore[attr-defined]
    except Exception:  # pragma: no cover - defensive
        has_cuda, count = False, 0
    if has_cuda and count > 0:
        return "gpu"
    if key == "gpu":
        raise OcrError(
            "OCR device 'gpu' requested but this PaddlePaddle build has no CUDA device; "
            "install paddlepaddle-gpu or pass --ocr-device cpu"
        )
    return "cpu"


def create_ocr_engine(
    name: str,
    language: str,
    device: str = "auto",
    renderings: tuple[str, ...] = DEFAULT_RENDERINGS,
    retry_confidence: float = 0.6,
) -> OcrEngine | None:
    key = name.strip().lower()
    if key in {"none", "off", "disabled"}:
        return None
    if key in {"auto", "paddleocr"}:
        return PaddleOcrEngine(language, device, renderings, retry_confidence)
    raise OcrError(f"Unknown OCR engine: {name}. Supported: auto, none, {', '.join(SUPPORTED_ENGINES)}")


def parse_renderings(text: str) -> tuple[str, ...]:
    """Parse ``--ocr-renderings``; 'none' or an empty string disables retries."""
    names = [part.strip().lower() for part in text.split(",") if part.strip()]
    if not names or names == ["none"]:
        return ()
    unknown = [name for name in names if name not in RENDERING_NAMES]
    if unknown:
        raise OcrError(f"Unknown OCR rendering(s): {', '.join(unknown)}; choose from {', '.join(RENDERING_NAMES)}")
    return tuple(dict.fromkeys(names))


def is_confident(reading: OcrReading, threshold: float) -> bool:
    if not reading.text or reading.status != "ok":
        return False
    return reading.confidence >= threshold


class OcrCache:
    """Per-frame OCR result cache so a re-run only recognises new frames.

    Grouping and SRT parameters change far more often than the recognition
    result of a given crop, so the readings are kept on disk next to the crops.
    One JSONL line per (frame, region) pair; a signature line guards against
    reusing readings produced by another engine or language.
    """

    def __init__(self, path: Path, signature: str) -> None:
        self.path = Path(path)
        self.signature = signature
        self.hits = 0
        self.misses = 0
        self._entries: dict[str, dict[str, object]] = {}
        self._load()

    @staticmethod
    def _mode_key(region: tuple[int, int] | None) -> str:
        return "full" if region is None else f"{int(region[0])}:{int(region[1])}"

    def _read_key(self, frame: int, region: tuple[int, int] | None) -> str:
        return f"{frame}|{self._mode_key(region)}"

    def _load(self) -> None:
        if not self.path.is_file():
            return
        try:
            with self.path.open(encoding="utf-8") as handle:
                first = handle.readline().strip()
                if not first:
                    return
                header = json.loads(first)
                if header.get("signature") != self.signature:
                    # Different engine/language: old readings are not comparable.
                    return
                for line in handle:
                    line = line.strip()
                    if not line:
                        continue
                    entry = json.loads(line)
                    self._entries[str(entry["k"])] = entry["v"]
        except (OSError, ValueError, KeyError):
            self._entries = {}

    def get(self, frame: int, region: tuple[int, int] | None) -> OcrReading | None:
        value = self._entries.get(self._read_key(frame, region))
        if value is None:
            self.misses += 1
            return None
        self.hits += 1
        return OcrReading(
            text=str(value.get("text", "")),
            confidence=float(value.get("confidence", 0.0)),
            engine=str(value.get("engine", "cache")),
            box_count=int(value.get("box_count", 0)),
            status=str(value.get("status", "ok")),
            render=str(value.get("render", "color")),
        )

    def put(self, frame: int, region: tuple[int, int] | None, reading: OcrReading) -> None:
        self._entries[self._read_key(frame, region)] = {
            "text": reading.text,
            "confidence": round(float(reading.confidence), 4),
            "engine": reading.engine,
            "box_count": int(reading.box_count),
            "status": reading.status,
            "render": reading.render,
        }

    def flush(self) -> None:
        """Rewrite the cache file; one header line plus one line per reading."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_suffix(self.path.suffix + ".tmp")
        try:
            with temporary.open("w", encoding="utf-8") as handle:
                handle.write(json.dumps({"signature": self.signature}, ensure_ascii=False) + "\n")
                for key, value in self._entries.items():
                    handle.write(json.dumps({"k": key, "v": value}, ensure_ascii=False) + "\n")
            temporary.replace(self.path)
        except OSError:
            # A cache that cannot be written must never fail the task.
            temporary.unlink(missing_ok=True)

    def summary(self) -> str:
        return f"OCR cache hits {self.hits}, misses {self.misses}"
