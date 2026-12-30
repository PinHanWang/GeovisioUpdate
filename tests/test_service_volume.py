"""volume 結構、路徑安全與批次名稱解析的測試。"""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from src.config.settings import Settings
from src.service.errors import (
    AMBIGUOUS_NAME,
    BATCH_NOT_FOUND,
    PATH_NOT_ALLOWED,
    VALIDATION_ERROR,
    VOLUME_NOT_MOUNTED,
    ServiceError,
)
from src.service.service_config import ServiceConfig
from src.service.volume import KINDS, VolumeLayout


def _make_volume(root: Path) -> VolumeLayout:
    for kind in KINDS:
        (root / "input" / kind).mkdir(parents=True, exist_ok=True)
        (root / "images" / kind).mkdir(parents=True, exist_ok=True)
    return VolumeLayout(root)


def _is_case_sensitive(folder: Path) -> bool:
    probe = folder / "CaseProbe"
    probe.mkdir()
    try:
        return not (folder / "caseprobe").exists()
    finally:
        probe.rmdir()


class VolumeTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.volume = _make_volume(self.root)
        self.case_sensitive = _is_case_sensitive(self.root)

    def tearDown(self):
        self._tmp.cleanup()

    def code_of(self, call, *args, **kwargs) -> str:
        with self.assertRaises(ServiceError) as ctx:
            call(*args, **kwargs)
        return ctx.exception.code


class TestStructure(VolumeTestCase):
    def test_ensure_structure_is_idempotent_and_creates_only_writable_dirs(self):
        self.volume.ensure_structure()
        self.volume.ensure_structure()
        for directory in self.volume.writable_dirs:
            self.assertTrue(directory.is_dir(), directory)
        self.assertEqual(self.volume.pano_state_dir, self.root.resolve() / "state" / "pano")

    def test_expected_structure_reports_existence(self):
        by_path = {e["path"]: e for e in self.volume.expected_structure()}
        self.assertTrue(by_path["input/tms"]["exists"])
        self.assertFalse(by_path["input/tms"]["writable_by_service"])
        self.assertFalse(by_path["state/pano"]["exists"])
        self.assertTrue(by_path["state/pano"]["writable_by_service"])
        self.volume.ensure_structure()
        self.assertTrue({e["path"]: e for e in self.volume.expected_structure()}["state/pano"]["exists"])

    def test_check_mount_refuses_when_not_a_mount_point(self):
        self.assertEqual(self.code_of(self.volume.check_mount), VOLUME_NOT_MOUNTED)
        with patch("src.service.volume.os.path.ismount", return_value=True):
            self.volume.check_mount()

    def test_service_may_write_only_under_state_output_logs(self):
        self.volume.ensure_structure()
        self.volume.assert_writable_path(self.volume.jobs_dir / "x" / "job.json")
        self.volume.assert_writable_path(self.volume.reports_dir / "r.csv")
        self.assertEqual(self.code_of(self.volume.assert_writable_path, self.root / "input" / "tms" / "a.csv"), PATH_NOT_ALLOWED)
        self.assertEqual(self.code_of(self.volume.assert_writable_path, self.root / "images" / "tms" / "a.jpg"), PATH_NOT_ALLOWED)


