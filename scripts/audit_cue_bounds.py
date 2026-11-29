"""Audit subtitle cue bounds against the frames themselves.

For every cue in ``result.srt`` the frames just before the start and just after
the end are re-OCR'd from the saved crops.  If those neighbour frames still read
the same line, the cue is truncated: it started late or ended early.

    uv run python scripts/audit_cue_bounds.py <task dir> [--steps 2]
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from PIL import Image

REPO = Path(__file__).resolve().parents[1]
if str(REPO / "src") not in sys.path:
    sys.path.insert(0, str(REPO / "src"))

from creator_agent.subtitle_extractor.extraction import text_containment  # noqa: E402
from creator_agent.subtitle_extractor.ocr import PaddleOcrEngine  # noqa: E402

STILL_THERE = 0.6


def parse_srt(path: Path) -> list[tuple[float, float, str]]:
    cues: list[tuple[float, float, str]] = []
    for block in path.read_text(encoding="utf-8").strip().split("\n\n"):
        lines = [line for line in block.splitlines() if line.strip()]
        if len(lines) < 3:
            continue
        start, _, end = lines[1].partition(" --> ")
        cues.append((_seconds(start), _seconds(end), " ".join(lines[2:])))
    return cues


def _seconds(stamp: str) -> float:
    hh, mm, rest = stamp.split(":")
    ss, _, ms = rest.partition(",")
    return int(hh) * 3600 + int(mm) * 60 + int(ss) + int(ms) / 1000


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("task_dir", type=Path)
    parser.add_argument("--steps", type=int, default=2)
    parser.add_argument("--frames-from", type=Path, default=None)
    args = parser.parse_args()

    source = args.frames_from or args.task_dir
    crops = source / "crops"
    times = _frame_times(source)
    if not times:
        print(f"no frame_index.csv under {args.task_dir}")
        return 2
    cues = parse_srt(args.task_dir / "result.srt")
    engine = PaddleOcrEngine(language="ch", device="gpu")

    def read(index: int) -> str:
        path = crops / f"{index:06d}.png"
        if not path.exists():
            return ""
        return engine.read(Image.open(path).convert("RGB")).text or ""

    late_start: list[int] = []
    early_end: list[int] = []
    start_missing: list[int] = []
    end_missing: list[int] = []
    lost = 0.0
    for number, (start, end, text) in enumerate(cues):
        # A cue covers [start, end) in seconds: end sits on the next frame's pts.
        first = _frame_at(times, start)
        last = _frame_at(times, end - 0.001)
        here = read(first)
        if not here or text_containment(here, text) < STILL_THERE:
            start_missing.append(number)
        there = read(last)
        if not there or text_containment(there, text) < STILL_THERE:
            end_missing.append(number)
        for step in range(1, args.steps + 1):
            before = read(first - step)
            if before and text_containment(before, text) >= STILL_THERE:
                late_start.append(number)
                lost += times[first][1] - times[first - step][1]
                break
        for step in range(1, args.steps + 1):
            after = read(last + step)
            if after and text_containment(after, text) >= STILL_THERE:
                early_end.append(number)
                lost += times[last + step][1] - times[last][1]
                break

    report = {
        "cues": len(cues),
        "late_start": len(late_start),
        "early_end": len(early_end),
        "start_without_text": len(start_missing),
        "end_without_text": len(end_missing),
        "lost_seconds": round(lost, 2),
        "late_start_ids": late_start,
        "early_end_ids": early_end,
        "start_without_text_ids": start_missing,
        "end_without_text_ids": end_missing,
    }
    out = args.task_dir / "bounds_audit.json"
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    keys = ("cues", "late_start", "early_end", "start_without_text", "end_without_text", "lost_seconds")
    print(json.dumps({k: report[k] for k in keys}, ensure_ascii=False))
    print(f"detail -> {out}")
    return 0


def _frame_times(task_dir: Path) -> list[tuple[int, float]]:
    path = task_dir / "frames" / "frame_index.csv"
    if not path.exists():
        path = task_dir / "frame_index.csv"
    if not path.exists():
        return []
    rows: list[tuple[int, float]] = []
    for line in path.read_text(encoding="utf-8").splitlines()[1:]:
        cells = line.split(",")
        if len(cells) < 3:
            continue
        rows.append((int(cells[0]), float(cells[2])))
    return rows


def _frame_at(times: list[tuple[int, float]], value: float) -> int:
    """Index of the last frame whose pts is at or before ``value``."""
    lo, hi = 0, len(times) - 1
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if times[mid][1] <= value + 5e-4:  # SRT stamps are rounded to the millisecond
            lo = mid
        else:
            hi = mid - 1
    return lo


if __name__ == "__main__":
    raise SystemExit(main())



