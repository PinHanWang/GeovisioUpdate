"""
360 影片前處理骨架與 Settings 設定覆蓋單元測試（Task 1 / P0）

驗證項目：
1. 新模組 `src.video` 與 `src.pano` 可正常匯入
2. `Settings` 360 前處理新屬性預設值正確，且輸出路徑預設不指向 D 槽
3. `config.toml` 的 `[video_prep]` 區段可覆蓋預設值
4. `.env` 環境變數可覆蓋 `config.toml` 與預設值（使用臨時檔與隔離載入，不讀取開發機真實 `.env`）
"""

import importlib
import importlib.util
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import dotenv

from src.config.settings import Settings

_SETTINGS_SRC = Path(__file__).resolve().parent.parent / "src" / "config" / "settings.py"

_VIDEO_PREP_ENV_KEYS = (
    "VIDEO_PREP_INPUT_DIR",
    "VIDEO_PREP_OUTPUT_DIR",
    "EXIFTOOL_PATH",
    "FFMPEG_PATH",
    "FFPROBE_PATH",
    "VIDEO_PREP_EXTRACT_INTERVAL_SEC",
    "VIDEO_PREP_HEADING_WINDOW_SEC",
    "VIDEO_PREP_HEADING_OFFSET_DEG",
    "VIDEO_PREP_FRAME_RATE_NUM",
    "VIDEO_PREP_FRAME_RATE_DEN",
    "VIDEO_PREP_EXPECTED_WIDTH",
    "VIDEO_PREP_EXPECTED_HEIGHT",
    "VIDEO_PREP_EXPECTED_TIMECODE_CHECK",
)


def _load_isolated_settings(
    toml_text: str | None = None,
    env_text: str | None = None,
):
    """在隔離的臨時目錄載入 settings.py，避免觸碰開發機真實 `.env` 或污染全域 Settings。"""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        target_settings = root / "src" / "config" / "settings.py"
        target_settings.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(_SETTINGS_SRC, target_settings)

        if toml_text is not None:
            (root / "config.toml").write_text(toml_text, encoding="utf-8")

        tmp_env_path = root / ".env"
        if env_text is not None:
            tmp_env_path.write_text(env_text, encoding="utf-8")

        real_load_dotenv = dotenv.load_dotenv

        def _fake_load_dotenv(*args, **kwargs):
            if env_text is not None:
                return real_load_dotenv(dotenv_path=tmp_env_path, override=True)
            return False

        clean_env = {k: v for k, v in os.environ.items() if k not in _VIDEO_PREP_ENV_KEYS}

        with patch.dict(os.environ, clean_env, clear=True), patch(
            "dotenv.load_dotenv", side_effect=_fake_load_dotenv
        ):
            spec = importlib.util.spec_from_file_location("_isolated_settings_test", target_settings)
            assert spec is not None and spec.loader is not None
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            return module.Settings