class TestPathSafety(VolumeTestCase):
    def test_dotdot_is_rejected_even_if_it_stays_inside(self):
        (self.root / "input" / "tms" / "b1").mkdir()
        self.assertEqual(
            self.code_of(self.volume.resolve_path, "input/tms/../tms/b1", self.volume.input_root), PATH_NOT_ALLOWED
        )

    def test_path_outside_allowed_root_is_rejected(self):
        self.assertEqual(self.code_of(self.volume.resolve_path, "images/tms", self.volume.input_root), PATH_NOT_ALLOWED)
        outside = Path(self._tmp.name).parent
        self.assertEqual(self.code_of(self.volume.resolve_path, str(outside), self.volume.input_root), PATH_NOT_ALLOWED)

    def test_symlink_escaping_volume_is_rejected(self):
        with tempfile.TemporaryDirectory() as other:
            link = self.root / "input" / "tms" / "escape"
            try:
                os.symlink(other, link, target_is_directory=True)
            except (OSError, NotImplementedError):
                self.skipTest("此環境無法建立符號連結（Windows 需要開發人員模式或系統管理員權限）")
            self.assertEqual(
                self.code_of(self.volume.resolve_path, "input/tms/escape", self.volume.input_root), PATH_NOT_ALLOWED
            )

    def test_relative_path_is_relative_to_volume_root(self):
        (self.root / "input" / "tms" / "b1").mkdir()
        resolved = self.volume.resolve_path("input/tms/b1", self.volume.input_root)
        self.assertEqual(resolved, (self.root / "input" / "tms" / "b1").resolve())


