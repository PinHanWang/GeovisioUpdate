"""注入驗證：有注入 AppConfig 時，整條平面路徑以注入值為準，完全不看 Settings。

用「兩個方向」證明：Settings 說 A、注入說 B，實際行為必須是 B。
"""

from __future__ import annotations

import json
import unittest
from pathlib import Path

from golden_support import run_flat_scenario

GOLDEN_DIR = Path(__file__).parent / "golden"


def _golden(name: str) -> dict:
    return json.loads((GOLDEN_DIR / f"{name}.json").read_text(encoding="utf-8"))


class TestFlatConfigInjection(unittest.IsolatedAsyncioTestCase):
    async def test_injection_turns_upload_set_on_while_settings_says_off(self):
        """Settings 的 USE_UPLOAD_SET_API=False（標準上傳情境），注入 True → 請求序列等同 UploadSet 黃金檔。"""
        actual = await run_flat_scenario(
            "standard_upload", config_overrides={"features": {"use_upload_set_api": True}}
        )
        self.assertEqual(actual, _golden("standard_uploadset"))

    async def test_injection_turns_upload_set_off_while_settings_says_on(self):
        """Settings 的 USE_UPLOAD_SET_API=True（UploadSet 情境），注入 False → 請求序列等同標準上傳黃金檔。"""
        actual = await run_flat_scenario(
            "standard_uploadset", config_overrides={"features": {"use_upload_set_api": False}}
        )
        self.assertEqual(actual, _golden("standard_upload"))

    async def test_empty_injection_equals_no_injection(self):
        """注入一份和 Settings 完全相同的設定，結果與不注入相同。"""
        for scenario in ("standard_upload", "standard_backfill", "tms_upload"):
            with self.subTest(scenario=scenario):
                self.assertEqual(
                    await run_flat_scenario(scenario, config_overrides={}),
                    _golden(scenario),
                )


if __name__ == "__main__":
    unittest.main()
