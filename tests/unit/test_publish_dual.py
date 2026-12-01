from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from creator_agent.doraemon.metadata import (
    MetadataError,
    load_metadata,
    normalize_metadata,
    source_hash,
    update_metadata,
)
from creator_agent.doraemon.publishing import record_upload, video_hash
from scripts import publish_dual


def save(folder, data):
    (folder / "metadata.json").write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


@pytest.fixture
def materials(tmp_path):
    folder = tmp_path / "素材 !"
    folder.mkdir()
    data = normalize_metadata(
        {
            "episode": "0941",
            "stories": [{"title": f"物語{i}", "synopsis": f"物語{i}のあらすじ。"} for i in (1, 2)],
        }
    )
    for i, story in enumerate(data["stories"], 1):
        for name in (
            f"941_{i}_final.mp4",
            f"941_{i}.jpg",
            f"941_{i}_4k.jpg",
            f"941_{i}_4k_bilibili.jpg",
            f"portrait_{i}.jpg",
            f"landscape_{i}.jpg",
        ):
            (folder / name).write_bytes(b"local test asset")
        story["image_file"] = f"941_{i}.jpg"
        story["zh"] = {
            "title": f"故事{i}",
            "synopsis": f"故事{i}第一段。\n\n第二段。\n",
            "source_hash": source_hash(story),
        }
        story["publish"] = {
            "title": f"哆啦a梦941 故事{i}",
            "video_path": f"941_{i}_final.mp4",
            "douyin": {
                "tags": ["哆啦A梦", "大雄"],
                "cover_portrait_path": f"portrait_{i}.jpg",
                "cover_landscape_path": f"landscape_{i}.jpg",
            },
            "bilibili": {"tags": [f"标签{n}" for n in range(11)], "tid": 24},
        }
    save(folder, data)
    return folder, data


def job(folder, **overrides):
    args = dict(
        story="941_1",
        schedule=None,
        tid=None,
        douyin_account="default",
        bilibili_account="default",
        only=None,
        b=False,
    )
    args.update(overrides)
    return publish_dual.PublishJob(folder, SimpleNamespace(**args))


def flag(command, name):
    return command[command.index(name) + 1]


def test_commands_use_story_metadata_and_preserve_bilibili_newlines(materials):
    folder, data = materials
    selected = job(folder, story="941_2")
    commands = dict(selected.build_commands(headed=True))
    douyin, bilibili = commands["抖音"], commands["B站"]
    for cmd in commands.values():
        assert flag(cmd, "--file") == str(folder / "941_2_final.mp4")
        assert flag(cmd, "--title") == "哆啦a梦941 故事2"
    assert flag(douyin, "--desc") == "#哆啦A梦 #大雄"
    assert flag(douyin, "--tags") == "哆啦A梦,大雄"
    assert flag(douyin, "--declaration") == "虚构演绎，仅供娱乐"
    assert flag(douyin, "--collection") == "哆啦A梦2026合集"
    assert flag(douyin, "--thumbnail-portrait") == str(folder / "portrait_2.jpg")
    assert flag(douyin, "--thumbnail-landscape") == str(folder / "landscape_2.jpg")
    assert "--headed" in douyin
    assert flag(bilibili, "--desc") == data["stories"][1]["zh"]["synopsis"]
    assert flag(bilibili, "--thumbnail") == str(folder / "941_2.jpg")
    assert len(flag(bilibili, "--tags").split(",")) == 11
    assert flag(bilibili, "--tid") == "24"


def test_explicit_story_required_for_multiple_stories(materials):
    folder, data = materials
    with pytest.raises(MetadataError, match="--story"):
        job(folder, story=None)
    with pytest.raises(MetadataError, match="没有故事"):
        job(folder, story="942_1")
    data["stories"] = data["stories"][:1]
    save(folder, data)
    assert job(folder, story=None).story_id == "941_1"


def test_douyin_trims_to_five_tags(materials, capsys):
    # Douyin takes 5 topics at most. A metadata.json with more (hand-edited, or
    # written by an older tag rule) must still publish instead of failing.
    folder, data = materials
    data["stories"][0]["publish"]["douyin"]["tags"] = [f"标签{i}" for i in range(8)]
    save(folder, data)

    selected = job(folder)
    douyin = dict(selected.build_commands(headed=True))["抖音"]
    assert flag(douyin, "--tags") == "标签0,标签1,标签2,标签3,标签4"
    assert flag(douyin, "--desc") == "#标签0 #标签1 #标签2 #标签3 #标签4"
    assert flag(douyin, "--desc").count("#") == 5
    assert "最多 5 个标签" in capsys.readouterr().err


def test_bilibili_keeps_its_own_limit(materials):
    folder, data = materials
    data["stories"][0]["publish"]["bilibili"]["tags"] = [f"标签{i}" for i in range(12)]
    save(folder, data)
    with pytest.raises(MetadataError, match="标签必须"):
        job(folder, only="bilibili")


@pytest.mark.parametrize("tags", [[], ["#大雄"], ["大雄", "大雄"], ["大 雄"], "大雄"])
def test_invalid_tags_fail_before_upload(materials, tags):
    folder, data = materials
    data["stories"][0]["publish"]["douyin"]["tags"] = tags
    save(folder, data)
    with pytest.raises(MetadataError):
        job(folder)


def test_only_selected_platform_assets_are_required(materials):
    folder, data = materials
    data["stories"][0]["publish"]["douyin"] = {}
    save(folder, data)
    assert len(job(folder, only="bilibili").build_commands(False)) == 1
    with pytest.raises(MetadataError):
        job(folder)


