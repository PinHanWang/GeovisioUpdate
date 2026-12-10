"""
360 全景上傳辨識框寫入與 dry-run 預覽單元測試（第四批 Task 5，全 mock，零網路請求）

涵蓋完成條件全部要求：
1. Settings 新增 PANO_WRITE_ANNOTATIONS (True) 與 PANO_MAX_ANNOTATIONS_PER_PICTURE (100)
2. 寫入順序嚴格在 wait_item_ready 為 ready 之後；未 ready 不呼叫 create_item_annotation
3. shape 與 semantics 直接取自 StandardAnnotation.to_api_payload(img_width, img_height)（實際圖檔尺寸）
4. 超過 max_annotations_per_picture 上限只寫前 N 個並記錄警告
5. 單框失敗（to_api_payload 回 None、API 回 None 或例外）不中止整張或整批，彙總回報未寫入清單
6. 續傳狀態檔新增 annotations_done（布林），重跑時已完成不重寫；未完成時補寫且不重傳圖片
7. write_annotations=False 時不寫入辨識框
8. 沒有 annotations 的記錄行為與第三批完全相同
9. 全部日誌絕不含 token
10. dry-run 輸出含每張照片辨識框數量及前 2 個完整 shape 與 semantics，不建立 ClientSession/GeoVisioAPIClient
"""

import contextlib
import datetime
import io
import json
import logging
import struct
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from src.config.settings import Settings
from src.models.schema import SemanticTag, SequenceBatch, StandardAnnotation, StandardImageRecord
from src.pano import __main__ as pano_main
from src.pano import uploader as pano_uploader
from src.pano.uploader import PanoImageUploader, PanoUploadRunner, PanoUploadStateStore


def _minimal_jpeg(width: int, height: int) -> bytes:
    sof = struct.pack(">BHHB", 8, height, width, 1) + b"\x01\x11\x00"
    return b"\xff\xd8\xff\xc0" + struct.pack(">H", len(sof) + 2) + sof + b"\xff\xd9"


def _mock_post_response(status: int, json_body=None, text_body: str = ""):
    resp = MagicMock()
    resp.status = status
    resp.json = AsyncMock(return_value=json_body if json_body is not None else {})
    resp.text = AsyncMock(return_value=text_body)
    cm = MagicMock()
    cm.__aenter__ = AsyncMock(return_value=resp)
    cm.__aexit__ = AsyncMock(return_value=None)
    return cm


def _poly_ann(label: str = "指25-路名", conf: float = 0.7563, model: str = "YoloTraffic-test", x0: int = 4010) -> StandardAnnotation:
    return StandardAnnotation(
        label_key="detection_label",
        label_value=label,
        shape_px={
            "type": "Polygon",
            "coordinates": [[[x0, 1707], [x0 + 68, 1709], [x0 + 68, 1758], [x0, 1757], [x0, 1707]]],
        },
        confidence=conf,
        model_name=model,
    )


def _make_record(keyname: str, seq: int = 1, annotations=(), semantics=None) -> StandardImageRecord:
    return StandardImageRecord(
        keyname=keyname,
        gps_time="2025-05-27T03:00:46.764Z",
        gps_x=121.5116628,
        gps_y=25.02422339,
        seq=seq,
        heading=106.2,
        semantics=(SemanticTag(key="speed", value="20"),) if semantics is None else semantics,
        annotations=tuple(annotations),
    )


