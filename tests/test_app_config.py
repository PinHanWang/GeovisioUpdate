"""AppConfig 測試：完整性、快照、不可變。"""

from __future__ import annotations

import dataclasses
import datetime
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from src.config.app_config import (
    DERIVED_SETTINGS,
    LOCKED_FIELDS,
    SETTINGS_MAP,
    UNMAPPED_SETTINGS,
    AppConfig,
    ConfigHolder,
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


class TestWithOverrides(unittest.TestCase):
    def setUp(self):
        self.base = AppConfig.from_settings()

    def test_returns_new_copy_and_keeps_original(self):
        changed = self.base.with_overrides(
            upload={"pipeline_mode": "backfill"},
            features={"use_upload_set_api": True},
        )
        self.assertEqual(changed.upload.pipeline_mode, "backfill")
        self.assertTrue(changed.features.use_upload_set_api)
        self.assertEqual(self.base.upload.pipeline_mode, Settings.PIPELINE_MODE)
        self.assertEqual(self.base.features.use_upload_set_api, Settings.USE_UPLOAD_SET_API)

    def test_untouched_groups_are_shared_not_copied(self):
        changed = self.base.with_overrides(retry={"attempts": 5})
        self.assertIs(changed.pano, self.base.pano)
        self.assertIsNot(changed.retry, self.base.retry)
        self.assertEqual(changed.retry.min_wait, self.base.retry.min_wait)

    def test_no_arguments_returns_equal_config(self):
        self.assertEqual(self.base.with_overrides(), self.base)

    def test_lists_in_overrides_become_tuples(self):
        changed = self.base.with_overrides(adapter={"fallback_image_size": [1280, 720]})
        self.assertEqual(changed.adapter.fallback_image_size, (1280, 720))

    def test_unknown_group_raises(self):
        with self.assertRaisesRegex(ValueError, "未知的設定群組: nope"):
            self.base.with_overrides(nope={"x": 1})

    def test_unknown_field_raises_and_names_the_field(self):
        with self.assertRaisesRegex(ValueError, "retry.nope"):
            self.base.with_overrides(retry={"nope": 1})

    def test_guard_fields_cannot_be_overridden(self):
        """埠白名單、黑名單與受保護序列清單只能由使用者改設定檔，API 請求改不了。"""
        self.assertEqual(
            LOCKED_FIELDS,
            {("pano", "allowed_ports"), ("pano", "blocked_ports"), ("pano", "protected_collection_ids")},
        )
        for group, field in LOCKED_FIELDS:
            with self.subTest(field=f"{group}.{field}"):
                with self.assertRaisesRegex(ValueError, f"{group}.{field}"):
                    self.base.with_overrides(**{group: {field: ()}})

    def test_partial_failure_changes_nothing(self):
        """同一次呼叫中有一個欄位不合法時，整個呼叫失敗，不會回傳改到一半的設定。"""
        with self.assertRaises(ValueError):
            self.base.with_overrides(retry={"attempts": 5}, pano={"allowed_ports": ()})
        self.assertEqual(self.base.retry.attempts, Settings.RETRY_ATTEMPTS)


class TestConfigHolder(unittest.TestCase):
    def test_returns_injected_config(self):
        class Holder(ConfigHolder):
            def __init__(self, config=None):
                self._config = config

        injected = AppConfig.from_settings().with_overrides(retry={"attempts": 11})
        with patch.object(Settings, "RETRY_ATTEMPTS", 3):
            self.assertIs(Holder(injected).config, injected)
            self.assertEqual(Holder(injected).config.retry.attempts, 11)

    def test_without_injection_reads_settings_at_access_time(self):
        """沒注入時要即時讀 Settings：既有測試在建構物件之後才 patch Settings。"""
        class Holder(ConfigHolder):
            def __init__(self, config=None):
                self._config = config

        holder = Holder()
        with patch.object(Settings, "RETRY_ATTEMPTS", 7):
            self.assertEqual(holder.config.retry.attempts, 7)
        with patch.object(Settings, "RETRY_ATTEMPTS", 9):
            self.assertEqual(holder.config.retry.attempts, 9)

    def test_works_even_if_init_never_ran(self):
        """測試常用 __new__ 或 MagicMock 繞過 __init__；類別預設值要讓它仍可用。"""
        class Holder(ConfigHolder):
            pass

        self.assertEqual(Holder().config.retry.attempts, Settings.RETRY_ATTEMPTS)


class TestConfigMethodsMatchSettings(unittest.TestCase):
    """AppConfig 的五個方法必須與 Settings 同名方法行為相同。"""

    def test_get_batch_config_all_tiers(self):
        config = AppConfig.from_settings()
        for size in (0, 1, 499, 500, 1999, 2000, 99999):
            with self.subTest(size=size):
                self.assertEqual(config.get_batch_config(size), Settings.get_batch_config(size))

    def test_get_auth_config(self):
        for enable, token in ((False, None), (True, None), (True, "tok")):
            with self.subTest(enable=enable, token=token):
                with patch.object(Settings, "ENABLE_AUTH", enable), \
                     patch.object(Settings, "GEOVISIO_API_TOKEN", token):
                    self.assertEqual(AppConfig.from_settings().get_auth_config(), Settings.get_auth_config())

    def test_get_specified_dates(self):
        for raw in ("", "2026-10-22", "2026-10-23, 2026-10-22,,bad,2026-10-22"):
            with self.subTest(raw=raw):
                with patch.object(Settings, "SPECIFIED_DATES", raw):
                    self.assertEqual(AppConfig.from_settings().get_specified_dates(), Settings.get_specified_dates())
        with patch.object(Settings, "SPECIFIED_DATES", "2026-10-23,2026-10-22"):
            self.assertEqual(
                AppConfig.from_settings().get_specified_dates(),
                [datetime.date(2026, 10, 22), datetime.date(2026, 10, 23)],
            )

    def test_validate(self):
        cases = [
            {},
            {"TMS_GEOVISIO_URL": ""},
            {"CSV_FOLDER_PATH": "", "CSV_FILE_PATH": ""},
            {"PIPELINE_MODE": "upload", "IMAGE_BASE_PATH": ""},
            {"PIPELINE_MODE": "backfill", "DATABASE_URL": ""},
            {"ENABLE_AUTH": True, "GEOVISIO_API_TOKEN": None},
            {"DEFAULT_VISIBILITY": "nobody"},
            {"UPLOAD_SET_POLL_MIN_SECONDS": 0},
            {"UPLOAD_SET_POLL_SECONDS_PER_PHOTO": -1.0},
        ]
        base = dict(
            TMS_GEOVISIO_URL="http://x:3000", CSV_FOLDER_PATH="/in", CSV_FILE_PATH="", IMAGE_BASE_PATH="/img",
            DATABASE_URL="postgresql://u:p@h/db", PIPELINE_MODE="upload", ENABLE_AUTH=False,
            GEOVISIO_API_TOKEN=None, DEFAULT_VISIBILITY="anyone", UPLOAD_SET_POLL_MIN_SECONDS=600,
            UPLOAD_SET_POLL_SECONDS_PER_PHOTO=2.0,
        )
        for override in cases:
            with self.subTest(override=override):
                values = {**base, **override}
                patches = [patch.object(Settings, k, v) for k, v in values.items()]
                for p in patches:
                    p.start()
                try:
                    expected = Settings.validate()
                    actual = AppConfig.from_settings().validate()
                finally:
                    for p in patches:
                        p.stop()
                self.assertEqual(actual, expected)

    def test_get_csv_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            (folder / "b.csv").write_text("x", encoding="utf-8")
            (folder / "a.CSV").write_text("x", encoding="utf-8")
            (folder / "c.jsonl").write_text("x", encoding="utf-8")
            single = folder / "single.dat"
            single.write_text("x", encoding="utf-8")
            scenarios = [
                {"CSV_FOLDER_PATH": str(folder), "CSV_FILE_PATH": ""},
                {"CSV_FOLDER_PATH": "", "CSV_FILE_PATH": str(single)},
                {"CSV_FOLDER_PATH": "", "CSV_FILE_PATH": str(folder / "missing.csv")},
                {"CSV_FOLDER_PATH": str(folder / "nope"), "CSV_FILE_PATH": ""},
                {"CSV_FOLDER_PATH": "", "CSV_FILE_PATH": ""},
            ]
            for values in scenarios:
                for extensions in ((".csv",), (".jsonl", ".json")):
                    with self.subTest(values=values, extensions=extensions):
                        with patch.object(Settings, "CSV_FOLDER_PATH", values["CSV_FOLDER_PATH"]), \
                             patch.object(Settings, "CSV_FILE_PATH", values["CSV_FILE_PATH"]):
                            self.assertEqual(
                                AppConfig.from_settings().get_csv_files(extensions),
                                Settings.get_csv_files(extensions),
                            )


if __name__ == "__main__":
    unittest.main()