def test_default_video_name_is_used_without_scanning_other_videos(materials):
    folder, data = materials
    data["stories"][0]["publish"]["video_path"] = None
    save(folder, data)
    # Normalized metadata names <story>_final.mp4; that is used as the Douyin
    # master when no <story>_dy/<story>_dy.mp4 export exists.
    assert job(folder).video == folder / "941_1_final.mp4"
    (folder / "941_1_final.mp4").rename(folder / "different-name.mp4")
    # Other files in the folder are never guessed into a publish.
    with pytest.raises(MetadataError, match=r"941_1_dy/941_1_dy\.mp4"):
        job(folder)


def test_no_video_or_cover_fallbacks(materials):
    folder, data = materials
    publish = data["stories"][0]["publish"]
    publish["video_path"] = ""
    save(folder, data)
    # Douyin takes the 剪映 export; with no _dy file and no master there is
    # nothing to upload and the message says exactly which file is expected.
    with pytest.raises(MetadataError, match=r"941_1_dy/941_1_dy\.mp4"):
        job(folder)
    publish["video_path"] = "941_1_final.mp4"
    publish["douyin"]["cover_portrait_path"] = None
    (folder / "cover.jpg").write_bytes(b"old cover")
    save(folder, data)
    # Covers come from make_douyin_covers; say so instead of "asset path missing".
    with pytest.raises(MetadataError, match="封面还没生成"):
        job(folder)
    publish["douyin"]["cover_portrait_path"] = publish["douyin"]["cover_landscape_path"]
    save(folder, data)
    with pytest.raises(MetadataError, match="独立文件"):
        job(folder)


def test_old_publish_package_is_not_supported(tmp_path):
    (tmp_path / "title.txt").write_text("旧标题", encoding="utf-8")
    (tmp_path / "video.mp4").write_bytes(b"old video")
    with pytest.raises(MetadataError, match="metadata.json"):
        job(tmp_path)


def dy_export(folder, story_id, name=None):
    """Create the 剪映 export folder the way the editor leaves it."""
    export = folder / f"{story_id}_dy"
    export.mkdir(exist_ok=True)
    video = export / (name or f"{story_id}_dy.mp4")
    video.write_bytes(b"jianying export")
    (export / f"{video.stem}.srt").write_text("1\n", encoding="utf-8")
    return video


def b_export(folder, story_id):
    video = folder / f"{story_id}_b.mp4"
    video.write_bytes(b"bilibili export")
    return video


def test_douyin_prefers_the_jianying_dy_export(materials):
    folder, _ = materials
    exported = dy_export(folder, "941_1")
    selected = job(folder)
    commands = dict(selected.build_commands(headed=True))
    # Douyin uploads the exported cut, Bilibili keeps the master.
    assert flag(commands["抖音"], "--file") == str(exported)
    assert flag(commands["B站"], "--file") == str(folder / "941_1_final.mp4")


def test_dy_videos_lists_every_export_and_skips_unknown_stories(materials):
    folder, data = materials
    first = dy_export(folder, "941_1")
    second = dy_export(folder, "941_2")
    stranger = folder / "999_1_dy"
    stranger.mkdir()
    (stranger / "999_1_dy.mp4").write_bytes(b"not in metadata")

    assert publish_dual.dy_videos(folder, data["stories"]) == [("941_1", first), ("941_2", second)]


def test_dy_videos_loops_over_several_files_of_one_story(materials):
    folder, data = materials
    dy_export(folder, "941_1")
    part = dy_export(folder, "941_1", "941_1_part2_dy.mp4")

    found = publish_dual.dy_videos(folder, data["stories"])
    assert [story for story, _ in found] == ["941_1", "941_1"]
    assert found[-1][1] == part


def test_dy_videos_accepts_a_flat_export_in_the_materials_root(materials):
    # 剪映 is not forced to export into a subfolder: a plain 941_2_dy.mp4 left
    # next to metadata.json must be publishable without moving it.
    folder, data = materials
    flat = folder / "941_2_dy.mp4"
    flat.write_bytes(b"jianying export")

    assert publish_dual.dy_videos(folder, data["stories"]) == [("941_2", flat)]


def test_flat_root_export_is_picked_as_the_douyin_video(materials):
    folder, _ = materials
    flat = folder / "941_1_dy.mp4"
    flat.write_bytes(b"jianying export")

    assert job(folder).video == flat


def test_dry_run_with_dy_publishes_each_export(materials, monkeypatch, capsys):
    folder, _ = materials
    dy_export(folder, "941_1")
    dy_export(folder, "941_2")
    monkeypatch.setattr(publish_dual, "sau_exe", lambda: folder / "not-installed")
    monkeypatch.setattr(sys, "argv", ["publish_dual.py", str(folder), "--dy", "--only", "douyin", "--dry-run"])

    assert publish_dual.main() == 0
    printed = capsys.readouterr().out
    assert printed.count("upload-video") == 2
    assert "941_1_dy.mp4" in printed and "941_2_dy.mp4" in printed


def test_dry_run_with_dy_can_be_limited_to_one_story(materials, monkeypatch, capsys):
    folder, _ = materials
    dy_export(folder, "941_1")
    dy_export(folder, "941_2")
    monkeypatch.setattr(publish_dual, "sau_exe", lambda: folder / "not-installed")
    monkeypatch.setattr(
        sys, "argv", ["publish_dual.py", str(folder), "--dy", "--story", "941_2", "--only", "douyin", "--dry-run"]
    )

    assert publish_dual.main() == 0
    printed = capsys.readouterr().out
    assert "941_2_dy.mp4" in printed and "941_1_dy.mp4" not in printed


