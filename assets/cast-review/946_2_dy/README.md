# 人物标注包（946_2_dy）

模型自己看片时给每个出现的人编了号（`C001`…`C055`），这些编号只是图像聚类的结果：同一个人可能被拆成几个号，两个不同的人也可能被塞进一个号。标注一次，编号就变成真名，后面重跑解说直接受益。

## 先看两张图

`人物总览.jpg`：55 个编号排在一起，每格是"编号 + 出现帧数"，下面竖着 3 张不同时期的画面。一格里的三张如果长得不一样，就说明这个编号混了人。

`时间轴/<编号>.jpg`：出现次数最多的 14 个编号，每个一条时间轴（8 张画面，从左到右，标了秒数）。判断"哪个时段是谁"看这张最快。

## 要填的只有两列

打开 `人物标注.csv`（Excel 双击即可），前几列是参考信息，从 `我的初步判断` 往后才是你要动的：

- **`你填写的姓名`**：同一个人写同样的名字，`C001`/`C011`/`C027` 都写"大雄"，我会合并成一个角色。不需要的人物留空，按路人处理。
- **`混入时段（例：0-60 大雄爸爸；其余 大雄）`**：只有一格混了两个人时才填，格式照这个写即可，分号隔开多段：

  ```
  0-60 是大雄爸爸；476-480 是大雄爸爸；其余 大雄
  ```

  秒数就是视频里的秒数，时间轴图上标着。写了时段的编号，`你填写的姓名` 可以填"其余"那个人的名字，也可以留空。

## 填完变成名单

```powershell
uv run python scripts/build_cast.py output/video-explainer/946_2_dy --out config/casts/946_2_dy.json
```

同名合并、按时段拆人、再按镜头算出"每一秒谁在场"，写出新的 cast 文件；标了"混入多人"却没写时段的编号会被跳过并列出来提醒。然后只重跑解说（约 12 分钟，视觉阶段不用重来）：

```powershell
uv run video-explainer --video assets/946_2_dy.mp4 --srt assets/946_2_dy.srt `
  --config C:\to4k\local-qwen3vl.toml --cast config/casts/946_2_dy.json --from-stage narration
```

## 想让它自己认人

以上是事后纠名。要让模型下次看新片也认得，把每个角色一张正脸放到 `faces/` 下，文件名就是角色名（`faces/大雄.jpg`），视觉阶段会把头像和画面一起送进模型，要求它直接说姓名而不是编号。代价是重跑视觉阶段，约 2 小时。

## 重新生成标注包

```powershell
uv run python scripts/make_cast_review.py output/video-explainer/946_2_dy --out assets/cast-review/946_2_dy
```

依赖输出目录里的 `01_frames/frames.json`、`02_visual_analysis/observations.json`、`03_characters/characters.json`。