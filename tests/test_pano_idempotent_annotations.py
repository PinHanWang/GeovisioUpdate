"""
360 全景上傳辨識框冪等寫入單元測試（第五批 Task 1，全 mock，零網路請求）

涵蓋完成條件全部要求：
1. fetch_item_state 自組 GET /api/collections/{cid}/items/{iid}、帶 Bearer token、日誌與例外不含 token、非 200／網路例外拋 ItemStateFetchError
2. annotation_key 對伺服器格式與本地格式算出相同鍵，浮點與整數座標不影響，支援 Polygon 與 BBox
3. 全部是新框 → 全寫入；部分已存在 → 只寫缺的；全部已存在 → 不寫；查詢失敗 → fail-closed 不盲寫且全記失敗
4. 部分失敗不得標記 annotations_done=True
5. 模擬「第 3 個框寫入後中斷、狀態檔未更新，重跑不重複」
6. 沒有 annotations 的記錄不呼叫 fetch_item_state，行為不變
"""

import asyncio
import datetime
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
from src.pano.uploader import (
    ItemNotReadyError,
    ItemStateFetchError,
    PanoImageUploader,
    PanoUploadRunner,
    PanoUploadStateStore,
    annotation_key,
    fetch_item_state,
)


def _minimal_jpeg(width: int, height: int) -> bytes:
    sof = struct.pack(">BHHB", 8, height, width, 1) + b"\x01\x11\x00"
    return b"\xff\xd8\xff\xc0" + struct.pack(">H", len(sof) + 2) + sof + b"\xff\xd9"


def _mock_http_response(status: int, json_body=None, text_body: str = ""):
    resp = MagicMock()
    resp.status = status
    resp.json = AsyncMock(return_value=json_body if json_body is not None else {})
    resp.text = AsyncMock(return_value=text_body)
    cm = MagicMock()
    cm.__aenter__ = AsyncMock(return_value=resp)
    cm.__aexit__ = AsyncMock(return_value=None)
    return cm


def _poly_ann(label: str, x0: int, conf: float = 0.85, model: str = "YoloTraffic-test") -> StandardAnnotation:
    return StandardAnnotation(
        label_key="detection_label",
        label_value=label,
        shape_px={
            "type": "Polygon",
            "coordinates": [[[x0, 1700], [x0 + 60, 1702], [x0 + 60, 1750], [x0, 1749], [x0, 1700]]],
        },
        confidence=conf,
        model_name=model,
    )


def _make_record(keyname: str = "20250527030046764_000000001", seq: int = 1, annotations=()) -> StandardImageRecord:
    return StandardImageRecord(
        keyname=keyname,
        gps_time="2025-05-27T03:00:46.764Z",
        gps_x=121.5116628,
        gps_y=25.02422339,
        seq=seq,
        heading=106.2,
        semantics=(SemanticTag(key="speed", value="20"),),
        annotations=tuple(annotations),
    )