def test_dy_without_exports_explains_what_is_missing(materials, monkeypatch):
    folder, _ = materials
    monkeypatch.setattr(sys, "argv", ["publish_dual.py", str(folder), "--dy", "--dry-run"])
    monkeypatch.setattr(publish_dual, "sau_exe", lambda: folder / "not-installed")

    assert publish_dual.main() == 2


def test_b_videos_lists_known_bilibili_exports_only(materials):
    folder, data = materials
    first = b_export(folder, "941_1")
    second = b_export(folder, "941_2")
    (folder / "999_1_b.mp4").write_bytes(b"not in metadata")
    (folder / "941_1_b.srt").write_text("not a video", encoding="utf-8")

    assert publish_dual.b_videos(folder, data["stories"]) == [("941_1", first), ("941_2", second)]


def test_bilibili_batch_uses_b_video_optimized_cover_and_multiline_description(materials):
    folder, data = materials
    video = b_export(folder, "941_1")

    selected = job(folder, only="bilibili", b=True)
    command = dict(selected.build_commands(headed=False))["B站"]

    assert flag(command, "--file") == str(video)
    assert flag(command, "--title") == "哆啦a梦941 故事1"
    assert flag(command, "--desc") == data["stories"][0]["zh"]["synopsis"]
    assert "\n\n第二段。\n" in flag(command, "--desc")
    assert flag(command, "--thumbnail") == str(folder / "941_1_4k_bilibili.jpg")


def test_dry_run_with_b_publishes_each_bilibili_export(materials, monkeypatch, capsys):
    folder, _ = materials
    b_export(folder, "941_1")
    b_export(folder, "941_2")
    monkeypatch.setattr(publish_dual, "sau_exe", lambda: folder / "not-installed")
    monkeypatch.setattr(sys, "argv", ["publish_dual.py", str(folder), "--b", "--dry-run"])

    assert publish_dual.main() == 0
    printed = capsys.readouterr().out
    assert printed.count("upload-video") == 2
    assert printed.count(" bilibili upload-video ") == 2
    assert "941_1_b.mp4" in printed and "941_2_b.mp4" in printed
    assert "941_1_4k_bilibili.jpg" in printed and "941_2_4k_bilibili.jpg" in printed


def test_b_without_exports_explains_what_is_missing(materials, monkeypatch, capsys):
    folder, _ = materials
    monkeypatch.setattr(sys, "argv", ["publish_dual.py", str(folder), "--b", "--dry-run"])

    assert publish_dual.main() == 2
    assert "_b.mp4" in capsys.readouterr().err


def test_stale_translation_is_not_publishable(materials):
    folder, data = materials
    data["stories"][0]["synopsis"] = "更新したあらすじ。"
    save(folder, data)
    with pytest.raises(MetadataError, match="过期"):
        job(folder)


def test_absolute_asset_paths_and_overrides(materials):
    folder, data = materials
    data["stories"][0]["publish"]["video_path"] = str(folder / "941_1_final.mp4")
    save(folder, data)
    selected = job(folder / "metadata.json", tid="25", schedule="2026-12-01 10:15", douyin_account="main")
    douyin, bilibili = [cmd for _, cmd in selected.build_commands(False)]
    assert flag(douyin, "--account") == "main"
    assert flag(douyin, "--schedule") == "2026-12-01 10:15"
    assert "--headless" in douyin
    assert flag(bilibili, "--tid") == "25"


def test_dry_run_does_not_publish_or_require_sau(materials, monkeypatch):
    folder, _ = materials
    run = Mock(side_effect=AssertionError("must not upload"))
    monkeypatch.setattr(publish_dual.subprocess, "run", run)
    monkeypatch.setattr(publish_dual, "sau_exe", lambda: folder / "not-installed")
    monkeypatch.setattr(sys, "argv", ["publish_dual.py", str(folder), "--story", "941_1", "--dry-run"])
    assert publish_dual.main() == 0
    run.assert_not_called()


@pytest.mark.parametrize("answer", ["n", "", "yes"])
def test_publish_requires_explicit_y(materials, monkeypatch, answer):
    folder, _ = materials
    executable = folder / "sau"
    executable.touch()
    monkeypatch.setattr(publish_dual, "sau_exe", lambda: executable)
    monkeypatch.setattr(sys, "argv", ["publish_dual.py", str(folder), "--story", "941_1"])
    monkeypatch.setattr("builtins.input", lambda prompt: answer)
    run = Mock(side_effect=AssertionError("must not upload"))
    monkeypatch.setattr(publish_dual.subprocess, "run", run)
    assert publish_dual.main() == 1
    run.assert_not_called()


def test_one_failed_platform_does_not_block_other(materials, monkeypatch):
    folder, _ = materials
    executable = folder / "sau"
    executable.touch()
    monkeypatch.setattr(publish_dual, "sau_exe", lambda: executable)
    monkeypatch.setattr(sys, "argv", ["publish_dual.py", str(folder), "--story", "941_1", "--yes"])
    # First call is each platform's session check, then the uploads.
    ok_result = SimpleNamespace(returncode=0, stdout="valid", stderr="")
    # check douyin, check bilibili, douyin upload (dies), re-check douyin, bilibili upload
    run = Mock(side_effect=[ok_result, ok_result, OSError("upload error"), ok_result, ok_result])
    monkeypatch.setattr(publish_dual.subprocess, "run", run)
    assert publish_dual.main() == 1
    uploads = [call.args[0] for call in run.call_args_list if "upload-video" in call.args[0]]
    assert [cmd[1] for cmd in uploads] == ["douyin", "bilibili"]


