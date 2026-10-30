"""
P1 舊 bug 迴歸與分頁單元測試
"""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pandas as pd

from src.adapters.tms_csv_adapter import TmsLegacyCsvAdapter
from src.api.geovisio_api_client import GeoVisioAPIClient
from src.api.image_uploader import ImageUploader
from src.models.schema import StandardImageRecord
from src.preprocessing.gps_preprocessor import GPSDataPreprocessor


class TestCollectionsPagination(unittest.IsolatedAsyncioTestCase):
    """驗證 get_all_collections 跟隨 STAC links (rel='next') 分頁、去重、頁數上限與快取行為"""

    def _make_three_pages(self) -> list[dict]:
        return [
            {
                "collections": [
                    {"id": "col-1", "title": "2025-05-01 - Sequence ID: 1"},
                    {"id": "col-2", "title": "2025-05-01 - Sequence ID: 2"},
                ],
                "links": [
                    {
                        "rel": "self",
                        "href": "https://192.168.61.1:5000/api/collections",
                    },
                    {
                        "rel": "next",
                        "href": "https://192.168.61.1:5000/api/collections?limit=2&sortby=%2Bcreated,%2Bid&page=cursor_page_2",
                    },
                ],
            },
            {
                "collections": [
                    # 故意包含重複的 col-2 以驗證依 id 去重
                    {"id": "col-2", "title": "2025-05-01 - Sequence ID: 2 (duplicate)"},
                    {"id": "col-3", "title": "2025-05-02 - Sequence ID: 3"},
                ],
                "links": [
                    {
                        "rel": "next",
                        "href": "https://192.168.61.1:5000/api/collections?limit=2&sortby=%2Bcreated,%2Bid&page=cursor_page_3",
                    },
                ],
            },
            {
                "collections": [
                    {"id": "col-4", "title": "2025-05-03 - Sequence ID: 4"},
                ],
                "links": [
                    {
                        "rel": "self",
                        "href": "https://192.168.61.1:5000/api/collections?limit=2&page=cursor_page_3",
                    }
                ],
            },
        ]

    async def test_get_all_collections_merges_three_pages_deduplicates_and_caches(self):
        session = MagicMock()
        client = GeoVisioAPIClient(base_url="http://192.168.61.1:5000", session=session)
        client._save_json_output = AsyncMock()
        pages = self._make_three_pages()
        client._request = AsyncMock(side_effect=pages)

        result = await client.get_all_collections(use_cache=True)

        self.assertIsNotNone(result)
        self.assertEqual(client._request.await_count, 3)
        ids = [c["id"] for c in result["collections"]]
        self.assertEqual(ids, ["col-1", "col-2", "col-3", "col-4"])

        # 第二次呼叫 use_cache=True 不應再發送任何 _request
        cached_result = await client.get_all_collections(use_cache=True)
        self.assertIs(cached_result, result)
        self.assertEqual(client._request.await_count, 3)

        # find_collection_by_sequence 能找到位於第 3 頁的 col-4
        found = await client.find_collection_by_sequence("4", "2025-05-03")
        self.assertIsNotNone(found)
        self.assertEqual(found["id"], "col-4")
        self.assertEqual(client._request.await_count, 3)

    async def test_get_all_collections_respects_max_pages_limit(self):
        session = MagicMock()
        client = GeoVisioAPIClient(base_url="http://192.168.61.1:5000", session=session)
        client._save_json_output = AsyncMock()
        pages = self._make_three_pages()
        client._request = AsyncMock(side_effect=pages)

        with self.assertLogs("src.api.geovisio_api_client", level="WARNING") as cm:
            result = await client.get_all_collections(use_cache=False, max_pages=2)

        self.assertIsNotNone(result)
        self.assertEqual(client._request.await_count, 2)
        ids = [c["id"] for c in result["collections"]]
        self.assertEqual(ids, ["col-1", "col-2", "col-3"])
        self.assertTrue(any("已達最大頁數上限" in msg for msg in cm.output))

    async def test_get_all_collections_failure_on_page_two_does_not_cache_partial_result(self):
        session = MagicMock()
        client = GeoVisioAPIClient(base_url="http://192.168.61.1:5000", session=session)
        client._save_json_output = AsyncMock()
        pages = self._make_three_pages()
        # 第 1 頁成功，第 2 頁回 None (模擬中途失敗)
        client._request = AsyncMock(side_effect=[pages[0], None])

        with self.assertLogs("src.api.geovisio_api_client", level="WARNING") as cm:
            result = await client.get_all_collections(use_cache=True)

        self.assertIsNotNone(result)
        self.assertEqual(len(result["collections"]), 2)
        self.assertTrue(any("請求失敗，結果不完整且不寫入快取" in msg for msg in cm.output))
        # 關鍵驗證：不快取不完整結果
        self.assertIsNone(client._collections_cache)


