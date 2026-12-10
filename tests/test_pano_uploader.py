"""
360 全景上傳表單組裝、JPEG SOF 尺寸讀取、重試與續傳單元測試（第三批 Task 2 / P5，全 mock）

嚴格規定：不得發出任何真實網路請求，不得讀大檔，測試期間清掉 Settings.IMAGE_BASE_PATH。
"""

import datetime
import io
import json
import logging
import struct
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp

from src.config.settings import Settings
from src.models.schema import SemanticTag, SequenceBatch, StandardAnnotation, StandardImageRecord
from src.pano.guards import StateDirGuardError
from src.pano.jpeg_size import (
    InvalidJpegError,
    is_equirectangular_2_to_1,
    read_jpeg_dimensions,
    read_jpeg_dimensions_from_stream,
)
from src.pano.uploader import (
    MAX_PANO_IMAGE_BYTES,
    PanoImageUploader,
    PanoUploadRunner,
    PanoUploadStateStore,
    build_form_fields,
    build_pano_picture_semantics,
    create_pano_api_client,
)


def _make_minimal_jpeg(width: int, height: int, sof_marker: int = 0xC0, extra_app1: bytes = b"Exif\x00\x00test") -> bytes:
    """合成最小合法 JPEG 位元組（SOI + APP1 + SOF0/1/2 + EOI），不依賴 Pillow。"""
    app1_seg = b"\xff\xe1" + struct.pack(">H", len(extra_app1) + 2) + extra_app1
    # SOF payload: precision(1) + height(2) + width(2) + num_components(1) + 1*3 bytes
    sof_payload = struct.pack(">BHHB", 8, height, width, 1) + b"\x01\x11\x00"
    sof_seg = bytes([0xFF, sof_marker]) + struct.pack(">H", len(sof_payload) + 2) + sof_payload
    return b"\xff\xd8" + app1_seg + sof_seg + b"\xff\xd9"


def _make_record(keyname: str = "20250527025015000_000000001", seq: int = 1, heading=135.9, **kw) -> StandardImageRecord:
    base = dict(
        keyname=keyname,
        gps_time="2025-05-27T02:50:15.000Z",
        gps_x=121.50517596,
        gps_y=25.03345978,
        seq=seq,
        heading=heading,
        semantics=(SemanticTag(key="speed", value="15"),),
    )
    base.update(kw)
    return StandardImageRecord(**base)


def _make_mock_response(status: int, json_body=None, text_body: str = ""):
    resp = MagicMock()
    resp.status = status
    resp.json = AsyncMock(return_value=json_body if json_body is not None else {})
    resp.text = AsyncMock(return_value=text_body)
    cm = MagicMock()
    cm.__aenter__ = AsyncMock(return_value=resp)
    cm.__aexit__ = AsyncMock(return_value=None)
    return cm


