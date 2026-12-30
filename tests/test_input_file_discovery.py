"""
輸入檔案探索測試

驗證 `Settings.get_csv_files` 依 Adapter 宣告的副檔名掃描資料夾：
- 預設仍只抓 `.csv`（向下相容，交工案不受影響）
- 標準格式 Adapter 掃描 `.jsonl`、`.json`
- 單檔模式（`CSV_FILE_PATH`）不限副檔名
- 管線把 Adapter 宣告的副檔名傳給檔案探索
"""

import contextlib
import io
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from src.adapters.base_adapter import BaseUploadAdapter
from src.adapters.standard_adapter import StandardSchemaAdapter
from src.adapters.tms_csv_adapter import TmsLegacyCsvAdapter
from src.config.app_config import AppConfig
from src.config.settings import Settings
from src.upload_pipeline import GeoVisioUploadPipeline


def _touch(folder: Path, *names: str) -> None:
    for name in names:
        (folder / name).write_text("x", encoding="utf-8")


class TestGetCsvFilesByExtension(unittest.TestCase):
    """資料夾掃描依副檔名過濾"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.folder = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)

    def _scan(self, **kwargs):
        with mock.patch.object(Settings, "CSV_FOLDER_PATH", str(self.folder)), \
                mock.patch.object(Settings, "CSV_FILE_PATH", ""):
            return Settings.get_csv_files(**kwargs)

    def test_default_scans_only_csv_for_backward_compatibility(self):
        _touch(self.folder, "a.csv", "b.jsonl", "c.json", "d.txt")
        self.assertEqual([p.name for p in self._scan()], ["a.csv"])

    def test_standard_extensions_pick_jsonl_and_json_sorted_by_name(self):
        _touch(self.folder, "z.jsonl", "a.json", "m.csv", "k.txt")
        found = self._scan(extensions=(".jsonl", ".json"))
        self.assertEqual([p.name for p in found], ["a.json", "z.jsonl"])

    def test_extension_match_is_case_insensitive(self):
        _touch(self.folder, "A.CSV", "b.JsonL")
        self.assertEqual([p.name for p in self._scan()], ["A.CSV"])
        self.assertEqual([p.name for p in self._scan(extensions=(".jsonl",))], ["b.JsonL"])

    def test_ignores_subfolders_and_directories_named_like_files(self):
        (self.folder / "fake.csv").mkdir()
        sub = self.folder / "sub"
        sub.mkdir()
        _touch(sub, "inner.csv")
        _touch(self.folder, "real.csv")
        self.assertEqual([p.name for p in self._scan()], ["real.csv"])

    def test_empty_result_warns_with_extensions(self):
        _touch(self.folder, "a.txt")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            found = self._scan(extensions=(".jsonl", ".json"))
        self.assertEqual(found, [])
        self.assertIn(".jsonl", buf.getvalue())

    def test_missing_folder_returns_empty(self):
        missing = self.folder / "no_such_folder"
        with mock.patch.object(Settings, "CSV_FOLDER_PATH", str(missing)), \
                mock.patch.object(Settings, "CSV_FILE_PATH", ""), \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(Settings.get_csv_files(), [])

    def test_single_file_mode_accepts_any_extension(self):
        target = self.folder / "ai_output.jsonl"
        _touch(self.folder, "ai_output.jsonl")
        with mock.patch.object(Settings, "CSV_FOLDER_PATH", ""), \
                mock.patch.object(Settings, "CSV_FILE_PATH", str(target)):
            self.assertEqual(Settings.get_csv_files(), [target])
            self.assertEqual(Settings.get_csv_files(extensions=(".jsonl",)), [target])


class TestAdapterDeclaredExtensions(unittest.TestCase):
    """每個 Adapter 宣告自己能處理的副檔名"""

    def test_base_default_is_csv(self):
        self.assertEqual(BaseUploadAdapter.input_extensions, (".csv",))

    def test_tms_adapter_reads_csv(self):
        self.assertEqual(TmsLegacyCsvAdapter.input_extensions, (".csv",))

    def test_standard_adapter_reads_jsonl_and_json(self):
        self.assertEqual(StandardSchemaAdapter.input_extensions, (".jsonl", ".json"))


class TestPipelinePassesAdapterExtensions(unittest.IsolatedAsyncioTestCase):
    """管線把 Adapter 宣告的副檔名交給檔案探索"""

    async def _run_with(self, adapter_name: str):
        pipeline = GeoVisioUploadPipeline(adapter_name=adapter_name)
        with mock.patch.object(GeoVisioUploadPipeline, "validate_env"), \
                mock.patch.object(GeoVisioUploadPipeline, "initialize_modules", new=mock.AsyncMock()), \
                mock.patch.object(GeoVisioUploadPipeline, "_finalize", new=mock.AsyncMock()), \
                mock.patch.object(AppConfig, "get_csv_files", return_value=[]) as scan:
            await pipeline.run()
        return scan

    async def test_standard_adapter_scans_jsonl_and_json(self):
        scan = await self._run_with("standard")
        scan.assert_called_once()
        self.assertEqual(tuple(scan.call_args.kwargs["extensions"]), (".jsonl", ".json"))

    async def test_tms_adapter_scans_csv(self):
        scan = await self._run_with("tms_csv")
        scan.assert_called_once()
        self.assertEqual(tuple(scan.call_args.kwargs["extensions"]), (".csv",))


if __name__ == "__main__":
    unittest.main()