class TestVideoPrepSkeletonAndSettings(unittest.TestCase):
    """Task 1（P0）模組匯入與設定覆蓋測試"""

    def test_new_packages_importable(self):
        video_mod = importlib.import_module("src.video")
        pano_mod = importlib.import_module("src.pano")
        self.assertIsNotNone(video_mod)
        self.assertIsNotNone(pano_mod)

    def test_default_values_without_env_or_toml(self):
        isolated = _load_isolated_settings(toml_text=None, env_text=None)

        self.assertEqual(isolated.VIDEO_PREP_INPUT_DIR, "")
        self.assertEqual(isolated.VIDEO_PREP_OUTPUT_DIR, "")
        self.assertFalse(isolated.VIDEO_PREP_OUTPUT_DIR.upper().startswith("D:"))
        self.assertEqual(isolated.EXIFTOOL_PATH, "exiftool")
        self.assertEqual(isolated.FFMPEG_PATH, "ffmpeg")
        self.assertEqual(isolated.FFPROBE_PATH, "ffprobe")

        self.assertIsInstance(isolated.VIDEO_PREP_EXTRACT_INTERVAL_SEC, float)
        self.assertEqual(isolated.VIDEO_PREP_EXTRACT_INTERVAL_SEC, 1.0)
        self.assertIsInstance(isolated.VIDEO_PREP_HEADING_WINDOW_SEC, float)
        self.assertEqual(isolated.VIDEO_PREP_HEADING_WINDOW_SEC, 3.0)
        self.assertIsInstance(isolated.VIDEO_PREP_HEADING_OFFSET_DEG, float)
        self.assertEqual(isolated.VIDEO_PREP_HEADING_OFFSET_DEG, 0.0)
        self.assertEqual(isolated.VIDEO_PREP_FRAME_RATE_NUM, 30000)
        self.assertEqual(isolated.VIDEO_PREP_FRAME_RATE_DEN, 1001)
        self.assertEqual(isolated.VIDEO_PREP_EXPECTED_WIDTH, 7680)
        self.assertEqual(isolated.VIDEO_PREP_EXPECTED_HEIGHT, 3840)
        self.assertIs(isolated.VIDEO_PREP_EXPECTED_TIMECODE_CHECK, True)

    def test_config_toml_overrides_defaults(self):
        toml_text = (
            "[video_prep]\n"
            "extract_interval_sec = 2.5\n"
            "heading_window_sec = 5.5\n"
            "heading_offset_deg = 12.25\n"
            "frame_rate_num = 60000\n"
            "frame_rate_den = 1001\n"
            "expected_width = 5760\n"
            "expected_height = 2880\n"
            "expected_timecode_check = false\n"
        )
        isolated = _load_isolated_settings(toml_text=toml_text, env_text=None)

        self.assertEqual(isolated.VIDEO_PREP_EXTRACT_INTERVAL_SEC, 2.5)
        self.assertEqual(isolated.VIDEO_PREP_HEADING_WINDOW_SEC, 5.5)
        self.assertEqual(isolated.VIDEO_PREP_HEADING_OFFSET_DEG, 12.25)
        self.assertEqual(isolated.VIDEO_PREP_FRAME_RATE_NUM, 60000)
        self.assertEqual(isolated.VIDEO_PREP_FRAME_RATE_DEN, 1001)
        self.assertEqual(isolated.VIDEO_PREP_EXPECTED_WIDTH, 5760)
        self.assertEqual(isolated.VIDEO_PREP_EXPECTED_HEIGHT, 2880)
        self.assertIs(isolated.VIDEO_PREP_EXPECTED_TIMECODE_CHECK, False)

    def test_dotenv_overrides_config_toml_and_defaults(self):
        toml_text = (
            "[video_prep]\n"
            "extract_interval_sec = 2.5\n"
            "heading_window_sec = 5.5\n"
            "heading_offset_deg = 12.25\n"
            "frame_rate_num = 60000\n"
            "frame_rate_den = 1001\n"
            "expected_width = 5760\n"
            "expected_height = 2880\n"
            "expected_timecode_check = true\n"
        )
        env_text = (
            "VIDEO_PREP_INPUT_DIR=H:\\DCIM\\Camera01\n"
            "VIDEO_PREP_OUTPUT_DIR=F:\\pano_prep_test\n"
            "EXIFTOOL_PATH=C:\\tools\\exiftool.exe\n"
            "FFMPEG_PATH=C:\\tools\\ffmpeg.exe\n"
            "FFPROBE_PATH=C:\\tools\\ffprobe.exe\n"
            "VIDEO_PREP_EXTRACT_INTERVAL_SEC=0.5\n"
            "VIDEO_PREP_HEADING_WINDOW_SEC=4.25\n"
            "VIDEO_PREP_HEADING_OFFSET_DEG=-3.5\n"
            "VIDEO_PREP_FRAME_RATE_NUM=24000\n"
            "VIDEO_PREP_FRAME_RATE_DEN=1001\n"
            "VIDEO_PREP_EXPECTED_WIDTH=3840\n"
            "VIDEO_PREP_EXPECTED_HEIGHT=1920\n"
            "VIDEO_PREP_EXPECTED_TIMECODE_CHECK=false\n"
        )
        isolated = _load_isolated_settings(toml_text=toml_text, env_text=env_text)

        self.assertEqual(isolated.VIDEO_PREP_INPUT_DIR, r"H:\DCIM\Camera01")
        self.assertEqual(isolated.VIDEO_PREP_OUTPUT_DIR, r"F:\pano_prep_test")
        self.assertEqual(isolated.EXIFTOOL_PATH, r"C:\tools\exiftool.exe")
        self.assertEqual(isolated.FFMPEG_PATH, r"C:\tools\ffmpeg.exe")
        self.assertEqual(isolated.FFPROBE_PATH, r"C:\tools\ffprobe.exe")

        self.assertEqual(isolated.VIDEO_PREP_EXTRACT_INTERVAL_SEC, 0.5)
        self.assertEqual(isolated.VIDEO_PREP_HEADING_WINDOW_SEC, 4.25)
        self.assertEqual(isolated.VIDEO_PREP_HEADING_OFFSET_DEG, -3.5)
        self.assertEqual(isolated.VIDEO_PREP_FRAME_RATE_NUM, 24000)
        self.assertEqual(isolated.VIDEO_PREP_FRAME_RATE_DEN, 1001)
        self.assertEqual(isolated.VIDEO_PREP_EXPECTED_WIDTH, 3840)
        self.assertEqual(isolated.VIDEO_PREP_EXPECTED_HEIGHT, 1920)
        self.assertIs(isolated.VIDEO_PREP_EXPECTED_TIMECODE_CHECK, False)

    def test_live_settings_exposes_video_prep_attributes(self):
        for attr in _VIDEO_PREP_ENV_KEYS:
            self.assertTrue(hasattr(Settings, attr), f"Settings 缺少屬性: {attr}")


if __name__ == "__main__":
    unittest.main()
