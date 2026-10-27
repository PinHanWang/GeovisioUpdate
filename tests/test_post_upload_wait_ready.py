"""
上傳後寫入照片屬性：等待照片處理完成

背景：GeoVisio 2.9.0 對「處理中」(geovisio:status = waiting-for-process) 的照片，
拒絕任何 `PATCH /api/collections/{c}/items/{i}`（HTTP 400，訊息提到 visibility）。
上傳程式在照片上傳完立刻寫屬性，於是整批屬性寫入失敗，而且失敗結果被丟棄，
程式仍回報「成功」。

修正：
  1. 寫屬性前先輪詢照片狀態，等到 ready 才寫（只在上傳路徑；回填的照片早已 ready，不必多送請求）
  2. 等不到 ready（逾時或 broken）時不寫、記錄為屬性寫入失敗，不再悄悄吞掉
"""

import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from src.api.geovisio_api_client import GeoVisioAPIClient
from src.api.image_uploader import ImageUploader
from src.config.settings import Settings
from src.models.schema import SemanticTag, StandardImageRecord


def _item(status):
    return {"properties": {"geovisio:status": status}}


def _client() -> GeoVisioAPIClient:
    return GeoVisioAPIClient("http://x", MagicMock(), dry_run=False)


class TestWaitItemReady(unittest.IsolatedAsyncioTestCase):
    async def test_returns_true_once_ready_after_processing(self):
        client = _client()
        client._request = AsyncMock(side_effect=[_item("waiting-for-process"), _item("preparing"), _item("ready")])
        ok = await client.wait_item_ready("c", "i", timeout=5, initial_wait=0.01, max_wait=0.02)
        self.assertTrue(ok)
        self.assertEqual(client._request.await_count, 3)
        self.assertEqual(client._request.await_args.args[:2], ("GET", "/api/collections/c/items/i"))

    async def test_already_ready_needs_one_request(self):
        client = _client()
        client._request = AsyncMock(return_value=_item("ready"))
        self.assertTrue(await client.wait_item_ready("c", "i", timeout=5, initial_wait=0.01, max_wait=0.02))
        self.assertEqual(client._request.await_count, 1)

    async def test_broken_picture_stops_immediately_and_returns_false(self):
        client = _client()
        client._request = AsyncMock(return_value=_item("broken"))
        self.assertFalse(await client.wait_item_ready("c", "i", timeout=5, initial_wait=0.01, max_wait=0.02))
        self.assertEqual(client._request.await_count, 1)

    async def test_timeout_returns_false(self):
        client = _client()
        client._request = AsyncMock(return_value=_item("waiting-for-process"))
        self.assertFalse(await client.wait_item_ready("c", "i", timeout=0.2, initial_wait=0.01, max_wait=0.02))

    async def test_failed_get_is_retried_then_times_out(self):
        client = _client()
        client._request = AsyncMock(return_value=None)  # _request 失敗時回傳 None
        self.assertFalse(await client.wait_item_ready("c", "i", timeout=0.2, initial_wait=0.01, max_wait=0.02))
        self.assertGreater(client._request.await_count, 1)

    async def test_missing_ids_return_false_without_request(self):
        client = _client()
        client._request = AsyncMock()
        self.assertFalse(await client.wait_item_ready("", "i", timeout=1))
        client._request.assert_not_awaited()

    async def test_dry_run_does_not_wait(self):
        client = GeoVisioAPIClient("http://x", MagicMock(), dry_run=True)
        client._request = AsyncMock()
        self.assertTrue(await client.wait_item_ready("c", "i", timeout=1))
        client._request.assert_not_awaited()


class TestUploaderWaitsBeforePatching(unittest.IsolatedAsyncioTestCase):
    def _uploader(self, ready):
        api = MagicMock()
        api.session = MagicMock()
        api.wait_item_ready = AsyncMock(return_value=ready)
        api.update_item_metadata = AsyncMock(return_value=True)
        api.create_item_annotation = AsyncMock(return_value={"id": "a"})
        up = ImageUploader(api_client=api)
        up.enable_semantics_upload = True
        up.enable_annotations_upload = False
        return up, api

    def _record(self):
        return StandardImageRecord(
            keyname="K1", gps_time="2026-04-22T10:31:32.809+08:00", gps_x=121.5, gps_y=25.0, seq=1,
            semantics=(SemanticTag(key="case_no", value="2026年第一分案"),),
        )

    async def test_wait_ready_true_waits_then_patches(self):
        up, api = self._uploader(ready=True)
        res = await up._apply_post_upload_attributes(
            collection_id="c", picture_id="p", record=self._record(), img_width=1920, img_height=1080, wait_ready=True)
        api.wait_item_ready.assert_awaited_once()
        api.update_item_metadata.assert_awaited_once()
        self.assertTrue(res["ok"])

    async def test_not_ready_skips_patch_and_reports_failure(self):
        up, api = self._uploader(ready=False)
        res = await up._apply_post_upload_attributes(
            collection_id="c", picture_id="p", record=self._record(), img_width=1920, img_height=1080, wait_ready=True)
        api.update_item_metadata.assert_not_awaited()
        self.assertFalse(res["ok"])

    async def test_default_does_not_wait_so_backfill_sends_no_extra_requests(self):
        up, api = self._uploader(ready=True)
        await up._apply_post_upload_attributes(
            collection_id="c", picture_id="p", record=self._record(), img_width=1920, img_height=1080)
        api.wait_item_ready.assert_not_awaited()
        api.update_item_metadata.assert_awaited_once()

    async def test_nothing_to_write_does_not_wait(self):
        """沒有任何屬性或辨識框要寫時，不必等照片處理"""
        up, api = self._uploader(ready=True)
        up.enable_semantics_upload = False
        up.enable_annotations_upload = False
        await up._apply_post_upload_attributes(
            collection_id="c", picture_id="p", record=self._record(), img_width=1920, img_height=1080, wait_ready=True)
        api.wait_item_ready.assert_not_awaited()

    async def test_failed_attributes_are_recorded_not_swallowed(self):
        up, api = self._uploader(ready=False)
        up.record_attribute_result("K1", {"ok": False})
        up.record_attribute_result("K2", {"ok": True})
        self.assertEqual(up.attribute_failures, ["K1"])


class TestSettings(unittest.TestCase):
    def test_item_ready_timeout_default(self):
        self.assertEqual(Settings.ITEM_READY_TIMEOUT, 60)


if __name__ == "__main__":
    unittest.main()