class TestResolveBatchByName(VolumeTestCase):
    def test_batch_name_resolves_input_folder_and_images_folder(self):
        (self.root / "input" / "standard" / "b1").mkdir()
        (self.root / "images" / "standard" / "b1").mkdir()
        resolved = self.volume.resolve_batch("standard", batch="b1")
        self.assertEqual(resolved.input_path, (self.root / "input" / "standard" / "b1").resolve())
        self.assertEqual(resolved.images_dir, (self.root / "images" / "standard" / "b1").resolve())
        self.assertEqual(resolved.to_dict()["batch"], "b1")

    def test_batch_name_resolves_single_input_file_without_extension(self):
        (self.root / "input" / "tms" / "b2.csv").write_text("KeyName\n", encoding="utf-8")
        (self.root / "images" / "tms" / "b2").mkdir()
        self.assertEqual(
            self.volume.resolve_batch("tms", batch="b2").input_path,
            (self.root / "input" / "tms" / "b2.csv").resolve(),
        )

    def test_extension_must_match_kind(self):
        """交工只收 .csv，所以 input/tms/b3.jsonl 不算候選。"""
        (self.root / "input" / "tms" / "b3.jsonl").write_text("{}", encoding="utf-8")
        (self.root / "images" / "tms" / "b3").mkdir()
        self.assertEqual(self.code_of(self.volume.resolve_batch, "tms", batch="b3"), BATCH_NOT_FOUND)

    def test_case_insensitive_fallback_when_no_exact_match(self):
        (self.root / "input" / "standard" / "Batch").mkdir()
        (self.root / "images" / "standard" / "Batch").mkdir()
        self.assertEqual(self.volume.resolve_batch("standard", batch="batch").input_path.name, "Batch")

    def test_exact_match_beats_case_insensitive_match(self):
        """Linux 容器內 `Batch` 與 `batch` 是兩個資料夾；Windows 主機不分大小寫，無法建立兩者。"""
        if not self.case_sensitive:
            self.skipTest("檔案系統不分大小寫")
        for name in ("Batch", "batch"):
            (self.root / "input" / "standard" / name).mkdir()
        (self.root / "images" / "standard" / "batch").mkdir()
        self.assertEqual(self.volume.resolve_batch("standard", batch="batch").input_path.name, "batch")

    def test_several_case_insensitive_matches_are_ambiguous(self):
        if not self.case_sensitive:
            self.skipTest("檔案系統不分大小寫")
        for name in ("Batch", "BATCH"):
            (self.root / "input" / "standard" / name).mkdir()
        self.assertEqual(self.code_of(self.volume.resolve_batch, "standard", batch="bAtCh"), AMBIGUOUS_NAME)

    def test_same_name_folder_and_file_is_ambiguous(self):
        (self.root / "input" / "standard" / "dup").mkdir()
        (self.root / "input" / "standard" / "dup.jsonl").write_text("{}", encoding="utf-8")
        (self.root / "images" / "standard" / "dup").mkdir()
        with self.assertRaises(ServiceError) as ctx:
            self.volume.resolve_batch("standard", batch="dup")
        self.assertEqual(ctx.exception.code, AMBIGUOUS_NAME)
        self.assertEqual(ctx.exception.http_status, 409)
        self.assertEqual(ctx.exception.details["candidates"], ["dup", "dup.jsonl"])

    def test_file_name_with_extension_is_accepted(self):
        """使用者常直接填完整檔名：b2.csv 與 b2 找到同一個檔案。"""
        (self.root / "input" / "tms" / "b2.csv").write_text("KeyName\n", encoding="utf-8")
        (self.root / "images" / "tms" / "b2").mkdir()
        expected = (self.root / "input" / "tms" / "b2.csv").resolve()
        self.assertEqual(self.volume.resolve_batch("tms", input="b2.csv", images="b2").input_path, expected)
        self.assertEqual(self.volume.resolve_batch("tms", input="b2", images="b2").input_path, expected)

    def test_full_file_name_still_respects_kind_extension(self):
        (self.root / "input" / "tms" / "x.jsonl").write_text("{}", encoding="utf-8")
        self.assertEqual(
            self.code_of(self.volume.resolve_batch, "tms", input="x.jsonl", need_images=False), BATCH_NOT_FOUND
        )

    def test_folder_and_file_with_same_stem_still_ambiguous_for_stem_but_not_for_full_name(self):
        (self.root / "input" / "standard" / "dup").mkdir()
        (self.root / "input" / "standard" / "dup.jsonl").write_text("{}", encoding="utf-8")
        self.assertEqual(
            self.code_of(self.volume.resolve_batch, "standard", input="dup", need_images=False), AMBIGUOUS_NAME
        )
        resolved = self.volume.resolve_batch("standard", input="dup.jsonl", need_images=False)
        self.assertEqual(resolved.input_path.name, "dup.jsonl")

    def test_not_found_lists_available_batches(self):
        (self.root / "input" / "tms" / "real").mkdir()
        with self.assertRaises(ServiceError) as ctx:
            self.volume.resolve_batch("tms", batch="missing")
        self.assertEqual(ctx.exception.code, BATCH_NOT_FOUND)
        self.assertEqual(ctx.exception.http_status, 404)
        self.assertEqual(ctx.exception.details["available"], ["real"])

    def test_kinds_are_isolated_from_each_other(self):
        (self.root / "input" / "tms" / "only_tms").mkdir()
        (self.root / "images" / "tms" / "only_tms").mkdir()
        self.assertEqual(self.code_of(self.volume.resolve_batch, "standard", batch="only_tms"), BATCH_NOT_FOUND)

    def test_input_and_images_can_be_overridden_separately(self):
        (self.root / "input" / "standard" / "data1").mkdir()
        (self.root / "images" / "standard" / "pics9").mkdir()
        resolved = self.volume.resolve_batch("standard", input="data1", images="pics9")
        self.assertIsNone(resolved.batch)
        self.assertEqual(resolved.images_dir.name, "pics9")

    def test_validation_errors(self):
        self.assertEqual(self.code_of(self.volume.resolve_batch, "nope", batch="x"), VALIDATION_ERROR)
        self.assertEqual(self.code_of(self.volume.resolve_batch, "tms"), VALIDATION_ERROR)
        (self.root / "input" / "tms" / "b").mkdir()
        self.assertEqual(self.code_of(self.volume.resolve_batch, "tms", input="b"), VALIDATION_ERROR)

    def test_need_images_false_skips_images(self):
        (self.root / "input" / "tms" / "b").mkdir()
        resolved = self.volume.resolve_batch("tms", batch="b", need_images=False)
        self.assertIsNone(resolved.images_dir)


