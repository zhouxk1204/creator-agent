"""生成人物标注包：一张总览图、每个高频编号的时间轴图、一张待填的表。

用法：
    uv run python scripts/make_cast_review.py output/video-explainer/946_2_dy --out assets/cast-review/946_2_dy
"""

import argparse
import csv
import json
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

CELL, COLS, PER_SHEET = 190, 5, 5
STRIP_CELL, STRIP_COUNT = 150, 8

try:
    FONT = ImageFont.truetype(r"C:\Windows\Fonts\msyh.ttc", 14)
except OSError:  # 非 Windows 或字体缺失时退回默认字体，中文会显示成方块
    FONT = ImageFont.load_default()

HEAD_FIELDS = [
    "编号",
    "出现帧数",
    "首次出现秒",
    "末次出现秒",
    "时间轴图",
    "模型给的描述",
    "我的初步判断",
    "是否混入多人",
    "你填写的姓名",
    "混入时段（例：0-60 大雄爸爸；其余 大雄）",
]

GUESS = {
    "C001": ("大雄（同一编号里混进了大雄爸爸）", "是"),
    "C002": ("混了两个以上的人", "是"),
    "C004": ("大雄爸爸 + 戴帽的男孩", "是"),
    "C041": ("大雄 + 高中生大雄", "是"),
    "C003": ("哆啦A梦", ""),
    "C013": ("哆啦A梦（与 C003 重复）", ""),
    "C011": ("大雄（与 C001 重复）", ""),
    "C027": ("大雄（与 C001/C011 重复）", ""),
    "C025": ("老师", ""),
    "C015": ("初中生大雄（对照时间轴确认）", ""),
}

LEGEND = "每格：编号 + 出现帧数，下面竖着 3 张不同时期的画面；同一编号里人不一样，就是“混入多人”，在表里写时段"


def crop(src: Image.Image, box: list[int]) -> Image.Image:
    w, h = src.size
    x0, y0, x1, y1 = (box[0] * w / 1000, box[1] * h / 1000, box[2] * w / 1000, box[3] * h / 1000)
    px, py = (x1 - x0) * 0.22, (y1 - y0) * 0.22
    return src.crop((max(0, int(x0 - px)), max(0, int(y0 - py)), min(w, int(x1 + px)), min(h, int(y1 + py))))


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("output", type=Path)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--top", type=int, default=14, help="为出现次数最多的多少个编号单独出时间轴图")
    args = parser.parse_args()

    root = args.output
    kit = args.out
    (kit / "时间轴").mkdir(parents=True, exist_ok=True)

    frames = {f["id"]: f for f in json.loads((root / "01_frames/frames.json").read_text(encoding="utf-8"))["frames"]}
    obs = json.loads((root / "02_visual_analysis/observations.json").read_text(encoding="utf-8"))["observations"]
    chars = json.loads((root / "03_characters/characters.json").read_text(encoding="utf-8"))["characters"]
    frame_dir = root / "01_frames"

    sightings: dict[str, list] = {}
    for o in obs:
        for p in o.get("people") or []:
            box = p.get("bbox")
            if isinstance(box, list) and len(box) == 4:
                area = (box[2] - box[0]) * (box[3] - box[1])
                sightings.setdefault(p.get("character_id"), []).append((area, o["id"], box))

    order = sorted((c for c in sightings if c), key=lambda c: -len(sightings[c]))
    by_time = {c: sorted(sightings[c], key=lambda h: frames[h[1]]["time_ms"]) for c in order}

    tiles: dict[str, Image.Image] = {}
    for cid in order:
        hits = by_time[cid]
        picks = [hits[round(i * (len(hits) - 1) / 2)] for i in range(3)] if len(hits) > 1 else hits * 3
        tiles[cid] = picks

    sheet_h = 3 * CELL + 26
    sheets = []
    for page in range(0, len(order), PER_SHEET):
        sheet = Image.new("RGB", (COLS * CELL, sheet_h), "white")
        draw = ImageDraw.Draw(sheet)
        for i, cid in enumerate(order[page : page + PER_SHEET]):
            x = i * CELL + 4
            draw.text((x, 4), f"{cid} · {len(sightings[cid])} 帧", fill="black", font=FONT)
            for j, (_, fid, box) in enumerate(tiles[cid]):
                src = Image.open(frame_dir / frames[fid]["image"]).convert("RGB")
                img = crop(src, box)
                img.thumbnail((CELL - 10, CELL - 6))
                sheet.paste(img, (x, 22 + j * CELL))
        sheets.append(sheet)
    width = sheets[0].width
    overview = Image.new("RGB", (width, sheet_h * len(sheets) + 30), "white")
    ImageDraw.Draw(overview).text((6, 6), LEGEND, fill="black", font=FONT)
    for i, sheet in enumerate(sheets):
        overview.paste(sheet, (0, 24 + i * sheet_h))
    overview.save(kit / "人物总览.jpg", quality=86)

    for cid in order[: args.top]:
        hits = by_time[cid]
        picks = [hits[round(i * (len(hits) - 1) / (STRIP_COUNT - 1))] for i in range(STRIP_COUNT)]
        strip = Image.new("RGB", (STRIP_CELL * STRIP_COUNT, STRIP_CELL + 22), "white")
        draw = ImageDraw.Draw(strip)
        draw.text((4, 4), f"{cid} · {len(sightings[cid])} 帧 · 按时间从左到右", fill="black", font=FONT)
        for j, (_, fid, box) in enumerate(picks):
            src = Image.open(frame_dir / frames[fid]["image"]).convert("RGB")
            img = crop(src, box)
            img.thumbnail((STRIP_CELL - 6, STRIP_CELL - 8))
            strip.paste(img, (j * STRIP_CELL, 20))
            draw.text((j * STRIP_CELL + 4, STRIP_CELL), f"{frames[fid]['time_ms'] // 1000}s", fill="black", font=FONT)
        strip.save(kit / "时间轴" / f"{cid}.jpg", quality=86)

    rows = []
    for cid in order:
        hits = by_time[cid]
        times = [frames[h[1]]["time_ms"] for h in hits]
        desc = next((c["descriptors"][0] for c in chars if c["id"] == cid and c.get("descriptors")), "")
        name, mixed = GUESS.get(cid, ("", ""))
        rows.append(
            {
                "编号": cid,
                "出现帧数": len(hits),
                "首次出现秒": round(times[0] / 1000),
                "末次出现秒": round(times[-1] / 1000),
                "时间轴图": f"时间轴/{cid}.jpg" if cid in order[: args.top] else "",
                "模型给的描述": desc,
                "我的初步判断": name,
                "是否混入多人": mixed,
                "你填写的姓名": "",
                "混入时段（例：0-60 大雄爸爸；其余 大雄）": "",
            }
        )
    with (kit / "人物标注.csv").open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=HEAD_FIELDS)
        writer.writeheader()
        writer.writerows(rows)

    print(f"{kit}：{len(rows)} 个编号，总览 1 张，时间轴 {min(args.top, len(rows))} 张")


if __name__ == "__main__":
    main()