def test_upload_logs_show_job_progress_file_size_and_completion(materials, monkeypatch, capsys):
    folder, _ = materials
    executable = folder / "sau"
    executable.touch()
    monkeypatch.setattr(publish_dual, "sau_exe", lambda: executable)
    monkeypatch.setattr(
        sys, "argv", ["publish_dual.py", str(folder), "--story", "941_1", "--only", "bilibili", "--yes"]
    )
    monkeypatch.setattr(
        publish_dual.subprocess,
        "run",
        Mock(return_value=SimpleNamespace(returncode=0, stdout="valid", stderr="")),
    )

    assert publish_dual.main() == 0
    printed = capsys.readouterr().out
    assert "发布 1/1：941_1" in printed
    assert "开始上传：941_1_final.mp4" in printed
    assert "MiB" in printed
    assert "实时日志" in printed
    assert "成功（耗时" in printed


def session_stub(monkeypatch, folder, results):
    """sau stub: results decide each `check`/`login` return code in order."""
    monkeypatch.setattr(publish_dual, "sau_exe", lambda: folder / "sau.exe")
    calls = []

    def run(cmd, **kwargs):
        calls.append(cmd)
        return SimpleNamespace(returncode=results.pop(0) if results else 0, stdout="", stderr="")

    monkeypatch.setattr(publish_dual.subprocess, "run", run)
    return calls


def test_ensure_session_skips_login_when_the_check_passes(materials, monkeypatch):
    folder, _ = materials
    calls = session_stub(monkeypatch, folder, [0])

    assert publish_dual.ensure_session("douyin", "default") is True
    assert [cmd[2] for cmd in calls] == ["check"]


def test_ensure_session_logs_in_when_the_cookie_is_gone(materials, monkeypatch, capsys):
    folder, _ = materials
    calls = session_stub(monkeypatch, folder, [1, 0])  # check invalid -> login ok
    monkeypatch.setattr(publish_dual, "_stdin_is_interactive", lambda: True)

    assert publish_dual.ensure_session("douyin", "default") is True
    assert calls[0][2] == "check"
    # The login is exactly what sau's error message tells the user to run.
    assert calls[1][2:] == ["login", "--account", "default", "--headed"]
    assert "[登录]" in capsys.readouterr().out


def test_ensure_session_login_for_bilibili_has_no_headed_flag(materials, monkeypatch):
    folder, _ = materials
    calls = session_stub(monkeypatch, folder, [1, 0])
    monkeypatch.setattr(publish_dual, "_stdin_is_interactive", lambda: True)

    assert publish_dual.ensure_session("bilibili", "main") is True
    assert calls[1][2:] == ["login", "--account", "main"]


def test_ensure_session_without_a_terminal_explains_the_manual_command(materials, monkeypatch):
    folder, _ = materials
    session_stub(monkeypatch, folder, [1])
    monkeypatch.setattr(publish_dual, "_stdin_is_interactive", lambda: False)

    with pytest.raises(MetadataError, match="sau douyin login --account default"):
        publish_dual.ensure_session("douyin", "default")


def test_ensure_session_fails_when_the_login_is_abandoned(materials, monkeypatch):
    folder, _ = materials
    session_stub(monkeypatch, folder, [1, 1])  # check invalid -> login failed
    monkeypatch.setattr(publish_dual, "_stdin_is_interactive", lambda: True)

    with pytest.raises(MetadataError, match="登录没有完成"):
        publish_dual.ensure_session("douyin", "default")


def test_publish_logs_in_before_the_first_upload(materials, monkeypatch):
    folder, _ = materials
    dy_export(folder, "941_1")
    for name in ("portrait_1.jpg", "landscape_1.jpg"):
        (folder / name).write_bytes(b"cover")
    data = json.loads((folder / "metadata.json").read_text(encoding="utf-8"))
    data["stories"][0]["publish"]["douyin"]["cover_portrait_path"] = "portrait_1.jpg"
    data["stories"][0]["publish"]["douyin"]["cover_landscape_path"] = "landscape_1.jpg"
    save(folder, data)
    executable = folder / "sau.exe"
    executable.touch()
    monkeypatch.setattr(publish_dual, "sau_exe", lambda: executable)
    monkeypatch.setattr(publish_dual, "_stdin_is_interactive", lambda: True)
    monkeypatch.setattr(sys, "argv", ["publish_dual.py", str(folder), "--dy", "--only", "douyin", "--yes"])
    calls = session_stub(monkeypatch, folder, [1, 0, 0])  # check -> login -> upload

    assert publish_dual.main() == 0
    assert [cmd[2] for cmd in calls] == ["check", "login", "upload-video"]


def test_failed_upload_relogs_in_and_retries_once(materials, monkeypatch):
    folder, data = materials
    dy_export(folder, "941_1")
    for name in ("portrait_1.jpg", "landscape_1.jpg"):
        (folder / name).write_bytes(b"cover")
    data["stories"][0]["publish"]["douyin"]["cover_portrait_path"] = "portrait_1.jpg"
    data["stories"][0]["publish"]["douyin"]["cover_landscape_path"] = "landscape_1.jpg"
    save(folder, data)
    (folder / "sau.exe").touch()
    monkeypatch.setattr(publish_dual, "_stdin_is_interactive", lambda: True)
    monkeypatch.setattr(sys, "argv", ["publish_dual.py", str(folder), "--dy", "--only", "douyin", "--yes"])
    # check ok -> upload fails -> re-check invalid -> ensure_session check ->
    # login ok -> retried upload ok
    calls = session_stub(monkeypatch, folder, [0, 1, 1, 1, 0, 0])

    assert publish_dual.main() == 0
    assert [cmd[2] for cmd in calls] == ["check", "upload-video", "check", "check", "login", "upload-video"]