class TestPanoAnnotationsUpload(unittest.IsolatedAsyncioTestCase):
    """第四批 Task 5：辨識框寫入、續傳與相容性測試（全 mock）"""

    def setUp(self):
        self._img_patch = patch.object(Settings, "IMAGE_BASE_PATH", None)
        self._img_patch.start()

        async def _valid_exif_batch(paths, exiftool_path=None):
            return {
                Path(p).resolve(): {
                    "SourceFile": str(Path(p).resolve()),
                    "GPSLatitude": 25.02422339,
                    "GPSLongitude": 121.5116628,
                    "DateTimeOriginal": "2025:05:27 03:00:46",
                    "GPSImgDirection": 106.2,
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
        self._img_patch.stop()

    def test_settings_defaults_and_no_image_uploader_import(self):
        self.assertIs(Settings.PANO_WRITE_ANNOTATIONS, True)
        self.assertEqual(Settings.PANO_MAX_ANNOTATIONS_PER_PICTURE, 100)
        self.assertFalse(hasattr(pano_uploader, "ImageUploader"))
        self.assertFalse(hasattr(pano_main, "ImageUploader"))

    async def test_annotations_written_strictly_after_ready_with_exact_payload_and_actual_dimensions(self):
        call_order = []
        with tempfile.TemporaryDirectory() as tmp:
            img = Path(tmp) / "20250527030046764_000000001.jpg"
            img.write_bytes(_minimal_jpeg(7680, 3840))

            ann_poly = _poly_ann("指25-路名", 0.7563, "YoloTraffic-test")
            # 用 bbox_norm 驗證確實使用實際 7680x3840 而非 1920x1080 預設尺寸
            ann_bbox = StandardAnnotation(
                label_key="detection_label",
                label_value="禁25-禁止停車",
                bbox_norm=(0.5, 0.5, 0.1, 0.1),
                confidence=0.88,
                model_name="YoloTraffic-test",
            )
            rec = _make_record("20250527030046764_000000001", seq=1, annotations=(ann_poly, ann_bbox))

            mock_api = MagicMock(base_url="http://192.168.61.1:13000", auth_config=None)

            async def _wait_ready(cid, pid, timeout=None):
                call_order.append("wait_item_ready")
                return True

            async def _update_meta(cid, pid, semantics=None):
                call_order.append("update_item_metadata")
                return True

            async def _create_ann(collection_id, item_id, shape, semantics):
                call_order.append(("create_item_annotation", shape, semantics))
                return {"id": f"ann-{len(call_order)}"}

            mock_api.wait_item_ready = AsyncMock(side_effect=_wait_ready)
            mock_api.update_item_metadata = AsyncMock(side_effect=_update_meta)
            mock_api.create_item_annotation = AsyncMock(side_effect=_create_ann)

            mock_session = MagicMock()
            mock_session.patch = MagicMock(return_value=_mock_post_response(200, {"geovisio:status": "waiting-for-process", "geovisio:visibility": "owner-only"}))
            mock_session.get = MagicMock(
                side_effect=lambda url, **kwargs: (
                    _mock_post_response(200, {"properties": {"geovisio:status": "ready", "annotations": []}})
                    if "/items/" in url
                    else _mock_post_response(200, {"id": "col-ann-1", "geovisio:status": "waiting-for-process", "geovisio:visibility": "owner-only"})
                )
            )

            def _post(*args, **kwargs):
                call_order.append("post_picture")
                return _mock_post_response(201, {"id": "pic-1"})

            mock_session.post = MagicMock(side_effect=_post)

            uploader = PanoImageUploader(
                mock_api,
                mock_session,
                verified_base_url="http://192.168.61.1:13000",
                write_annotations=True,
                max_annotations_per_picture=100,
            )
            res = await uploader.upload_one("col-1", rec, img)

            self.assertEqual(res.status, "uploaded")
            self.assertTrue(res.annotations_done)
            self.assertEqual(res.annotations_written, 2)
            self.assertEqual(res.annotations_failed_indices, ())

            # 嚴格順序：post_picture -> wait_item_ready -> update_item_metadata -> create_item_annotation x2
            self.assertEqual(call_order[0], "post_picture")
            self.assertEqual(call_order[1], "wait_item_ready")
            self.assertEqual(call_order[2], "update_item_metadata")
            self.assertEqual(call_order[3][0], "create_item_annotation")
            self.assertEqual(call_order[4][0], "create_item_annotation")

            # 第 1 個 Polygon shape 與 semantics 與 to_api_payload(7680, 3840) 完全一致
            expected_poly = ann_poly.to_api_payload(7680, 3840)
            self.assertEqual(call_order[3][1], expected_poly["shape"])
            self.assertEqual(call_order[3][2], expected_poly["semantics"])

            # 第 2 個 bbox_norm 驗證確實用 7680x3840（center 3840, 1920; w=768, h=384 -> [3456, 1728, 4224, 2112]）
            self.assertEqual(call_order[4][1], [3456, 1728, 4224, 2112])

    async def test_max_annotations_cap_writes_first_n_and_logs_warning(self):
        with tempfile.TemporaryDirectory() as tmp:
            img = Path(tmp) / "20250527030046764_000000001.jpg"
            img.write_bytes(_minimal_jpeg(7680, 3840))
            anns = tuple(_poly_ann(f"標誌{i}", 0.9, "M1", x0=100 + i * 100) for i in range(4))
            rec = _make_record("20250527030046764_000000001", seq=1, annotations=anns)

            mock_api = MagicMock(base_url="http://192.168.61.1:13000", auth_config=None)
            mock_api.wait_item_ready = AsyncMock(return_value=True)
            mock_api.update_item_metadata = AsyncMock(return_value=True)
            mock_api.create_item_annotation = AsyncMock(return_value={"id": "ann-ok"})
            mock_session = MagicMock()
            mock_session.patch = MagicMock(return_value=_mock_post_response(200, {"geovisio:status": "waiting-for-process", "geovisio:visibility": "owner-only"}))
            mock_session.get = MagicMock(
                side_effect=lambda url, **kwargs: (
                    _mock_post_response(200, {"properties": {"geovisio:status": "ready", "annotations": []}})
                    if "/items/" in url
                    else _mock_post_response(200, {"id": "col-ann-1", "geovisio:status": "waiting-for-process", "geovisio:visibility": "owner-only"})
                )
            )
            mock_session.post = MagicMock(return_value=_mock_post_response(201, {"id": "pic-1"}))

            uploader = PanoImageUploader(
                mock_api,
                mock_session,
                verified_base_url="http://192.168.61.1:13000",
                write_annotations=True,
                max_annotations_per_picture=2,
            )
            with self.assertLogs("src.pano.uploader", level=logging.WARNING) as cm:
                res = await uploader.upload_one("col-1", rec, img)

            self.assertEqual(res.annotations_written, 2)
            self.assertTrue(res.annotations_done)
            self.assertEqual(mock_api.create_item_annotation.await_count, 2)
            self.assertTrue(any("超過上限" in m for m in cm.output))

    async def test_single_annotation_failure_and_none_payload_do_not_abort_and_no_token_in_logs(self):
        secret_token = "SECRET_TOKEN_TASK5_NEVER_LOG_123456"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            images_dir = root / "images"
            state_dir = root / "state"
            images_dir.mkdir()

            rec1 = _make_record(
                "20250527030046764_000000001",
                seq=1,
                annotations=(
                    _poly_ann("指25-路名", 0.9, "M1", x0=100),  # #1 成功
                    StandardAnnotation(label_value="", shape_px=None),  # #2 to_api_payload 回 None -> 失敗並繼續
                    _poly_ann("禁25-禁止停車", 0.8, "M1", x0=300),  # #3 API 回 None -> 失敗並繼續
                    _poly_ann("限5-最高速限", 0.7, "M1", x0=500),  # #4 API 拋例外 -> 失敗並繼續
                    _poly_ann("輔2-安全導引", 0.6, "M1", x0=700),  # #5 成功
                ),
            )
            rec2 = _make_record(
                "20250527030056774_000000002",
                seq=2,
                annotations=(_poly_ann("指25-路名", 0.95, "M1", x0=200),),  # 下一張仍正常成功
            )
            for r in (rec1, rec2):
                (images_dir / f"{r.keyname}.jpg").write_bytes(_minimal_jpeg(7680, 3840))

            batch = SequenceBatch(
                sequence_id="pano_ann_seq",
                collection_date=datetime.date(2025, 5, 27),
                title="AnnSeq",
                project_name="StandardUpload",
                records=[rec1, rec2],
            )

            mock_api = MagicMock(base_url="http://192.168.61.1:13000", auth_config={"static_token": secret_token})
            mock_api.get_token = AsyncMock(return_value=secret_token)
            mock_api.create_collection = AsyncMock(return_value="col-ann-1")
            mock_api.wait_item_ready = AsyncMock(return_value=True)
            mock_api.update_item_metadata = AsyncMock(return_value=True)
            mock_api.create_item_annotation = AsyncMock(
                side_effect=[
                    {"id": "a1"},       # rec1 #1 成功
                    None,               # rec1 #3 API 回 None
                    RuntimeError("err"),  # rec1 #4 API 拋例外
                    {"id": "a5"},       # rec1 #5 成功
                    {"id": "b1"},       # rec2 #1 成功
                ]
            )
            mock_session = MagicMock()
            mock_session.patch = MagicMock(return_value=_mock_post_response(200, {"geovisio:status": "waiting-for-process", "geovisio:visibility": "owner-only"}))
            mock_session.get = MagicMock(
                side_effect=lambda url, **kwargs: (
                    _mock_post_response(200, {"properties": {"geovisio:status": "ready", "annotations": []}})
                    if "/items/" in url
                    else _mock_post_response(200, {"id": "col-ann-1", "geovisio:status": "waiting-for-process", "geovisio:visibility": "owner-only"})
                )
            )
            mock_session.post = MagicMock(
                side_effect=[
                    _mock_post_response(201, {"id": "pic-1"}),
                    _mock_post_response(201, {"id": "pic-2"}),
                ]
            )

            uploader = PanoImageUploader(
                mock_api,
                mock_session,
                verified_base_url="http://192.168.61.1:13000",
                write_annotations=True,
                max_annotations_per_picture=100,
            )
            store = PanoUploadStateStore(state_dir)
            runner = PanoUploadRunner(mock_api, uploader, store, title_prefix="__test_360_", max_concurrent=1)

            with self.assertLogs("src.pano.uploader", level=logging.DEBUG) as log_cap:
                summary = await runner.run([batch], images_dir)

            self.assertEqual(summary.uploaded, 2)
            self.assertEqual(summary.failed, 0)
            self.assertEqual(summary.annotations_written, 3)
            self.assertEqual(summary.annotations_unwritten, [(rec1.keyname, (2, 3, 4))])

            # 檢查狀態檔 annotations_done：rec1=False, rec2=True
            state_lines = [json.loads(ln) for ln in store.state_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
            self.assertEqual(len(state_lines), 2)
            self.assertIs(state_lines[0]["annotations_done"], False)
            self.assertIs(state_lines[1]["annotations_done"], True)

            # 日誌絕不可洩漏 token
            self.assertNotIn(secret_token, "\n".join(log_cap.output))

    async def test_resume_skips_completed_annotations_and_backfills_only_incomplete(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            images_dir = root / "images"
            state_dir = root / "state"
            images_dir.mkdir()

            rec_done = _make_record("20250527030046764_000000001", seq=1, annotations=(_poly_ann(),))
            rec_todo = _make_record("20250527030056774_000000002", seq=2, annotations=(_poly_ann("禁25-禁止停車"),))
            for r in (rec_done, rec_todo):
                (images_dir / f"{r.keyname}.jpg").write_bytes(_minimal_jpeg(7680, 3840))

            # 模擬第 1 次執行已寫入狀態檔：rec_done 已完成辨識框，rec_todo 圖片已上傳但辨識框尚未完成
            init_store = PanoUploadStateStore(state_dir)
            init_store.record_uploaded(
                keyname=rec_done.keyname,
                collection_id="col-resume",
                picture_id="pic-done",
                sequence_id="pano_resume",
                annotations_done=True,
            )
            init_store.record_uploaded(
                keyname=rec_todo.keyname,
                collection_id="col-resume",
                picture_id="pic-todo",
                sequence_id="pano_resume",
                annotations_done=False,
            )

            batch = SequenceBatch(
                sequence_id="pano_resume",
                collection_date=datetime.date(2025, 5, 27),
                title="ResumeAnn",
                project_name="StandardUpload",
                records=[rec_done, rec_todo],
            )

            mock_api = MagicMock(base_url="http://192.168.61.1:13000", auth_config=None)
            mock_api.create_collection = AsyncMock()
            mock_api.wait_item_ready = AsyncMock(return_value=True)
            mock_api.create_item_annotation = AsyncMock(return_value={"id": "ann-backfilled"})
            mock_session = MagicMock()
            mock_session.patch = MagicMock(return_value=_mock_post_response(200, {"geovisio:status": "waiting-for-process", "geovisio:visibility": "owner-only"}))
            mock_session.get = MagicMock(
                side_effect=lambda url, **kwargs: (
                    _mock_post_response(200, {"properties": {"geovisio:status": "ready", "annotations": []}})
                    if "/items/" in url
                    else _mock_post_response(200, {"id": "col-ann-1", "geovisio:status": "waiting-for-process", "geovisio:visibility": "owner-only"})
                )
            )

            store2 = PanoUploadStateStore(state_dir)
            uploader = PanoImageUploader(
                mock_api,
                mock_session,
                verified_base_url="http://192.168.61.1:13000",
                write_annotations=True,
            )
            runner = PanoUploadRunner(mock_api, uploader, store2, title_prefix="__test_360_", max_concurrent=1)

            # 第 2 次重跑：不重傳任何圖片、不重寫 rec_done、只補寫 rec_todo
            summary2 = await runner.run([batch], images_dir)
            mock_session.post.assert_not_called()
            mock_api.create_collection.assert_not_awaited()
            self.assertEqual(summary2.skipped_state, 2)
            self.assertEqual(summary2.annotations_written, 1)
            self.assertEqual(mock_api.create_item_annotation.await_count, 1)
            self.assertEqual(mock_api.create_item_annotation.await_args.kwargs["item_id"], "pic-todo")

            # 第 3 次重跑：兩張皆 annotations_done=True，完全不呼叫 create_item_annotation
            mock_api.create_item_annotation.reset_mock()
            mock_api.wait_item_ready.reset_mock()
            store3 = PanoUploadStateStore(state_dir)
            runner3 = PanoUploadRunner(mock_api, uploader, store3, title_prefix="__test_360_", max_concurrent=1)
            summary3 = await runner3.run([batch], images_dir)
            self.assertEqual(summary3.skipped_state, 2)
            self.assertEqual(summary3.annotations_written, 0)
            mock_api.create_item_annotation.assert_not_awaited()
            mock_api.wait_item_ready.assert_not_awaited()

    async def test_write_annotations_false_skips_annotations_and_no_annotations_matches_batch3(self):
        with tempfile.TemporaryDirectory() as tmp:
            img = Path(tmp) / "20250527030046764_000000001.jpg"
            img.write_bytes(_minimal_jpeg(7680, 3840))

            # (A) write_annotations=False：即使有 annotations 也不寫入，且 annotations_done=False
            rec_with_ann = _make_record("20250527030046764_000000001", seq=1, annotations=(_poly_ann(),))
            mock_api_off = MagicMock(base_url="http://192.168.61.1:13000", auth_config=None)
            mock_api_off.wait_item_ready = AsyncMock(return_value=True)
            mock_api_off.update_item_metadata = AsyncMock(return_value=True)
            mock_api_off.create_item_annotation = AsyncMock(return_value={"id": "should-not-happen"})
            sess_off = MagicMock()
            sess_off.post = MagicMock(return_value=_mock_post_response(201, {"id": "pic-off"}))

            up_off = PanoImageUploader(
                mock_api_off,
                sess_off,
                verified_base_url="http://192.168.61.1:13000",
                write_annotations=False,
            )
            res_off = await up_off.upload_one("col-1", rec_with_ann, img)
            self.assertEqual(res_off.status, "uploaded")
            self.assertFalse(res_off.annotations_done)
            self.assertEqual(res_off.annotations_written, 0)
            mock_api_off.create_item_annotation.assert_not_awaited()
            mock_api_off.update_item_metadata.assert_awaited_once()

            # (B) 沒有 annotations 的記錄（write_annotations=True）：行為與第三批完全一致
            rec_no_ann = _make_record("20250527030046764_000000001", seq=1, annotations=())
            mock_api_plain = MagicMock(base_url="http://192.168.61.1:13000", auth_config=None)
            mock_api_plain.wait_item_ready = AsyncMock(return_value=True)
            mock_api_plain.update_item_metadata = AsyncMock(return_value=True)
            mock_api_plain.create_item_annotation = AsyncMock()
            sess_plain = MagicMock()
            sess_plain.post = MagicMock(return_value=_mock_post_response(201, {"id": "pic-plain"}))

            up_plain = PanoImageUploader(
                mock_api_plain,
                sess_plain,
                verified_base_url="http://192.168.61.1:13000",
                write_annotations=True,
            )
            res_plain = await up_plain.upload_one("col-1", rec_no_ann, img)
            self.assertEqual(res_plain.status, "uploaded")
            self.assertTrue(res_plain.attributes_written)
            self.assertTrue(res_plain.annotations_done)
            self.assertEqual(res_plain.annotations_written, 0)
            self.assertEqual(res_plain.annotations_failed_indices, ())
            mock_api_plain.wait_item_ready.assert_awaited_once()
            mock_api_plain.update_item_metadata.assert_awaited_once()
            mock_api_plain.create_item_annotation.assert_not_awaited()

    def test_dry_run_displays_annotation_counts_and_first_two_shapes_and_semantics_without_network(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            images_dir = root / "pano_out"
            images_dir.mkdir()
            kn = "20250527030046764_000000001"
            (images_dir / f"{kn}.jpg").write_bytes(_minimal_jpeg(7680, 3840))
            jsonl_path = images_dir / "records_annotated.jsonl"
            rec_dict = {
                "keyname": kn,
                "capture_time": "2025-05-27T03:00:46.764Z",
                "lon": 121.5116628,
                "lat": 25.02422339,
                "heading": 106.2,
                "sequence_id": "pano_ann_test_20250527",
                "semantics": [{"key": "speed", "value": "0"}],
                "annotations": [
                    {
                        "shape_px": {
                            "type": "Polygon",
                            "coordinates": [[[4010, 1707], [4078, 1709], [4078, 1758], [4010, 1757], [4010, 1707]]],
                        },
                        "label_key": "detection_label",
                        "label_value": "指25-路名",
                        "confidence": 0.7563,
                        "model_name": "YoloTraffic-test",
                    },
                    {
                        "shape_px": {
                            "type": "Polygon",
                            "coordinates": [[[3891, 1887], [3923, 1888], [3923, 1914], [3891, 1914], [3891, 1887]]],
                        },
                        "label_key": "detection_label",
                        "label_value": "輔2-安全導引",
                        "confidence": 0.4712,
                        "model_name": "YoloTraffic-test",
                    },
                    {
                        "shape_px": {
                            "type": "Polygon",
                            "coordinates": [[[4800, 1761], [4844, 1756], [4844, 1918], [4800, 1918], [4800, 1761]]],
                        },
                        "label_key": "detection_label",
                        "label_value": "禁25-禁止停車",
                        "confidence": 0.5411,
                        "model_name": "YoloTraffic-test",
                    },
                ],
            }
            jsonl_path.write_text(json.dumps(rec_dict, ensure_ascii=False) + "\n", encoding="utf-8")

            stdout_buf = io.StringIO()
            with patch.object(Settings, "TMS_GEOVISIO_URL", ""), \
                 patch.object(Settings, "GEOVISIO_API_TOKEN", ""), \
                 patch.object(Settings, "PANO_STATE_DIR", ""), \
                 patch("src.pano.__main__.aiohttp.ClientSession") as mock_sess_cls, \
                 patch("src.pano.uploader.GeoVisioAPIClient") as mock_api_cls, \
                 contextlib.redirect_stdout(stdout_buf):
                rc = pano_main.main(["--input", str(jsonl_path), "--images", str(images_dir), "--dry-run", "--limit", "3"])

            self.assertEqual(rc, 0)
            mock_sess_cls.assert_not_called()
            mock_api_cls.assert_not_called()

            out = stdout_buf.getvalue()
            self.assertIn("辨識框數量: 3 個", out)
            self.assertIn("辨識框 #1 shape", out)
            self.assertIn("辨識框 #2 shape", out)
            self.assertNotIn("辨識框 #3 shape", out)
            self.assertIn("指25-路名", out)
            self.assertIn("輔2-安全導引", out)
            self.assertIn("detection_confidence[detection_label=指25-路名]", out)
            self.assertIn("detection_model[detection_label=指25-路名]", out)


if __name__ == "__main__":
    unittest.main()
