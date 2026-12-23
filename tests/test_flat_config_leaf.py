"""葉節點模組注入 AppConfig 的測試：注入值優先、沒注入時行為不變。"""

from __future__ import annotations

import unittest
from unittest.mock import MagicMock, patch

from src.adapters.standard_adapter import StandardSchemaAdapter
from src.adapters.tms_csv_adapter import TmsLegacyCsvAdapter, get_upload_adapter
from src.config.app_config import AppConfig
from src.config.settings import Settings
from src.optimization.resource_monitor import ResourceMonitor, get_resource_monitor
from src.optimization.sequence_batch_handler import SequenceBatchHandler, get_sequence_batch_handler


def _config(**groups) -> AppConfig:
    return AppConfig.from_settings().with_overrides(**groups)


class TestLeafModulesUseInjectedConfig(unittest.TestCase):
    def test_sequence_batch_handler_uses_injected_thresholds(self):
        cfg = _config(batch={"small_threshold": 7, "medium_threshold": 9})
        with patch.object(Settings, "SEQUENCE_SMALL_THRESHOLD", 500):
            handler = SequenceBatchHandler(config=cfg)
        self.assertEqual((handler.small_threshold, handler.medium_threshold), (7, 9))

    def test_sequence_batch_handler_without_config_reads_settings(self):
        with patch.object(Settings, "SEQUENCE_SMALL_THRESHOLD", 11):
            self.assertEqual(SequenceBatchHandler().small_threshold, 11)

    def test_resource_monitor_uses_injected_thresholds_and_explicit_args_still_win(self):
        cfg = _config(monitor={"job_queue_safe_threshold": 5, "job_queue_warning_threshold": 50})
        monitor = ResourceMonitor(config=cfg)
        self.assertEqual((monitor.safe_threshold, monitor.warning_threshold), (5, 50))
        self.assertEqual(ResourceMonitor(safe_threshold=8, config=cfg).safe_threshold, 8)

    def test_singletons_unchanged_without_config_and_fresh_with_config(self):
        self.assertIs(get_sequence_batch_handler(), get_sequence_batch_handler())
        self.assertIs(get_resource_monitor(), get_resource_monitor())
        cfg = _config(batch={"small_threshold": 3})
        fresh = get_sequence_batch_handler(cfg)
        self.assertIsNot(fresh, get_sequence_batch_handler())
        self.assertEqual(fresh.small_threshold, 3)
        self.assertIsNot(get_sequence_batch_handler(cfg), fresh)

    def test_tms_adapter_uses_injected_project_and_vehicle(self):
        cfg = _config(upload={"project_name": "Injected", "vehicle_type": "moto"})
        adapter = TmsLegacyCsvAdapter(config=cfg)
        self.assertEqual((adapter.project_name, adapter.vehicle_type), ("Injected", "MOTO"))

    def test_standard_adapter_uses_injected_settings(self):
        cfg = _config(adapter={"project_name": "Std", "time_threshold": 12.0, "timezone": "UTC"})
        adapter = StandardSchemaAdapter(config=cfg)
        self.assertEqual(adapter.project_name, "Std")
        self.assertEqual(adapter.time_threshold, 12.0)
        self.assertEqual(adapter.timezone_str, "UTC")

    def test_get_upload_adapter_picks_by_injected_input_adapter(self):
        cfg = _config(upload={"input_adapter": "standard"})
        with patch.object(Settings, "INPUT_ADAPTER", "tms_csv"):
            self.assertIsInstance(get_upload_adapter(config=cfg), StandardSchemaAdapter)
            self.assertIsInstance(get_upload_adapter(), TmsLegacyCsvAdapter)
        with self.assertRaises(ValueError):
            get_upload_adapter("nope", config=cfg)


class TestDuplicateCheckerUsesInjectedConfig(unittest.TestCase):
    def test_injected_cache_size_and_db_url(self):
        from src.optimization.duplicate_checker import DuplicateChecker, get_duplicate_checker

        cfg = _config(dedup={"max_cache_size": 40}, environment={"database_url": "postgresql://i/db"})
        with patch.object(Settings, "DEDUP_MAX_CACHE_SIZE", 999), \
             patch.object(Settings, "DATABASE_URL", "postgresql://s/db"):
            checker = DuplicateChecker(config=cfg)
        self.assertEqual(checker.max_cache_size, 40)
        self.assertEqual(checker.db_url, "postgresql://i/db")
        self.assertIs(get_duplicate_checker(), get_duplicate_checker())
        self.assertIsNot(get_duplicate_checker(cfg), get_duplicate_checker())

    def test_explicit_db_url_still_wins(self):
        from src.optimization.duplicate_checker import DuplicateChecker

        cfg = _config(environment={"database_url": "postgresql://i/db"})
        self.assertEqual(DuplicateChecker(db_url="postgresql://x/db", config=cfg).db_url, "postgresql://x/db")


class TestApiClientUsesInjectedConfig(unittest.TestCase):
    def test_dry_run_default_comes_from_injected_config(self):
        from src.api.geovisio_api_client import GeoVisioAPIClient

        cfg = _config(features={"backfill_dry_run": True})
        with patch.object(Settings, "BACKFILL_DRY_RUN", False):
            self.assertTrue(GeoVisioAPIClient("http://x:3000", object(), config=cfg).dry_run)
            self.assertFalse(GeoVisioAPIClient("http://x:3000", object()).dry_run)

    def test_explicit_dry_run_false_wins_over_config(self):
        """360 上傳強制 dry_run=False；即使設定要求 dry-run 也不能被蓋掉。"""
        from src.api.geovisio_api_client import GeoVisioAPIClient

        cfg = _config(features={"backfill_dry_run": True})
        self.assertFalse(GeoVisioAPIClient("http://x:3000", object(), dry_run=False, config=cfg).dry_run)


class TestImageUploaderUsesInjectedConfig(unittest.TestCase):
    def test_injected_values_win_and_are_read_at_construction(self):
        from src.api.image_uploader import ImageUploader

        cfg = _config(
            retry={"attempts": 9},
            upload={"max_concurrent_uploads": 3, "upload_timeout": 5},
            features={"enable_deduplication": False},
        )
        with patch.object(Settings, "RETRY_ATTEMPTS", 1), \
             patch.object(Settings, "MAX_CONCURRENT_UPLOADS", 10):
            uploader = ImageUploader(api_client=MagicMock(), config=cfg)
        self.assertEqual(uploader.retry_attempts, 9)
        self.assertEqual(uploader.max_concurrent, 3)
        self.assertEqual(uploader.upload_timeout, 5)
        self.assertFalse(uploader.enable_deduplication)

    def test_without_config_reads_settings_at_construction(self):
        from src.api.image_uploader import ImageUploader

        with patch.object(Settings, "RETRY_ATTEMPTS", 4):
            uploader = ImageUploader(api_client=MagicMock())
        with patch.object(Settings, "RETRY_ATTEMPTS", 8):
            self.assertEqual(uploader.retry_attempts, 4)


if __name__ == "__main__":
    unittest.main()
