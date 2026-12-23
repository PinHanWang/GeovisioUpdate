"""批次預檢的測試。"""

from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from pathlib import Path

from src.service.batches import collect_data_files, extract_keynames, scan_images, summarize_batch, validate_batch
from src.service.errors import FILES_CHANGING, VALIDATION_ERROR, WRONG_FILE_TYPE
from src.service.volume import ResolvedBatch


def _jsonl(path: Path, keynames: list[str]) -> None:
    path.write_text("\n".join(json.dumps({"keyname": k}) for k in keynames) + "\n", encoding="utf-8")


def _images(folder: Path, keynames: list[str]) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    for name in keynames:
        (folder / f"{name}.jpg").write_bytes(b"\xff\xd8\xff\xd9")


class BatchTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def batch(self, kind: str, input_path: Path, images: Path | None) -> ResolvedBatch:
        return ResolvedBatch(kind=kind, batch="b", input_path=input_path, images_dir=images)

    def run_validate(self, resolved: ResolvedBatch, **kwargs):
        return asyncio.run(validate_batch(resolved, **kwargs))

    def codes(self, items: list[dict]) -> list[str]:
        return [i["code"] for i in items]


class TestPreflight(BatchTestCase):
    def test_complete_standard_batch_passes(self):
        folder = self.root / "in"
        folder.mkdir()
        _jsonl(folder / "a.jsonl", ["k1", "k2"])
        _images(self.root / "img", ["k1", "k2"])
        report = self.run_validate(self.batch("standard", folder, self.root / "img"))
        self.assertTrue(report.ok, report.errors)
        self.assertEqual((report.record_count, report.image_count, report.input_files), (2, 2, ["a.jsonl"]))

    def test_missing_images_are_listed(self):
        file = self.root / "a.jsonl"
        _jsonl(file, ["k1", "k2", "k3"])
        _images(self.root / "img", ["k1"])
        report = self.run_validate(self.batch("standard", file, self.root / "img"))
        self.assertFalse(report.ok)
        self.assertEqual(report.missing_images, ["k2", "k3"])
        self.assertEqual(report.errors[0]["count"], 2)

    def test_wrong_file_type_names_the_file(self):
        folder = self.root / "in"
        folder.mkdir()
        (folder / "good.csv").write_text("KeyName\nk1\n", encoding="utf-8")
        _jsonl(folder / "oops.jsonl", ["k1"])
        _images(self.root / "img", ["k1"])
        report = self.run_validate(self.batch("tms", folder, self.root / "img"))
        self.assertFalse(report.ok)
        wrong = [e for e in report.errors if e["code"] == WRONG_FILE_TYPE]
        self.assertEqual([e["file"] for e in wrong], ["oops.jsonl"])

    def test_no_usable_data_file(self):
        folder = self.root / "in"
        folder.mkdir()
        (folder / "readme.txt").write_text("x", encoding="utf-8")
        report = self.run_validate(self.batch("standard", folder, None))
        self.assertEqual(self.codes(report.errors), [VALIDATION_ERROR])

    def test_subfolder_in_images_is_a_warning_not_an_error(self):
        file = self.root / "a.jsonl"
        _jsonl(file, ["k1"])
        _images(self.root / "img", ["k1"])
        (self.root / "img" / "nested").mkdir()
        report = self.run_validate(self.batch("standard", file, self.root / "img"))
        self.assertTrue(report.ok)
        self.assertEqual(self.codes(report.warnings), ["SUBDIRECTORY_IGNORED"])
        self.assertEqual(report.warnings[0]["folders"], ["nested"])

    def test_unparseable_input_is_reported_with_file_name(self):
        file = self.root / "bad.jsonl"
        file.write_text("not json\n", encoding="utf-8")
        _images(self.root / "img", [])
        report = self.run_validate(self.batch("standard", file, self.root / "img"))
        self.assertFalse(report.ok)
        self.assertEqual(report.errors[0]["file"], "bad.jsonl")

    def test_tms_csv_utf8_and_big5(self):
        for name, encoding in (("u.csv", "utf-8-sig"), ("b.csv", "cp950")):
            with self.subTest(encoding=encoding):
                file = self.root / name
                file.write_bytes("KeyName,label\nk1,標線人行道\nk1,標線停止線\nk2,x\n".encode(encoding))
                _images(self.root / f"img_{name}", ["k1", "k2"])
                report = self.run_validate(self.batch("tms", file, self.root / f"img_{name}"))
                self.assertTrue(report.ok, report.errors)
                self.assertEqual(report.record_count, 3)  # 交工 CSV 一個框一列，keyname 會重複
                self.assertEqual(report.image_count, 2)

    def test_tms_csv_without_keyname_column(self):
        file = self.root / "x.csv"
        file.write_text("a,b\n1,2\n", encoding="utf-8")
        report = self.run_validate(self.batch("tms", file, None))
        self.assertFalse(report.ok)

    def test_images_not_checked_when_images_dir_is_none(self):
        file = self.root / "a.jsonl"
        _jsonl(file, ["k1"])
        report = self.run_validate(self.batch("standard", file, None))
        self.assertTrue(report.ok)
        self.assertIsNone(report.image_count)

    def test_files_still_changing_are_detected(self):
        file = self.root / "a.jsonl"
        _jsonl(file, ["k1"])
        _images(self.root / "img", ["k1"])

        async def grow_later():
            await asyncio.sleep(0.05)
            with file.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps({"keyname": "k1"}) + "\n")

        async def scenario():
            return await asyncio.gather(
                validate_batch(self.batch("standard", file, self.root / "img"), stable_seconds=0.2),
                grow_later(),
            )

        report, _ = asyncio.run(scenario())
        self.assertIn(FILES_CHANGING, self.codes(report.errors))

    def test_new_image_appearing_during_the_check_is_detected(self):
        """複製中的資料夾會出現新檔案：影像數量與資料夾修改時間改變。"""
        file = self.root / "a.jsonl"
        _jsonl(file, ["k1"])
        _images(self.root / "img", ["k1"])

        async def add_image_later():
            await asyncio.sleep(0.05)
            (self.root / "img" / "k2.jpg").write_bytes(b"\xff\xd8\xff\xd9")

        async def scenario():
            return await asyncio.gather(
                validate_batch(self.batch("standard", file, self.root / "img"), stable_seconds=0.3),
                add_image_later(),
            )

        report, _ = asyncio.run(scenario())
        self.assertIn(FILES_CHANGING, self.codes(report.errors))

    def test_stable_files_pass_the_stability_check(self):
        file = self.root / "a.jsonl"
        _jsonl(file, ["k1"])
        _images(self.root / "img", ["k1"])
        report = self.run_validate(self.batch("standard", file, self.root / "img"), stable_seconds=0.05)
        self.assertTrue(report.ok, report.errors)

    def test_report_to_dict_has_no_paths_leaking_secrets(self):
        file = self.root / "a.jsonl"
        _jsonl(file, ["k1"])
        data = self.run_validate(self.batch("standard", file, None)).to_dict()
        self.assertEqual(set(data), {"ok", "errors", "warnings", "input_files", "record_count", "image_count", "missing_images"})


