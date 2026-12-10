"""
360 全景上傳設定與防呆護欄單元測試（第三批 Task 1 / P5）

涵蓋：
1. `[pano]` 設定預設值、config.toml 覆蓋、環境變數覆蓋，以及 `_cfg_get` 回 None 時退回安全預設清單
2. 埠白名單 fail-closed：僅 13000 通過；3000/5000/5001/5446/15446/80/443 全被擋
3. 無埠號（http://host、https://host）、埠號解析失敗（http://host:abc）、空字串與缺主機均被擋
4. blocked_ports 即使被放進 allowed_ports 亦被擋；尾端 `/` 處理與回傳已驗證 base_url 不含尾端 `/`
5. 前綴為空被擋、張數 101（含 --limit 101）被擋、--confirm-target 不符被擋、並發 3 被擋、state_dir 保護
"""

import importlib.util
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import dotenv

from src.config.settings import Settings
from src.pano.guards import (
    ConcurrencyGuardError,
    ConfirmTargetGuardError,
    PictureLimitGuardError,
    StateDirGuardError,
    TargetUrlGuardError,
    TitlePrefixGuardError,
    validate_concurrency,
    validate_confirm_target,
    validate_picture_count,
    validate_state_dir,
    validate_target_url,
    validate_title_prefix,
)

_SETTINGS_SRC = Path(__file__).resolve().parent.parent / "src" / "config" / "settings.py"
_PANO_ENV_KEYS = (
    "PANO_STATE_DIR",
    "PANO_TITLE_PREFIX",
    "PANO_MAX_CONCURRENT",
    "PANO_MAX_PICTURES_PER_RUN",
    "PANO_SEND_GPANO_OVERRIDES",
    "PANO_SEND_HEADING_OVERRIDE",
    "PANO_IS_BLURRED",
    "PANO_WRITE_ANNOTATIONS",
    "PANO_MAX_ANNOTATIONS_PER_PICTURE",
    "PANO_HIDE_NEW_SEQUENCES",
)


def _load_isolated_settings(toml_text: str | None = None, env_text: str | None = None):
    """在隔離臨時目錄載入 settings.py，不碰開發機 `.env` 亦不污染全域 Settings。"""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        target = root / "src" / "config" / "settings.py"
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(_SETTINGS_SRC, target)
        if toml_text is not None:
            (root / "config.toml").write_text(toml_text, encoding="utf-8")
        tmp_env = root / ".env"
        if env_text is not None:
            tmp_env.write_text(env_text, encoding="utf-8")

        real_load = dotenv.load_dotenv

        def _fake_load(*args, **kwargs):
            if env_text is not None:
                return real_load(dotenv_path=tmp_env, override=True)
            return False

        clean_env = {k: v for k, v in os.environ.items() if k not in _PANO_ENV_KEYS}
        with patch.dict(os.environ, clean_env, clear=True), patch("dotenv.load_dotenv", side_effect=_fake_load):
            spec = importlib.util.spec_from_file_location("_isolated_pano_settings", target)
            assert spec is not None and spec.loader is not None
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            return mod.Settings


