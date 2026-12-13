"""Task folder resolution for the subtitle batch file."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))

from subtitle_task_paths import find_reusable, pick_task  # noqa: E402


def test_first_run_uses_the_plain_task_folder(tmp_path):
    base = tmp_path / "946_1_ocr_srt"
    assert pick_task(base) == base


def test_existing_task_folders_are_never_reused_as_output(tmp_path):
    base = tmp_path / "demo_srt"
    base.mkdir()
    (tmp_path / "demo_srt2").mkdir()
    assert pick_task(base) == tmp_path / "demo_srt3"


def test_reuse_needs_crops_and_a_frame_index(tmp_path):
    base = tmp_path / "demo_srt"
    base.mkdir()
    (base / "frame_index.csv").write_text("frame_index,pts\n", encoding="utf-8")
    crops = tmp_path / "demo_crops"
    crops.mkdir()

    # Without a crop config the crops cannot be trusted, so the run decodes again.
    assert find_reusable(base, crops) is None

    (crops / "crop_config.json").write_text("{}", encoding="utf-8")
    assert find_reusable(base, crops) == base


def test_reuse_picks_the_newest_task_folder(tmp_path):
    base = tmp_path / "demo_srt"
    for name in ("demo_srt", "demo_srt2", "demo_srt3"):
        folder = tmp_path / name
        folder.mkdir()
        (folder / "frame_index.csv").write_text("frame_index,pts\n", encoding="utf-8")
    crops = tmp_path / "demo_crops"
    crops.mkdir()
    (crops / "crop_config.json").write_text("{}", encoding="utf-8")

    assert find_reusable(base, crops) == tmp_path / "demo_srt3"


def test_reuse_folder_is_ignored_when_it_has_no_frame_index(tmp_path):
    base = tmp_path / "demo_srt"
    (tmp_path / "demo_srt2").mkdir()
    crops = tmp_path / "demo_crops"
    crops.mkdir()
    (crops / "crop_config.json").write_text("{}", encoding="utf-8")

    assert find_reusable(base, crops) is None