class TestHelpers(BatchTestCase):
    def test_scan_images_returns_only_jpegs_and_subfolders(self):
        folder = self.root / "img"
        (folder / "sub").mkdir(parents=True)
        for name in ("b.JPG", "a.jpg", "c.jpeg", "d.png", "e.txt"):
            (folder / name).write_bytes(b"x")
        images, subdirs = scan_images(folder)
        self.assertEqual((images, subdirs), (["a.jpg", "b.JPG", "c.jpeg"], ["sub"]))

    def test_summary_measures_image_bytes_only_when_detailed(self):
        from src.service.volume import VolumeLayout

        volume = VolumeLayout(self.root)
        (self.root / "input" / "standard" / "b1").mkdir(parents=True)
        (self.root / "input" / "standard" / "b1" / "a.jsonl").write_bytes(b'{"keyname": "k1"}\n')
        _images(self.root / "images" / "standard" / "b1", ["k1", "k2"])
        quick = summarize_batch(volume, "standard", "b1")
        full = summarize_batch(volume, "standard", "b1", detailed=True)
        self.assertEqual((quick["image_count"], quick["input_size_bytes"]), (2, 18))
        self.assertNotIn("images_size_bytes", quick)
        self.assertEqual(full["images_size_bytes"], 8)

    def test_collect_data_files_is_not_recursive_and_ignores_other_extensions(self):
        folder = self.root / "in"
        (folder / "sub").mkdir(parents=True)
        (folder / "a.csv").write_text("x", encoding="utf-8")
        (folder / "b.json").write_text("[]", encoding="utf-8")
        (folder / "c.txt").write_text("x", encoding="utf-8")
        (folder / "sub" / "d.csv").write_text("x", encoding="utf-8")
        right, wrong = collect_data_files(self.batch("tms", folder, None))
        self.assertEqual([p.name for p in right], ["a.csv"])
        self.assertEqual([p.name for p in wrong], ["b.json"])

    def test_extract_keynames_from_json_list_and_records_object(self):
        a = self.root / "a.json"
        a.write_text(json.dumps([{"keyname": "k1"}]), encoding="utf-8")
        b = self.root / "b.json"
        b.write_text(json.dumps({"records": [{"keyname": "k2"}]}), encoding="utf-8")
        keynames, failures = extract_keynames("standard", [a, b])
        self.assertEqual((keynames, failures), (["k1", "k2"], []))


if __name__ == "__main__":
    unittest.main()