class TestPanoIdempotentAnnotations(unittest.IsolatedAsyncioTestCase):
    """第五批 Task 1：fetch_item_state、annotation_key 與冪等寫入測試（全 mock）"""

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

    def test_annotation_key_matches_local_and_server_formats_and_float_rounding(self):
        local_poly = {
            "type": "Polygon",
            "coordinates": [[[4010, 1707], [4078, 1709], [4078, 1758], [4010, 1757], [4010, 1707]]],
        }
        # 伺服器回傳帶浮點誤差與未閉合 4 點形式，仍應得出完全相同的鍵
        server_poly_float = {
            "type": "Polygon",
            "coordinates": [[[4010.2, 1706.8], [4078.0, 1709.1], [4077.9, 1758.3], [4010.1, 1757.0], [4010.2, 1706.8]]],
        }
        server_poly_unclosed = {
            "type": "Polygon",
            "coordinates": [[[4010.0, 1707.0], [4078.0, 1709.0], [4078.0, 1758.0], [4010.0, 1757.0]]],
        }

        k_local = annotation_key(local_poly, "指25-路名")
        k_float = annotation_key(server_poly_float, "指25-路名")
        k_unclosed = annotation_key(server_poly_unclosed, " 指25-路名 ")
        k_other_label = annotation_key(local_poly, "禁25-禁止停車")

        self.assertIsNotNone(k_local)
        self.assertEqual(k_local, k_float)
        self.assertEqual(k_local, k_unclosed)
        self.assertNotEqual(k_local, k_other_label)

        # BBox 陣列：整數與浮點四捨五入算出相同鍵
        self.assertEqual(
            annotation_key([10, 20, 50, 60], "標誌A"),
            annotation_key([10.2, 19.8, 50.1, 59.9], "標誌A"),
        )
        # 無效形狀回傳 None
        self.assertIsNone(annotation_key({"type": "Point", "coordinates": [1, 2]}, "X"))
        self.assertIsNone(annotation_key(None, "X"))

    async def test_fetch_item_state_sends_bearer_token_parses_fields_and_never_leaks_token(self):
        secret_token = "SUPER_SECRET_BATCH5_TOKEN_999888"
        mock_api = MagicMock(base_url="http://192.168.61.1:13000", auth_config={"static_token": secret_token})
        mock_api.get_token = AsyncMock(return_value=secret_token)

        sample_item = {
            "id": "pic-1",
            "properties": {
                "geovisio:status": "ready",
                "view:azimuth": 106,
                "semantics": [{"key": "keyname", "value": "20250527030046764_000000001"}],
                "annotations": [
                    {
                        "id": "ann-uuid-1",
                        "shape": {"type": "Polygon", "coordinates": [[[100, 1700], [160, 1702], [160, 1750], [100, 1749], [100, 1700]]]},
                        "semantics": [
                            {"key": "detection_label", "value": "指25-路名"},
                            {"key": "detection_confidence[detection_label=指25-路名]", "value": "0.85"},
                        ],
                    }
                ],
            },
        }
        mock_session = MagicMock()
        mock_session.get = MagicMock(return_value=_mock_http_response(200, sample_item))

        state = await fetch_item_state(
            mock_session,
            "http://192.168.61.1:13000/",
            "col-1",
            "pic-1",
            api_client=mock_api,
        )
        self.assertEqual(state.status, "ready")
        self.assertEqual(state.view_azimuth, 106.0)
        self.assertEqual(len(state.annotations), 1)
        self.assertEqual(state.annotations[0].annotation_id, "ann-uuid-1")
        self.assertEqual(
            mock_session.get.call_args.args[0],
            "http://192.168.61.1:13000/api/collections/col-1/items/pic-1",
        )
        self.assertEqual(
            mock_session.get.call_args.kwargs["headers"]["Authorization"],
            f"Bearer {secret_token}",
        )

        # 非 200 丟出 ItemStateFetchError 且錯誤訊息不含 token
        mock_session.get = MagicMock(return_value=_mock_http_response(500, text_body="internal error"))
        with self.assertRaises(ItemStateFetchError) as ctx_500:
            await fetch_item_state(mock_session, "http://192.168.61.1:13000", "col-1", "pic-1", api_client=mock_api)
        self.assertNotIn(secret_token, str(ctx_500.exception))

        # 網路例外丟出 ItemStateFetchError 且不含 token
        mock_session.get = MagicMock(side_effect=aiohttp.ClientError("conn dropped"))
        with self.assertRaises(ItemStateFetchError) as ctx_net:
            await fetch_item_state(mock_session, "http://192.168.61.1:13000", "col-1", "pic-1", api_client=mock_api)
        self.assertNotIn(secret_token, str(ctx_net.exception))

    async def test_idempotent_modes_all_new_partial_existing_all_existing_and_fetch_failure(self):
        ann1 = _poly_ann("指25-路名", x0=100)
        ann2 = _poly_ann("禁25-禁止停車", x0=300)
        ann3 = _poly_ann("限5-最高速限", x0=500)
        rec = _make_record(annotations=(ann1, ann2, ann3))

        def _remote_entry(ann_id: str, ann: StandardAnnotation):
            p = ann.to_api_payload(7680, 3840)
            return {
                "id": ann_id,
                "shape": p["shape"],
                "semantics": [{"key": s["key"], "value": s["value"]} for s in p["semantics"]],
            }

        # 1. 全部是新框 → 全寫入
        mock_api = MagicMock(base_url="http://192.168.61.1:13000", auth_config=None)
        mock_api.create_item_annotation = AsyncMock(return_value={"id": "new-ann"})
        mock_sess = MagicMock()
        mock_sess.get = MagicMock(return_value=_mock_http_response(200, {"properties": {"geovisio:status": "ready", "annotations": []}}))
        uploader = PanoImageUploader(mock_api, mock_sess, verified_base_url="http://192.168.61.1:13000")

        r_all_new = await uploader.write_annotations_for_picture("col-1", "pic-1", rec, 7680, 3840)
        self.assertTrue(r_all_new.annotations_done)
        self.assertEqual(r_all_new.written, 3)
        self.assertEqual(r_all_new.skipped_existing, 0)
        self.assertEqual(r_all_new.failed_indices, ())
        self.assertEqual(mock_api.create_item_annotation.await_count, 3)

        # 2. 部分已存在（ann1、ann3 已存在）→ 只寫缺的 ann2
        mock_api.create_item_annotation.reset_mock()
        mock_sess.get = MagicMock(
            return_value=_mock_http_response(
                200,
                {
                    "properties": {
                        "geovisio:status": "ready",
                        "annotations": [_remote_entry("a1", ann1), _remote_entry("a3", ann3)],
                    }
                },
            )
        )
        r_partial = await uploader.write_annotations_for_picture("col-1", "pic-1", rec, 7680, 3840)
        self.assertTrue(r_partial.annotations_done)
        self.assertEqual(r_partial.written, 1)
        self.assertEqual(r_partial.skipped_existing, 2)
        self.assertEqual(r_partial.failed_indices, ())
        self.assertEqual(mock_api.create_item_annotation.await_count, 1)
        self.assertEqual(mock_api.create_item_annotation.await_args.kwargs["shape"], ann2.to_api_payload(7680, 3840)["shape"])

        # 3. 全部已存在 → 零次 create_item_annotation 呼叫，仍為 annotations_done=True
        mock_api.create_item_annotation.reset_mock()
        mock_sess.get = MagicMock(
            return_value=_mock_http_response(
                200,
                {
                    "properties": {
                        "geovisio:status": "ready",
                        "annotations": [_remote_entry("a1", ann1), _remote_entry("a2", ann2), _remote_entry("a3", ann3)],
                    }
                },
            )
        )
        r_all_exist = await uploader.write_annotations_for_picture("col-1", "pic-1", rec, 7680, 3840)
        self.assertTrue(r_all_exist.annotations_done)
        self.assertEqual(r_all_exist.written, 0)
        self.assertEqual(r_all_exist.skipped_existing, 3)
        self.assertEqual(r_all_exist.failed_indices, ())
        mock_api.create_item_annotation.assert_not_awaited()

        # 4. 查詢失敗（HTTP 503）→ fail-closed 不盲寫，全部記為失敗且 annotations_done=False
        mock_api.create_item_annotation.reset_mock()
        mock_sess.get = MagicMock(return_value=_mock_http_response(503, text_body="service unavailable"))
        with self.assertLogs("src.pano.uploader", level=logging.WARNING):
            r_fetch_fail = await uploader.write_annotations_for_picture("col-1", "pic-1", rec, 7680, 3840)
        self.assertFalse(r_fetch_fail.annotations_done)
        self.assertEqual(r_fetch_fail.written, 0)
        self.assertEqual(r_fetch_fail.skipped_existing, 0)
        self.assertEqual(r_fetch_fail.failed_indices, (1, 2, 3))
        mock_api.create_item_annotation.assert_not_awaited()

    async def test_interrupt_after_third_annotation_and_rerun_causes_zero_duplicates(self):
        """
        模擬「第 3 個框寫入後中斷、狀態檔仍為未完成，重跑不重複」：
        - 照片共 5 個辨識框。
        - 第 1 次執行：寫入第 1、2、3 個框成功存入模擬伺服器，第 4、5 個框因斷線失敗；
          狀態檔記錄 annotations_done=False（且部分失敗不得標記 True）。
        - 第 2 次重跑：不重傳照片，先 GET 查出伺服器已有前 3 個框，略過前 3 個並只補寫第 4、5 個；
          最終伺服器共 5 個框（零重複），狀態檔才更新為 annotations_done=True。
        """
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            images_dir = root / "images"
            state_dir = root / "state"
            images_dir.mkdir()

            anns = tuple(_poly_ann(f"標誌{i}", x0=100 + i * 120) for i in range(1, 6))
            rec = _make_record("20250527030046764_000000001", seq=1, annotations=anns)
            (images_dir / f"{rec.keyname}.jpg").write_bytes(_minimal_jpeg(7680, 3840))

            batch = SequenceBatch(
                sequence_id="pano_idemp_seq",
                collection_date=datetime.date(2025, 5, 27),
                title="IdempSeq",
                project_name="StandardUpload",
                records=[rec],
            )

            # 模擬伺服器端持久化之辨識框清單
            server_annotations = []
            fail_after_count = {"remaining_ok": 3}

            async def _fake_create_ann(collection_id, item_id, shape, semantics):
                if fail_after_count["remaining_ok"] <= 0:
                    raise RuntimeError("simulated mid-write network interrupt")
                fail_after_count["remaining_ok"] -= 1
                entry = {
                    "id": f"srv-ann-{len(server_annotations) + 1}",
                    "shape": shape,
                    "semantics": [{"key": s["key"], "value": s["value"]} for s in semantics],
                }
                server_annotations.append(entry)
                return {"id": entry["id"]}

            def _fake_get(*args, **kwargs):
                url = args[0] if args else kwargs.get("url", "")
                if "/items/" not in str(url):
                    return _mock_http_response(
                        200,
                        {"id": "col-idemp-1", "geovisio:status": "waiting-for-process", "geovisio:visibility": "owner-only"},
                    )
                return _mock_http_response(
                    200,
                    {
                        "id": "pic-1",
                        "properties": {
                            "geovisio:status": "ready",
                            "view:azimuth": 106,
                            "annotations": list(server_annotations),
                        },
                    },
                )

            mock_api = MagicMock(base_url="http://192.168.61.1:13000", auth_config=None)
            mock_api.create_collection = AsyncMock(return_value="col-idemp-1")
            mock_api.wait_item_ready = AsyncMock(return_value=True)
            mock_api.update_item_metadata = AsyncMock(return_value=True)
            mock_api.create_item_annotation = AsyncMock(side_effect=_fake_create_ann)

            mock_session = MagicMock()
            mock_session.post = MagicMock(return_value=_mock_http_response(201, {"id": "pic-1"}))
            mock_session.patch = MagicMock(
                return_value=_mock_http_response(
                    200,
                    {"geovisio:status": "waiting-for-process", "geovisio:visibility": "owner-only"},
                )
            )
            mock_session.get = MagicMock(side_effect=_fake_get)

            # 第 1 次執行：寫入 3 個後中斷（第 4、5 個失敗）
            store1 = PanoUploadStateStore(state_dir)
            uploader1 = PanoImageUploader(mock_api, mock_session, verified_base_url="http://192.168.61.1:13000")
            runner1 = PanoUploadRunner(mock_api, uploader1, store1, title_prefix="__test_360_", max_concurrent=1)

            summary1 = await runner1.run([batch], images_dir)
            self.assertEqual(summary1.uploaded, 1)
            self.assertEqual(summary1.annotations_written, 3)
            self.assertEqual(summary1.annotations_skipped_existing, 0)
            self.assertEqual(summary1.annotations_unwritten, [(rec.keyname, (4, 5))])
            self.assertEqual(len(server_annotations), 3)
            # 確認狀態檔未標記 annotations_done=True
            self.assertFalse(PanoUploadStateStore(state_dir).is_annotations_done(rec.keyname))

            # 第 2 次重跑（伺服器恢復正常）：圖片不重傳，前 3 個略過，只補寫第 4、5 個
            fail_after_count["remaining_ok"] = 10
            mock_session.post.reset_mock()
            mock_api.create_item_annotation.reset_mock()

            store2 = PanoUploadStateStore(state_dir)
            uploader2 = PanoImageUploader(mock_api, mock_session, verified_base_url="http://192.168.61.1:13000")
            runner2 = PanoUploadRunner(mock_api, uploader2, store2, title_prefix="__test_360_", max_concurrent=1)

            summary2 = await runner2.run([batch], images_dir)
            mock_session.post.assert_not_called()
            self.assertEqual(summary2.skipped_state, 1)
            self.assertEqual(summary2.annotations_written, 2)
            self.assertEqual(summary2.annotations_skipped_existing, 3)
            self.assertEqual(summary2.annotations_unwritten, [])
            self.assertEqual(mock_api.create_item_annotation.await_count, 2)
            # 伺服器最終恰為 5 個不重複辨識框
            self.assertEqual(len(server_annotations), 5)
            self.assertTrue(PanoUploadStateStore(state_dir).is_annotations_done(rec.keyname))

            # 即使狀態檔遺失 annotations_done=True，再次直接呼叫 write_annotations_for_picture 亦零寫入
            mock_api.create_item_annotation.reset_mock()
            r3 = await uploader2.write_annotations_for_picture("col-idemp-1", "pic-1", rec, 7680, 3840)
            self.assertTrue(r3.annotations_done)
            self.assertEqual(r3.written, 0)
            self.assertEqual(r3.skipped_existing, 5)
            mock_api.create_item_annotation.assert_not_awaited()

    async def test_record_without_annotations_never_calls_fetch_item_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            img = Path(tmp) / "20250527030046764_000000001.jpg"
            img.write_bytes(_minimal_jpeg(7680, 3840))
            rec = _make_record(annotations=())

            mock_api = MagicMock(base_url="http://192.168.61.1:13000", auth_config=None)
            mock_api.wait_item_ready = AsyncMock(return_value=True)
            mock_api.update_item_metadata = AsyncMock(return_value=True)
            mock_api.create_item_annotation = AsyncMock()
            mock_sess = MagicMock()
            mock_sess.post = MagicMock(return_value=_mock_http_response(201, {"id": "pic-plain"}))
            mock_sess.get = MagicMock()

            uploader = PanoImageUploader(mock_api, mock_sess, verified_base_url="http://192.168.61.1:13000")
            res = await uploader.upload_one("col-1", rec, img)

            self.assertEqual(res.status, "uploaded")
            self.assertTrue(res.annotations_done)
            self.assertEqual(res.annotations_written, 0)
            self.assertEqual(res.annotations_skipped_existing, 0)
            mock_sess.get.assert_not_called()
            mock_api.create_item_annotation.assert_not_awaited()

    async def test_fetch_item_state_classifies_not_ready_vs_general_error(self):
        secret_token = "SECRET_TASK1B_TOKEN_555666"
        mock_api = MagicMock(base_url="http://192.168.61.1:13000", auth_config={"static_token": secret_token})
        mock_api.get_token = AsyncMock(return_value=secret_token)
        mock_sess = MagicMock()

        # 1. aiohttp.ClientError（如 aiohttp 無法解析 102 回應）→ ItemNotReadyError（為 ItemStateFetchError 子類）
        mock_sess.get = MagicMock(side_effect=aiohttp.ClientError("invalid status line 102"))
        with self.assertRaises(ItemNotReadyError) as ctx_ce:
            await fetch_item_state(mock_sess, "http://192.168.61.1:13000", "col-1", "pic-1", api_client=mock_api)
        self.assertIsInstance(ctx_ce.exception, ItemStateFetchError)
        self.assertNotIn(secret_token, str(ctx_ce.exception))

        # 2. asyncio.TimeoutError → ItemNotReadyError
        mock_sess.get = MagicMock(side_effect=asyncio.TimeoutError())
        with self.assertRaises(ItemNotReadyError) as ctx_to:
            await fetch_item_state(mock_sess, "http://192.168.61.1:13000", "col-1", "pic-1", api_client=mock_api)
        self.assertNotIn(secret_token, str(ctx_to.exception))

        # 3. HTTP 102 → ItemNotReadyError
        mock_sess.get = MagicMock(return_value=_mock_http_response(102, text_body="Processing"))
        with self.assertRaises(ItemNotReadyError):
            await fetch_item_state(mock_sess, "http://192.168.61.1:13000", "col-1", "pic-1", api_client=mock_api)

        # 4. 一般 HTTP 500 → ItemStateFetchError 且不是 ItemNotReadyError
        mock_sess.get = MagicMock(return_value=_mock_http_response(500, text_body="server error"))
        with self.assertRaises(ItemStateFetchError) as ctx_500:
            await fetch_item_state(mock_sess, "http://192.168.61.1:13000", "col-1", "pic-1", api_client=mock_api)
        self.assertNotIsInstance(ctx_500.exception, ItemNotReadyError)

        # 5. JSON 解析失敗 → ItemStateFetchError 且不是 ItemNotReadyError
        bad_json_resp = _mock_http_response(200)
        bad_json_resp.__aenter__.return_value.json = AsyncMock(side_effect=ValueError("invalid json"))
        mock_sess.get = MagicMock(return_value=bad_json_resp)
        with self.assertRaises(ItemStateFetchError) as ctx_json:
            await fetch_item_state(mock_sess, "http://192.168.61.1:13000", "col-1", "pic-1", api_client=mock_api)
        self.assertNotIsInstance(ctx_json.exception, ItemNotReadyError)

    async def test_write_annotations_polls_wait_item_ready_on_not_ready_and_skips_on_500(self):
        ann1 = _poly_ann("指25-路名", x0=100)
        ann2 = _poly_ann("禁25-禁止停車", x0=300)
        rec = _make_record(annotations=(ann1, ann2))
        p1 = ann1.to_api_payload(7680, 3840)

        # (A) 初次查詢遇 ClientError（模擬 HTTP 102 處理中）→ 呼叫 wait_item_ready 輪詢到 ready → 重查後只寫缺漏的 ann2
        mock_api = MagicMock(base_url="http://192.168.61.1:13000", auth_config=None)
        mock_api.wait_item_ready = AsyncMock(return_value=True)
        mock_api.create_item_annotation = AsyncMock(return_value={"id": "ann-2-new"})

        mock_sess = MagicMock()
        mock_sess.get = MagicMock(
            side_effect=[
                aiohttp.ClientError("102 Processing cannot be parsed"),
                _mock_http_response(
                    200,
                    {
                        "properties": {
                            "geovisio:status": "ready",
                            "annotations": [
                                {
                                    "id": "existing-1",
                                    "shape": p1["shape"],
                                    "semantics": [{"key": s["key"], "value": s["value"]} for s in p1["semantics"]],
                                }
                            ],
                        }
                    },
                ),
            ]
        )
        uploader = PanoImageUploader(mock_api, mock_sess, verified_base_url="http://192.168.61.1:13000")
        res_ok = await uploader.write_annotations_for_picture("col-1", "pic-1", rec, 7680, 3840)

        mock_api.wait_item_ready.assert_awaited_once_with("col-1", "pic-1", timeout=uploader.item_ready_timeout)
        self.assertEqual(mock_sess.get.call_count, 2)
        self.assertTrue(res_ok.annotations_done)
        self.assertEqual(res_ok.written, 1)
        self.assertEqual(res_ok.skipped_existing, 1)
        self.assertEqual(res_ok.failed_indices, ())
        self.assertEqual(mock_api.create_item_annotation.await_count, 1)

        # (B) 一般 500 錯誤不應觸發 wait_item_ready 輪詢，直接 fail-closed 記失敗
        mock_api_500 = MagicMock(base_url="http://192.168.61.1:13000", auth_config=None)
        mock_api_500.wait_item_ready = AsyncMock(return_value=True)
        mock_api_500.create_item_annotation = AsyncMock()
        mock_sess_500 = MagicMock()
        mock_sess_500.get = MagicMock(return_value=_mock_http_response(500, text_body="boom"))
        up_500 = PanoImageUploader(mock_api_500, mock_sess_500, verified_base_url="http://192.168.61.1:13000")

        res_500 = await up_500.write_annotations_for_picture("col-1", "pic-1", rec, 7680, 3840)
        mock_api_500.wait_item_ready.assert_not_awaited()
        mock_api_500.create_item_annotation.assert_not_awaited()
        self.assertFalse(res_500.annotations_done)
        self.assertEqual(res_500.failed_indices, (1, 2))

    async def test_persistently_not_ready_marks_annotations_unwritten_and_continues_batch(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            images_dir = root / "images"
            state_dir = root / "state"
            images_dir.mkdir()

            rec1 = _make_record("20250527030046764_000000001", seq=1, annotations=(_poly_ann("標誌1", x0=100),))
            rec2 = _make_record("20250527030056774_000000002", seq=2, annotations=(_poly_ann("標誌2", x0=200),))
            for r in (rec1, rec2):
                (images_dir / f"{r.keyname}.jpg").write_bytes(_minimal_jpeg(7680, 3840))

            batch = SequenceBatch(
                sequence_id="pano_not_ready_seq",
                collection_date=datetime.date(2025, 5, 27),
                title="NotReadySeq",
                project_name="StandardUpload",
                records=[rec1, rec2],
            )

            mock_api = MagicMock(base_url="http://192.168.61.1:13000", auth_config=None)
            mock_api.create_collection = AsyncMock(return_value="col-nr-1")
            # rec1: 上傳後 ready=True，但 fetch_item_state 遇 HTTP 102 後再 wait_item_ready 始終 False（未就緒）
            # rec2: 上傳後 ready=True，fetch_item_state 正常 200 並成功寫入辨識框
            mock_api.wait_item_ready = AsyncMock(side_effect=[True, False, True])
            mock_api.update_item_metadata = AsyncMock(return_value=True)
            mock_api.create_item_annotation = AsyncMock(return_value={"id": "ann-rec2"})

            mock_sess = MagicMock()
            mock_sess.post = MagicMock(
                side_effect=[
                    _mock_http_response(201, {"id": "pic-1"}),
                    _mock_http_response(201, {"id": "pic-2"}),
                ]
            )
            mock_sess.patch = MagicMock(
                return_value=_mock_http_response(
                    200,
                    {"geovisio:status": "waiting-for-process", "geovisio:visibility": "owner-only"},
                )
            )
            mock_sess.get = MagicMock(
                side_effect=[
                    _mock_http_response(
                        200,
                        {"id": "col-nr-1", "geovisio:status": "waiting-for-process", "geovisio:visibility": "owner-only"},
                    ),
                    _mock_http_response(102, text_body="Processing"),
                    _mock_http_response(200, {"properties": {"geovisio:status": "ready", "annotations": []}}),
                ]
            )

            store = PanoUploadStateStore(state_dir)
            uploader = PanoImageUploader(mock_api, mock_sess, verified_base_url="http://192.168.61.1:13000")
            runner = PanoUploadRunner(mock_api, uploader, store, title_prefix="__test_360_", max_concurrent=1)

            summary = await runner.run([batch], images_dir)
            self.assertEqual(summary.uploaded, 2)
            self.assertEqual(summary.failed, 0)
            self.assertEqual(summary.annotations_written, 1)
            self.assertEqual(summary.annotations_unwritten, [(rec1.keyname, (1,))])
            self.assertEqual(mock_api.create_item_annotation.await_count, 1)
            self.assertEqual(mock_api.create_item_annotation.await_args.kwargs["item_id"], "pic-2")
            self.assertFalse(PanoUploadStateStore(state_dir).is_annotations_done(rec1.keyname))
            self.assertTrue(PanoUploadStateStore(state_dir).is_annotations_done(rec2.keyname))


if __name__ == "__main__":
    unittest.main()
