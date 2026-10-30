"""
UploadSet 一階段上傳模式之 ImageUploader 單元測試

測試涵蓋：
1. 呼叫順序（find_open_upload_set -> create_upload_set -> list_upload_set_files -> POST files -> complete -> poll ready）
2. 沿用既有 UploadSet（續傳不新建）
3. 清單內照片不重傳（計入 skipped，避免重複上傳）
4. (c) 409 回應計入「已存在／略過」，不計入 successful
5. (a) total_failed > 0 時不呼叫 complete_upload_set，保留未派送的 UploadSet 供續傳
6. (b) complete_upload_set 失敗時不執行輪詢，且不回報成功
7. 輪詢逾時優雅結束並標記失敗
8. USE_UPLOAD_SET_API=false 時走 legacy 流程
"""

import asyncio
import unittest
from unittest.mock import AsyncMock, MagicMock, patch
from datetime import date

from src.api.geovisio_api_client import GeoVisioAPIClient
from src.api.image_uploader import ImageUploader
from src.config.settings import Settings
from src.models.schema import StandardImageRecord, SequenceBatch


def _make_mock_record(keyname: str, seq: int = 1) -> StandardImageRecord:
    return StandardImageRecord(
        keyname=keyname,
        seq=seq,
        gps_x=121.5,
        gps_y=25.0,
        gps_time="2026-07-21T08:00:00Z",
    )


