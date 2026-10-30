"""
UploadSet 一階段上傳模式之 ImageUploader 單元測試

測試涵蓋：
1. 呼叫順序（find_open_upload_set -> create_upload_set -> list_upload_set_files -> POST files -> complete -> poll ready）
2. 沿用既有 UploadSet（續傳不新建）
3. 清單內照片不重傳（避免重複上傳）
4. 409 回應視為已存在，不算失敗
5. 單張失敗不影響其他照片上傳
6. 輪詢逾時優雅結束
7. USE_UPLOAD_SET_API=false 時走 legacy 流程
"""

import asyncio
import os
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
            return True

        self.uploader.safe_upload_uploadset_file = AsyncMock(side_effect=fake_post_file)

        res = await self.uploader.upload_sequence(batch)

        self.assertEqual(res["successful"], 2)
        self.assertEqual(res["failed"], 0)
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
        self.api_client.complete_upload_set = AsyncMock()
        self.api_client.get_upload_set = AsyncMock(return_value={"completed": True, "dispatched": True, "ready": True})
        self.uploader.safe_upload_uploadset_file = AsyncMock(return_value=True)

        res = await self.uploader.upload_sequence(batch)

        self.api_client.find_open_upload_set.assert_awaited_once_with("img_001")
        self.api_client.create_upload_set.assert_not_awaited()
        self.assertEqual(batch.upload_set_id, "existing_us_999")
        self.assertEqual(res["successful"], 1)

    @patch("os.path.exists", return_value=True)
    @patch("builtins.open", MagicMock())
    @patch.object(Settings, "USE_UPLOAD_SET_API", True)
    async def test_upload_sequence_uploadset_skips_files_in_server_list(self, mock_exists):
        """驗證 list_upload_set_files 內已存在的檔案不會再次呼叫 safe_upload_uploadset_file"""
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
        self.api_client.complete_upload_set = AsyncMock()
        self.api_client.get_upload_set = AsyncMock(return_value={"completed": True, "dispatched": True, "ready": True})
        self.uploader.safe_upload_uploadset_file = AsyncMock(return_value=True)

        res = await self.uploader.upload_sequence(batch)

        # 只有 img_002 會被上傳
        self.uploader.safe_upload_uploadset_file.assert_awaited_once()
        uploaded_record = self.uploader.safe_upload_uploadset_file.await_args.args[2]
        self.assertEqual(uploaded_record.keyname, "img_002")

        # 成功數為 2（1 個已在清單 + 1 個新上傳）
        self.assertEqual(res["successful"], 2)
        self.assertEqual(res["failed"], 0)

    @patch("os.path.exists", return_value=True)
    @patch("builtins.open", MagicMock())
    @patch.object(Settings, "USE_UPLOAD_SET_API", True)
    async def test_upload_sequence_uploadset_409_treated_as_success(self, mock_exists):
        """驗證 POST files 回 409 時視為已存在，不算失敗"""
        rec = _make_mock_record("img_409", seq=1)

        # 模擬 _upload_uploadset_file_with_retry 拋出 409 ImageAlreadyExistsError
        from src.api.exceptions import ImageAlreadyExistsError
        self.uploader._upload_uploadset_file_with_retry = AsyncMock(
            side_effect=ImageAlreadyExistsError("duplicate photo")
        )

        semaphore = asyncio.Semaphore(1)
        ok = await self.uploader.safe_upload_uploadset_file(semaphore, "us_123", rec)
        self.assertTrue(ok)

    @patch("os.path.exists", return_value=True)
    @patch("builtins.open", MagicMock())
    @patch.object(Settings, "USE_UPLOAD_SET_API", True)
    async def test_upload_sequence_uploadset_single_failure_does_not_break_others(self, mock_exists):
        """驗證單張照片上傳失敗時，其他照片仍繼續上傳且統計正確"""
        records = [_make_mock_record("img_ok_1"), _make_mock_record("img_fail"), _make_mock_record("img_ok_2")]
        batch = SequenceBatch(
            sequence_id="seq_1",
            collection_date=date(2026, 7, 21),
            title="Test Seq",
            records=records,
        )

        self.api_client.find_open_upload_set = AsyncMock(return_value={"id": "us_123"})
        self.api_client.list_upload_set_files = AsyncMock(return_value={"files": []})
        self.api_client.complete_upload_set = AsyncMock()
        self.api_client.get_upload_set = AsyncMock(return_value={"completed": True, "dispatched": True, "ready": True})

        async def fake_safe_upload(sem, us_id, rec):
            if rec.keyname == "img_fail":
                return False
            return True

        self.uploader.safe_upload_uploadset_file = AsyncMock(side_effect=fake_safe_upload)

        res = await self.uploader.upload_sequence(batch)

        self.assertEqual(res["successful"], 2)
        self.assertEqual(res["failed"], 1)
        self.assertEqual(self.uploader.safe_upload_uploadset_file.await_count, 3)
        self.api_client.complete_upload_set.assert_awaited_once_with("us_123")

    @patch("os.path.exists", return_value=True)
    @patch("builtins.open", MagicMock())
    @patch("asyncio.sleep", AsyncMock())
    @patch.object(Settings, "USE_UPLOAD_SET_API", True)
    async def test_upload_sequence_uploadset_poll_timeout_handled_gracefully(self, mock_exists):
        """驗證輪詢未達 ready 狀態時於逾時後結束，不無限卡住"""
        records = [_make_mock_record("img_001")]
        batch = SequenceBatch(
            sequence_id="seq_1",
            collection_date=date(2026, 7, 21),
            title="Test Seq",
            records=records,
        )

        self.api_client.find_open_upload_set = AsyncMock(return_value={"id": "us_123"})
        self.api_client.list_upload_set_files = AsyncMock(return_value={"files": []})
        self.api_client.complete_upload_set = AsyncMock()
        # 始終未 ready
        self.api_client.get_upload_set = AsyncMock(return_value={"completed": True, "dispatched": False, "ready": False})
        self.uploader.safe_upload_uploadset_file = AsyncMock(return_value=True)

        res = await self.uploader.upload_sequence(batch)

        self.assertEqual(res["successful"], 1)
        self.assertEqual(self.api_client.get_upload_set.await_count, 120)  # 600s / 5s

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