class TestResolveBatchByPath(VolumeTestCase):
    def test_relative_path_input_and_images(self):
        (self.root / "input" / "tms" / "p1").mkdir()
        (self.root / "images" / "tms" / "p1").mkdir()
        resolved = self.volume.resolve_batch("tms", input="input/tms/p1", images="images/tms/p1")
        self.assertEqual(resolved.input_path.name, "p1")
        self.assertEqual(resolved.images_dir.name, "p1")

    def test_absolute_path_inside_volume(self):
        folder = self.root / "images" / "pano" / "proj"
        folder.mkdir()
        (self.root / "input" / "pano" / "proj.jsonl").write_text("{}", encoding="utf-8")
        resolved = self.volume.resolve_batch(
            "pano", input=str(self.root / "input" / "pano" / "proj.jsonl"), images=str(folder)
        )
        self.assertEqual(resolved.images_dir, folder.resolve())

    def test_path_in_wrong_root_is_rejected(self):
        (self.root / "images" / "tms" / "p").mkdir()
        self.assertEqual(
            self.code_of(self.volume.resolve_batch, "tms", input="images/tms/p", images="images/tms/p"),
            PATH_NOT_ALLOWED,
        )

    def test_relative_path_may_start_from_the_kind_folder(self):
        """`b1/sub` 等同 `input/tms/b1/sub`；影像同理。"""
        (self.root / "input" / "tms" / "b1" / "sub").mkdir(parents=True)
        (self.root / "images" / "tms" / "b1" / "sub").mkdir(parents=True)
        resolved = self.volume.resolve_batch("tms", input="b1/sub", images="b1/sub")
        self.assertEqual(resolved.input_path, (self.root / "input" / "tms" / "b1" / "sub").resolve())
        self.assertEqual(resolved.images_dir, (self.root / "images" / "tms" / "b1" / "sub").resolve())

    def test_volume_relative_path_wins_when_both_forms_exist(self):
        (self.root / "input" / "tms" / "input" / "tms" / "odd").mkdir(parents=True)
        (self.root / "input" / "tms" / "odd").mkdir()
        resolved = self.volume.resolve_batch("tms", input="input/tms/odd", need_images=False)
        self.assertEqual(resolved.input_path, (self.root / "input" / "tms" / "odd").resolve())

    def test_kind_relative_form_still_cannot_escape(self):
        self.assertEqual(
            self.code_of(self.volume.resolve_batch, "tms", input="b1/../../../etc", need_images=False), PATH_NOT_ALLOWED
        )

    def test_not_found_path_lists_available_batches(self):
        (self.root / "input" / "tms" / "real").mkdir()
        with self.assertRaises(ServiceError) as ctx:
            self.volume.resolve_batch("tms", input="nope/sub", need_images=False)
        self.assertEqual(ctx.exception.code, BATCH_NOT_FOUND)
        self.assertEqual(ctx.exception.details["available"], ["real"])

    def test_missing_path_is_not_found(self):
        self.assertEqual(
            self.code_of(self.volume.resolve_batch, "tms", input="input/tms/none", need_images=False),
            BATCH_NOT_FOUND,
        )


class TestServiceConfig(unittest.TestCase):
    def test_from_settings_reads_current_values_without_caching(self):
        with patch.object(Settings, "SERVICE_VOLUME_DIR", "/data/v"), \
             patch.object(Settings, "SERVICE_API_KEY", "k"), \
             patch.object(Settings, "SERVICE_WRITE_CONCURRENCY", 3):
            first = ServiceConfig.from_settings()
        with patch.object(Settings, "SERVICE_WRITE_CONCURRENCY", 4):
            second = ServiceConfig.from_settings()
        self.assertEqual((first.volume_dir, first.api_key, first.write_concurrency), (Path("/data/v"), "k", 3))
        self.assertEqual(second.write_concurrency, 4)

    def test_problems_lists_every_issue(self):
        good = ServiceConfig(volume_dir=Path("/v"), api_key="k")
        self.assertEqual(good.problems(), [])
        bad = ServiceConfig(volume_dir=Path("/v"), api_key=" ", write_concurrency=0, read_concurrency=0, stable_seconds=-1)
        self.assertEqual(len(bad.problems()), 4)
        self.assertEqual(len(ServiceConfig(volume_dir=Path("/v"), api_key="k", port=0).problems()), 1)


if __name__ == "__main__":
    unittest.main()
