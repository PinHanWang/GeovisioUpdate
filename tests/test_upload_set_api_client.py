"""
UploadSet API 客戶端方法單元測試
"""
import unittest
from unittest.mock import AsyncMock, MagicMock

from src.api.geovisio_api_client import GeoVisioAPIClient


class TestUploadSetAPIClient(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.session = MagicMock()
        self.client = GeoVisioAPIClient(base_url="http://192.168.61.1:3000", session=self.session)
        self.client._request = AsyncMock()

    async def test_create_upload_set_includes_fixed_flags_and_params(self):
        self.client._request.return_value = {"id": "us-123", "title": "Test US"}
        res = await self.client.create_upload_set(
            title="Test US",
            estimated_nb_files=50,
            semantics=[{"key": "test_key", "value": "test_val"}],
            metadata={"tms_first_keyname": "K001"},
            relative_heading=0.0,
            visibility="owner-only",
        )
        self.assertEqual(res["id"], "us-123")
        self.client._request.assert_awaited_once_with(
            "POST",
            "/api/upload_sets",
            json={
                "title": "Test US",
                "no_split": True,
                "no_deduplication": True,
                "estimated_nb_files": 50,
                "semantics": [{"key": "test_key", "value": "test_val"}],
                "metadata": {"tms_first_keyname": "K001"},
                "relative_heading": 0,
                "visibility": "owner-only",
            },
        )

    async def test_get_and_complete_and_list_files(self):
        self.client._request.return_value = {"status": "ok"}

        # get_upload_set
        await self.client.get_upload_set("us-123", quiet=True)
        self.client._request.assert_awaited_with("GET", "/api/upload_sets/us-123", quiet=True)

        # complete_upload_set
        await self.client.complete_upload_set("us-123")
        self.client._request.assert_awaited_with("POST", "/api/upload_sets/us-123/complete")

        # list_upload_set_files
        await self.client.list_upload_set_files("us-123")
        self.client._request.assert_awaited_with("GET", "/api/upload_sets/us-123/files")

    async def test_find_open_upload_set_single_match(self):
        self.client._request.return_value = {
            "upload_sets": [
                {
                    "id": "us-dispatched",
                    "dispatched": True,
                    "metadata": {"tms_first_keyname": "TARGET_K"},
                    "created_at": "2026-10-30T10:00:00Z",
                },
                {
                    "id": "us-open-other",
                    "dispatched": False,
                    "metadata": {"tms_first_keyname": "OTHER_K"},
                    "created_at": "2026-10-30T10:01:00Z",
                },
                {
                    "id": "us-open-target",
                    "dispatched": False,
                    "metadata": {"tms_first_keyname": "TARGET_K"},
                    "created_at": "2026-10-30T10:02:00Z",
                },
            ],
            "links": [],
        }

        found = await self.client.find_open_upload_set("TARGET_K")
        self.assertIsNotNone(found)
        self.assertEqual(found["id"], "us-open-target")

    async def test_find_open_upload_set_multiple_matches_picks_newest_with_warning(self):
        self.client._request.return_value = {
            "upload_sets": [
                {
                    "id": "us-old",
                    "dispatched": False,
                    "metadata": {"tms_first_keyname": "TARGET_K"},
                    "created_at": "2026-10-30T10:00:00Z",
                },
                {
                    "id": "us-newest",
                    "dispatched": False,
                    "metadata": {"tms_first_keyname": "TARGET_K"},
                    "created_at": "2026-10-30T10:05:00Z",
                },
            ],
            "links": [],
        }

        with self.assertLogs("src.api.geovisio_api_client", level="WARNING") as cm:
            found = await self.client.find_open_upload_set("TARGET_K")

        self.assertIsNotNone(found)
        self.assertEqual(found["id"], "us-newest")
        self.assertTrue(any("找到 2 筆未派送 UploadSet" in msg for msg in cm.output))

    async def test_find_open_upload_set_pagination(self):
        # 模擬兩頁：第 1 頁沒有，第 2 頁有匹配
        page1 = {
            "upload_sets": [
                {"id": "us-1", "dispatched": False, "metadata": {"tms_first_keyname": "K1"}},
            ],
            "links": [{"rel": "next", "href": "http://192.168.61.1:3000/api/users/me/upload_sets?page=2"}],
        }
        page2 = {
            "upload_sets": [
                {"id": "us-2", "dispatched": False, "metadata": {"tms_first_keyname": "TARGET_K"}},
            ],
            "links": [],
        }
        self.client._request.side_effect = [page1, page2]

        found = await self.client.find_open_upload_set("TARGET_K")
        self.assertIsNotNone(found)
        self.assertEqual(found["id"], "us-2")
        self.assertEqual(self.client._request.await_count, 2)
