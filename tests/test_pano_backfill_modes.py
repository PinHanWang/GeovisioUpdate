"""
360 全景後補模式（--mode annotate / heading / visibility）單元測試（第五批 Task 2，全 mock，零網路請求）

涵蓋完成條件全部要求：
1. 所有非 upload 模式走同一組護欄（埠白名單／禁用埠、--confirm-target、張數上限）
2. 序列完整預期標題保護（僅前綴相符但完整標題不符時整批中止、零寫入，且不呼叫 get_collection_by_id）
3. 照片 keyname 語意不符時略過不寫入
4. annotate / heading 絕不呼叫任何上傳端點（post / create_collection）
5. 狀態檔找不到時改用 --collection-id 分頁查詢 keyname 語意對照，兩者皆找不到記為 not_found 並繼續
6. annotate 遇 ItemNotReadyError（HTTP 102 / ClientError）先用 wait_item_ready 輪詢再冪等寫入
7. heading 圓周差比對（359 vs 0 差 1° 視為相同不送 PATCH；超差才送整數 PATCH）
8. visibility --visible true 沒帶 --confirm-publish 會中止；visible 一律以字串 'true'/'false' 送出並 GET 確認
9. 三種模式 --dry-run 均不建立 ClientSession 與 GeoVisioAPIClient
"""

import contextlib
import datetime
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp

from src.config.settings import Settings
from src.models.schema import SemanticTag, SequenceBatch, StandardAnnotation, StandardImageRecord
from src.pano import __main__ as pano_main
from src.pano.backfill import (
    SequenceTitleMismatchError,
    circular_heading_diff_deg,
    is_heading_within_tolerance,
    run_backfill_annotate,
    run_backfill_heading,
    run_backfill_visibility,
)
from src.pano.registry import PanoCollectionRegistry
from src.pano.uploader import PanoImageUploader, PanoUploadStateStore


def _mock_http_response(status: int, json_body=None, text_body: str = ""):
    resp = MagicMock()
    resp.status = status
    resp.json = AsyncMock(return_value=json_body if json_body is not None else {})
    resp.text = AsyncMock(return_value=text_body)
    cm = MagicMock()
    cm.__aenter__ = AsyncMock(return_value=resp)
    cm.__aexit__ = AsyncMock(return_value=None)
    return cm


def _poly_ann(label: str = "指25-路名", x0: int = 100) -> StandardAnnotation:
    return StandardAnnotation(
        label_key="detection_label",
        label_value=label,
        shape_px={
            "type": "Polygon",
            "coordinates": [[[x0, 1700], [x0 + 50, 1700], [x0 + 50, 1750], [x0, 1750], [x0, 1700]]],
        },
        confidence=0.88,
        model_name="YoloTraffic-test",
    )


def _write_backfill_jsonl(path: Path, count: int = 2) -> list:
    rows = []
    for i in range(1, count + 1):
        kn = f"202505270300{i:02d}000_{i:09d}"
        rows.append(
            {
                "keyname": kn,
                "capture_time": f"2025-05-27T03:00:{i:02d}.000Z",
                "lon": 121.51 + i * 0.0001,
                "lat": 25.02,
                "heading": 106.2 if i == 1 else 359.6,
                "sequence_id": "pano_p6b_ann_test",
                "semantics": [{"key": "speed", "value": "20"}],
                "annotations": [
                    {
                        "shape_px": {
                            "type": "Polygon",
                            "coordinates": [[[100, 1700], [150, 1700], [150, 1750], [100, 1750], [100, 1700]]],
                        },
                        "label_key": "detection_label",
                        "label_value": "指25-路名",
                        "confidence": 0.88,
                        "model_name": "YoloTraffic-test",
                    }
                ],
            }
        )
    path.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8")
    return rows