class TestLegacyRegressions(unittest.TestCase):
    """驗證 architecture_overview.md 第 6 節列出的舊 bug 迴歸測試"""

    def test_encoding_cp950_and_utf8_chinese_labels_without_corruption(self):
        """1. 編碼：確認 CP950 與 UTF-8 的中文 label 皆無亂碼 (無 '')"""
        csv_text = (
            "KeyName,GPS_X,GPS_Y,label\n"
            "20250519083559000_A,121.5170,25.0478,標線人行道\n"
            "20250519083600000_A,121.5171,25.0479,行人穿越道\n"
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            cp950_path = Path(tmpdir) / "sample_cp950.csv"
            utf8_path = Path(tmpdir) / "sample_utf8.csv"
            cp950_path.write_bytes(csv_text.encode("cp950"))
            utf8_path.write_bytes(csv_text.encode("utf-8"))

            df_cp950 = GPSDataPreprocessor._read_csv_auto_encoding(cp950_path)
            df_utf8 = GPSDataPreprocessor._read_csv_auto_encoding(utf8_path)

        for df in (df_cp950, df_utf8):
            labels = list(df["label"])
            self.assertEqual(labels, ["標線人行道", "行人穿越道"])
            for label in labels:
                self.assertNotIn("\ufffd", label)

    def test_missing_optional_speed_and_url_columns(self):
        """2. 選填欄位：缺少 speed 與 url 欄位時不拋出 KeyError，缺值為 None"""
        df = pd.DataFrame(
            [
                {
                    "KeyName": "20250519083559000_A",
                    "GPSTime": "2025-05-19T08:35:59.000",
                    "GPS_X": 121.5170,
                    "GPS_Y": 25.0478,
                    "group_id": 0,
                }
            ]
        )
        row = df.iloc[0]
        record = StandardImageRecord.from_row(row, seq=1)
        self.assertIsNone(record.speed)
        self.assertIsNone(record.img_url)

        adapter = TmsLegacyCsvAdapter(project_name="TestProj", vehicle_type="CAR")
        date_batches = adapter.build_date_sequence_batches(df, Path("subproj_test.csv"))
        self.assertEqual(len(date_batches), 1)
        _, seq_batches = date_batches[0]
        self.assertEqual(len(seq_batches), 1)
        batch_rec = seq_batches[0].records[0]
        self.assertIsNone(batch_rec.speed)
        self.assertIsNone(batch_rec.img_url)

    def test_sequence_position_is_one_based_and_continuous_per_sequence(self):
        """3. position：DataFrame index 不從 0 開始且不連續時，各序列內 position 仍為 1..N 連續"""
        df = pd.DataFrame(
            [
                {
                    "KeyName": "20250519083559000_A",
                    "GPSTime": "2025-05-19T08:35:59.000",
                    "GPS_X": 121.5170,
                    "GPS_Y": 25.0478,
                    "group_id": 10,
                },
                {
                    "KeyName": "20250519083600000_A",
                    "GPSTime": "2025-05-19T08:36:00.000",
                    "GPS_X": 121.5171,
                    "GPS_Y": 25.0479,
                    "group_id": 10,
                },
                {
                    "KeyName": "20250519090000000_A",
                    "GPSTime": "2025-05-19T09:00:00.000",
                    "GPS_X": 121.5200,
                    "GPS_Y": 25.0500,
                    "group_id": 25,
                },
                {
                    "KeyName": "20250519090001000_A",
                    "GPSTime": "2025-05-19T09:00:01.000",
                    "GPS_X": 121.5201,
                    "GPS_Y": 25.0501,
                    "group_id": 25,
                },
                {
                    "KeyName": "20250519090002000_A",
                    "GPSTime": "2025-05-19T09:00:02.000",
                    "GPS_X": 121.5202,
                    "GPS_Y": 25.0502,
                    "group_id": 25,
                },
            ],
            index=[105, 208, 512, 999, 1024],
        )

        adapter = TmsLegacyCsvAdapter(project_name="TestProj", vehicle_type="CAR")
        date_batches = adapter.build_date_sequence_batches(df, Path("subproj_test.csv"))
        self.assertEqual(len(date_batches), 1)
        _, seq_batches = date_batches[0]
        self.assertEqual(len(seq_batches), 2)

        batch_by_id = {b.sequence_id: b for b in seq_batches}
        self.assertEqual([r.seq for r in batch_by_id["10"].records], [1, 2])
        self.assertEqual([r.seq for r in batch_by_id["25"].records], [1, 2, 3])

        # 同時確認直接傳入非連續 index 的單一序列 DataFrame 給 ImageUploader._normalize_to_records 也是 1..N
        seq25_df = df[df["group_id"] == 25]
        norm_records = ImageUploader._normalize_to_records(seq25_df)
        self.assertEqual([r.seq for r in norm_records], [1, 2, 3])


if __name__ == "__main__":
    unittest.main()
