"""
第五批 Task 3：新序列預設隱藏（hide_new_sequences）單元測試（全部 mock，零網路請求）
"""

from __future__ import annotations

import contextlib
import datetime
import io
import json
import logging
from pathlib import Path
import struct
import tempfile
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp

from src.config.settings import Settings
from src.models.schema import SequenceBatch, StandardImageRecord
from src.pano.__main__ import main
from src.pano.uploader import (
    PanoImageUploader,
    PanoUploadRunner,
    PanoUploadStateStore,
    PreflightCheckResult,
    _is_collection_confirmed_hidden,
    hide_collection_and_verify,
)

# GeoVisio 2.16.0 對剛建立且已 PATCH {"visible": "false"} 之空序列的真實 GET 回應（節錄）
REAL_HIDDEN_COLLECTION_RESPONSE = {
    "id": "55a63904-c6ec-41cc-a0ea-b83248cab7e6",
    "title": "20250527_全景影像巡檢測試",
    "type": "Collection",
    "geovisio:status": "waiting-for-process",
    "geovisio:visibility": "owner-only",
    "stats:items": {"count": 0},
    "semantics": [],
}


def _minimal_jpeg(width: int = 7680, height: int = 3840) -> bytes:
    sof_body = struct.pack(">BHHB", 8, height, width, 3) + b"\x01\x11\x00\x02\x11\x00\x03\x11\x00"
    sof_seg = b"\xFF\xC0" + struct.pack(">H", len(sof_body) + 2) + sof_body
    return b"\xFF\xD8" + sof_seg + b"\xFF\xDA\x00\x02\xFF\xD9"


def _make_record(keyname: str, seq: int = 1) -> StandardImageRecord:
    return StandardImageRecord(
        keyname=keyname,
        seq=seq,
        gps_time="2025-05-27T02:50:15.000Z",
        gps_x=121.505239,
        gps_y=25.033399,
        heading=106.2,
        speed=25.0,
    )


def _mock_http_response(status: int, json_body=None, text_body: str = ""):
    resp = MagicMock()
    resp.status = status
    if isinstance(json_body, Exception):
        resp.json = AsyncMock(side_effect=json_body)
    else:
        resp.json = AsyncMock(return_value=json_body if json_body is not None else {})
    resp.text = AsyncMock(return_value=text_body)
    cm = MagicMock()
    cm.__aenter__ = AsyncMock(return_value=resp)
    cm.__aexit__ = AsyncMock(return_value=None)
    return cm


async def _fake_preflight_pass(records, images_dir):
    return {
        rec.keyname: PreflightCheckResult(
            keyname=rec.keyname,
            image_path=images_dir / f"{rec.keyname}.jpg",
            ok=True,
            width=7680,
            height=3840,
            errors=(),
        )
        for rec in records
    }


def _write_sample_dataset(root: Path, count: int = 2) -> tuple[Path, Path]:
    images_dir = root / "pano_out"
    images_dir.mkdir(parents=True, exist_ok=True)
    rows = []
    for i in range(1, count + 1):
        kn = f"202505270300{i:02d}000_{i:09d}"
        (images_dir / f"{kn}.jpg").write_bytes(_minimal_jpeg(7680, 3840))
        rows.append(
            {
                "keyname": kn,
                "capture_time": f"2025-05-27T03:00:{i:02d}.000Z",
                "lon": 121.51 + i * 0.0001,
                "lat": 25.02,
                "heading": 106.2,
                "sequence_id": "pano_hide_cli_seq",
                "semantics": [{"key": "speed", "value": "20"}],
            }
        )
    jsonl_path = images_dir / "records.jsonl"
    jsonl_path.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8")
    return jsonl_path, images_dir