def test_saved_target_accepts_bom_and_quoted_override(tmp_path, monkeypatch):
    monkeypatch.setattr(publish_dual, "REPO_ROOT", tmp_path)
    (tmp_path / "logs").mkdir()
    (tmp_path / "logs/.last_doraemon_materials").write_text(str(tmp_path / "saved"), encoding="utf-8-sig")
    monkeypatch.setattr("builtins.input", lambda prompt: "")
    assert publish_dual.choose_target(None, True) == tmp_path / "saved/metadata.json"
    monkeypatch.setattr("builtins.input", lambda prompt: f' "{tmp_path / "manual"}" ')
    assert publish_dual.choose_target(None, True) == tmp_path / "manual/metadata.json"


def test_saved_target_is_used_without_asking(tmp_path, monkeypatch):
    # A weekly publish must not stop at a path prompt: the materials launcher
    # just re-recorded the folder.
    monkeypatch.setattr(publish_dual, "REPO_ROOT", tmp_path)
    (tmp_path / "logs").mkdir()
    saved = tmp_path / "doraemon_942"
    saved.mkdir()
    (saved / "metadata.json").write_text("{}", encoding="utf-8")
    (tmp_path / "logs/.last_doraemon_materials").write_text(f"{saved}\n", encoding="utf-8")
    monkeypatch.setattr("builtins.input", lambda prompt: pytest.fail("must not prompt when a folder is saved"))

    assert publish_dual.choose_target(None) == saved / "metadata.json"


def test_saved_target_that_vanished_fails_fast_without_a_terminal(tmp_path, monkeypatch):
    monkeypatch.setattr(publish_dual, "REPO_ROOT", tmp_path)
    (tmp_path / "logs").mkdir()
    (tmp_path / "logs/.last_doraemon_materials").write_text(str(tmp_path / "deleted"), encoding="utf-8")
    monkeypatch.setattr(publish_dual, "_stdin_is_interactive", lambda: False)
    monkeypatch.setattr("builtins.input", lambda prompt: pytest.fail("must not prompt without a terminal"))

    with pytest.raises(MetadataError, match="没有可用记录"):
        publish_dual.choose_target(None)