class TestJpegSizeReader(unittest.TestCase):
    """純標準庫 JPEG SOF 尺寸讀取測試（合成最小位元組）"""

    def test_reads_sof0_sof1_sof2_dimensions(self):
        for marker in (0xC0, 0xC1, 0xC2):
            with self.subTest(marker=hex(marker)):
                raw = _make_minimal_jpeg(7680, 3840, sof_marker=marker)
                w, h = read_jpeg_dimensions_from_stream(io.BytesIO(raw))
                self.assertEqual((w, h), (7680, 3840))
                self.assertTrue(is_equirectangular_2_to_1(w, h))

    def test_rejects_non_jpeg_truncated_and_missing_sof(self):
        with self.assertRaises(InvalidJpegError):
            read_jpeg_dimensions_from_stream(io.BytesIO(b"\x89PNG\r\n\x1a\n"))
        with self.assertRaises(InvalidJpegError):
            read_jpeg_dimensions_from_stream(io.BytesIO(b"\xff\xd8\xff\xe1\x00\x20short"))
        with self.assertRaises(InvalidJpegError):
            read_jpeg_dimensions_from_stream(io.BytesIO(b"\xff\xd8\xff\xd9"))
        with self.assertRaises(InvalidJpegError):
            read_jpeg_dimensions_from_stream(io.BytesIO(_make_minimal_jpeg(0, 3840)))

    def test_reads_from_disk_and_missing_file_raises(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "pano.jpg"
            p.write_bytes(_make_minimal_jpeg(7680, 3840))
            self.assertEqual(read_jpeg_dimensions(p), (7680, 3840))
            with self.assertRaises(FileNotFoundError):
                read_jpeg_dimensions(Path(tmp) / "missing.jpg")


class TestPanoFormAndUploader(unittest.IsolatedAsyncioTestCase):
    """Task 2 表單組裝、重試、續傳、token 隱藏與屬性寫入測試（全 mock）"""

    def setUp(self):
        self._img_base_patch = patch.object(Settings, "IMAGE_BASE_PATH", None)
        self._img_base_patch.start()

        async def _valid_exif_batch(paths, exiftool_path=None):
            return {
                Path(p).resolve(): {
                    "SourceFile": str(Path(p).resolve()),
                    "GPSLatitude": 25.03345978,
                    "GPSLongitude": 121.50517596,
                    "DateTimeOriginal": "2025:05:27 02:50:15",
                    "GPSImgDirection": 135.9,
                    "ProjectionType": "equirectangular",
                    "FullPanoWidthPixels": 7680,
                    "FullPanoHeightPixels": 3840,
                }
                for p in paths
            }

        self._exif_patch = patch("src.pano.uploader.read_exiftool_metadata_batch", side_effect=_valid_exif_batch)
        self._exif_patch.start()

    def tearDown(self):
        self._exif_patch.stop()
        self._img_base_patch.stop()

    def test_build_form_fields_heading_gpano_and_actual_dimensions(self):
        rec = _make_record(heading=135.9)
        fields = build_form_fields(
            rec,
            Path("a.jpg"),
            7680,
            3840,
            send_gpano_overrides=True,
            is_blurred=True,
        )
        # heading 必須為分數字串 "1359/10"（P6c 定案），寬高取實際參數而非 1920x1080
        self.assertEqual(
            fields,
            [
                ("position", "1"),
                ("isBlurred", "true"),
                ("override_capture_time", "2025-05-27T02:50:15.000Z"),
                ("override_latitude", "25.03345978"),
                ("override_longitude", "121.50517596"),
                ("override_Exif.GPSInfo.GPSImgDirection", "1359/10"),
                ("override_Exif.GPSInfo.GPSImgDirectionRef", "T"),
                ("override_Xmp.GPano.ProjectionType", "equirectangular"),
                ("override_Xmp.GPano.FullPanoWidthPixels", "7680"),
                ("override_Xmp.GPano.FullPanoHeightPixels", "3840"),
            ],
        )

        # 無 heading 且關閉 send_gpano_overrides 與 is_blurred=False
        rec_no_hdg = _make_record(heading=None)
        fields_off = build_form_fields(
            rec_no_hdg,
            Path("a.jpg"),
            5760,
            2880,
            send_gpano_overrides=False,
            is_blurred=False,
        )
        keys_off = [k for k, _ in fields_off]
        self.assertNotIn("override_Exif.GPSInfo.GPSImgDirection", keys_off)
        self.assertNotIn("override_Exif.GPSInfo.GPSImgDirectionRef", keys_off)
        self.assertNotIn("override_Xmp.GPano.ProjectionType", keys_off)
        self.assertIn(("isBlurred", "false"), fields_off)

    def test_create_pano_api_client_forces_dry_run_false_even_when_backfill_dry_run_true(self):
        mock_session = MagicMock()
        with patch.object(Settings, "BACKFILL_DRY_RUN", True):
            client = create_pano_api_client("http://192.168.61.1:13000", mock_session, auth_config=None)
        self.assertIs(client.dry_run, False)
        self.assertEqual(client.base_url, "http://192.168.61.1:13000")

        with patch("src.pano.uploader.GeoVisioAPIClient") as mock_cls:
            create_pano_api_client("http://192.168.61.1:13000", mock_session, auth_config={"static_token": "tok"})
            mock_cls.assert_called_once_with(
                base_url="http://192.168.61.1:13000",
                session=mock_session,
                auth_config={"static_token": "tok"},
                dry_run=False,
            )

    def test_annotations_logged_and_ignored_in_semantics(self):
        rec = _make_record(
            annotations=(StandardAnnotation(label_value="標線", bbox_norm=(0.5, 0.5, 0.1, 0.1)),)
        )
        with self.assertLogs("src.pano.uploader", level=logging.WARNING) as cm:
            sem = build_pano_picture_semantics(rec, include_keyname=True)
        self.assertTrue(any("annotations" in msg for msg in cm.output))
        self.assertEqual(
            sem,
            [
                {"key": "keyname", "value": rec.keyname, "action": "add"},
                {"key": "speed", "value": "15", "action": "add"},
            ],
        )

    async def test_rejects_non_2_to_1_image_without_posting(self):
        with tempfile.TemporaryDirectory() as tmp:
            img = Path(tmp) / "flat.jpg"
            img.write_bytes(_make_minimal_jpeg(1920, 1080))
            mock_session = MagicMock()
            mock_api = MagicMock(base_url="http://192.168.61.1:13000", auth_config=None)
            uploader = PanoImageUploader(mock_api, mock_session, verified_base_url="http://192.168.61.1:13000")

            res = await uploader.upload_one("col-1", _make_record(), img)
            self.assertEqual(res.status, "failed")
            self.assertIn("2:1", res.error or "")
            mock_session.post.assert_not_called()

    async def test_http_201_409_500_retry_500_exhausted_400_and_no_token_in_logs(self):
        secret_token = "SUPER_SECRET_JWT_TOKEN_DO_NOT_LOG_987654"
        with tempfile.TemporaryDirectory() as tmp:
            img = Path(tmp) / "20250527025015000_000000001.jpg"
            img.write_bytes(_make_minimal_jpeg(7680, 3840))

            mock_api = MagicMock()
            mock_api.base_url = "http://192.168.61.1:13000"
            mock_api.auth_config = {"static_token": secret_token}
            mock_api.get_token = AsyncMock(return_value=secret_token)
            mock_api.wait_item_ready = AsyncMock(return_value=True)
            mock_api.update_item_metadata = AsyncMock(return_value=True)

            with patch.object(Settings, "RETRY_ATTEMPTS", 3), \
                 patch.object(Settings, "RETRY_MIN_WAIT", 0), \
                 patch.object(Settings, "RETRY_MAX_WAIT", 0), \
                 patch.object(Settings, "ENABLE_KEYNAME_SEMANTIC", True):

                with self.assertLogs("src.pano.uploader", level=logging.DEBUG) as log_cap:
                    # 1. 201 成功
                    sess_201 = MagicMock()
                    sess_201.post = MagicMock(return_value=_make_mock_response(201, {"id": "pic-201"}))
                    up = PanoImageUploader(mock_api, sess_201, verified_base_url="http://192.168.61.1:13000")
                    r201 = await up.upload_one("col-1", _make_record(), img)
                    self.assertEqual(r201.status, "uploaded")
                    self.assertEqual(r201.picture_id, "pic-201")
                    self.assertTrue(r201.attributes_written)
                    mock_api.get_token.assert_awaited()
                    sent_url = sess_201.post.call_args.args[0]
                    self.assertEqual(sent_url, "http://192.168.61.1:13000/api/collections/col-1/items")
                    self.assertEqual(
                        sess_201.post.call_args.kwargs["headers"]["Authorization"],
                        f"Bearer {secret_token}",
                    )

                    # 2. 409 跳過（不重試）
                    sess_409 = MagicMock()
                    sess_409.post = MagicMock(return_value=_make_mock_response(409, text_body="already exists"))
                    up_409 = PanoImageUploader(mock_api, sess_409, verified_base_url="http://192.168.61.1:13000")
                    r409 = await up_409.upload_one("col-1", _make_record(), img)
                    self.assertEqual(r409.status, "skipped_409")
                    self.assertEqual(sess_409.post.call_count, 1)

                    # 3. 500 重試後成功
                    sess_500_ok = MagicMock()
                    sess_500_ok.post = MagicMock(
                        side_effect=[
                            _make_mock_response(500, text_body="temp err"),
                            _make_mock_response(201, {"id": "pic-retry-ok"}),
                        ]
                    )
                    up_retry = PanoImageUploader(mock_api, sess_500_ok, verified_base_url="http://192.168.61.1:13000")
                    r_retry = await up_retry.upload_one("col-1", _make_record(), img)
                    self.assertEqual(r_retry.status, "uploaded")
                    self.assertEqual(r_retry.picture_id, "pic-retry-ok")
                    self.assertEqual(sess_500_ok.post.call_count, 2)

                    # 4. 500 重試耗盡失敗
                    sess_500_fail = MagicMock()
                    sess_500_fail.post = MagicMock(
                        side_effect=[
                            _make_mock_response(500, text_body="err1"),
                            _make_mock_response(502, text_body="err2"),
                            _make_mock_response(503, text_body="err3"),
                        ]
                    )
                    up_fail = PanoImageUploader(mock_api, sess_500_fail, verified_base_url="http://192.168.61.1:13000")
                    r_fail = await up_fail.upload_one("col-1", _make_record(), img)
                    self.assertEqual(r_fail.status, "failed")
                    self.assertEqual(sess_500_fail.post.call_count, 3)

                    # 5. 400 不重試
                    sess_400 = MagicMock()
                    sess_400.post = MagicMock(return_value=_make_mock_response(400, text_body="bad request"))
                    up_400 = PanoImageUploader(mock_api, sess_400, verified_base_url="http://192.168.61.1:13000")
                    r_400 = await up_400.upload_one("col-1", _make_record(), img)
                    self.assertEqual(r_400.status, "failed")
                    self.assertEqual(sess_400.post.call_count, 1)

                # 全部日誌絕不可包含 token
                all_logs = "\n".join(log_cap.output)
                self.assertNotIn(secret_token, all_logs)

    async def test_create_collection_none_is_fatal_for_sequence(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            images_dir = root / "images"
            state_dir = root / "state"
            images_dir.mkdir()
            rec1 = _make_record("20250527025015000_000000001", seq=1)
            (images_dir / f"{rec1.keyname}.jpg").write_bytes(_make_minimal_jpeg(7680, 3840))

            batch = SequenceBatch(
                sequence_id="pano_seq_1",
                collection_date=datetime.date(2025, 5, 27),
                title="T1",
                project_name="StandardUpload",
                records=[rec1],
            )
            mock_api = MagicMock(base_url="http://192.168.61.1:13000", auth_config=None)
            mock_api.create_collection = AsyncMock(return_value=None)
            mock_session = MagicMock()
            uploader = PanoImageUploader(mock_api, mock_session, verified_base_url="http://192.168.61.1:13000")
            store = PanoUploadStateStore(state_dir)
            runner = PanoUploadRunner(mock_api, uploader, store, title_prefix="__test_360_", max_concurrent=1)

            summary = await runner.run([batch], images_dir)
            self.assertEqual(summary.failed_sequences, ["pano_seq_1"])
            self.assertEqual(summary.failed, 1)
            self.assertEqual(summary.uploaded, 0)
            mock_session.post.assert_not_called()

    async def test_resume_skips_uploaded_keynames_reuses_collection_and_tolerates_unready_attrs(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            images_dir = root / "images"
            state_dir = root / "state"
            images_dir.mkdir()
            rec1 = _make_record("20250527025015000_000000001", seq=1)
            rec2 = _make_record("20250527025016001_000000002", seq=2)
            rec3 = _make_record("20250527025017002_000000003", seq=3)
            for r in (rec1, rec2, rec3):
                (images_dir / f"{r.keyname}.jpg").write_bytes(_make_minimal_jpeg(7680, 3840))

            # 預先在狀態檔寫入 rec1（已屬於 col-existing）
            store_init = PanoUploadStateStore(state_dir)
            store_init.record_uploaded(
                keyname=rec1.keyname,
                collection_id="col-existing",
                picture_id="pic-1",
                sequence_id="pano_seq_resume",
            )

            batch = SequenceBatch(
                sequence_id="pano_seq_resume",
                collection_date=datetime.date(2025, 5, 27),
                title="ResumeSeq",
                project_name="StandardUpload",
                records=[rec1, rec2, rec3],
            )

            mock_api = MagicMock(base_url="http://192.168.61.1:13000", auth_config=None)
            mock_api.create_collection = AsyncMock(return_value="should-not-be-called")
            # rec2 等不到 ready（False），rec3 正常 ready（True）-> 不中止整批
            mock_api.wait_item_ready = AsyncMock(side_effect=[False, True])
            mock_api.update_item_metadata = AsyncMock(return_value=True)

            mock_session = MagicMock()
            mock_session.post = MagicMock(
                side_effect=[
                    _make_mock_response(201, {"id": "pic-2"}),
                    _make_mock_response(201, {"id": "pic-3"}),
                ]
            )

            store = PanoUploadStateStore(state_dir)
            uploader = PanoImageUploader(mock_api, mock_session, verified_base_url="http://192.168.61.1:13000")
            runner = PanoUploadRunner(mock_api, uploader, store, title_prefix="__test_360_", max_concurrent=1)

            summary = await runner.run([batch], images_dir)
            # 沿用 col-existing，不重建序列
            mock_api.create_collection.assert_not_awaited()
            self.assertEqual(summary.skipped_state, 1)
            self.assertEqual(summary.uploaded, 2)
            self.assertEqual(summary.failed, 0)
            self.assertEqual(summary.attributes_unwritten_keynames, [rec2.keyname])

            # 驗證狀態檔已追加 rec2 與 rec3（共 3 行）
            lines = [json.loads(ln) for ln in store.state_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
            self.assertEqual(len(lines), 3)
            self.assertEqual([x["keyname"] for x in lines], [rec1.keyname, rec2.keyname, rec3.keyname])

    def test_state_store_rejects_empty_or_d_drive_state_dir(self):
        with self.assertRaises(StateDirGuardError):
            PanoUploadStateStore(Path(r"D:\bad_state"))

    async def test_post_picture_sends_memory_bytes_not_file_object(self):
        """第七批 Task 1：picture 欄位必須為記憶體 bytes，不得為已開啟的檔案物件，且欄位順序不變"""
        with tempfile.TemporaryDirectory() as tmp:
            raw_bytes = _make_minimal_jpeg(7680, 3840)
            img = Path(tmp) / "20250527025015000_000000001.jpg"
            img.write_bytes(raw_bytes)

            captured_forms: list[aiohttp.FormData] = []

            def _capture_post(url, data=None, headers=None, timeout=None):
                captured_forms.append(data)
                return _make_mock_response(202, {"id": "pic-mem-1"})

            mock_api = MagicMock(base_url="http://192.168.61.1:13000", auth_config=None)
            mock_api.wait_item_ready = AsyncMock(return_value=True)
            mock_api.update_item_metadata = AsyncMock(return_value=True)
            mock_session = MagicMock()
            mock_session.post = MagicMock(side_effect=_capture_post)

            uploader = PanoImageUploader(mock_api, mock_session, verified_base_url="http://192.168.61.1:13000")
            res = await uploader.upload_one("col-1", _make_record(), img, preflight_checked=True)

            self.assertEqual(res.status, "uploaded")
            self.assertEqual(res.picture_id, "pic-mem-1")
            self.assertEqual(len(captured_forms), 1)
            form = captured_forms[0]
            self.assertIsInstance(form, aiohttp.FormData)

            # 檢查 FormData._fields：最後一筆應為 picture，其值為 bytes 且非檔案物件
            field_names = [type_opts["name"] for type_opts, _headers, _val in form._fields]
            self.assertEqual(field_names[-1], "picture")
            self.assertEqual(field_names[0], "position")

            pic_opts, pic_headers, pic_val = form._fields[-1]
            self.assertIsInstance(pic_val, bytes)
            self.assertNotIsInstance(pic_val, io.IOBase)
            self.assertEqual(pic_val, raw_bytes)
            self.assertEqual(pic_opts.get("filename"), img.name)
            self.assertEqual(pic_headers.get("Content-Type"), "image/jpeg")

    async def test_retry_rebuilds_fresh_form_data_with_complete_bytes(self):
        """第八批 Task 1（原第七批測試更新）：第 1 次 bytes 連線例外、第 2 次改為 stream 成功，兩次皆為全新 FormData 且內容相同"""
        secret_token = "SECRET_BATCH8_NEVER_LOG_TOKEN_111"
        with tempfile.TemporaryDirectory() as tmp:
            raw_bytes = _make_minimal_jpeg(7680, 3840)
            img = Path(tmp) / "20250527025015000_000000001.jpg"
            img.write_bytes(raw_bytes)

            captured_forms: list[aiohttp.FormData] = []
            captured_kinds: list[str] = []
            captured_payloads: list[bytes] = []
            attempt = {"n": 0}

            def _flaky_post(url, data=None, headers=None, timeout=None):
                attempt["n"] += 1
                captured_forms.append(data)
                _opts, _hdrs, pic_val = data._fields[-1]
                if isinstance(pic_val, bytes):
                    captured_kinds.append("bytes")
                    captured_payloads.append(pic_val)
                elif isinstance(pic_val, io.IOBase):
                    captured_kinds.append("stream")
                    captured_payloads.append(pic_val.read())
                else:
                    captured_kinds.append(type(pic_val).__name__)
                    captured_payloads.append(b"")
                if attempt["n"] == 1:
                    raise aiohttp.ClientOSError(64, "指定的網路名稱無法使用")
                return _make_mock_response(202, {"id": "pic-retry-stream-ok"})

            mock_api = MagicMock(base_url="http://192.168.61.1:13000", auth_config={"static_token": secret_token})
            mock_api.get_token = AsyncMock(return_value=secret_token)
            mock_api.wait_item_ready = AsyncMock(return_value=True)
            mock_api.update_item_metadata = AsyncMock(return_value=True)
            mock_session = MagicMock()
            mock_session.post = MagicMock(side_effect=_flaky_post)

            with patch.object(Settings, "RETRY_ATTEMPTS", 3), \
                 patch.object(Settings, "RETRY_MIN_WAIT", 0), \
                 patch.object(Settings, "RETRY_MAX_WAIT", 0):
                uploader = PanoImageUploader(mock_api, mock_session, verified_base_url="http://192.168.61.1:13000")
                with self.assertLogs("src.pano.uploader", level=logging.DEBUG) as log_cap:
                    res = await uploader.upload_one("col-1", _make_record(), img, preflight_checked=True)

            self.assertEqual(res.status, "uploaded")
            self.assertEqual(res.picture_id, "pic-retry-stream-ok")
            self.assertEqual(len(captured_forms), 2)
            # 兩次嘗試絕不可重用同一個 FormData 實例
            self.assertIsNot(captured_forms[0], captured_forms[1])
            # 第 1 次 bytes、第 2 次 stream（檔案物件），內容逐位元組相同
            self.assertEqual(captured_kinds, ["bytes", "stream"])
            self.assertEqual(captured_payloads, [raw_bytes, raw_bytes])
            # 日誌包含兩種方式與成功嘗試資訊，且絕不含 token
            all_logs = "\n".join(log_cap.output)
            self.assertIn("method=bytes", all_logs)
            self.assertIn("method=stream", all_logs)
            self.assertIn("attempt=2", all_logs)
            self.assertNotIn(secret_token, all_logs)

    async def test_retry_alternates_bytes_stream_bytes_on_connection_errors_and_exhaustion(self):
        """第八批 Task 1：1:bytes → 2:stream → 3:bytes 輪流成功，以及三次皆中斷時重試耗盡回報失敗"""
        secret_token = "SECRET_BATCH8_ALT_TOKEN_222"
        with tempfile.TemporaryDirectory() as tmp:
            raw_bytes = _make_minimal_jpeg(7680, 3840)
            img = Path(tmp) / "20250527025015000_000000001.jpg"
            img.write_bytes(raw_bytes)

            mock_api = MagicMock(base_url="http://192.168.61.1:13000", auth_config={"static_token": secret_token})
            mock_api.get_token = AsyncMock(return_value=secret_token)
            mock_api.wait_item_ready = AsyncMock(return_value=True)
            mock_api.update_item_metadata = AsyncMock(return_value=True)

            with patch.object(Settings, "RETRY_ATTEMPTS", 3), \
                 patch.object(Settings, "RETRY_MIN_WAIT", 0), \
                 patch.object(Settings, "RETRY_MAX_WAIT", 0):
                # (A) 第 1 次 bytes 連線例外、第 2 次 stream 斷線、第 3 次 bytes 成功
                forms_a: list[aiohttp.FormData] = []
                kinds_a: list[str] = []
                payloads_a: list[bytes] = []
                n_a = {"n": 0}

                def _post_third_ok(url, data=None, headers=None, timeout=None):
                    n_a["n"] += 1
                    forms_a.append(data)
                    _o, _h, pv = data._fields[-1]
                    if isinstance(pv, bytes):
                        kinds_a.append("bytes")
                        payloads_a.append(pv)
                    elif isinstance(pv, io.IOBase):
                        kinds_a.append("stream")
                        payloads_a.append(pv.read())
                    if n_a["n"] == 1:
                        raise aiohttp.ClientOSError(64, "指定的網路名稱無法使用")
                    if n_a["n"] == 2:
                        raise aiohttp.ServerDisconnectedError("server disconnected")
                    return _make_mock_response(202, {"id": "pic-third-ok"})

                sess_a = MagicMock()
                sess_a.post = MagicMock(side_effect=_post_third_ok)
                up_a = PanoImageUploader(mock_api, sess_a, verified_base_url="http://192.168.61.1:13000")
                with self.assertLogs("src.pano.uploader", level=logging.DEBUG) as logs_a:
                    res_a = await up_a.upload_one("col-1", _make_record(), img, preflight_checked=True)

                self.assertEqual(res_a.status, "uploaded")
                self.assertEqual(res_a.picture_id, "pic-third-ok")
                self.assertEqual(len(forms_a), 3)
                self.assertEqual(len({id(f) for f in forms_a}), 3)
                self.assertEqual(kinds_a, ["bytes", "stream", "bytes"])
                self.assertEqual(payloads_a, [raw_bytes, raw_bytes, raw_bytes])
                joined_a = "\n".join(logs_a.output)
                self.assertIn("attempt=3, method=bytes", joined_a)
                self.assertIn("method=stream", joined_a)
                self.assertNotIn(secret_token, joined_a)

                # (B) 三次皆連線例外：重試耗盡回報失敗，順序同樣為 bytes -> stream -> bytes
                kinds_b: list[str] = []

                def _post_always_fail(url, data=None, headers=None, timeout=None):
                    _o, _h, pv = data._fields[-1]
                    kinds_b.append("bytes" if isinstance(pv, bytes) else "stream")
                    raise aiohttp.ClientOSError(64, "指定的網路名稱無法使用")

                sess_b = MagicMock()
                sess_b.post = MagicMock(side_effect=_post_always_fail)
                up_b = PanoImageUploader(mock_api, sess_b, verified_base_url="http://192.168.61.1:13000")
                res_b = await up_b.upload_one("col-1", _make_record(), img, preflight_checked=True)

                self.assertEqual(res_b.status, "failed")
                self.assertEqual(sess_b.post.call_count, 3)
                self.assertEqual(kinds_b, ["bytes", "stream", "bytes"])

                # (C) 409 與 400 不重試且只用 bytes
                kinds_409: list[str] = []

                def _post_409(url, data=None, headers=None, timeout=None):
                    _o, _h, pv = data._fields[-1]
                    kinds_409.append("bytes" if isinstance(pv, bytes) else "stream")
                    return _make_mock_response(409, text_body="dup")

                sess_409 = MagicMock()
                sess_409.post = MagicMock(side_effect=_post_409)
                up_409 = PanoImageUploader(mock_api, sess_409, verified_base_url="http://192.168.61.1:13000")
                r_409 = await up_409.upload_one("col-1", _make_record(), img, preflight_checked=True)
                self.assertEqual(r_409.status, "skipped_409")
                self.assertEqual(kinds_409, ["bytes"])

                kinds_400: list[str] = []

                def _post_400(url, data=None, headers=None, timeout=None):
                    _o, _h, pv = data._fields[-1]
                    kinds_400.append("bytes" if isinstance(pv, bytes) else "stream")
                    return _make_mock_response(400, text_body="bad")

                sess_400 = MagicMock()
                sess_400.post = MagicMock(side_effect=_post_400)
                up_400 = PanoImageUploader(mock_api, sess_400, verified_base_url="http://192.168.61.1:13000")
                r_400 = await up_400.upload_one("col-1", _make_record(), img, preflight_checked=True)
                self.assertEqual(r_400.status, "failed")
                self.assertEqual(kinds_400, ["bytes"])

    async def test_missing_file_returns_failed_without_unhandled_exception(self):
        """第七批 Task 1：檔案不存在時回報失敗、不丟出未處理例外、不呼叫 POST"""
        with tempfile.TemporaryDirectory() as tmp:
            missing_img = Path(tmp) / "not_found.jpg"
            mock_api = MagicMock(base_url="http://192.168.61.1:13000", auth_config=None)
            mock_session = MagicMock()
            uploader = PanoImageUploader(mock_api, mock_session, verified_base_url="http://192.168.61.1:13000")

            # 1. 透過 upload_one
            res = await uploader.upload_one("col-1", _make_record(), missing_img, preflight_checked=True)
            self.assertEqual(res.status, "failed")
            self.assertTrue(bool(res.error))
            mock_session.post.assert_not_called()

            # 2. 直接呼叫 _post_picture_once（bytes 與 stream 皆安全回報 file_error）
            for m in ("bytes", "stream"):
                outcome, pic_id, err_msg = await uploader._post_picture_once(
                    "http://192.168.61.1:13000/api/collections/col-1/items",
                    [("position", "1")],
                    missing_img,
                    "missing_key",
                    method=m,
                )
                self.assertEqual(outcome, "file_error")
                self.assertIsNone(pic_id)
                self.assertIn("不存在", err_msg or "")
            mock_session.post.assert_not_called()

    async def test_rejects_image_exceeding_50mb_limit_without_reading_into_memory(self):
        """第七／八批 Task 1：超過 50 MB 上限的檔案於 bytes 與 stream 兩條路徑皆必須被拒絕且不呼叫 POST"""
        self.assertEqual(MAX_PANO_IMAGE_BYTES, 50 * 1024 * 1024)
        with tempfile.TemporaryDirectory() as tmp:
            raw_bytes = _make_minimal_jpeg(7680, 3840)
            img = Path(tmp) / "oversized_sim.jpg"
            img.write_bytes(raw_bytes)
            self.assertGreater(len(raw_bytes), 10)

            mock_api = MagicMock(base_url="http://192.168.61.1:13000", auth_config=None)
            mock_session = MagicMock()
            uploader = PanoImageUploader(mock_api, mock_session, verified_base_url="http://192.168.61.1:13000")

            # 1. bytes 路徑（經由 upload_one）：不呼叫 read_bytes 與 session.post
            with patch("src.pano.uploader.MAX_PANO_IMAGE_BYTES", 10), \
                 patch.object(Path, "read_bytes", side_effect=AssertionError("超過上限不應呼叫 read_bytes")):
                res = await uploader.upload_one("col-1", _make_record(), img, preflight_checked=True)

            self.assertEqual(res.status, "failed")
            self.assertIn("超過上限", res.error or "")
            mock_session.post.assert_not_called()

            # 2. stream 路徑（直接呼叫 _post_picture_once(method="stream")）：不呼叫 open 與 session.post
            with patch("src.pano.uploader.MAX_PANO_IMAGE_BYTES", 10), \
                 patch.object(Path, "open", side_effect=AssertionError("超過上限不應呼叫 open")):
                outcome, pic_id, err_msg = await uploader._post_picture_once(
                    "http://192.168.61.1:13000/api/collections/col-1/items",
                    [("position", "1")],
                    img,
                    "oversized_stream",
                    method="stream",
                    attempt_number=2,
                )

            self.assertEqual(outcome, "file_error")
            self.assertIsNone(pic_id)
            self.assertIn("超過上限", err_msg or "")
            mock_session.post.assert_not_called()


if __name__ == "__main__":
    unittest.main()
