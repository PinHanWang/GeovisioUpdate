"""
P1 舊 bug 迴歸與分頁單元測試
"""

import unittest
from unittest.mock import AsyncMock, MagicMock

from src.api.geovisio_api_client import GeoVisioAPIClient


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


if __name__ == "__main__":
    unittest.main()