class TestPanoSettingsAndGuards(unittest.TestCase):
    """第三批 Task 1（P5）設定與防呆護欄測試"""

    # ------------------------------------------------------------------
    # 1. [pano] 設定預設值與 _cfg_get 回 None 時 fail-closed 退回預設
    # ------------------------------------------------------------------
    def test_pano_settings_defaults_when_toml_missing(self):
        isolated = _load_isolated_settings(toml_text=None, env_text=None)
        self.assertEqual(isolated.PANO_STATE_DIR, "")
        self.assertFalse(isolated.PANO_STATE_DIR.upper().startswith("D:"))
        self.assertEqual(isolated.PANO_TITLE_PREFIX, "__test_360_")
        self.assertEqual(isolated.PANO_MAX_CONCURRENT, 1)
        self.assertEqual(isolated.PANO_MAX_PICTURES_PER_RUN, 100)
        self.assertEqual(isolated.PANO_ALLOWED_PORTS, (3000,))
        self.assertEqual(isolated.PANO_BLOCKED_PORTS, (5000, 5001, 5446))
        self.assertIs(isolated.PANO_SEND_GPANO_OVERRIDES, False)
        self.assertIs(isolated.PANO_SEND_HEADING_OVERRIDE, True)
        self.assertIs(isolated.PANO_IS_BLURRED, True)
        self.assertIs(isolated.PANO_WRITE_ANNOTATIONS, True)
        self.assertEqual(isolated.PANO_MAX_ANNOTATIONS_PER_PICTURE, 100)
        self.assertIs(isolated.PANO_HIDE_NEW_SEQUENCES, False)

        # 即使 _cfg_get 回 None，用該預設清單仍只放行 3000，擋住 13000、5000 與無埠號
        self.assertEqual(
            validate_target_url(
                "http://192.168.61.1:3000/",
                allowed_ports=isolated.PANO_ALLOWED_PORTS,
                blocked_ports=isolated.PANO_BLOCKED_PORTS,
            ),
            "http://192.168.61.1:3000",
        )
        for bad_url in ("http://192.168.61.1:13000", "http://192.168.61.1:5000", "http://192.168.61.1"):
            with self.assertRaises(TargetUrlGuardError):
                validate_target_url(
                    bad_url,
                    allowed_ports=isolated.PANO_ALLOWED_PORTS,
                    blocked_ports=isolated.PANO_BLOCKED_PORTS,
                )

    def test_pano_settings_empty_port_lists_in_toml_fall_back_to_defaults(self):
        isolated_empty = _load_isolated_settings(
            toml_text="[pano]\nallowed_ports = []\nblocked_ports = []\n",
            env_text=None,
        )
        self.assertEqual(isolated_empty.PANO_ALLOWED_PORTS, (3000,))
        self.assertEqual(isolated_empty.PANO_BLOCKED_PORTS, (5000, 5001, 5446))

    def test_pano_settings_live_attributes_present(self):
        self.assertEqual(Settings.PANO_ALLOWED_PORTS, (3000,))
        self.assertEqual(Settings.PANO_BLOCKED_PORTS, (5000, 5001, 5446))
        self.assertEqual(Settings.PANO_TITLE_PREFIX, "__test_360_")
        self.assertEqual(Settings.PANO_MAX_CONCURRENT, 1)
        self.assertEqual(Settings.PANO_MAX_PICTURES_PER_RUN, 100)
        self.assertIs(Settings.PANO_SEND_GPANO_OVERRIDES, False)
        self.assertIs(Settings.PANO_SEND_HEADING_OVERRIDE, True)
        self.assertIs(Settings.PANO_IS_BLURRED, True)
        self.assertIs(Settings.PANO_WRITE_ANNOTATIONS, True)
        self.assertEqual(Settings.PANO_MAX_ANNOTATIONS_PER_PICTURE, 100)
        self.assertIs(Settings.PANO_HIDE_NEW_SEQUENCES, False)

    def test_guard_falls_back_to_safe_defaults_if_settings_ports_are_none_or_empty(self):
        for fake_allowed, fake_blocked in ((None, None), ((), ()), ([], [])):
            with self.subTest(allowed=fake_allowed, blocked=fake_blocked):
                with patch.object(Settings, "PANO_ALLOWED_PORTS", fake_allowed), \
                     patch.object(Settings, "PANO_BLOCKED_PORTS", fake_blocked):
                    self.assertEqual(validate_target_url("http://192.168.61.1:3000"), "http://192.168.61.1:3000")
                    for blocked_or_disallowed in (
                        "http://192.168.61.1:13000",
                        "http://192.168.61.1:5000",
                        "http://192.168.61.1:80",
                    ):
                        with self.assertRaises(TargetUrlGuardError):
                            validate_target_url(blocked_or_disallowed)

    # ------------------------------------------------------------------
    # 2. 目標 URL 與埠白名單 / 黑名單（fail-closed）
    # ------------------------------------------------------------------
    def test_only_port_3000_passes_and_strips_trailing_slash(self):
        self.assertEqual(validate_target_url("http://192.168.61.1:3000"), "http://192.168.61.1:3000")
        self.assertEqual(validate_target_url("http://192.168.61.1:3000/"), "http://192.168.61.1:3000")
        self.assertEqual(validate_target_url("https://prod.local:3000///"), "https://prod.local:3000")

    def test_disallowed_and_blocked_ports_are_rejected(self):
        for port in (13000, 5000, 5001, 5446, 15446, 80, 443):
            with self.subTest(port=port):
                with self.assertRaises(TargetUrlGuardError):
                    validate_target_url(f"http://192.168.61.1:{port}")

    def test_missing_port_invalid_port_empty_and_missing_host_are_rejected(self):
        bad_urls = [
            "http://host",
            "https://host",
            "http://192.168.61.1/",
            "http://host:abc",
            "http://host:99999",
            "http://host:",
            "",
            "   ",
            None,
            "http://:3000",
            "192.168.61.1:3000",
            "ftp://192.168.61.1:3000",
        ]
        for url in bad_urls:
            with self.subTest(url=url):
                with self.assertRaises(TargetUrlGuardError):
                    validate_target_url(url)

    def test_userinfo_spoofed_urls_evaluated_by_actual_host_port(self):
        # 實際主機埠為 5000（禁用且不在白名單）→ 必須中止
        for spoof_bad in ("http://h:3000@x:5000", "http://192.168.61.1:3000@x:5000"):
            with self.subTest(url=spoof_bad):
                with self.assertRaises(TargetUrlGuardError):
                    validate_target_url(spoof_bad)
        # 實際主機埠為 3000（在白名單且非禁用）→ 依實際主機埠號通過
        self.assertEqual(validate_target_url("http://h:5000@x:3000/"), "http://h:5000@x:3000")

    def test_blocked_port_rejected_even_if_misconfigured_into_allowed_ports(self):
        # 5000 被誤放進 allowed_ports 仍被第二層 blocked_ports 擋下
        with self.assertRaises(TargetUrlGuardError):
            validate_target_url(
                "http://192.168.61.1:5000",
                allowed_ports=(3000, 5000),
                blocked_ports=(5000, 5001, 5446),
            )
        # 3000 被誤放進 blocked_ports 時同樣仍被第二層擋下
        with self.assertRaises(TargetUrlGuardError):
            validate_target_url(
                "http://192.168.61.1:3000",
                allowed_ports=(3000,),
                blocked_ports=(3000, 5000, 5001, 5446),
            )

    # ------------------------------------------------------------------
    # 3. confirm-target、標題前綴、張數上限、並發上限與狀態檔資料夾
    # ------------------------------------------------------------------
    def test_confirm_target_matching_with_and_without_trailing_slash(self):
        verified = validate_target_url("http://192.168.61.1:3000/")
        self.assertEqual(verified, "http://192.168.61.1:3000")
        self.assertEqual(validate_confirm_target(verified, "http://192.168.61.1:3000"), "http://192.168.61.1:3000")
        self.assertEqual(validate_confirm_target(verified, "http://192.168.61.1:3000/"), "http://192.168.61.1:3000")

        with self.assertRaises(ConfirmTargetGuardError):
            validate_confirm_target(verified, None)
        with self.assertRaises(ConfirmTargetGuardError):
            validate_confirm_target(verified, "")
        with self.assertRaises(ConfirmTargetGuardError):
            validate_confirm_target(verified, "http://192.168.61.1:5000")

    def test_title_prefix_guard(self):
        self.assertEqual(validate_title_prefix("__test_360_", dry_run=False), "__test_360_")
        self.assertEqual(validate_title_prefix("", dry_run=True), "")
        with self.assertRaises(TitlePrefixGuardError):
            validate_title_prefix("", dry_run=False)
        with self.assertRaises(TitlePrefixGuardError):
            validate_title_prefix("   ", dry_run=False)

    def test_picture_limit_guard(self):
        self.assertEqual(validate_picture_count(100), 100)
        self.assertEqual(validate_picture_count(1255, limit=100), 100)
        self.assertEqual(validate_picture_count(60, limit=3), 3)
        with self.assertRaises(PictureLimitGuardError):
            validate_picture_count(101)
        with self.assertRaises(PictureLimitGuardError):
            validate_picture_count(1255)
        with self.assertRaises(PictureLimitGuardError):
            validate_picture_count(1255, limit=101)
        with self.assertRaises(PictureLimitGuardError):
            validate_picture_count(60, limit=0)
        with self.assertRaises(PictureLimitGuardError):
            validate_picture_count(60, limit=-5)
        # 設定值 500 仍被硬上限截為 100
        self.assertEqual(validate_picture_count(100, max_pictures_per_run=500), 100)
        with self.assertRaises(PictureLimitGuardError):
            validate_picture_count(101, max_pictures_per_run=500)
        with self.assertRaises(PictureLimitGuardError):
            validate_picture_count(500, limit=101, max_pictures_per_run=500)
        # 設定值 50 時以 50 為準
        self.assertEqual(validate_picture_count(50, max_pictures_per_run=50), 50)
        with self.assertRaises(PictureLimitGuardError):
            validate_picture_count(51, max_pictures_per_run=50)
        with self.assertRaises(PictureLimitGuardError):
            validate_picture_count(100, limit=51, max_pictures_per_run=50)

    def test_concurrency_guard(self):
        self.assertEqual(validate_concurrency(1), 1)
        self.assertEqual(validate_concurrency(2), 2)
        for bad in (0, -1, 3, 10):
            with self.subTest(concurrency=bad):
                with self.assertRaises(ConcurrencyGuardError):
                    validate_concurrency(bad)

    def test_state_dir_guard(self):
        with self.assertRaises(StateDirGuardError):
            validate_state_dir("")
        with self.assertRaises(StateDirGuardError):
            validate_state_dir(r"D:\pano_state")
        repo_sub = Path(__file__).resolve().parent.parent / "output" / "state"
        with self.assertRaises(StateDirGuardError):
            validate_state_dir(str(repo_sub))
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(validate_state_dir(tmp), Path(tmp).resolve())


if __name__ == "__main__":
    unittest.main()
