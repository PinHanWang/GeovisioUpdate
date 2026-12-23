"""平面上傳黃金測試：把現行程式實際送出的請求序列與黃金檔逐項比對。

這組測試不證明行為「正確」，只證明重構前後「完全相同」。
需要有意改變行為時，用 `UPDATE_GOLDEN=1` 重新產生黃金檔，並在 commit 說明改變原因。
"""

from __future__ import annotations

import json
import os
import unittest
from pathlib import Path

from golden_support import SCENARIOS, run_flat_scenario

GOLDEN_DIR = Path(__file__).parent / "golden"


class TestFlatGolden(unittest.IsolatedAsyncioTestCase):
    async def _check(self, scenario: str) -> None:
        actual = await run_flat_scenario(scenario)
        path = GOLDEN_DIR / f"{scenario}.json"

        if os.getenv("UPDATE_GOLDEN") == "1":
            GOLDEN_DIR.mkdir(exist_ok=True)
            path.write_text(
                json.dumps(actual, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
                newline="\n",
            )
            self.skipTest(f"已更新黃金檔: {path.name}")

        self.assertTrue(path.exists(), f"缺少黃金檔 {path.name}，請先用 UPDATE_GOLDEN=1 產生")
        expected = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(actual, expected)

    async def test_standard_upload(self):
        await self._check("standard_upload")

    async def test_standard_uploadset(self):
        await self._check("standard_uploadset")

    async def test_standard_backfill(self):
        await self._check("standard_backfill")

    async def test_tms_upload(self):
        await self._check("tms_upload")

    def test_scenarios_are_all_covered(self):
        """情境清單與上面的測試方法一一對應，避免新增情境卻沒測。"""
        covered = {name[len("test_"):] for name in dir(self) if name.startswith("test_") and name[5:] in SCENARIOS}
        self.assertEqual(covered, set(SCENARIOS))


if __name__ == "__main__":
    unittest.main()