class TestPanoHideNewSequences(unittest.IsolatedAsyncioTestCase):
    """第五批 Task 3：新序列預設隱藏完整單元測試（全 mock）"""

    def setUp(self):
        self._img_patch = patch.object(Settings, "IMAGE_BASE_PATH", None)
        self._img_patch.start()
        self._pf_patch = patch("src.pano.uploader.preflight_check_images", side_effect=_fake_preflight_pass)
        self._pf_patch.start()

    def tearDown(self):
        self._pf_patch.stop()
        self._img_patch.stop()

    def test_settings_default_hide_new_sequences_is_false(self):
        self.assertIs(Settings.PANO_HIDE_NEW_SEQUENCES, False)

    async def test_default_hide_new_sequences_false_uploads_directly_without_hide_patch(self):
        """第九批 Task 1：不指定 hide_new_sequences 時預設為 False，新建序列直接公開、不送隱藏 PATCH"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            images_dir = root / "images"
            state_dir = root / "state"
            images_dir.mkdir()

            rec1 = _make_record("20250527025015000_000000001", seq=1)
            (images_dir / f"{rec1.keyname}.jpg").write_bytes(_minimal_jpeg(7680, 3840))

            batch = SequenceBatch(
                sequence_id="pano_default_public_seq",
                collection_date=datetime.date(2025, 5, 27),
                title="DefaultPublicSeq",
                project_name="StandardUpload",
                records=[rec1],
            )

            mock_api = MagicMock(base_url="http://192.168.61.1:3000", auth_config=None)
            mock_api.create_collection = AsyncMock(return_value="col-pub-default-1")
            mock_api.wait_item_ready = AsyncMock(return_value=True)
            mock_api.update_item_metadata = AsyncMock(return_value=True)

            mock_session = MagicMock()
            mock_session.patch = MagicMock(side_effect=AssertionError("預設 hide_new_sequences=False 不應送隱藏 PATCH"))
            mock_session.get = MagicMock(side_effect=AssertionError("預設 hide_new_sequences=False 不應送隱藏 GET"))
            mock_session.post = MagicMock(return_value=_mock_http_response(201, {"id": "pic-1"}))

            uploader = PanoImageUploader(mock_api, mock_session, verified_base_url="http://192.168.61.1:3000")
            store = PanoUploadStateStore(state_dir)
            # 不傳 hide_new_sequences，驗證預設值讀取 Settings.PANO_HIDE_NEW_SEQUENCES (False)
            runner = PanoUploadRunner(
                mock_api,
                uploader,
                store,
                title_prefix="__test_360_",
                max_concurrent=1,
                verify_heading_at_end=False,
            )
            self.assertIs(runner.hide_new_sequences, False)

            summary = await runner.run([batch], images_dir)
            mock_session.patch.assert_not_called()
            mock_session.get.assert_not_called()
            self.assertEqual(summary.uploaded, 1)
            self.assertEqual(summary.failed, 0)
            self.assertEqual(summary.sequence_visibility[0].status, "skipped_disabled")
            self.assertEqual(summary.sequence_visibility[0].collection_id, "col-pub-default-1")

    async def test_hide_new_sequences_true_hides_before_any_photo_upload_and_sends_string_false(self):
        secret_token = "SECRET-HIDE-TOKEN-999"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            images_dir = root / "images"
            state_dir = root / "state"
            images_dir.mkdir()

            rec1 = _make_record("20250527025015000_000000001", seq=1)
            rec2 = _make_record("20250527025016000_000000002", seq=2)
            for r in (rec1, rec2):
                (images_dir / f"{r.keyname}.jpg").write_bytes(_minimal_jpeg(7680, 3840))

            batch = SequenceBatch(
                sequence_id="pano_new_seq",
                collection_date=datetime.date(2025, 5, 27),
                title="NewSeq",
                project_name="StandardUpload",
                records=[rec1, rec2],
            )

            events: list[str] = []
            patch_calls: list[dict] = []

            async def _fake_create_collection(title: str):
                events.append(f"create_collection:{title}")
                return "col-new-1"

            def _fake_patch(url, json=None, headers=None, timeout=None):
                events.append("patch_hide")
                patch_calls.append({"url": url, "json": json, "headers": dict(headers or {})})
                return _mock_http_response(
                    200,
                    {**REAL_HIDDEN_COLLECTION_RESPONSE, "id": "col-new-1"},
                )

            def _fake_get(url, headers=None, timeout=None):
                if "/items/" in str(url):
                    events.append("get_heading_verify")
                    return _mock_http_response(200, {"properties": {"geovisio:status": "ready", "view:azimuth": 106}})
                events.append("get_verify")
                return _mock_http_response(
                    200,
                    {**REAL_HIDDEN_COLLECTION_RESPONSE, "id": "col-new-1"},
                )

            post_counter = {"n": 0}

            def _fake_post(url, data=None, headers=None, timeout=None):
                post_counter["n"] += 1
                events.append(f"post_photo_{post_counter['n']}")
                return _mock_http_response(201, {"id": f"pic-{post_counter['n']}"})

            mock_api = MagicMock(base_url="http://192.168.61.1:13000", auth_config={"static_token": secret_token})
            mock_api.get_token = AsyncMock(return_value=secret_token)
            mock_api.create_collection = AsyncMock(side_effect=_fake_create_collection)
            mock_api.wait_item_ready = AsyncMock(return_value=True)
            mock_api.update_item_metadata = AsyncMock(return_value=True)

            mock_session = MagicMock()
            mock_session.patch = MagicMock(side_effect=_fake_patch)
            mock_session.get = MagicMock(side_effect=_fake_get)
            mock_session.post = MagicMock(side_effect=_fake_post)

            uploader = PanoImageUploader(mock_api, mock_session, verified_base_url="http://192.168.61.1:13000")
            store = PanoUploadStateStore(state_dir)
            runner = PanoUploadRunner(
                mock_api,
                uploader,
                store,
                title_prefix="__test_360_",
                max_concurrent=1,
                hide_new_sequences=True,
            )

            with self.assertLogs("src.pano.uploader", level=logging.DEBUG) as log_cap:
                summary = await runner.run([batch], images_dir)

            # 嚴格斷言呼叫順序：先建序列 -> PATCH 隱藏 -> GET 確認 -> 才開始 POST 照片 -> 結束唯讀方位角驗證
            self.assertEqual(
                events,
                [
                    "create_collection:__test_360_NewSeq",
                    "patch_hide",
                    "get_verify",
                    "post_photo_1",
                    "post_photo_2",
                    "get_heading_verify",
                    "get_heading_verify",
                ],
            )
            self.assertEqual(len(patch_calls), 1)
            self.assertEqual(patch_calls[0]["url"], "http://192.168.61.1:13000/api/collections/col-new-1")
            self.assertEqual(patch_calls[0]["json"], {"visible": "false"})
            # 嚴格確認是字串 "false" 而非布林 False
            self.assertIs(type(patch_calls[0]["json"]["visible"]), str)
            self.assertEqual(patch_calls[0]["headers"].get("Authorization"), f"Bearer {secret_token}")

            self.assertEqual(summary.uploaded, 2)
            self.assertEqual(summary.failed, 0)
            self.assertEqual(summary.failed_sequences, [])
            self.assertEqual(len(summary.sequence_visibility), 1)
            self.assertEqual(summary.sequence_visibility[0].sequence_id, "pano_new_seq")
            self.assertEqual(summary.sequence_visibility[0].collection_id, "col-new-1")
            self.assertEqual(summary.sequence_visibility[0].status, "hidden")

            # 日誌絕不洩漏 token
            self.assertNotIn(secret_token, "\n".join(log_cap.output))

    async def test_hide_failure_aborts_sequence_without_uploading_and_preserves_collection_id(self):
        cases = [
            (
                "patch_400",
                _mock_http_response(400, text_body="Bad Request"),
                _mock_http_response(200, {**REAL_HIDDEN_COLLECTION_RESPONSE, "id": "col-orphan-99"}),
                None,
            ),
            (
                "patch_net_err",
                aiohttp.ClientError("conn reset"),
                _mock_http_response(200, {**REAL_HIDDEN_COLLECTION_RESPONSE, "id": "col-orphan-99"}),
                None,
            ),
            (
                "get_500",
                _mock_http_response(200, {}),
                _mock_http_response(500, text_body="err"),
                None,
            ),
            (
                "get_public_anyone",
                _mock_http_response(200, {}),
                _mock_http_response(200, {**REAL_HIDDEN_COLLECTION_RESPONSE, "id": "col-orphan-99", "geovisio:visibility": "anyone"}),
                "anyone",
            ),
            (
                "get_logged_only",
                _mock_http_response(200, {}),
                _mock_http_response(200, {**REAL_HIDDEN_COLLECTION_RESPONSE, "id": "col-orphan-99", "geovisio:visibility": "logged-only"}),
                "logged-only",
            ),
            (
                "get_missing_visibility_fail_closed",
                _mock_http_response(200, {}),
                _mock_http_response(200, {"id": "col-orphan-99", "geovisio:status": "waiting-for-process"}),
                "geovisio:visibility",
            ),
            (
                "get_visibility_none",
                _mock_http_response(200, {}),
                _mock_http_response(200, {**REAL_HIDDEN_COLLECTION_RESPONSE, "id": "col-orphan-99", "geovisio:visibility": None}),
                "None",
            ),
            (
                "get_non_dict_json",
                _mock_http_response(200, {}),
                _mock_http_response(200, ["not", "an", "object"]),
                "geovisio:visibility",
            ),
            (
                "get_status_hidden_but_visibility_anyone",
                _mock_http_response(200, {}),
                _mock_http_response(
                    200,
                    {**REAL_HIDDEN_COLLECTION_RESPONSE, "id": "col-orphan-99", "geovisio:status": "hidden", "geovisio:visibility": "anyone"},
                ),
                "anyone",
            ),
            (
                "get_visible_false_but_visibility_anyone",
                _mock_http_response(200, {}),
                _mock_http_response(
                    200,
                    {**REAL_HIDDEN_COLLECTION_RESPONSE, "id": "col-orphan-99", "visible": False, "geovisio:visibility": "anyone"},
                ),
                "anyone",
            ),
        ]

        for label, patch_outcome, get_outcome, expected_reason_substr in cases:
            with self.subTest(case=label):
                with tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    images_dir = root / "images"
                    state_dir = root / "state"
                    images_dir.mkdir()

                    rec1 = _make_record("20250527025015000_000000001", seq=1)
                    rec2 = _make_record("20250527025016000_000000002", seq=2)
                    for r in (rec1, rec2):
                        (images_dir / f"{r.keyname}.jpg").write_bytes(_minimal_jpeg(7680, 3840))

                    batch_fail = SequenceBatch(
                        sequence_id="pano_hide_fail",
                        collection_date=datetime.date(2025, 5, 27),
                        title="FailSeq",
                        project_name="StandardUpload",
                        records=[rec1, rec2],
                    )

                    mock_api = MagicMock(base_url="http://192.168.61.1:13000", auth_config=None)
                    mock_api.create_collection = AsyncMock(return_value="col-orphan-99")
                    mock_api.wait_item_ready = AsyncMock(return_value=True)

                    mock_session = MagicMock()
                    if isinstance(patch_outcome, Exception):
                        mock_session.patch = MagicMock(side_effect=patch_outcome)
                    else:
                        mock_session.patch = MagicMock(return_value=patch_outcome)
                    mock_session.get = MagicMock(return_value=get_outcome)
                    mock_session.post = MagicMock(side_effect=AssertionError("隱藏失敗時絕不得呼叫 POST 上傳照片"))

                    uploader = PanoImageUploader(mock_api, mock_session, verified_base_url="http://192.168.61.1:13000")
                    store = PanoUploadStateStore(state_dir)
                    runner = PanoUploadRunner(
                        mock_api,
                        uploader,
                        store,
                        title_prefix="__test_360_",
                        max_concurrent=1,
                        hide_new_sequences=True,
                    )

                    summary = await runner.run([batch_fail], images_dir)

                    mock_session.post.assert_not_called()
                    self.assertEqual(summary.uploaded, 0)
                    self.assertEqual(summary.failed, 2)
                    self.assertEqual(summary.failed_sequences, ["pano_hide_fail"])
                    self.assertEqual(summary.failed_sequence_collection_ids, {"pano_hide_fail": "col-orphan-99"})
                    self.assertEqual(len(summary.sequence_visibility), 1)
                    self.assertEqual(summary.sequence_visibility[0].status, "hide_failed")
                    self.assertEqual(summary.sequence_visibility[0].collection_id, "col-orphan-99")
                    if expected_reason_substr is not None:
                        self.assertIn(expected_reason_substr, summary.sequence_visibility[0].detail)
                    for res in summary.results:
                        self.assertEqual(res.status, "failed")
                        self.assertEqual(res.collection_id, "col-orphan-99")
                        self.assertIn("col-orphan-99", res.error or "")

    async def test_hide_new_sequences_false_skips_patch_and_get(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            images_dir = root / "images"
            state_dir = root / "state"
            images_dir.mkdir()

            rec1 = _make_record("20250527025015000_000000001", seq=1)
            (images_dir / f"{rec1.keyname}.jpg").write_bytes(_minimal_jpeg(7680, 3840))

            batch = SequenceBatch(
                sequence_id="pano_visible_seq",
                collection_date=datetime.date(2025, 5, 27),
                title="VisibleSeq",
                project_name="StandardUpload",
                records=[rec1],
            )

            mock_api = MagicMock(base_url="http://192.168.61.1:13000", auth_config=None)
            mock_api.create_collection = AsyncMock(return_value="col-vis-1")
            mock_api.wait_item_ready = AsyncMock(return_value=True)
            mock_api.update_item_metadata = AsyncMock(return_value=True)

            mock_session = MagicMock()
            mock_session.patch = MagicMock(side_effect=AssertionError("hide_new_sequences=False 不應送 PATCH"))
            mock_session.get = MagicMock(side_effect=AssertionError("hide_new_sequences=False 不應送 collection GET"))
            mock_session.post = MagicMock(return_value=_mock_http_response(201, {"id": "pic-1"}))

            uploader = PanoImageUploader(mock_api, mock_session, verified_base_url="http://192.168.61.1:13000")
            store = PanoUploadStateStore(state_dir)
            runner = PanoUploadRunner(
                mock_api,
                uploader,
                store,
                title_prefix="__test_360_",
                max_concurrent=1,
                hide_new_sequences=False,
                verify_heading_at_end=False,
            )

            summary = await runner.run([batch], images_dir)
            mock_session.patch.assert_not_called()
            mock_session.get.assert_not_called()
            self.assertEqual(summary.uploaded, 1)
            self.assertEqual(summary.failed, 0)
            self.assertEqual(summary.sequence_visibility[0].status, "skipped_disabled")
            self.assertEqual(summary.sequence_visibility[0].collection_id, "col-vis-1")

    async def test_resume_reusing_existing_collection_does_not_resend_hide_patch(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            images_dir = root / "images"
            state_dir = root / "state"
            images_dir.mkdir()

            rec1 = _make_record("20250527025015000_000000001", seq=1)
            rec2 = _make_record("20250527025016000_000000002", seq=2)
            for r in (rec1, rec2):
                (images_dir / f"{r.keyname}.jpg").write_bytes(_minimal_jpeg(7680, 3840))

            init_store = PanoUploadStateStore(state_dir)
            init_store.record_uploaded(
                keyname=rec1.keyname,
                collection_id="col-existing-77",
                picture_id="pic-1",
                sequence_id="pano_resume_seq",
            )

            batch = SequenceBatch(
                sequence_id="pano_resume_seq",
                collection_date=datetime.date(2025, 5, 27),
                title="ResumeSeq",
                project_name="StandardUpload",
                records=[rec1, rec2],
            )

            mock_api = MagicMock(base_url="http://192.168.61.1:13000", auth_config=None)
            mock_api.create_collection = AsyncMock(side_effect=AssertionError("續傳序列不應重呼 create_collection"))
            mock_api.wait_item_ready = AsyncMock(return_value=True)
            mock_api.update_item_metadata = AsyncMock(return_value=True)

            mock_session = MagicMock()
            mock_session.patch = MagicMock(side_effect=AssertionError("續傳沿用序列不應重送隱藏 PATCH"))
            mock_session.get = MagicMock(side_effect=AssertionError("續傳沿用序列不應重送隱藏 GET"))
            mock_session.post = MagicMock(return_value=_mock_http_response(201, {"id": "pic-2"}))

            store = PanoUploadStateStore(state_dir)
            uploader = PanoImageUploader(mock_api, mock_session, verified_base_url="http://192.168.61.1:13000")
            runner = PanoUploadRunner(
                mock_api,
                uploader,
                store,
                title_prefix="__test_360_",
                max_concurrent=1,
                hide_new_sequences=True,
                verify_heading_at_end=False,
            )

            summary = await runner.run([batch], images_dir)
            mock_api.create_collection.assert_not_awaited()
            mock_session.patch.assert_not_called()
            mock_session.get.assert_not_called()
            self.assertEqual(summary.skipped_state, 1)
            self.assertEqual(summary.uploaded, 1)
            self.assertEqual(summary.sequence_visibility[0].status, "reused")
            self.assertEqual(summary.sequence_visibility[0].collection_id, "col-existing-77")

    def test_cli_outputs_visibility_summary_and_orphan_id_on_hide_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            jsonl_path, images_dir = _write_sample_dataset(root, count=2)
            state_dir = root / "state"
            stdout_buf = io.StringIO()
            stderr_buf = io.StringIO()

            mock_session = MagicMock()
            mock_session.patch = MagicMock(return_value=_mock_http_response(500, text_body="server err"))
            mock_session.post = MagicMock(side_effect=AssertionError("隱藏失敗時不應上傳"))
            session_cm = MagicMock()
            session_cm.__aenter__ = AsyncMock(return_value=mock_session)
            session_cm.__aexit__ = AsyncMock(return_value=None)

            mock_api = MagicMock(base_url="http://192.168.61.1:3000", auth_config=None)
            mock_api.create_collection = AsyncMock(return_value="col-orphan-cli-42")

            with patch.object(Settings, "TMS_GEOVISIO_URL", "http://192.168.61.1:3000"), \
                 patch.object(Settings, "ENABLE_AUTH", False), \
                 patch.object(Settings, "PANO_STATE_DIR", str(state_dir)), \
                 patch.object(Settings, "PANO_HIDE_NEW_SEQUENCES", True), \
                 patch("src.pano.__main__.aiohttp.TCPConnector", return_value=MagicMock()), \
                 patch("src.pano.__main__.aiohttp.ClientSession", return_value=session_cm), \
                 patch("src.pano.uploader.GeoVisioAPIClient", return_value=mock_api), \
                 contextlib.redirect_stdout(stdout_buf), \
                 contextlib.redirect_stderr(stderr_buf):
                rc = main(
                    [
                        "--input",
                        str(jsonl_path),
                        "--images",
                        str(images_dir),
                        "--limit",
                        "2",
                        "--confirm-target",
                        "http://192.168.61.1:3000",
                    ]
                )

            self.assertEqual(rc, 1)
            mock_session.post.assert_not_called()
            self.assertIn("序列隱藏狀態:", stdout_buf.getvalue())
            self.assertIn("hide_failed", stdout_buf.getvalue())
            self.assertIn("col-orphan-cli-42", stdout_buf.getvalue())
            self.assertIn("col-orphan-cli-42", stderr_buf.getvalue())

    async def test_real_hidden_collection_response_is_confirmed_hidden(self):
        # 真實回應（geovisio:status='waiting-for-process', geovisio:visibility='owner-only'，沒有 visible）
        ok_direct, detail_direct = _is_collection_confirmed_hidden(dict(REAL_HIDDEN_COLLECTION_RESPONSE))
        self.assertTrue(ok_direct)
        self.assertIn("owner-only", detail_direct)

        mock_sess = MagicMock()
        mock_sess.patch = MagicMock(return_value=_mock_http_response(200, dict(REAL_HIDDEN_COLLECTION_RESPONSE)))
        mock_sess.get = MagicMock(return_value=_mock_http_response(200, dict(REAL_HIDDEN_COLLECTION_RESPONSE)))
        ok, detail = await hide_collection_and_verify(
            session=mock_sess,
            verified_base_url="http://192.168.61.1:13000",
            collection_id=REAL_HIDDEN_COLLECTION_RESPONSE["id"],
        )
        self.assertTrue(ok)
        self.assertIn("owner-only", detail)
        # 確認 PATCH 仍嚴格送出字串 {"visible": "false"}
        patch_kwargs = mock_sess.patch.call_args.kwargs
        self.assertEqual(patch_kwargs["json"], {"visible": "false"})
        self.assertIs(type(patch_kwargs["json"]["visible"]), str)

    async def test_is_collection_confirmed_hidden_strict_visibility_only(self):
        missing_vis = {k: v for k, v in REAL_HIDDEN_COLLECTION_RESPONSE.items() if k != "geovisio:visibility"}
        rejected_cases = [
            ("anyone", {**REAL_HIDDEN_COLLECTION_RESPONSE, "geovisio:visibility": "anyone"}, "anyone"),
            ("logged_only", {**REAL_HIDDEN_COLLECTION_RESPONSE, "geovisio:visibility": "logged-only"}, "logged-only"),
            ("missing_visibility", missing_vis, "geovisio:visibility"),
            ("visibility_none", {**REAL_HIDDEN_COLLECTION_RESPONSE, "geovisio:visibility": None}, "None"),
            ("visibility_empty_str", {**REAL_HIDDEN_COLLECTION_RESPONSE, "geovisio:visibility": ""}, "geovisio:visibility"),
            ("visibility_non_str", {**REAL_HIDDEN_COLLECTION_RESPONSE, "geovisio:visibility": False}, "False"),
            ("non_dict_list", ["owner-only"], "geovisio:visibility"),
            ("non_dict_str", "owner-only", "geovisio:visibility"),
            ("non_dict_none", None, "geovisio:visibility"),
            (
                "status_hidden_but_visibility_anyone",
                {**REAL_HIDDEN_COLLECTION_RESPONSE, "geovisio:status": "hidden", "geovisio:visibility": "anyone"},
                "anyone",
            ),
            (
                "only_status_hidden_without_visibility",
                {"id": "col-old", "geovisio:status": "hidden"},
                "geovisio:visibility",
            ),
            (
                "visible_bool_false_but_visibility_anyone",
                {**REAL_HIDDEN_COLLECTION_RESPONSE, "visible": False, "geovisio:visibility": "anyone"},
                "anyone",
            ),
            (
                "visible_str_false_but_visibility_anyone",
                {**REAL_HIDDEN_COLLECTION_RESPONSE, "visible": "false", "geovisio:visibility": "anyone"},
                "anyone",
            ),
            (
                "only_visible_false_without_visibility",
                {"id": "col-old", "visible": False},
                "geovisio:visibility",
            ),
            (
                "only_visible_str_false_without_visibility",
                {"id": "col-old", "visible": "false"},
                "geovisio:visibility",
            ),
        ]
        for label, body, expected_substr in rejected_cases:
            with self.subTest(case=label):
                ok_direct, detail_direct = _is_collection_confirmed_hidden(body)
                self.assertFalse(ok_direct, msg=f"案例 {label} 應判為未隱藏")
                self.assertIn(expected_substr, detail_direct)

                mock_sess = MagicMock()
                mock_sess.patch = MagicMock(return_value=_mock_http_response(200, {}))
                mock_sess.get = MagicMock(return_value=_mock_http_response(200, body))
                ok, detail = await hide_collection_and_verify(
                    session=mock_sess,
                    verified_base_url="http://192.168.61.1:13000",
                    collection_id="col-reject-1",
                )
                self.assertFalse(ok, msg=f"案例 {label} 經 hide_collection_and_verify 應判為失敗")
                self.assertIn(expected_substr, detail)


if __name__ == "__main__":
    unittest.main()