def test_publisher_imports_without_site_packages():
    script = Path(publish_dual.__file__).resolve()
    result = subprocess.run(
        [sys.executable, "-S", str(script), "--help"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert "--story" in result.stdout


@pytest.mark.parametrize("name", ["doraemon/03_publish", "publish_dual"])
def test_publish_launchers_use_python_prompts_and_forward_arguments(name):
    path = Path(__file__).resolve().parents[2] / "bat" / f"{name}.bat"
    raw = path.read_bytes()
    assert b"\n" not in raw.replace(b"\r\n", b"")
    text = raw.decode("ascii")
    assert "setlocal DisableDelayedExpansion" in text
    # No path prompt of its own: the saved materials folder is used as-is.
    assert "--prompt-target" not in text
    assert 'publish_dual.py" %*' in text
    assert "title.txt" not in text


def test_bilibili_launcher_prepares_covers_then_publishes_every_b_export():
    text = (Path(__file__).resolve().parents[2] / "bat/doraemon/03_publish.bat").read_text(encoding="ascii")
    bilibili = text.split("\n:setup\n", 1)[1].split("\n:douyin\n", 1)[0]
    assert bilibili.index("make_bilibili_covers.py") < bilibili.index('publish_dual.py" %*')
    assert "--b --only bilibili" in bilibili
    assert "--dy" not in bilibili


def test_douyin_launcher_makes_covers_then_publishes_every_dy_export():
    # Covers first (both orientations, so the metadata paths exist), then one
    # upload per 剪映 _dy export.
    text = (Path(__file__).resolve().parents[2] / "bat/doraemon/03_publish.bat").read_text(encoding="ascii")
    douyin = text.split("\n:douyin\n", 1)[1].split("\n:done\n", 1)[0]
    assert douyin.index("make_douyin_covers.py") < douyin.index("publish_dual.py")
    assert "--dy-only" in douyin
    assert "--dy --only douyin --headed" in douyin
    assert "--b " not in douyin


def test_merged_launcher_bootstraps_from_parent_and_selects_platform():
    root = Path(__file__).resolve().parents[2]
    text = (root / "bat/doraemon/03_publish.bat").read_text(encoding="ascii")
    assert 'call "%~dp0..\\_bootstrap.bat"' in text
    assert 'set "PLATFORM=both"' in text
    assert 'if /i "%~1"=="--only"' in text
    assert 'set "PLATFORM=%~2"' in text
    assert 'if /i "%PLATFORM%"=="douyin" goto :douyin' in text
    assert 'if /i "%PLATFORM%"=="bilibili" goto :done' in text
    assert text.index("make_bilibili_covers.py") < text.index("make_douyin_covers.py")
    assert not (root / "bat/publish_bilibili.bat").exists()
    assert not (root / "bat/publish_douyin.bat").exists()


def test_merged_launcher_continues_other_platform_and_preserves_failure_status():
    text = (Path(__file__).resolve().parents[2] / "bat/doraemon/03_publish.bat").read_text(encoding="ascii")
    setup = text.split("\n:setup\n", 1)[1]
    bilibili = setup.split("\n:douyin\n", 1)[0]
    assert setup.startswith('set "RC=0"\n')
    assert bilibili.count("if errorlevel 1 goto :bilibili_failed") == 2
    failure = bilibili.split("\n:bilibili_failed\n", 1)[1]
    assert 'set "RC=1"' in failure
    assert "goto :done" not in failure.split("\n:after_bilibili\n", 1)[0]
    assert 'if /i "%PLATFORM%"=="bilibili" goto :done' in failure
    assert text.count("if errorlevel 1 goto :douyin_failed") == 2
    assert 'set "RC=%ERRORLEVEL%"' not in text
    assert text.count('set "RC=0"') == 1
    # The translation gate runs before either platform and never touches RC.
    assert text.index("ensure_doraemon_translation.py") < text.index("make_bilibili_covers.py")
    assert text.index("ensure_doraemon_translation.py") < text.index("make_douyin_covers.py")
    assert "call :ensure_server" in text
    assert "exit /b %RC%" in text


def test_merged_launcher_skips_bilibili_when_no_b_video_exists():
    text = (Path(__file__).resolve().parents[2] / "bat/doraemon/03_publish.bat").read_text(encoding="ascii")
    bilibili = text.split("\n:setup\n", 1)[1].split("\n:douyin\n", 1)[0]
    # make_bilibili_covers.py returns 3 for "no _b video": skip, do not abort.
    assert bilibili.index("make_bilibili_covers.py") < bilibili.index("if errorlevel 3 goto :no_bilibili")
    assert ":no_bilibili" in bilibili
    assert "skipping Bilibili" in bilibili
    # Skipping must not end the run: it falls into :after_bilibili, which only
    # exits for --only bilibili, so "both" still reaches :douyin.
    skip = bilibili.split("\n:no_bilibili\n", 1)[1]
    assert "goto :done" not in skip.split("\n:after_bilibili\n", 1)[0]


def test_merged_launcher_translates_before_any_platform_step():
    text = (Path(__file__).resolve().parents[2] / "bat/doraemon/03_publish.bat").read_text(encoding="ascii")
    assert text.index("ensure_doraemon_translation.py") < text.index("make_bilibili_covers.py")
    assert text.index("ensure_doraemon_translation.py") < text.index("make_douyin_covers.py")
    assert text.index("ensure_doraemon_translation.py") < text.index('publish_dual.py" %*')
    assert "call :ensure_server" in text


def test_setup_installs_biliup_runtime_patches():
    root = Path(__file__).resolve().parents[2]
    setup = (root / "bat" / "setup_publish.bat").read_text(encoding="ascii")
    patch_dir = root / "tools" / "patches" / "social-auto-upload"
    assert r'set "SAU_PATCH=%REPO_ROOT%\tools\patches\social-auto-upload\%~1.patch"' in setup
    download_patch = (patch_dir / "bilibili-runtime-download.patch").read_text(encoding="utf-8")
    progress_patch = (patch_dir / "bilibili-upload-progress.patch").read_text(encoding="utf-8")

    assert "bilibili-runtime-download" in setup
    assert "bilibili-upload-progress" in setup
    assert "fetch_latest_release_via_git" in download_patch
    assert "GITHUB_DOWNLOAD_MIRRORS" in download_patch
    assert "403 rate limit exceeded" in download_patch
    assert "run_biliup_command(arguments, interactive=True)" in progress_patch
    assert "Live upload bytes, percentage, speed and ETA" in progress_patch


@pytest.fixture
def publisher(materials, monkeypatch):
    folder, _ = materials
    executable = folder / "sau.exe"
    executable.touch()
    monkeypatch.setattr(publish_dual, "sau_exe", lambda: executable)
    monkeypatch.setattr(publish_dual, "ensure_session", lambda platform, account: True)
    monkeypatch.setattr(publish_dual, "check_session", lambda platform, account: (True, "valid"))
    run = Mock(return_value=SimpleNamespace(returncode=0))
    monkeypatch.setattr(publish_dual.subprocess, "run", run)

    def invoke(*options):
        monkeypatch.setattr(sys, "argv", ["publish_dual.py", str(folder), "--story", "941_1", "--yes", *options])
        return publish_dual.main()

    return invoke, run


def upload_receipts(folder, platform, story_id="941_1"):
    data = load_metadata(folder / "metadata.json")
    story = next(story for story in data["stories"] if story["story_id"] == story_id)
    return story["publish"][platform].get("uploads", [])


@pytest.mark.parametrize("platform", ["douyin", "bilibili"])
def test_success_is_recorded_and_retry_skips_without_login_or_confirmation(materials, publisher, monkeypatch, platform):
    folder, _ = materials
    invoke, run = publisher
    assert invoke("--only", platform, "--schedule", "2026-12-01 10:15") == 0
    receipt = upload_receipts(folder, platform)[0]
    assert receipt["status"] == "success"
    assert receipt["account"] == "default"
    assert receipt["video_path"] == "941_1_final.mp4"
    assert receipt["video_sha256"] == video_hash(folder / "941_1_final.mp4")
    assert receipt["schedule"] == "2026-12-01 10:15"
    assert receipt["uploaded_at"].endswith("+00:00")
    run.reset_mock()
    monkeypatch.setattr(publish_dual, "ensure_session", Mock(side_effect=AssertionError("must not log in")))
    monkeypatch.setattr("builtins.input", Mock(side_effect=AssertionError("must not confirm")))
    monkeypatch.setattr(sys, "argv", ["publish_dual.py", str(folder), "--story", "941_1", "--only", platform])
    assert publish_dual.main() == 0
    run.assert_not_called()
    assert len(upload_receipts(folder, platform)) == 1


def test_partial_success_is_saved_immediately_and_only_failed_platform_retries(materials, publisher):
    folder, _ = materials
    invoke, run = publisher

    def first_run(cmd, **kwargs):
        if cmd[1] == "bilibili":
            assert len(upload_receipts(folder, "douyin")) == 1
            return SimpleNamespace(returncode=1)
        return SimpleNamespace(returncode=0)

    run.side_effect = first_run
    assert invoke() == 1
    assert upload_receipts(folder, "bilibili") == []
    run.reset_mock(side_effect=True)
    assert invoke() == 0
    assert [call.args[0][1] for call in run.call_args_list] == ["bilibili"]
    assert len(upload_receipts(folder, "douyin")) == len(upload_receipts(folder, "bilibili")) == 1


def test_multiple_exports_record_each_success_and_retry_only_failed_file(materials, publisher):
    folder, _ = materials
    first = dy_export(folder, "941_1")
    second = dy_export(folder, "941_1", "941_1_part2_dy.mp4")
    second.write_bytes(b"different second cut")
    invoke, run = publisher
    run.side_effect = [SimpleNamespace(returncode=0), SimpleNamespace(returncode=1)]
    assert invoke("--dy", "--only", "douyin") == 1
    assert [receipt["video_path"] for receipt in upload_receipts(folder, "douyin")] == [
        first.relative_to(folder).as_posix()
    ]
    run.reset_mock(side_effect=True)
    assert invoke("--dy", "--only", "douyin") == 0
    assert [flag(call.args[0], "--file") for call in run.call_args_list] == [str(second)]
    assert len(upload_receipts(folder, "douyin")) == 2


def test_identical_exports_in_same_batch_are_not_uploaded_twice(materials, publisher):
    folder, _ = materials
    dy_export(folder, "941_1")
    dy_export(folder, "941_1", "941_1_copy_dy.mp4")
    invoke, run = publisher
    assert invoke("--dy", "--only", "douyin") == 0
    assert run.call_count == 1
    assert len(upload_receipts(folder, "douyin")) == 1


@pytest.mark.parametrize("platform", ["douyin", "bilibili"])
@pytest.mark.parametrize("resource", ["cover", "tags", "video"])
def test_resource_validation_failure_does_not_block_other_platform(materials, publisher, platform, resource):
    folder, data = materials
    dy_export(folder, "941_1")
    story = data["stories"][0]
    if resource == "tags":
        story["publish"][platform]["tags"] = []
    elif resource == "cover":
        if platform == "douyin":
            story["publish"][platform]["cover_portrait_path"] = "missing.jpg"
        else:
            story["image_file"] = "missing.jpg"
    elif platform == "douyin":
        story["publish"][platform]["video_path"] = "missing.mp4"
    else:
        story["publish"]["video_path"] = "missing.mp4"
    save(folder, data)
    invoke, run = publisher
    assert invoke() == 2
    other = "bilibili" if platform == "douyin" else "douyin"
    assert [call.args[0][1] for call in run.call_args_list] == [other]
    assert upload_receipts(folder, platform) == []
    assert len(upload_receipts(folder, other)) == 1


def test_batch_validation_failure_does_not_block_other_story(materials, publisher, monkeypatch):
    folder, data = materials
    b_export(folder, "941_1")
    b_export(folder, "941_2")
    data["stories"][0]["publish"]["bilibili"]["tags"] = []
    save(folder, data)
    _, run = publisher
    monkeypatch.setattr(sys, "argv", ["publish_dual.py", str(folder), "--b", "--yes"])
    assert publish_dual.main() == 2
    assert [flag(call.args[0], "--file") for call in run.call_args_list] == [str(folder / "941_2_b.mp4")]
    assert upload_receipts(folder, "bilibili") == []
    assert len(upload_receipts(folder, "bilibili", "941_2")) == 1


def test_dry_run_reports_invalid_platform_and_prints_valid_platform_without_records(materials, publisher, capsys):
    folder, data = materials
    data["stories"][0]["image_file"] = "missing.jpg"
    save(folder, data)
    original = (folder / "metadata.json").read_bytes()
    invoke, run = publisher
    assert invoke("--dry-run") == 2
    run.assert_not_called()
    printed = capsys.readouterr()
    assert "douyin upload-video" in printed.out
    assert "bilibili" in printed.err and "校验失败" in printed.err
    assert (folder / "metadata.json").read_bytes() == original


def test_cancel_does_not_write_upload_records(materials, publisher, monkeypatch):
    folder, _ = materials
    _, run = publisher
    original = (folder / "metadata.json").read_bytes()
    monkeypatch.setattr(sys, "argv", ["publish_dual.py", str(folder), "--story", "941_1"])
    monkeypatch.setattr("builtins.input", lambda prompt: "n")
    assert publish_dual.main() == 1
    run.assert_not_called()
    assert (folder / "metadata.json").read_bytes() == original


def test_uploaded_video_skips_even_if_its_cover_translation_and_tags_are_now_invalid(materials, publisher):
    folder, _ = materials
    invoke, run = publisher
    assert invoke("--only", "bilibili") == 0

    def invalidate(data):
        story = data["stories"][0]
        story["image_file"] = "missing.jpg"
        story["publish"]["bilibili"]["tags"] = []
        story["zh"] = None
        story["publish"]["title"] = None

    update_metadata(folder / "metadata.json", invalidate)
    run.reset_mock()
    assert invoke("--only", "bilibili") == 0
    run.assert_not_called()


def test_changed_video_content_is_a_new_upload(materials, publisher):
    folder, _ = materials
    invoke, run = publisher
    assert invoke("--only", "bilibili") == 0
    (folder / "941_1_final.mp4").write_bytes(b"re-exported video")
    assert invoke("--only", "bilibili") == 0
    assert run.call_count == 2
    assert len(upload_receipts(folder, "bilibili")) == 2


def test_moved_directory_and_renamed_export_reuses_success_receipt(materials, publisher, monkeypatch):
    folder, _ = materials
    invoke, run = publisher
    assert invoke("--only", "bilibili") == 0
    moved = folder.with_name("moved materials")
    folder.rename(moved)
    (moved / "941_1_final.mp4").rename(moved / "renamed.mp4")
    update_metadata(
        moved / "metadata.json", lambda data: data["stories"][0]["publish"].update(video_path="renamed.mp4")
    )
    run.reset_mock()
    monkeypatch.setattr(sys, "argv", ["publish_dual.py", str(moved), "--story", "941_1", "--only", "bilibili"])
    assert publish_dual.main() == 0
    run.assert_not_called()


def test_receipts_are_scoped_to_account_and_platform(materials, publisher):
    folder, _ = materials
    invoke, run = publisher
    assert invoke("--only", "bilibili") == 0
    assert invoke("--only", "bilibili", "--bilibili-account", "other") == 0
    assert invoke("--only", "douyin") == 0
    assert run.call_count == 3
    assert [receipt["account"] for receipt in upload_receipts(folder, "bilibili")] == ["default", "other"]
    assert len(upload_receipts(folder, "douyin")) == 1


@pytest.mark.parametrize("platform", ["douyin", "bilibili"])
@pytest.mark.parametrize("error", [MetadataError("expired cookie"), OSError("cannot run check")])
def test_session_failure_does_not_block_other_platform(materials, publisher, monkeypatch, platform, error):
    folder, _ = materials
    invoke, run = publisher

    def ensure(selected, account):
        if selected == platform:
            raise error
        return True

    monkeypatch.setattr(publish_dual, "ensure_session", ensure)
    assert invoke() == 1
    other = "bilibili" if platform == "douyin" else "douyin"
    assert [call.args[0][1] for call in run.call_args_list] == [other]
    assert upload_receipts(folder, platform) == []
    assert len(upload_receipts(folder, other)) == 1


def test_recheck_error_does_not_abort_other_platform(materials, publisher, monkeypatch):
    folder, _ = materials
    invoke, run = publisher
    run.side_effect = [SimpleNamespace(returncode=1), SimpleNamespace(returncode=0)]
    monkeypatch.setattr(publish_dual, "check_session", Mock(side_effect=OSError("check crashed")))
    assert invoke() == 1
    assert len(upload_receipts(folder, "bilibili")) == 1


def test_record_write_failure_is_explicit_and_does_not_block_other_platform(materials, publisher, monkeypatch, capsys):
    from creator_agent.doraemon import metadata

    folder, _ = materials
    invoke, run = publisher
    original_replace = metadata.os.replace
    replacements = []

    def replace(source, target):
        replacements.append(target)
        if len(replacements) == 1:
            raise OSError("disk full")
        original_replace(source, target)

    monkeypatch.setattr(metadata.os, "replace", replace)
    assert invoke() == 1
    assert run.call_count == 2
    assert upload_receipts(folder, "douyin") == []
    assert len(upload_receipts(folder, "bilibili")) == 1
    printed = capsys.readouterr()
    assert "上传已成功，但成功记录保存失败" in printed.err
    assert "不要直接重试" in printed.err


@pytest.mark.parametrize(
    "receipts", [{}, ["bad"], [{"status": "success", "account": "default", "video_sha256": "sha256:" + "z" * 64}]]
)
def test_corrupt_receipts_fail_closed_without_blocking_other_platform(materials, publisher, receipts):
    folder, data = materials
    data["stories"][0]["publish"]["douyin"]["uploads"] = receipts
    save(folder, data)
    invoke, run = publisher
    assert invoke() == 2
    assert [call.args[0][1] for call in run.call_args_list] == ["bilibili"]
    assert len(upload_receipts(folder, "bilibili")) == 1


@pytest.mark.parametrize("platform", ["douyin", "bilibili"])
def test_cover_preparation_skips_successful_videos_before_validating_resources(materials, monkeypatch, platform):
    from scripts import make_bilibili_covers, make_douyin_covers

    folder, _ = materials
    video = dy_export(folder, "941_1") if platform == "douyin" else b_export(folder, "941_1")
    record_upload(folder / "metadata.json", "941_1", platform, "default", video, video_hash(video), "title", None)
    (folder / "941_1_4k.jpg").unlink()
    update_metadata(folder / "metadata.json", lambda data: data["stories"][0].update(zh=None, image_file="missing.jpg"))
    script = make_douyin_covers if platform == "douyin" else make_bilibili_covers
    render = "render_cover" if platform == "douyin" else "make_bilibili_cover"
    no_render = Mock(side_effect=MetadataError("missing cover"))
    monkeypatch.setattr(script, render, no_render)
    options = ["--dy-only"] if platform == "douyin" else []
    monkeypatch.setattr(sys, "argv", ["covers.py", str(folder), "--story", "941_1", *options])
    assert script.main() == 0
    no_render.assert_not_called()
    monkeypatch.setattr(
        sys, "argv", ["covers.py", str(folder), "--story", "941_1", *options, f"--{platform}-account", "other"]
    )
    assert script.main() != 0


@pytest.mark.parametrize("answer", ["", "   "])
def test_empty_story_selection_never_defaults_to_first_story(materials, publisher, monkeypatch, answer):
    folder, _ = materials
    _, run = publisher
    monkeypatch.setattr(sys, "argv", ["publish_dual.py", str(folder)])
    monkeypatch.setattr("builtins.input", lambda prompt: answer)
    assert publish_dual.main() == 2
    run.assert_not_called()
    assert upload_receipts(folder, "douyin") == upload_receipts(folder, "bilibili") == []
