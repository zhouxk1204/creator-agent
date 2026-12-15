"""把人工标注表变成 cast 文件：同名的编号合并，一个编号混了多人就按时段拆。

用法：
    uv run python scripts/build_cast.py output/video-explainer/946_2_dy --out config/casts/946_2_dy.json

标注表默认取 `assets/cast-review/<输出目录名>/人物标注.csv`（可用 --csv 指定），只用这几列：
    `编号`、`你填写的姓名`、`混入时段（例：0-60 大雄爸爸；其余 大雄）`
同名即同一人；时段写法支持 "0-60 大雄爸爸；280-310 大雄爸爸；其余 大雄"。
被标了"混入多人"却没写时段的编号会被跳过并列出来。
"""

import argparse
import csv
import json
import re
from pathlib import Path

RULE = re.compile(r"(\d+)\s*[-~～到]\s*(\d+)\s*(?:秒|s)?\s*[是为:：]\s*([^\s；;，,、]+)")
REST = re.compile(r"其余\s*[是为:：]?\s*([^\s；;，,、]+)")


def parse_split(note: str) -> tuple[list[tuple[int, int, str]], str]:
    """'0-60 大雄爸爸；其余 大雄' → ([(0, 60, '大雄爸爸')], '大雄')"""
    rules = [(int(a), int(b), name) for a, b, name in RULE.findall(note or "")]
    rest = REST.search(note or "")
    return rules, rest.group(1) if rest else ""


def load_csv(path: Path) -> tuple[dict[str, dict], list[str]]:
    if not path.is_file():
        raise SystemExit(f"找不到标注表：{path}")
    mapping: dict[str, dict] = {}
    skipped: list[str] = []
    with path.open(encoding="utf-8-sig", newline="") as handle:
        for row in csv.DictReader(handle):
            cid = (row.get("编号") or "").strip()
            name = (row.get("你填写的姓名") or "").strip()
            note = row.get("混入时段（例：0-60 大雄爸爸；其余 大雄）") or row.get("备注") or ""
            rules, rest = parse_split(note)
            if not cid:
                continue
            if not name and not rules and not rest:
                continue
            if (row.get("是否混入多人") or "").strip() == "是" and not rules and not rest:
                skipped.append(cid)
                continue
            mapping[cid] = {"name": name or rest, "rules": rules, "rest": rest}
    return mapping, skipped


def name_at(entry: dict, seconds: float) -> str:
    for start, end, name in entry["rules"]:
        if start <= seconds < end:
            return name
    return entry["rest"] or entry["name"]


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("output", type=Path, help="video-explainer 的输出目录")
    parser.add_argument("--out", type=Path, default=Path("config/casts/cast.json"))
    parser.add_argument("--csv", type=Path, help="标注表路径，缺省为 assets/cast-review/<输出目录名>/人物标注.csv")
    parser.add_argument("--features", type=Path, help="可选：姓名→外观描述的 JSON，缺省用视觉模型给的第一条描述")
    args = parser.parse_args()

    root = args.output
    csv_path = args.csv or Path("assets/cast-review") / root.name / "人物标注.csv"
    mapping, skipped = load_csv(csv_path)
    if not mapping:
        raise SystemExit("标注表里还没有任何姓名或时段。")

    frames = {f["id"]: f for f in json.loads((root / "01_frames/frames.json").read_text(encoding="utf-8"))["frames"]}
    obs = json.loads((root / "02_visual_analysis/observations.json").read_text(encoding="utf-8"))["observations"]
    shots = json.loads((root / "02_visual_analysis/shots.json").read_text(encoding="utf-8"))["shots"]
    chars = json.loads((root / "03_characters/characters.json").read_text(encoding="utf-8"))["characters"]
    desc = {c["id"]: (c.get("descriptors") or [""])[0] for c in chars}
    extra = json.loads(args.features.read_text(encoding="utf-8")) if args.features else {}

    names_by_frame: dict[str, list[str]] = {}
    for row in obs:
        seen = names_by_frame.setdefault(row["id"], [])
        for person in row.get("people") or []:
            entry = mapping.get(person.get("character_id"))
            if not entry:
                continue
            name = name_at(entry, frames[row["id"]]["time_ms"] / 1000)
            if name and name not in seen:
                seen.append(name)

    order: list[str] = []
    for entry in mapping.values():
        for name in [entry["name"] or entry["rest"], *(n for _, _, n in entry["rules"]), entry["rest"]]:
            if name and name not in order:
                order.append(name)

    characters = [
        {
            "name": name,
            "features": extra.get(name)
            or next((desc[cid] for cid, e in mapping.items() if name in (e["name"], e["rest"]) and desc.get(cid)), "")
            or "外观由画面描述决定",
        }
        for name in order
    ]

    timeline, spilled = [], 0
    for shot in shots:
        names: list[str] = []
        for fid in shot["frame_ids"]:
            for name in names_by_frame.get(fid, []):
                if name not in names:
                    names.append(name)
        if len(names) > 4:
            spilled += 1
        timeline.append({"start_ms": shot["start_ms"], "end_ms": shot["end_ms"], "names": names, "shot": shot["id"]})

    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(
        json.dumps({"characters": characters, "timeline": timeline}, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    print(f"{args.out}：{len(characters)} 个角色，{len(timeline)} 个镜头（{spilled} 个镜头在场超过 4 人）")
    if skipped:
        print("以下编号标了“混入多人”却没写时段，已跳过：" + "、".join(skipped))


if __name__ == "__main__":
    main()
