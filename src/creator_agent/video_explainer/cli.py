"""从仓库根目录运行 video-explainer；所有路径都可显式覆盖。"""

import json
from pathlib import Path
from typing import Annotated

import httpx
import typer

from .client import Chat, Config
from .pipeline import Stage, run

app = typer.Typer(add_completion=False)


@app.command()
def explain(
    video: Annotated[Path, typer.Option(help="原视频路径（只读）。")] = Path("input/video.mp4"),
    srt: Annotated[Path, typer.Option(help="与原视频同一时间轴的 UTF-8 SRT。 ")] = Path("input/subtitle.srt"),
    output: Annotated[
        Path | None, typer.Option(help="素材专用输出目录。默认 output/video-explainer/<视频名>。")
    ] = None,
    config: Annotated[Path, typer.Option(help="本地模型接口配置。 ")] = Path("config/video-explainer.toml"),
    from_stage: Annotated[Stage | None, typer.Option(help="从此阶段强制重做；默认自动续跑。 ")] = None,
    through: Annotated[Stage, typer.Option(help="完成此阶段即停。 ")] = Stage.narration,
    cast: Annotated[
        Path | None, typer.Option(help="可选的人物名单 JSON：给出统一称呼、外观，以及每个时间段在场的人。")
    ] = None,
) -> None:
    """从视频和字幕生成带原片时间、逐句引用依据的中文解说。"""
    try:
        settings = Config.load(config)
        with httpx.Client(timeout=settings.timeout_seconds, trust_env=False) as client:
            result = run(
                video,
                srt,
                output or Path("output/video-explainer") / video.stem,
                settings,
                Chat(client, settings.vision),
                Chat(client, settings.text),
                from_stage=from_stage,
                through=through,
                cast=json.loads(cast.read_text(encoding="utf-8")) if cast else None,
                report=typer.echo,
            )
    except (OSError, RuntimeError, ValueError, KeyError) as exc:
        typer.echo(f"未完成：{exc}", err=True)
        raise typer.Exit(1) from exc
    typer.echo(f"已完成：{result}")


if __name__ == "__main__":
    app()
