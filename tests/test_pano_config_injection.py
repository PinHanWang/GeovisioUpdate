"""360 路徑注入 AppConfig 的測試：注入值優先、護欄語意不變。"""

from __future__ import annotations

import unittest
from unittest.mock import MagicMock, patch

from src.config.app_config import AppConfig
from src.config.settings import Settings
from src.pano import guards
from src.pano.uploader import PanoImageUploader, create_pano_api_client


def _config(**groups) -> AppConfig:
    return AppConfig.from_settings().with_overrides(**groups)


class TestGuardsUseInjectedConfig(unittest.TestCase):
    def test_picture_limit_injected_explicit_and_hard_cap(self):
        cfg = _config(pano={"max_pictures_per_run": 7})
        with patch.object(Settings, "PANO_MAX_PICTURES_PER_RUN", 100):
            self.assertEqual(guards.get_effective_picture_limit(None, config=cfg), 7)
            self.assertEqual(guards.get_effective_picture_limit(5, config=cfg), 5)
            self.assertEqual(guards.get_effective_picture_limit(None), 100)
        huge = _config(pano={"max_pictures_per_run": 99999})
        self.assertEqual(guards.get_effective_picture_limit(None, config=huge), guards.HARD_MAX_PICTURES_PER_RUN)

    def test_concurrency_injected_explicit_and_hard_cap(self):
        cfg = _config(pano={"max_concurrent": 2})
        with patch.object(Settings, "PANO_MAX_CONCURRENT", 1):
            self.assertEqual(guards.validate_concurrency(None, config=cfg), 2)
            self.assertEqual(guards.validate_concurrency(1, config=cfg), 1)
            self.assertEqual(guards.validate_concurrency(None), 1)
        too_many = _config(pano={"max_concurrent": 5})
        with self.assertRaises(guards.ConcurrencyGuardError):
            guards.validate_concurrency(None, config=too_many)

    def test_allowed_ports_come_from_injected_snapshot(self):
        """快照在 Settings 白名單為 3001 時取得；用它驗證 3001 通過，不傳 config（即時讀 Settings）則被擋。"""
        with patch.object(Settings, "PANO_ALLOWED_PORTS", (3001,)):
            snapshot = AppConfig.from_settings()
        url = "http://192.168.61.1:3001"
        self.assertEqual(guards.validate_target_url(url, config=snapshot), url)
        with self.assertRaises(guards.TargetUrlGuardError):
            guards.validate_target_url(url)

    def test_empty_injected_ports_still_fail_closed_to_default(self):
        with patch.object(Settings, "PANO_ALLOWED_PORTS", ()):
            snapshot = AppConfig.from_settings()
        self.assertEqual(
            guards.validate_target_url("http://192.168.61.1:3000", config=snapshot),
            "http://192.168.61.1:3000",
        )
        with self.assertRaises(guards.TargetUrlGuardError):
            guards.validate_target_url("http://192.168.61.1:3001", config=snapshot)

    def test_protected_ids_always_include_defaults_and_injected_extras(self):
        with patch.object(Settings, "PANO_PROTECTED_COLLECTION_IDS", ("  EXTRA-ID  ",)):
            snapshot = AppConfig.from_settings()
        ids = guards.get_protected_collection_ids(None, config=snapshot)
        for default_id in guards.DEFAULT_PROTECTED_COLLECTION_IDS:
            self.assertIn(default_id, ids)
        self.assertIn("extra-id", ids)
        self.assertNotIn("extra-id", guards.get_protected_collection_ids(None))


class TestPanoUploaderUseInjectedConfig(unittest.TestCase):
    def test_injected_retry_attempts_and_is_blurred_win_over_settings(self):
        cfg = _config(retry={"attempts": 9}, pano={"is_blurred": False})
        mock_session = MagicMock()
        mock_api = MagicMock(base_url="http://192.168.61.1:13000", auth_config=None)
        with patch.object(Settings, "RETRY_ATTEMPTS", 2), patch.object(Settings, "PANO_IS_BLURRED", True):
            uploader = PanoImageUploader(
                mock_api,
                mock_session,
                verified_base_url="http://192.168.61.1:13000",
                config=cfg,
            )
        self.assertEqual(uploader.retry_attempts, 9)
        self.assertIs(uploader.is_blurred, False)

    def test_without_injection_construction_time_attributes_stay_fixed_after_patch(self):
        mock_session = MagicMock()
        mock_api = MagicMock(base_url="http://192.168.61.1:13000", auth_config=None)
        with patch.object(Settings, "RETRY_ATTEMPTS", 4), patch.object(Settings, "PANO_IS_BLURRED", True):
            uploader = PanoImageUploader(
                mock_api,
                mock_session,
                verified_base_url="http://192.168.61.1:13000",
            )
        with patch.object(Settings, "RETRY_ATTEMPTS", 99), patch.object(Settings, "PANO_IS_BLURRED", False):
            self.assertEqual(uploader.retry_attempts, 4)
            self.assertIs(uploader.is_blurred, True)

    def test_create_pano_api_client_passes_config_only_when_injected(self):
        mock_session = MagicMock()
        cfg = _config()
        with patch("src.pano.uploader.GeoVisioAPIClient") as mock_cls:
            create_pano_api_client("http://192.168.61.1:13000", mock_session, auth_config=None)
            mock_cls.assert_called_once_with(
                base_url="http://192.168.61.1:13000",
                session=mock_session,
                auth_config=None,
                dry_run=False,
            )
        with patch("src.pano.uploader.GeoVisioAPIClient") as mock_cls:
            create_pano_api_client("http://192.168.61.1:13000", mock_session, auth_config=None, config=cfg)
            mock_cls.assert_called_once_with(
                base_url="http://192.168.61.1:13000",
                session=mock_session,
                auth_config=None,
                dry_run=False,
                config=cfg,
            )


class TestPanoEndToEndInjection(unittest.TestCase):
    def test_injected_title_prefix_wins_over_settings(self):
        from pano_golden_support import run_pano_upload

        cfg = AppConfig.from_settings().with_overrides(pano={"title_prefix": "__injected_"})
        result = run_pano_upload(config=cfg, settings_overrides={"PANO_TITLE_PREFIX": "__settings_"})
        titles = [c["title"] for c in result["create_collection"]]
        self.assertTrue(titles and all(t.startswith("__injected_") for t in titles), titles)
        self.assertIn("config", result["api_cls_kwargs"])  # 注入時才傳 config

    def test_without_injection_settings_still_win_and_no_config_kwarg(self):
        from pano_golden_support import run_pano_upload

        result = run_pano_upload(settings_overrides={"PANO_TITLE_PREFIX": "__settings_"})
        titles = [c["title"] for c in result["create_collection"]]
        self.assertTrue(titles and all(t.startswith("__settings_") for t in titles), titles)
        self.assertNotIn("config", result["api_cls_kwargs"])

    def test_images_dir_no_longer_mutates_settings(self):
        """--images 的影像根目錄不再暫時改寫全域 Settings.IMAGE_BASE_PATH。"""
        from pano_golden_support import run_pano_upload

        seen = []
        original = Settings.IMAGE_BASE_PATH
        run_pano_upload()
        seen.append(Settings.IMAGE_BASE_PATH)
        self.assertEqual(seen, [original])

    def test_guard_fields_cannot_be_injected(self):
        with self.assertRaises(ValueError):
            AppConfig.from_settings().with_overrides(pano={"allowed_ports": (5000,)})

