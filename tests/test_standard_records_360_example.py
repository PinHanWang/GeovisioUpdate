"""
360 標準格式範本檔驗證測試（第二批 Task 3 / P4 後半）

驗證 `docs/examples/standard_records_360.jsonl`：
1. 恰有 3 行、僅含標準公定欄位（無額外欄位）、含 `speed` 語意標籤
2. `keyname` 符合 `YYYYMMDDHHMMSSMMM_NNNNNNNNN` 且前 17 碼與 `capture_time` 的 UTC 毫秒一致
3. 直接呼叫 `StandardSchemaAdapter().load_batches(Path)`（清掉 `Settings.IMAGE_BASE_PATH`）能完全通過驗證
"""

import json
import re
import unittest
from pathlib import Path
from unittest.mock import patch

from src.adapters.standard_adapter import StandardSchemaAdapter
from src.config.settings import Settings
from src.video.embed_metadata import build_keyname

_EXAMPLE_360_PATH = Path(__file__).resolve().parent.parent / "docs" / "examples" / "standard_records_360.jsonl"
_ALLOWED_360_FIELDS = {"keyname", "capture_time", "lon", "lat", "heading", "sequence_id", "semantics"}
_KEYNAME_360_RE = re.compile(r"^\d{17}_\d{9}$")


class TestStandardRecords360Example(unittest.TestCase):
    """驗證 docs/examples/standard_records_360.jsonl 符合公定標準並通過 StandardSchemaAdapter"""

    def test_example_360_jsonl_format_and_fields(self):
        self.assertTrue(_EXAMPLE_360_PATH.is_file(), f"找不到範本檔: {_EXAMPLE_360_PATH}")
        lines = [ln.strip() for ln in _EXAMPLE_360_PATH.read_text(encoding="utf-8").splitlines() if ln.strip()]
        self.assertEqual(len(lines), 3)

        for idx, line in enumerate(lines, start=1):
            rec = json.loads(line)
            self.assertEqual(set(rec.keys()), _ALLOWED_360_FIELDS)
            self.assertRegex(rec["keyname"], _KEYNAME_360_RE)
            self.assertEqual(rec["keyname"], build_keyname(rec["capture_time"], idx))
            sem_keys = [s["key"] for s in rec["semantics"]]
            self.assertIn("speed", sem_keys)

    def test_example_360_passes_standard_schema_adapter(self):
        with patch.object(Settings, "IMAGE_BASE_PATH", None):
            result = StandardSchemaAdapter().load_batches(_EXAMPLE_360_PATH)

        total_records = sum(len(b.records) for _, batches in result for b in batches)
        total_sequences = sum(len(batches) for _, batches in result)
        self.assertEqual(total_records, 3)
        self.assertEqual(total_sequences, 1)

        batch = result[0][1][0]
        self.assertEqual(batch.sequence_id, "pano_20260101_080000")
        self.assertEqual(len({r.keyname for r in batch.records}), 3)


if __name__ == "__main__":
    unittest.main()
