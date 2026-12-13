"""Resolve the task / crops / cache folders for one subtitle run.

The batch file reads this instead of doing folder arithmetic in cmd: one video
always ends up with the same three neighbours in the materials folder

    <stem>_crops           cropped frames (the frame material, kept for reruns)
    <stem>_ocr_cache.jsonl OCR readings shared by every run of that video
    <stem>_srt[,2,3...]    the task itself, never overwritten

and an existing task folder without a crops folder is treated as incomplete,
so the next run decodes from the video again instead of trusting stale state.

Prints ``KEY=VALUE`` lines (TASK, CROPS, CACHE, REUSE, MODE) for the caller.
"""

from __future__ import annotations

import argparse
from pathlib import Path

MAX_SUFFIX = 99


def pick_task(base: Path) -> Path:
    if not base.exists():
        return base
    for suffix in range(2, MAX_SUFFIX + 1):
        candidate = base.with_name(f"{base.name}{suffix}")
        if not candidate.exists():
            return candidate
    raise SystemExit(f"Too many existing task folders next to {base}")


def find_reusable(base: Path, crops: Path) -> Path | None:
    """Newest existing task folder that can drive a crop-reuse run."""
    if not (crops / "crop_config.json").is_file():
        return None
    candidates: list[tuple[int, Path]] = []
    for folder in sorted(base.parent.glob(f"{base.name}*")):
        if not folder.is_dir() or not (folder / "frame_index.csv").is_file():
            continue
        suffix = folder.name[len(base.name) :]
        rank = int(suffix) if suffix.isdigit() else (0 if suffix == "" else -1)
        if rank >= 0:
            candidates.append((rank, folder))
    if not candidates:
        return None
    return max(candidates, key=lambda item: item[0])[1]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--video", required=True, help="input video path (only the stem is used)")
    parser.add_argument("--material", default="", help="materials folder; empty means the repo output folder")
    parser.add_argument("--output-root", default="", help="fallback root when --material is empty")
    args = parser.parse_args()

    stem = Path(args.video).stem
    root = Path(args.material) if args.material else Path(args.output_root or "output")
    base = root / f"{stem}_srt"
    crops = root / f"{stem}_crops"
    # "<ep>_ocr_cache.jsonl", but never "<ep>_ocr_ocr_cache.jsonl" when the
    # OCR-sized copy already says it is the OCR one.
    cache_name = f"{stem}_cache.jsonl" if stem.endswith("_ocr") else f"{stem}_ocr_cache.jsonl"
    cache = root / cache_name
    task = pick_task(base)
    reusable = find_reusable(base, crops)

    print(f"BASE={base}")
    print(f"TASK={task}")
    print(f"CROPS={crops}")
    print(f"CACHE={cache}")
    print(f"REUSE={reusable or ''}")
    print(f"MODE={'reuse' if reusable is not None else 'full'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