class TestUploadSetUploader(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.api_client = GeoVisioAPIClient("http://fake-geovisio", MagicMock(), dry_run=False)
        self.api_client.session = MagicMock()
        self.uploader = ImageUploader(
            api_client=self.api_client,
            dedup_checker=None,
            resource_monitor=None,
        )

    @patch("os.path.exists", return_value=True)
    @patch("builtins.open", MagicMock())
    @patch.object(Settings, "USE_UPLOAD_SET_API", True)
    async def test_upload_sequence_uploadset_call_order(self, mock_exists):
        """驗證基本流程與呼叫順序：find -> create -> list -> post -> complete -> poll"""
        records = [_make_mock_record("img_001", seq=1), _make_mock_record("img_002", seq=2)]
        batch = SequenceBatch(
            sequence_id="seq_1",
            collection_date=date(2026, 7, 21),
            title="Test Seq",
            records=records,
        )

        call_order = []

        async def fake_find(first_k):
            call_order.append("find_open_upload_set")
            return None

        async def fake_create(**kwargs):
            call_order.append("create_upload_set")
            return {"id": "us_123", "title": kwargs.get("title")}

        async def fake_list(us_id):
            call_order.append("list_upload_set_files")
            return {"files": []}

        async def fake_complete(us_id):
            call_order.append("complete_upload_set")
            return {"id": us_id}

        async def fake_get(us_id, quiet=False):
            call_order.append("get_upload_set")
            return {"id": us_id, "completed": True, "dispatched": True, "ready": True}

        self.api_client.find_open_upload_set = AsyncMock(side_effect=fake_find)
        self.api_client.create_upload_set = AsyncMock(side_effect=fake_create)
        self.api_client.list_upload_set_files = AsyncMock(side_effect=fake_list)
        self.api_client.complete_upload_set = AsyncMock(side_effect=fake_complete)
        self.api_client.get_upload_set = AsyncMock(side_effect=fake_get)

        async def fake_post_file(sem, us_id, rec):
            call_order.append(f"post_file_{rec.keyname}")
            return "success"

        self.uploader.safe_upload_uploadset_file = AsyncMock(side_effect=fake_post_file)

        res = await self.uploader.upload_sequence(batch)

        self.assertEqual(res["successful"], 2)
        self.assertEqual(res["failed"], 0)
        self.assertEqual(res["skipped"], 0)
        self.assertEqual(batch.upload_set_id, "us_123")

        expected_order = [
            "find_open_upload_set",
            "create_upload_set",
            "list_upload_set_files",
            "post_file_img_001",
            "post_file_img_002",
            "complete_upload_set",
            "get_upload_set",
        ]
        self.assertEqual(call_order, expected_order)

    @patch("os.path.exists", return_value=True)
    @patch("builtins.open", MagicMock())
    @patch.object(Settings, "USE_UPLOAD_SET_API", True)
    async def test_upload_sequence_uploadset_resumes_existing(self, mock_exists):
        """驗證若 find_open_upload_set 找到已存在的 open upload_set，沿用而不新建"""
        records = [_make_mock_record("img_001", seq=1)]
        batch = SequenceBatch(
            sequence_id="seq_1",
            collection_date=date(2026, 7, 21),
            title="Test Seq",
            records=records,
        )

        self.api_client.find_open_upload_set = AsyncMock(return_value={"id": "existing_us_999"})
        self.api_client.create_upload_set = AsyncMock()
        self.api_client.list_upload_set_files = AsyncMock(return_value={"files": []})
        self.api_client.complete_upload_set = AsyncMock(return_value={"id": "existing_us_999"})
        self.api_client.get_upload_set = AsyncMock(return_value={"completed": True, "dispatched": True, "ready": True})
        self.uploader.safe_upload_uploadset_file = AsyncMock(return_value="success")

        res = await self.uploader.upload_sequence(batch)

        self.api_client.find_open_upload_set.assert_awaited_once_with("img_001")
        self.api_client.create_upload_set.assert_not_awaited()
        self.assertEqual(batch.upload_set_id, "existing_us_999")
        self.assertEqual(res["successful"], 1)

    @patch("os.path.exists", return_value=True)
    @patch("builtins.open", MagicMock())
    @patch.object(Settings, "USE_UPLOAD_SET_API", True)
    async def test_upload_sequence_uploadset_skips_files_in_server_list(self, mock_exists):
        """驗證 list_upload_set_files 內已存在的檔案計入 skipped，不重複上傳"""
        records = [_make_mock_record("img_001", seq=1), _make_mock_record("img_002", seq=2)]
        batch = SequenceBatch(
            sequence_id="seq_1",
            collection_date=date(2026, 7, 21),
            title="Test Seq",
            records=records,
        )

        self.api_client.find_open_upload_set = AsyncMock(return_value={"id": "us_123"})
        # img_001 已經在伺服器清單中
        self.api_client.list_upload_set_files = AsyncMock(
            return_value={"files": [{"file_name": "img_001.jpg"}]}
        )
        self.api_client.complete_upload_set = AsyncMock(return_value={"id": "us_123"})
        self.api_client.get_upload_set = AsyncMock(return_value={"completed": True, "dispatched": True, "ready": True})
        self.uploader.safe_upload_uploadset_file = AsyncMock(return_value="success")

        res = await self.uploader.upload_sequence(batch)

        # 只有 img_002 會被上傳
        self.uploader.safe_upload_uploadset_file.assert_awaited_once()
        uploaded_record = self.uploader.safe_upload_uploadset_file.await_args.args[2]
        self.assertEqual(uploaded_record.keyname, "img_002")

        # 1 個新上傳成功 + 1 個清單已收（計入 skipped）
        self.assertEqual(res["successful"], 1)
        self.assertEqual(res["skipped"], 1)
        self.assertEqual(res["failed"], 0)

    @patch("os.path.exists", return_value=True)
    @patch("builtins.open", MagicMock())
    @patch.object(Settings, "USE_UPLOAD_SET_API", True)
    async def test_upload_sequence_uploadset_409_treated_as_skipped_not_successful(self, mock_exists):
        """
        驗證 (c)：POST files 回 409 時計入「已存在／略過」(skipped)，不計入 successful，不算失敗
        """
        records = [_make_mock_record("img_new", seq=1), _make_mock_record("img_409", seq=2)]
        batch = SequenceBatch(
            sequence_id="seq_1",
            collection_date=date(2026, 7, 21),
            title="Test Seq",
            records=records,
        )

        self.api_client.find_open_upload_set = AsyncMock(return_value={"id": "us_123"})
        self.api_client.list_upload_set_files = AsyncMock(return_value={"files": []})
        self.api_client.complete_upload_set = AsyncMock(return_value={"id": "us_123"})
        self.api_client.get_upload_set = AsyncMock(return_value={"completed": True, "dispatched": True, "ready": True})

        async def fake_safe_upload(sem, us_id, rec):
            if rec.keyname == "img_409":
                return "skipped"
            return "success"

        self.uploader.safe_upload_uploadset_file = AsyncMock(side_effect=fake_safe_upload)

        res = await self.uploader.upload_sequence(batch)

        # 只有 1 張真正新上傳，409 計入 skipped，failed 保持 0
        self.assertEqual(res["successful"], 1)
        self.assertEqual(res["skipped"], 1)
        self.assertEqual(res["failed"], 0)
        self.api_client.complete_upload_set.assert_awaited_once_with("us_123")

    @patch("os.path.exists", return_value=True)
    @patch("builtins.open", MagicMock())
    @patch.object(Settings, "USE_UPLOAD_SET_API", True)
    async def test_upload_sequence_uploadset_total_failed_does_not_call_complete(self, mock_exists):
        """
        驗證 (a)：total_failed > 0 時不呼叫 complete_upload_set，保留未派送的 UploadSet 供重跑續傳
        """
        records = [_make_mock_record("img_ok_1"), _make_mock_record("img_fail")]
        batch = SequenceBatch(
            sequence_id="seq_1",
            collection_date=date(2026, 7, 21),
            title="Test Seq",
            records=records,
        )

        self.api_client.find_open_upload_set = AsyncMock(return_value={"id": "us_123"})
        self.api_client.list_upload_set_files = AsyncMock(return_value={"files": []})
        self.api_client.complete_upload_set = AsyncMock()
        self.api_client.get_upload_set = AsyncMock()

        async def fake_safe_upload(sem, us_id, rec):
            if rec.keyname == "img_fail":
                return "failed"
            return "success"

        self.uploader.safe_upload_uploadset_file = AsyncMock(side_effect=fake_safe_upload)

        res = await self.uploader.upload_sequence(batch)

        self.assertEqual(res["successful"], 1)
        self.assertEqual(res["failed"], 1)
        # 關鍵驗證：complete_upload_set 絕對不被呼叫！
        self.api_client.complete_upload_set.assert_not_awaited()
        self.api_client.get_upload_set.assert_not_awaited()

    @patch("os.path.exists", return_value=True)
    @patch("builtins.open", MagicMock())
    @patch.object(Settings, "USE_UPLOAD_SET_API", True)
    async def test_upload_sequence_uploadset_complete_failure_does_not_poll_or_report_success(self, mock_exists):
        """
        驗證 (b)：檢查 complete_upload_set 回傳，失敗時不空等輪詢且不回報成功 (failed > 0)
        """
        records = [_make_mock_record("img_001")]
        batch = SequenceBatch(
            sequence_id="seq_1",
            collection_date=date(2026, 7, 21),
            title="Test Seq",
            records=records,
        )

        self.api_client.find_open_upload_set = AsyncMock(return_value={"id": "us_123"})
        self.api_client.list_upload_set_files = AsyncMock(return_value={"files": []})
        # complete_upload_set 呼叫失敗，回傳 None
        self.api_client.complete_upload_set = AsyncMock(return_value=None)
        self.api_client.get_upload_set = AsyncMock()
        self.uploader.safe_upload_uploadset_file = AsyncMock(return_value="success")

        res = await self.uploader.upload_sequence(batch)

        self.api_client.complete_upload_set.assert_awaited_once_with("us_123")
        # 關鍵驗證：不空等輪詢
        self.api_client.get_upload_set.assert_not_awaited()
        # 關鍵驗證：標記 failed，不回報成功
        self.assertGreater(res["failed"], 0)

    @patch("os.path.exists", return_value=True)
    @patch("builtins.open", MagicMock())
    @patch("asyncio.sleep", AsyncMock())
    @patch.object(Settings, "USE_UPLOAD_SET_API", True)
    async def test_upload_sequence_uploadset_poll_timeout_handled_gracefully(self, mock_exists):
        """驗證輪詢未達 ready 狀態時於逾時後結束，標記失敗不回報成功"""
        records = [_make_mock_record("img_001")]
        batch = SequenceBatch(
            sequence_id="seq_1",
            collection_date=date(2026, 7, 21),
            title="Test Seq",
            records=records,
        )

        self.api_client.find_open_upload_set = AsyncMock(return_value={"id": "us_123"})
        self.api_client.list_upload_set_files = AsyncMock(return_value={"files": []})
        self.api_client.complete_upload_set = AsyncMock(return_value={"id": "us_123"})
        # 始終未 ready
        self.api_client.get_upload_set = AsyncMock(return_value={"completed": True, "dispatched": False, "ready": False})
        self.uploader.safe_upload_uploadset_file = AsyncMock(return_value="success")

        res = await self.uploader.upload_sequence(batch)

        self.assertEqual(self.api_client.get_upload_set.await_count, 120)  # 600s / 5s
        self.assertGreater(res["failed"], 0)

    @patch.object(Settings, "USE_UPLOAD_SET_API", False)
    async def test_upload_sequence_legacy_when_flag_false(self):
        """驗證 USE_UPLOAD_SET_API=false 時直接呼叫 _upload_sequence_legacy"""
        self.uploader._upload_sequence_legacy = AsyncMock(return_value={"successful": 5, "failed": 0, "total": 5})
        self.uploader._upload_sequence_uploadset = AsyncMock()

        records = [_make_mock_record("img_001")]
        res = await self.uploader.upload_sequence(records, collection_id="col_123")

        self.uploader._upload_sequence_legacy.assert_awaited_once_with(records, "col_123")
        self.uploader._upload_sequence_uploadset.assert_not_awaited()
        self.assertEqual(res["successful"], 5)


if __name__ == "__main__":
    unittest.main()
