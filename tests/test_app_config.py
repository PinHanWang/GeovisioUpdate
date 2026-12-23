"""AppConfig 測試：完整性、快照、不可變。"""

from __future__ import annotations

import dataclasses
import unittest
from unittest.mock import patch

from src.config.app_config import (
    DERIVED_SETTINGS,
    SETTINGS_MAP,
    UNMAPPED_SETTINGS,
    AppConfig,
)
from src.config.settings import Settings


def _settings_attributes() -> set[str]:
    """Settings 上所有「設定值」屬性（大寫、非方法）。"""
    return {n for n in vars(Settings) if n.isupper() and not callable(getattr(Settings, n))}


class TestAppConfigCompleteness(unittest.TestCase):
    def test_every_settings_attribute_is_mapped_or_explicitly_excluded(self):
        """新增 Settings 屬性卻忘了加進 AppConfig 時，這個測試會失敗並指出名稱。"""
        mapped = {attr for group in SETTINGS_MAP.values() for attr in group.values()}
        known = mapped | DERIVED_SETTINGS | UNMAPPED_SETTINGS
        self.assertEqual(sorted(_settings_attributes() - known), [])

    def test_mapped_attributes_exist_on_settings(self):
        mapped = {attr for group in SETTINGS_MAP.values() for attr in group.values()}
        self.assertEqual(sorted(mapped - _settings_attributes()), [])

    def test_unmapped_settings_are_not_also_mapped(self):
        mapped = {attr for group in SETTINGS_MAP.values() for attr in group.values()}
        self.assertEqual(sorted(mapped & (DERIVED_SETTINGS | UNMAPPED_SETTINGS)), [])

    def test_group_dataclass_fields_match_map_keys(self):
        config = AppConfig.from_settings()
        for group_name, mapping in SETTINGS_MAP.items():
            group = getattr(config, group_name)
            self.assertEqual(
                {f.name for f in dataclasses.fields(group)},
                set(mapping),
                f"群組 {group_name} 的欄位與對照表不一致",
            )


class TestAppConfigSnapshot(unittest.TestCase):
    def test_from_settings_copies_current_values(self):
        with patch.object(Settings, "TMS_GEOVISIO_URL", "http://example.test:3000"), \
             patch.object(Settings, "RETRY_ATTEMPTS", 7), \
             patch.object(Settings, "USE_UPLOAD_SET_API", True), \
             patch.object(Settings, "PANO_MAX_CONCURRENT", 2):
            config = AppConfig.from_settings()
        self.assertEqual(config.environment.geovisio_url, "http://example.test:3000")
        self.assertEqual(config.retry.attempts, 7)
        self.assertTrue(config.features.use_upload_set_api)
        self.assertEqual(config.pano.max_concurrent, 2)

    def test_lists_become_tuples(self):
        with patch.object(Settings, "STANDARD_FALLBACK_IMAGE_SIZE", [1920, 1080]):
            config = AppConfig.from_settings()
        self.assertEqual(config.adapter.fallback_image_size, (1920, 1080))

    def test_batch_tiers_are_preserved(self):
        config = AppConfig.from_settings()
        self.assertEqual(config.batch.tiers, Settings.BATCH_TIERS)

    def test_derived_values_match_settings(self):
        config = AppConfig.from_settings()
        self.assertEqual(config.environment.docker_target_ip, Settings.DOCKER_TARGET_IP)
        self.assertEqual(config.dedup.preload_limit, Settings.DEDUP_PRELOAD_LIMIT)

    def test_snapshot_is_isolated_from_later_settings_changes(self):
        with patch.object(Settings, "RETRY_ATTEMPTS", 7):
            snapshot = AppConfig.from_settings()
            with patch.object(Settings, "RETRY_ATTEMPTS", 9):
                self.assertEqual(snapshot.retry.attempts, 7)

    def test_default_is_not_cached(self):
        """既有測試靠 patch Settings 改行為；default() 若快取，那些測試會悄悄失效。"""
        with patch.object(Settings, "RETRY_ATTEMPTS", 7):
            first = AppConfig.default()
        with patch.object(Settings, "RETRY_ATTEMPTS", 9):
            second = AppConfig.default()
        self.assertEqual(first.retry.attempts, 7)
        self.assertEqual(second.retry.attempts, 9)

    def test_config_is_frozen(self):
        config = AppConfig.from_settings()
        with self.assertRaises(dataclasses.FrozenInstanceError):
            config.retry.attempts = 99  # type: ignore[misc]
        with self.assertRaises(dataclasses.FrozenInstanceError):
            config.retry = config.connection  # type: ignore[misc]


if __name__ == "__main__":
    unittest.main()
