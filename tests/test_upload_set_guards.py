"""
UploadSet 模式防護測試

涵蓋：
1. 輪詢上限依照片數量調整（大序列不會被固定 10 分鐘卡住）
2. 照片都送完、但 complete 前中斷：重跑時仍要接續 complete，不能提前結束
3. 沒有未完成的 UploadSet 且照片全在庫：什麼都不做，不新建 UploadSet
4. upload_sequence 可明確指定 use_upload_set=False，不受全域旗標影響
5. 管線層：只有「已進序列」的照片才算完成；部分在序列內時退回舊流程接續，避免拆成兩個序列
"""

import unittest
from datetime import date
from unittest.mock import AsyncMock, MagicMock, patch

from src.api.geovisio_api_client import GeoVisioAPIClient
from src.api.image_uploader import ImageUploader
from src.config.settings import Settings
from src.models.schema import (
    PictureDBRecord,
    SequenceBatch,
    SequenceDBState,
    StandardImageRecord,
)

KEYS = ["20260721093956638_S9A9PPGG2", "20260721093957638_S9A9PPGG3", "20260721093958638_S9A9PPGG4"]


def _rec(keyname: str, seq: int = 1) -> StandardImageRecord:
    return StandardImageRecord(
        keyname=keyname, seq=seq, gps_x=121.5, gps_y=25.0, gps_time="2026-07-21T08:00:00Z"
    )


def _batch(n: int = 3) -> SequenceBatch:
    return SequenceBatch(
        sequence_id="87",
        collection_date=date(2026, 7, 21),
        title="T Date: 2026-07-21; Sequence ID: 87",
        records=[_rec(KEYS[i % len(KEYS)] + (str(i) if i >= len(KEYS) else ""), i + 1) for i in range(n)],
    )


def _pic(keyname: str, collection_id):
    return PictureDBRecord(keyname=keyname, picture_id=f"p-{keyname}", collection_id=collection_id, width=1, height=1)


class UploadSetGuardUploaderTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.api_client = GeoVisioAPIClient("http://fake-geovisio", MagicMock(), dry_run=False)
        self.api_client.session = MagicMock()
        self.uploader = ImageUploader(api_client=self.api_client, dedup_checker=None, resource_monitor=None)
        self.api_client.find_open_upload_set = AsyncMock(return_value={"id": "us_1"})
        self.api_client.list_upload_set_files = AsyncMock(return_value={"files": []})
        self.api_client.complete_upload_set = AsyncMock(return_value={"id": "us_1"})
        self.api_client.create_upload_set = AsyncMock(return_value={"id": "us_new"})
        # 始終未 ready，用來計算輪詢次數
        self.api_client.get_upload_set = AsyncMock(
            return_value={"completed": True, "dispatched": False, "ready": False}
        )
        self.uploader.safe_upload_uploadset_file = AsyncMock(return_value="success")

    @patch("asyncio.sleep", AsyncMock())
    @patch.object(Settings, "UPLOAD_SET_POLL_SECONDS_PER_PHOTO", 5.0)
    @patch.object(Settings, "UPLOAD_SET_POLL_MIN_SECONDS", 10)
    @patch.object(Settings, "USE_UPLOAD_SET_API", True)
    async def test_poll_limit_scales_with_photo_count(self):
        # 4 張 × 5 秒 = 20 秒 > 最短上限 10 秒 → 20 / 5 = 4 次
        res = await self.uploader.upload_sequence(_batch(4))
        self.assertEqual(self.api_client.get_upload_set.await_count, 4)
        self.assertGreater(res["failed"], 0)

    @patch("asyncio.sleep", AsyncMock())
    @patch.object(Settings, "UPLOAD_SET_POLL_SECONDS_PER_PHOTO", 0.0)
    @patch.object(Settings, "UPLOAD_SET_POLL_MIN_SECONDS", 10)
    @patch.object(Settings, "USE_UPLOAD_SET_API", True)
    async def test_poll_limit_never_below_minimum(self):
        # 每張加算為 0 時退回最短上限：10 / 5 = 2 次
        await self.uploader.upload_sequence(_batch(3))
        self.assertEqual(self.api_client.get_upload_set.await_count, 2)

    def _all_in_db_uploader(self):
        checker = MagicMock()
        checker.preload_keynames = AsyncMock()
        checker.should_skip_upload = AsyncMock(return_value=(True, "KeyName 已存在"))
        self.uploader.dedup_checker = checker
        self.uploader.enable_deduplication = True

    @patch("asyncio.sleep", AsyncMock())
    @patch.object(Settings, "USE_UPLOAD_SET_API", True)
    async def test_all_in_db_but_open_uploadset_is_still_completed(self):
        """照片都送完、complete 前中斷：重跑要接續 complete，不能因為『全部已在庫』就提前結束"""
        self._all_in_db_uploader()
        self.api_client.get_upload_set = AsyncMock(
            return_value={"completed": True, "dispatched": True, "ready": True}
        )

        res = await self.uploader.upload_sequence(_batch(3))

        self.api_client.create_upload_set.assert_not_awaited()
        self.api_client.complete_upload_set.assert_awaited_once_with("us_1")
        self.uploader.safe_upload_uploadset_file.assert_not_awaited()
        self.assertEqual(res["failed"], 0)
        self.assertEqual(res["skipped"], 3)

    @patch.object(Settings, "USE_UPLOAD_SET_API", True)
    async def test_all_in_db_and_no_open_uploadset_does_nothing(self):
        self._all_in_db_uploader()
        self.api_client.find_open_upload_set = AsyncMock(return_value=None)

        res = await self.uploader.upload_sequence(_batch(3))

        self.api_client.create_upload_set.assert_not_awaited()
        self.api_client.complete_upload_set.assert_not_awaited()
        self.assertEqual(res, {"successful": 0, "failed": 0, "skipped": 3, "total": 3})

    @patch.object(Settings, "USE_UPLOAD_SET_API", True)
    async def test_explicit_false_overrides_global_flag(self):
        self.uploader._upload_sequence_uploadset = AsyncMock()
        self.uploader._upload_sequence_legacy = AsyncMock(return_value={"successful": 1})

        await self.uploader.upload_sequence([_rec(KEYS[0])], "col-1", use_upload_set=False)

        self.uploader._upload_sequence_uploadset.assert_not_awaited()
        self.uploader._upload_sequence_legacy.assert_awaited_once()

    @patch.object(Settings, "USE_UPLOAD_SET_API", False)
    async def test_explicit_true_overrides_global_flag(self):
        self.uploader._upload_sequence_uploadset = AsyncMock(return_value={"successful": 1})
        self.uploader._upload_sequence_legacy = AsyncMock()

        await self.uploader.upload_sequence([_rec(KEYS[0])], use_upload_set=True)

        self.uploader._upload_sequence_uploadset.assert_awaited_once()
        self.uploader._upload_sequence_legacy.assert_not_awaited()


