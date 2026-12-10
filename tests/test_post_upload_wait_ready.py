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

import asyncio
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


class TestProcessingResponseIsNotAnError(unittest.IsolatedAsyncioTestCase):
    """
    照片還在處理時，GeoVisio 2.9.0 對 GET item 回 `HTTP/1.1 102 PROCESSING`，
    aiohttp 無法解析 1xx 而丟出 ClientResponseError。這是「還在處理」的正常現象，
    輪詢時不該記成 ERROR（上傳 2,680 張曾因此產生約 2,870 行假 ERROR，淹沒真正的錯誤）。
    """

    def _client_with_failing_session(self):
        import aiohttp

        client = _client()
        client.auth_config = None
        err = aiohttp.ClientResponseError(MagicMock(), (), status=400, message="Expected HTTP/, RTSP/ or ICE/")
        cm = MagicMock()
        cm.__aenter__ = AsyncMock(side_effect=err)
        cm.__aexit__ = AsyncMock(return_value=False)
        client.session = MagicMock()
        client.session.request = MagicMock(return_value=cm)
        return client

    async def test_quiet_request_does_not_log_error(self):
        client = self._client_with_failing_session()
        with self.assertNoLogs("src.api.geovisio_api_client", level="ERROR"):
            result = await client._request("GET", "/api/x", quiet=True)
        self.assertIsNone(result)

    async def test_default_request_still_logs_error(self):
        client = self._client_with_failing_session()
        with self.assertLogs("src.api.geovisio_api_client", level="ERROR"):
            await client._request("GET", "/api/x")

    async def test_wait_item_ready_polls_quietly(self):
        client = _client()
        client._request = AsyncMock(side_effect=[None, _item("ready")])
        await client.wait_item_ready("c", "i", timeout=5, initial_wait=0.01, max_wait=0.02)
        for call in client._request.await_args_list:
            self.assertTrue(call.kwargs.get("quiet"), "輪詢請求必須用 quiet=True")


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


class TestExistsAfterRetryIsNotSilent(unittest.IsolatedAsyncioTestCase):
    """
    第一次上傳因網路錯誤中斷，但伺服器其實已收下；重試時重複性檢查發現檔名已存在而「跳過」，
    屬性從頭到尾沒寫，也沒有任何記錄（2.16.0 實測：3 張照片因此缺 keyname/speed，統計卻只回報其他 3 張）。
    """

    def _uploader(self):
        api = MagicMock()
        api.session = MagicMock()
        return ImageUploader(api_client=api)

    def _record(self):
        return StandardImageRecord(keyname="K1", gps_time="2026-04-22T10:31:32.809+08:00",
                                   gps_x=121.5, gps_y=25.0, seq=1)

    def _fake_retry_state(self, record):
        state = MagicMock()
        state.outcome.exception.return_value = ConnectionError("aborted")
        state.attempt_number = 1
        state.next_action.sleep = 1.0
        state.args = ("col-1", record)
        return state

    async def test_exists_after_a_retry_is_recorded_as_attribute_failure(self):
        from src.api.exceptions import ImageAlreadyExistsError

        up = self._uploader()
        rec = self._record()
        up._log_retry_attempt(self._fake_retry_state(rec))      # 第一次上傳因網路錯誤進入重試
        up._upload_with_retry = AsyncMock(side_effect=ImageAlreadyExistsError("檔名重複"))
        ok = await up.safe_upload_image(asyncio.Semaphore(1), "col-1", rec)
        self.assertTrue(ok)                                      # 照片確實在庫，仍算上傳成功
        self.assertEqual(up.attribute_failures, ["K1"])          # 但屬性沒寫，必須留下記錄

    async def test_ordinary_duplicate_is_not_recorded(self):
        """續傳時照片本來就存在（沒有重試過）是正常情況，不算失敗"""
        from src.api.exceptions import ImageAlreadyExistsError

        up = self._uploader()
        up._upload_with_retry = AsyncMock(side_effect=ImageAlreadyExistsError("檔名重複"))
        ok = await up.safe_upload_image(asyncio.Semaphore(1), "col-1", self._record())
        self.assertTrue(ok)
        self.assertEqual(up.attribute_failures, [])


class TestCollectionSemanticsFailureIsRecorded(unittest.IsolatedAsyncioTestCase):
    """序列屬性 PATCH 失敗（例如連線中斷）曾完全不計入統計，最終仍顯示「Collection 失敗 0」"""

    def _pipeline(self, ok):
        import datetime

        from src.models.schema import SequenceBatch, SequenceDBState
        from src.upload_pipeline import GeoVisioUploadPipeline

        pipeline = GeoVisioUploadPipeline(adapter_name="standard")
        pipeline.api_client = MagicMock()
        pipeline.api_client.update_collection_semantics = AsyncMock(return_value=ok)
        batch = SequenceBatch(
            sequence_id="seq-1", collection_date=datetime.date(2026, 4, 22), title="t", project_name="P",
            records=[StandardImageRecord(keyname="K1", gps_time="2026-04-22T10:31:32.809+08:00",
                                         gps_x=121.5, gps_y=25.0, seq=1)],
        )
        return pipeline, batch, SequenceDBState()

    async def test_failure_is_recorded(self):
        pipeline, batch, state = self._pipeline(ok=False)
        with patch.object(Settings, "ENABLE_SEMANTICS_UPLOAD", True), \
                patch.object(Settings, "ENABLE_COLLECTION_SEMANTICS_UPLOAD", True):
            await pipeline._sync_collection_semantics("col-1", batch, state)
        self.assertEqual(pipeline.collection_semantics_failures, ["col-1"])

    async def test_success_is_not_recorded(self):
        pipeline, batch, state = self._pipeline(ok=True)
        with patch.object(Settings, "ENABLE_SEMANTICS_UPLOAD", True), \
                patch.object(Settings, "ENABLE_COLLECTION_SEMANTICS_UPLOAD", True):
            await pipeline._sync_collection_semantics("col-1", batch, state)
        self.assertEqual(pipeline.collection_semantics_failures, [])


class TestSettings(unittest.TestCase):
    def test_item_ready_timeout_default(self):
        self.assertEqual(Settings.ITEM_READY_TIMEOUT, 60)


if __name__ == "__main__":
    unittest.main()