class TestPanoBackfillModes(unittest.IsolatedAsyncioTestCase):
    """第五批 Task 2：後補模式完整單元測試（全 mock）"""

    def setUp(self):
        self._img_patch = patch.object(Settings, "IMAGE_BASE_PATH", None)
        self._img_patch.start()

    def tearDown(self):
        self._img_patch.stop()

    def test_circular_heading_diff_and_tolerance(self):
        self.assertAlmostEqual(circular_heading_diff_deg(359.0, 0.0), 1.0, places=6)
        self.assertAlmostEqual(circular_heading_diff_deg(0.0, 359.5), 0.5, places=6)
        self.assertAlmostEqual(circular_heading_diff_deg(10.0, 190.0), 180.0, places=6)
        self.assertTrue(is_heading_within_tolerance(359.0, 0.0, 1.0))
        self.assertFalse(is_heading_within_tolerance(358.9, 0.0, 1.0))
        self.assertFalse(is_heading_within_tolerance(None, 90.0, 1.0))

    def test_all_backfill_modes_enforce_guards_and_visibility_publish_confirm(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            jsonl_path = root / "records.jsonl"
            _write_backfill_jsonl(jsonl_path, count=2)
            state_dir = root / "state"

            # 1. 所有模式遇禁用埠 3000 均於護欄中止，不建立 ClientSession
            for extra_args in (
                ["--mode", "annotate"],
                ["--mode", "heading"],
                ["--mode", "visibility", "--visible", "false"],
            ):
                with self.subTest(guard="port_3000", args=extra_args):
                    err = io.StringIO()
                    with patch.object(Settings, "TMS_GEOVISIO_URL", "http://192.168.61.1:3000"), \
                         patch.object(Settings, "PANO_STATE_DIR", str(state_dir)), \
                         patch("src.pano.__main__.aiohttp.ClientSession") as mock_sess, \
                         contextlib.redirect_stderr(err):
                        rc = pano_main.main(
                            extra_args
                            + ["--input", str(jsonl_path), "--confirm-target", "http://192.168.61.1:3000"]
                        )
                    self.assertEqual(rc, 2)
                    self.assertIn("禁用埠", err.getvalue())
                    mock_sess.assert_not_called()

            # 2. 所有模式缺少 --confirm-target 均於護欄中止
            for extra_args in (
                ["--mode", "annotate"],
                ["--mode", "heading"],
                ["--mode", "visibility", "--visible", "false"],
            ):
                with self.subTest(guard="no_confirm_target", args=extra_args):
                    err = io.StringIO()
                    with patch.object(Settings, "TMS_GEOVISIO_URL", "http://192.168.61.1:13000"), \
                         patch.object(Settings, "PANO_STATE_DIR", str(state_dir)), \
                         patch("src.pano.__main__.aiohttp.ClientSession") as mock_sess, \
                         contextlib.redirect_stderr(err):
                        rc = pano_main.main(extra_args + ["--input", str(jsonl_path)])
                    self.assertEqual(rc, 2)
                    self.assertIn("--confirm-target", err.getvalue())
                    mock_sess.assert_not_called()

            # 3. 超過單次上限（--limit 101）於所有模式均被擋
            for extra_args in (
                ["--mode", "annotate", "--limit", "101"],
                ["--mode", "heading", "--limit", "101"],
            ):
                with self.subTest(guard="limit_exceeded", args=extra_args):
                    err = io.StringIO()
                    with patch("src.pano.__main__.aiohttp.ClientSession") as mock_sess, \
                         contextlib.redirect_stderr(err):
                        rc = pano_main.main(extra_args + ["--input", str(jsonl_path), "--dry-run"])
                    self.assertEqual(rc, 2)
                    self.assertIn("超過單次張數上限", err.getvalue())
                    mock_sess.assert_not_called()

            # 4. visibility --visible true 沒帶 --confirm-publish 必須中止
            err_pub = io.StringIO()
            with patch("src.pano.__main__.aiohttp.ClientSession") as mock_sess, \
                 contextlib.redirect_stderr(err_pub):
                rc_pub = pano_main.main(
                    ["--mode", "visibility", "--visible", "true", "--input", str(jsonl_path), "--dry-run"]
                )
            self.assertEqual(rc_pub, 2)
            self.assertIn("--confirm-publish", err_pub.getvalue())
            mock_sess.assert_not_called()

    def test_all_three_modes_dry_run_create_no_client_session_or_api_client(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            jsonl_path = root / "records.jsonl"
            rows = _write_backfill_jsonl(jsonl_path, count=2)
            state_dir = root / "state"
            store = PanoUploadStateStore(state_dir)
            store.record_uploaded(
                keyname=rows[0]["keyname"],
                collection_id="col-dry-1",
                picture_id="pic-dry-1",
                sequence_id="pano_p6b_ann_test",
                annotations_done=True,
            )

            cases = [
                (["--mode", "annotate", "--input", str(jsonl_path), "--dry-run"], "辨識框=1 個"),
                (["--mode", "heading", "--input", str(jsonl_path), "--dry-run"], "目標 heading=106"),
                (["--mode", "visibility", "--visible", "false", "--input", str(jsonl_path), "--dry-run"], "visible': 'false'"),
                (
                    ["--mode", "visibility", "--visible", "true", "--confirm-publish", "--input", str(jsonl_path), "--dry-run"],
                    "visible': 'true'",
                ),
            ]
            for argv, expected_substr in cases:
                with self.subTest(argv=argv):
                    out_buf = io.StringIO()
                    with patch.object(Settings, "TMS_GEOVISIO_URL", ""), \
                         patch.object(Settings, "GEOVISIO_API_TOKEN", ""), \
                         patch.object(Settings, "PANO_STATE_DIR", str(state_dir)), \
                         patch("src.pano.__main__.aiohttp.ClientSession") as mock_sess_cls, \
                         patch("src.pano.uploader.GeoVisioAPIClient") as mock_api_cls, \
                         contextlib.redirect_stdout(out_buf):
                        rc = pano_main.main(argv)
                    self.assertEqual(rc, 0)
                    mock_sess_cls.assert_not_called()
                    mock_api_cls.assert_not_called()
                    self.assertIn(expected_substr, out_buf.getvalue())
                    self.assertIn("col-dry-1", out_buf.getvalue())

    async def test_sequence_full_title_protection_aborts_even_when_prefix_matches(self):
        """即使標題以相同前綴開頭，只要與「完整預期標題」不同就必須整批中止且零寫入。"""
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp) / "state"
            rec = StandardImageRecord(
                keyname="20250527030001000_000000001",
                gps_time="2025-05-27T03:00:01.000Z",
                gps_x=121.51,
                gps_y=25.02,
                seq=1,
                heading=106.0,
                annotations=(_poly_ann(),),
            )
            batch = SequenceBatch(
                sequence_id="seq_a",
                collection_date=datetime.date(2025, 5, 27),
                title="ExpectedTitle",
                project_name="StandardUpload",
                records=[rec],
            )
            store = PanoUploadStateStore(state_dir)
            store.record_uploaded(
                keyname=rec.keyname,
                collection_id="col-wrong-title",
                picture_id="pic-1",
                sequence_id="seq_a",
                annotations_done=False,
            )

            mock_api = MagicMock(base_url="http://192.168.61.1:13000", auth_config=None)
            mock_api.get_collection_by_id = AsyncMock()
            mock_api.create_item_annotation = AsyncMock()
            mock_api.update_item_metadata = AsyncMock()

            mock_sess = MagicMock()
            # 前綴都是 __test_360_，但後半部不同 → 必須拒絕
            mock_sess.get = MagicMock(
                return_value=_mock_http_response(200, {"id": "col-wrong-title", "title": "__test_360_SomeoneElsesSeq"})
            )
            mock_sess.patch = MagicMock()
            mock_sess.post = MagicMock()

            uploader = PanoImageUploader(mock_api, mock_sess, verified_base_url="http://192.168.61.1:13000")

            with self.assertRaises(SequenceTitleMismatchError):
                await run_backfill_annotate(
                    batches=[batch],
                    state_store=store,
                    uploader=uploader,
                    api_client=mock_api,
                    session=mock_sess,
                    verified_base_url="http://192.168.61.1:13000",
                    title_prefix="__test_360_",
                )

            with self.assertRaises(SequenceTitleMismatchError):
                await run_backfill_heading(
                    batches=[batch],
                    state_store=store,
                    api_client=mock_api,
                    session=mock_sess,
                    verified_base_url="http://192.168.61.1:13000",
                    title_prefix="__test_360_",
                )

            with self.assertRaises(SequenceTitleMismatchError):
                await run_backfill_visibility(
                    batches=[batch],
                    state_store=store,
                    api_client=mock_api,
                    session=mock_sess,
                    verified_base_url="http://192.168.61.1:13000",
                    title_prefix="__test_360_",
                    visible=True,
                )

            # 絕不呼叫 get_collection_by_id，亦零任何寫入
            mock_api.get_collection_by_id.assert_not_awaited()
            mock_api.create_item_annotation.assert_not_awaited()
            mock_api.update_item_metadata.assert_not_awaited()
            mock_sess.patch.assert_not_called()
            mock_sess.post.assert_not_called()

    async def test_annotate_fallback_collection_pagination_not_ready_poll_and_keyname_check(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp) / "state"
            store = PanoUploadStateStore(state_dir)
            # 故意讓狀態檔為空，測試改用 --collection-id 分頁定位
            rec_ok = StandardImageRecord(
                keyname="kn_1",
                gps_time="2025-05-27T03:00:01.000Z",
                gps_x=121.51,
                gps_y=25.02,
                seq=1,
                annotations=(_poly_ann("標誌A", x0=100), _poly_ann("標誌B", x0=300)),
            )
            rec_mismatch = StandardImageRecord(
                keyname="kn_2",
                gps_time="2025-05-27T03:00:02.000Z",
                gps_x=121.51,
                gps_y=25.02,
                seq=2,
                annotations=(_poly_ann("標誌C", x0=500),),
            )
            rec_missing = StandardImageRecord(
                keyname="kn_missing",
                gps_time="2025-05-27T03:00:03.000Z",
                gps_x=121.51,
                gps_y=25.02,
                seq=3,
                annotations=(_poly_ann("標誌D", x0=700),),
            )
            batch = SequenceBatch(
                sequence_id="seq_ann",
                collection_date=datetime.date(2025, 5, 27),
                title="MyTitle",
                project_name="StandardUpload",
                records=[rec_ok, rec_mismatch, rec_missing],
            )

            existing_p1 = rec_ok.annotations[0].to_api_payload(7680, 3840)
            pic1_get_calls = {"n": 0}

            def _fake_get(url, params=None, headers=None, timeout=None):
                if url.endswith("/api/collections/col-fb"):
                    return _mock_http_response(200, {"id": "col-fb", "title": "__test_360_MyTitle"})
                if url.endswith("/api/collections/col-fb/items"):
                    if params and params.get("page") == "2":
                        return _mock_http_response(
                            200,
                            {
                                "features": [
                                    {"id": "pic-2", "properties": {"semantics": [{"key": "keyname", "value": "kn_2"}]}}
                                ],
                                "links": [],
                            },
                        )
                    return _mock_http_response(
                        200,
                        {
                            "features": [
                                {"id": "pic-1", "properties": {"semantics": [{"key": "keyname", "value": "kn_1"}]}}
                            ],
                            "links": [{"rel": "next", "href": "http://192.168.61.1:13000/api/collections/col-fb/items?page=2&limit=1000"}],
                        },
                    )
                if url.endswith("/items/pic-1"):
                    pic1_get_calls["n"] += 1
                    # 第 1 次 GET 模擬 aiohttp 102 ClientError → 觸發 wait_item_ready 輪詢
                    if pic1_get_calls["n"] == 1:
                        raise aiohttp.ClientError("102 Processing")
                    return _mock_http_response(
                        200,
                        {
                            "id": "pic-1",
                            "properties": {
                                "geovisio:status": "ready",
                                "semantics": [{"key": "keyname", "value": "kn_1"}],
                                "annotations": [
                                    {
                                        "id": "exist-1",
                                        "shape": existing_p1["shape"],
                                        "semantics": [{"key": s["key"], "value": s["value"]} for s in existing_p1["semantics"]],
                                    }
                                ],
                            },
                        },
                    )
                if url.endswith("/items/pic-2"):
                    # 伺服器回傳不同 keyname → 必須略過不寫入
                    return _mock_http_response(
                        200,
                        {
                            "id": "pic-2",
                            "properties": {
                                "geovisio:status": "ready",
                                "semantics": [{"key": "keyname", "value": "WRONG_KEYNAME"}],
                                "annotations": [],
                            },
                        },
                    )
                raise AssertionError(f"Unexpected GET {url}")

            mock_api = MagicMock(base_url="http://192.168.61.1:13000", auth_config=None)
            mock_api.create_collection = AsyncMock()
            mock_api.wait_item_ready = AsyncMock(return_value=True)
            mock_api.create_item_annotation = AsyncMock(return_value={"id": "new-ann-2"})
            mock_sess = MagicMock()
            mock_sess.get = MagicMock(side_effect=_fake_get)
            mock_sess.post = MagicMock()

            uploader = PanoImageUploader(mock_api, mock_sess, verified_base_url="http://192.168.61.1:13000")
            # Task 2b：--collection-id 備援路徑須存在於本機序列註冊表 pano_collections.jsonl
            registry = PanoCollectionRegistry(state_dir)
            registry.register_collection(
                collection_id="col-fb",
                sequence_id=batch.sequence_id,
                title="__test_360_FallbackTitle",
            )
            summary = await run_backfill_annotate(
                batches=[batch],
                state_store=store,
                uploader=uploader,
                api_client=mock_api,
                session=mock_sess,
                verified_base_url="http://192.168.61.1:13000",
                title_prefix="__test_360_",
                fallback_collection_id="col-fb",
                collection_registry=registry,
                max_concurrent=1,
            )

            # 不得呼叫任何上傳端點
            mock_sess.post.assert_not_called()
            mock_api.create_collection.assert_not_awaited()
            # pic-1 遇到 102 ClientError 後呼叫 wait_item_ready 並只寫缺的 1 個框
            mock_api.wait_item_ready.assert_awaited_once_with("col-fb", "pic-1", timeout=uploader.item_ready_timeout)
            self.assertEqual(mock_api.create_item_annotation.await_count, 1)
            self.assertEqual(summary.annotations_written, 1)
            self.assertEqual(summary.annotations_skipped_existing, 1)
            self.assertEqual(summary.keyname_mismatch, 1)
            self.assertEqual(summary.not_found, 1)
            self.assertEqual(summary.failed_pictures, 0)

    async def test_heading_mode_skips_within_tolerance_and_patches_only_diff_without_upload(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp) / "state"
            store = PanoUploadStateStore(state_dir)

            # rec_same: 預期 0（359.6 -> 0），伺服器讀到 359（圓周差 1.0 <= 1.0）→ 不送 PATCH
            rec_same = StandardImageRecord(
                keyname="kn_same", gps_time="2025-05-27T03:00:01.000Z", gps_x=121.51, gps_y=25.02, seq=1, heading=359.6
            )
            # rec_diff: 預期 106，伺服器讀到 140（差 34° > 1.0°）→ 送 PATCH heading=106
            rec_diff = StandardImageRecord(
                keyname="kn_diff", gps_time="2025-05-27T03:00:02.000Z", gps_x=121.51, gps_y=25.02, seq=2, heading=106.2
            )
            # rec_none: 無 heading → 記 no_heading
            rec_none = StandardImageRecord(
                keyname="kn_none", gps_time="2025-05-27T03:00:03.000Z", gps_x=121.51, gps_y=25.02, seq=3, heading=None
            )
            for r, pid in ((rec_same, "pic-same"), (rec_diff, "pic-diff")):
                store.record_uploaded(keyname=r.keyname, collection_id="col-h", picture_id=pid, sequence_id="seq_h")

            batch = SequenceBatch(
                sequence_id="seq_h",
                collection_date=datetime.date(2025, 5, 27),
                title="HSeq",
                project_name="StandardUpload",
                records=[rec_same, rec_diff, rec_none],
            )

            def _fake_get(url, params=None, headers=None, timeout=None):
                if url.endswith("/api/collections/col-h"):
                    return _mock_http_response(200, {"id": "col-h", "title": "__test_360_HSeq"})
                if url.endswith("/items/pic-same"):
                    return _mock_http_response(
                        200,
                        {
                            "id": "pic-same",
                            "properties": {
                                "geovisio:status": "ready",
                                "view:azimuth": 359,
                                "semantics": [{"key": "keyname", "value": "kn_same"}],
                            },
                        },
                    )
                if url.endswith("/items/pic-diff"):
                    return _mock_http_response(
                        200,
                        {
                            "id": "pic-diff",
                            "properties": {
                                "geovisio:status": "ready",
                                "view:azimuth": 140,
                                "semantics": [{"key": "keyname", "value": "kn_diff"}],
                            },
                        },
                    )
                raise AssertionError(f"Unexpected GET {url}")

            mock_api = MagicMock(base_url="http://192.168.61.1:13000", auth_config=None)
            mock_api.update_item_metadata = AsyncMock(return_value=True)
            mock_sess = MagicMock()
            mock_sess.get = MagicMock(side_effect=_fake_get)
            mock_sess.post = MagicMock()

            summary = await run_backfill_heading(
                batches=[batch],
                state_store=store,
                api_client=mock_api,
                session=mock_sess,
                verified_base_url="http://192.168.61.1:13000",
                title_prefix="__test_360_",
                tolerance_deg=1.0,
            )

            mock_sess.post.assert_not_called()
            mock_api.update_item_metadata.assert_awaited_once_with(
                collection_id="col-h",
                item_id="pic-diff",
                heading=106,
            )
            self.assertEqual(summary.patched, 1)
            self.assertEqual(summary.unchanged, 1)
            self.assertEqual(summary.no_heading, 1)
            self.assertEqual(summary.failed, 0)

    async def test_visibility_mode_sends_string_payload_and_verifies_with_get(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp) / "state"
            store = PanoUploadStateStore(state_dir)
            store.record_uploaded(
                keyname="kn_1",
                collection_id="col-vis-1",
                picture_id="pic-1",
                sequence_id="seq_vis",
            )
            rec = StandardImageRecord(
                keyname="kn_1", gps_time="2025-05-27T03:00:01.000Z", gps_x=121.51, gps_y=25.02, seq=1
            )
            batch = SequenceBatch(
                sequence_id="seq_vis",
                collection_date=datetime.date(2025, 5, 27),
                title="VisSeq",
                project_name="StandardUpload",
                records=[rec],
            )

            sent_payloads = []
            get_count = {"n": 0}

            def _fake_patch(url, json=None, headers=None, timeout=None):
                sent_payloads.append((url, json))
                return _mock_http_response(200, {"id": "col-vis-1"})

            def _fake_get(url, headers=None, timeout=None):
                get_count["n"] += 1
                # 第 1 次 GET 為標題保護，第 2 次為隱藏後確認，第 3 次為公開前標題保護，第 4 次為公開後確認
                status_val = "hidden" if get_count["n"] == 2 else "ready"
                return _mock_http_response(
                    200,
                    {"id": "col-vis-1", "title": "__test_360_VisSeq", "geovisio:status": status_val},
                )

            mock_api = MagicMock(base_url="http://192.168.61.1:13000", auth_config=None)
            mock_sess = MagicMock()
            mock_sess.get = MagicMock(side_effect=_fake_get)
            mock_sess.patch = MagicMock(side_effect=_fake_patch)

            # 1. 隱藏（visible="false" 字串）
            s_hide = await run_backfill_visibility(
                batches=[batch],
                state_store=store,
                api_client=mock_api,
                session=mock_sess,
                verified_base_url="http://192.168.61.1:13000",
                title_prefix="__test_360_",
                visible=False,
            )
            self.assertEqual(s_hide.succeeded, 1)
            self.assertEqual(s_hide.failed, 0)
            self.assertEqual(sent_payloads[0][0], "http://192.168.61.1:13000/api/collections/col-vis-1")
            self.assertEqual(sent_payloads[0][1], {"visible": "false"})
            self.assertIsInstance(sent_payloads[0][1]["visible"], str)

            # 2. 公開（visible="true" 字串）
            s_show = await run_backfill_visibility(
                batches=[batch],
                state_store=store,
                api_client=mock_api,
                session=mock_sess,
                verified_base_url="http://192.168.61.1:13000",
                title_prefix="__test_360_",
                visible=True,
            )
            self.assertEqual(s_show.succeeded, 1)
            self.assertEqual(sent_payloads[1][1], {"visible": "true"})
            self.assertIsInstance(sent_payloads[1][1]["visible"], str)


if __name__ == "__main__":
    unittest.main()