class UploadSetGuardPipelineTest(unittest.IsolatedAsyncioTestCase):
    def _pipeline(self, uploaded_pictures, collection_id=None):
        from src.upload_pipeline import GeoVisioUploadPipeline

        p = GeoVisioUploadPipeline(mode="upload", adapter_name="tms_csv")
        p.dedup_checker = MagicMock()
        p.dedup_checker.db_pool = MagicMock()
        p.dedup_checker.get_sequence_db_state = AsyncMock(
            return_value=SequenceDBState(collection_id=collection_id, uploaded_pictures=uploaded_pictures)
        )
        p.api_client = MagicMock()
        p.api_client.create_collection = AsyncMock(return_value="col-new")
        p._sync_collection_semantics = AsyncMock()
        p.uploader = MagicMock()
        p.uploader.upload_sequence = AsyncMock(return_value={"successful": 1, "failed": 0, "skipped": 0, "total": 1})
        return p

    async def _run(self, p, batch):
        return await p.upload_single_sequence(
            seq_data=batch, seq_id="87", collection_date=batch.collection_date, subproject_name="S"
        )

    @patch.object(Settings, "USE_UPLOAD_SET_API", True)
    async def test_all_in_sequence_is_skipped(self):
        batch = _batch(3)
        pics = {k: _pic(k, "col-old") for k in KEYS}
        p = self._pipeline(pics, "col-old")

        res = await self._run(p, batch)

        p.uploader.upload_sequence.assert_not_awaited()
        self.assertEqual(res, "col-old")

    @patch.object(Settings, "USE_UPLOAD_SET_API", True)
    async def test_partial_in_sequence_falls_back_to_legacy(self):
        """舊流程留下的半成品：不走 UploadSet（會拆成兩個序列），改用舊流程補到原序列"""
        batch = _batch(3)
        pics = {k: _pic(k, "col-old") for k in KEYS[:2]}
        p = self._pipeline(pics, "col-old")

        res = await self._run(p, batch)

        p.uploader.upload_sequence.assert_awaited_once()
        args, kwargs = p.uploader.upload_sequence.await_args
        self.assertEqual([r.keyname for r in args[0]], [KEYS[2]])  # 只補缺的那張
        self.assertEqual(args[1], "col-old")  # 補進原序列
        self.assertIs(kwargs.get("use_upload_set"), False)
        self.assertEqual(res, "col-old")

    @patch.object(Settings, "USE_UPLOAD_SET_API", True)
    async def test_pictures_only_in_open_uploadset_go_to_uploadset_flow(self):
        """照片都在未完成 UploadSet（尚未進序列）：交給 UploadSet 流程接續 complete，不能判定已完成"""
        batch = _batch(3)
        pics = {k: _pic(k, None) for k in KEYS}
        p = self._pipeline(pics, None)
        p.uploader.upload_sequence = AsyncMock(
            return_value={"successful": 0, "failed": 0, "skipped": 3, "total": 3}
        )

        res = await self._run(p, batch)

        p.uploader.upload_sequence.assert_awaited_once_with(batch)
        self.assertEqual(res, "uploadset_completed")

    @patch.object(Settings, "USE_UPLOAD_SET_API", True)
    async def test_nothing_in_db_goes_to_uploadset_flow(self):
        batch = _batch(3)
        p = self._pipeline({}, None)

        await self._run(p, batch)

        p.uploader.upload_sequence.assert_awaited_once_with(batch)

    @patch.object(Settings, "USE_UPLOAD_SET_API", False)
    async def test_flag_false_legacy_call_is_explicit(self):
        batch = _batch(3)
        p = self._pipeline({}, None)

        await self._run(p, batch)

        _, kwargs = p.uploader.upload_sequence.await_args
        self.assertIs(kwargs.get("use_upload_set"), False)


if __name__ == "__main__":
    unittest.main()
