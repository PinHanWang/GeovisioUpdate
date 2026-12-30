"""360 上傳黃金測試：現行程式實際送出的呼叫與黃金檔逐項比對。

只證明重構前後「完全相同」，不證明行為正確。需要有意改變行為時用 `UPDATE_GOLDEN=1`
重新產生，並在 commit 說明原因。
"""

from __future__ import annotations

import json
import os
import unittest
from pathlib import Path

from pano_golden_support import run_pano_upload

GOLDEN_PATH = Path(__file__).parent / "golden" / "pano_upload.json"


class TestPanoGolden(unittest.TestCase):
    def test_live_upload_call_sequence(self):
        actual = run_pano_upload()

        if os.getenv("UPDATE_GOLDEN") == "1":
            GOLDEN_PATH.parent.mkdir(exist_ok=True)
            GOLDEN_PATH.write_text(
                json.dumps(actual, ensure_ascii=False, indent=2, default=str) + "\n",
                encoding="utf-8",
                newline="\n",
            )
            self.skipTest("已更新黃金檔")

        self.assertTrue(GOLDEN_PATH.exists(), "缺少黃金檔，請先用 UPDATE_GOLDEN=1 產生")
        expected = json.loads(GOLDEN_PATH.read_text(encoding="utf-8"))
        self.assertEqual(json.loads(json.dumps(actual, default=str)), expected)

    def test_run_twice_gives_identical_result(self):
        """記錄必須是確定性的，否則黃金檔會間歇失敗。"""
        self.assertEqual(
            json.dumps(run_pano_upload(), sort_keys=True, default=str),
            json.dumps(run_pano_upload(), sort_keys=True, default=str),
        )


if __name__ == "__main__":
    unittest.main()
