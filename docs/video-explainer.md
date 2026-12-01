# 从视频和 SRT 生成解说稿（MVP）

**验收问题：** 给一段 1～3 分钟、有对话和镜头切换的素材，能否产出可读的中文解说，并让编辑逐句回到原片核对？第一版的交付物是稿子和引用，不是剪好的成片。

## 在家第一次运行

在**仓库根目录**操作。需要 uv、系统 FFmpeg 6 或更高版本（`ffmpeg`、`ffprobe`）以及能运行多图视觉模型的本地 Ollama。工具不会帮你安装或启动模型，不需要给 Python 环境装 PyTorch。建议选两人以上、有近远景和明显动作的短片；SRT 应来自同一剪辑版本，编码用 UTF-8。

1. 把文件放成 `input/video.mp4` 和 `input/subtitle.srt`。原片只读，本机输入和输出不提交 Git。
2. **先验证时间轴，不用开模型：**

   ```bash
   uv sync
   ffmpeg -version
   ffprobe -version
   uv run video-explainer --through frames
   ```

   打开 `output/video-explainer/video/01_frames/frames.json`，看视频尺寸、时长、首尾帧及抽出的 JPG。解析的字幕在 `04_dialogues/subtitles.json`。这一步不调用推理服务。

3. 启动 Ollama（桌面服务已运行则不要重复 `ollama serve`）。准备两个模型：

   ```bash
   ollama pull qwen3-vl:8b
   ollama pull qwen2.5:7b
   ollama list
   ```

4. **出第一版稿：** Windows 上双击 [`bat/run_video_explainer.bat`](../bat/run_video_explainer.bat) 即可，不用手动切换目录。首次运行会在需要时用 `uv sync` 准备 Python 环境；FFmpeg 和模型服务仍需提前准备。其他平台可在仓库根目录运行：

   ```bash
   uv run video-explainer
   ```

   同一命令可以续跑。先读 `output/video-explainer/video/06_narration/narration.txt`，再用同目录 `narration.json` 逐句验证，而不是只看文案是否流畅。

文件不必改名，也可显式指定：

```bash
uv run video-explainer --video "input/第一集片段.mp4" --srt "input/第一集片段.zh.srt" --output "output/第一集解说"
```

## 推理接口

[`config/video-explainer.toml`](../config/video-explainer.toml) 分别配置 `vision` 和 `text` 的 `base_url` 与 `model`。默认连本机 `http://127.0.0.1:11434/v1`。若已部署 LM Studio、vLLM 等服务，可以直接改为它们的 `/v1` 地址和实际模型 ID，或用 `--config <路径>` 指定另一份配置。把地址改成远程地址会把分析数据发过去；默认不会。

接口要求是 `POST /v1/chat/completions`、非流式、支持 `response_format: {"type":"json_object"}`。视觉端还必须支持在一条 user 消息中按顺序传入多张 `data:image/jpeg;base64,...` 图片。纯文本接口不能用于视觉端。如果视觉服务报告每次只支持一张图，可先把 `batch_size` 改为 `1` 跑通流程；要验收连续帧识别，需切换到支持多图的服务并调回 `4`。需要鉴权时设置环境变量 `VIDEO_EXPLAINER_API_KEY`，不要把密钥写进 TOML。

起始配置每批 4 帧。显存不足时先减小 `batch_size`；上下文过短或发生截断时，提高本地服务上下文长度（例如 16K，按显存调整）。慢机器可增大 `timeout_seconds`。接口拒绝 JSON、多图或返回无效引用时，命令报错并保留已完成的阶段，不会编造替代结果。

## 开发清单与人工验收

下列阶段已接入同一个 CLI。一次运行的全部产物都在指定的输出目录中：

| 阶段 | 中间结果 | 在样片上检查什么 |
|---|---|---|
| `frames` | `01_frames/frames.json`、JPG；`04_dialogues/subtitles.json` | 时长、帧率、分辨率正确；按秒抽样，尾段未漏；时间单位为毫秒。 |
| `visual` | `02_visual_analysis/observations.json`、`shots.json` | 顺序看连续帧：是否识别在场人物、粗略框、动作、明显表情和画面变化？ |
| `characters` | `03_characters/characters.json` | 沿代表帧回看：简单近远景切换后，是否仍是同一个 `C001`？ |
| `dialogues` | `04_dialogues/dialogues.json` | 跨秒和不足 1 秒的字幕是否映射到正确画面？同屏人物只是候选，不等于说话者。 |
| `events` | `05_events/events.json` | 跨镜头动作能否整理成剧情事件？引用的帧或台词是否支持摘要？ |
| `narration` | `06_narration/narration.json`、`narration.txt` | 每句有可用的素材区间、事件 ID 和底层证据 ID；读稿时没有无依据的动机或剧情。 |

**如何查一句解说：** 在 `narration.json` 的 `lines` 里选一句，用 `start_ms`、`end_ms` 定位素材。按 `frame_ids` 在 `frames.json` 里找同 `id` 的图片（`image` 路径相对 `01_frames/`），按 `dialogue_ids` 在 `dialogues.json` 里核对原文；`event_ids` 对应 `events.json`。不要求每句都有台词，纯画面事件可以只有帧依据。引用存在、时间正确由程序验证；引用是否真正支持解说的含义，仍需人看原片。

**时间与人物约定：** `time_ms` / `end_ms` 是从视频播放时间轴起算的半开采样区间，`source_time_ms` 是被采到的原始画面的时间戳。分数帧率或变帧率视频中，两者可以不同。`duration_ms` 是播放时间轴上的画面结束时刻，`format_duration_ms` 是容器报告的总时长（若可用）；纯音频片头片尾不产生人物画面依据。人物框为 `[左,上,右,下]` 的 0～1000 归一化坐标，不是原图像素。`shot_ids` 指向 `shots.json` 中按 `scene_change` 合并的连续采样区间。切换点是最早观察到新镜头的采样时刻，不是帧精确的切点；快速闪过的动作可能完全落在两张 JPG 之间。

## 如何只重跑有问题的一步

```bash
uv run video-explainer --through dialogues                 # 检查人物、字幕，不生成稿子
uv run video-explainer --from-stage events                  # 复用视觉结果，重做事件及解说
uv run video-explainer --from-stage narration               # 仅重写解说
uv run video-explainer --from-stage visual --through visual  # 仅重新观察画面
```

默认按源文件、阶段输入、模型和提示词复用结果。视觉调用中断后，**直接重跑原命令**，不用加 `--from-stage visual`，否则会重做视觉批次。改 SRT 不要求重抽帧或重新看图。也可以先备份，再人工校正 `observations.json`、`events.json` 等产物中的内容（保留 `cache_key` 和引用 ID），从下一阶段运行；`--from-stage` 会覆盖指定阶段及之后重新生成的文件。

`run.json` 写明本次运行的目标、阶段和状态。如果新一轮失败，之前成功生成的下游文件可能仍在，不能当成新一轮结果。不要同时向同一输出目录运行两个任务。四份可修改的提示词在 `src/creator_agent/video_explainer/prompts/`。

**本版不做：** 重新 ASR、身份认证、专用检测/跟踪/表征模型、自动剪辑、TTS、Agent 调度。旧工具 [`tools/video-explainer`](../tools/video-explainer/README.md) 仍可单独用于检测和导出分镜，新流程不消费它的 `scenes.json`。
