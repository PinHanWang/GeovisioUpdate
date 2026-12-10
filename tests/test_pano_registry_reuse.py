"""
第六批 Task 2：重用註冊表內既有隱藏空序列（只重用、絕不改可見度）單元測試（全部 mock，零網路請求）
"""

from __future__ import annotations

import asyncio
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
from src.pano.guards import DEFAULT_PROTECTED_COLLECTION_IDS, ProtectedCollectionGuardError
from src.pano.registry import PanoCollectionRegistry
from src.pano.uploader import (
    PanoImageUploader,
    PanoUploadRunner,
    PanoUploadStateStore,
    PreflightCheckResult,
    inspect_registry_collection_for_reuse,
)


# 真實 GeoVisio 2.16.0 已隱藏空序列回應範本
REAL_EMPTY_HIDDEN_COLLECTION = {
    "id": "55a63904-c6ec-41cc-a0ea-b83248cab7e6",
    "title": "__test_360_全景影像巡檢測試",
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


def _write_sample_dataset(root: Path, *, seq_id: str = "pano_reuse_seq", seq_title: str = "全景影像巡檢測試", count: int = 2) -> tuple[Path, Path]:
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
                "sequence_id": seq_id,
                "sequence_title": seq_title,
                "semantics": [{"key": "speed", "value": "20"}],
            }
        )
    jsonl_path = images_dir / "records.jsonl"
    jsonl_path.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8")
    return jsonl_path, images_dir


class TestPanoRegistryReuse(unittest.IsolatedAsyncioTestCase):
    """第六批 Task 2：註冊表序列安全重用與絕不變更可見度完整單元測試（全 mock）"""

    def setUp(self):
        self._img_patch = patch.object(Settings, "IMAGE_BASE_PATH", None)
        self._img_patch.start()
        self._pf_patch = patch("src.pano.uploader.preflight_check_images", side_effect=_fake_preflight_pass)
        self._pf_patch.start()

    def tearDown(self):
        self._pf_patch.stop()
        self._img_patch.stop()

    def _make_batch(self, images_dir: Path, *, seq_id: str = "pano_reuse_seq", title: str = "全景影像巡檢測試") -> SequenceBatch:
        rec1 = _make_record("20250527025015000_000000001", seq=1)
        rec2 = _make_record("20250527025016000_000000002", seq=2)
        for r in (rec1, rec2):
            (images_dir / f"{r.keyname}.jpg").write_bytes(_minimal_jpeg(7680, 3840))
        return SequenceBatch(
            sequence_id=seq_id,
            collection_date=datetime.date(2025, 5, 27),
            title=title,
            project_name="StandardUpload",
            records=[rec1, rec2],
        )

    async def test_reuse_registry_collection_when_all_checks_pass_never_creates_or_patches(self):
        """1. 註冊表有記錄且全部檢查通過（200、標題一致、owner-only、count==0、狀態檔無記錄）→ 重用、不 create_collection、不送任何 PATCH"""
        secret_token = "SECRET-REUSE-TOKEN-777"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            images_dir = root / "images"
            state_dir = root / "state"
            images_dir.mkdir()
            batch = self._make_batch(images_dir)

            reg_cid = REAL_EMPTY_HIDDEN_COLLECTION["id"]
            registry = PanoCollectionRegistry(state_dir)
            # 先寫一筆舊 ID、再寫最近一筆，驗證只檢查最近一筆
            registry.register_collection(
                collection_id="11111111-1111-1111-1111-111111111111",
                sequence_id=batch.sequence_id,
                title="__test_360_全景影像巡檢測試",
            )
            registry.register_collection(
                collection_id=reg_cid,
                sequence_id=batch.sequence_id,
                title="__test_360_全景影像巡檢測試",
            )

            get_calls: list[dict] = []
            post_urls: list[str] = []

            def _fake_get(url, headers=None, timeout=None):
                get_calls.append({"url": str(url), "headers": dict(headers or {})})
                if "/items/" in str(url):
                    return _mock_http_response(200, {"properties": {"geovisio:status": "ready", "view:azimuth": 106}})
                return _mock_http_response(200, dict(REAL_EMPTY_HIDDEN_COLLECTION))

            def _fake_post(url, data=None, headers=None, timeout=None):
                post_urls.append(str(url))
                return _mock_http_response(201, {"id": f"pic-{len(post_urls)}"})

            mock_api = MagicMock(base_url="http://192.168.61.1:13000", auth_config={"static_token": secret_token})
            mock_api.get_token = AsyncMock(return_value=secret_token)
            mock_api.create_collection = AsyncMock(side_effect=AssertionError("重用註冊表序列時不得呼叫 create_collection"))
            mock_api.wait_item_ready = AsyncMock(return_value=True)
            mock_api.update_item_metadata = AsyncMock(return_value=True)

            mock_sess = MagicMock()
            mock_sess.get = MagicMock(side_effect=_fake_get)
            mock_sess.patch = MagicMock(side_effect=AssertionError("重用註冊表序列時絕不得送出任何 PATCH"))
            mock_sess.post = MagicMock(side_effect=_fake_post)

            store = PanoUploadStateStore(state_dir)
            uploader = PanoImageUploader(mock_api, mock_sess, verified_base_url="http://192.168.61.1:13000")
            runner = PanoUploadRunner(
                mock_api,
                uploader,
                store,
                title_prefix="__test_360_",
                max_concurrent=1,
                hide_new_sequences=True,
                collection_registry=PanoCollectionRegistry(state_dir),
            )

            with self.assertLogs("src.pano.uploader", level=logging.DEBUG) as log_cap:
                summary = await runner.run([batch], images_dir)

            mock_api.create_collection.assert_not_awaited()
            mock_sess.patch.assert_not_called()
            # 確認 GET 查的是最近一筆註冊 ID 且帶 Bearer token
            self.assertEqual(get_calls[0]["url"], f"http://192.168.61.1:13000/api/collections/{reg_cid}")
            self.assertEqual(get_calls[0]["headers"].get("Authorization"), f"Bearer {secret_token}")
            self.assertEqual(len(post_urls), 2)
            self.assertTrue(all(f"/api/collections/{reg_cid}/items" in u for u in post_urls))
            self.assertEqual(summary.uploaded, 2)
            self.assertEqual(summary.failed, 0)
            self.assertEqual(summary.failed_sequences, [])
            self.assertEqual(len(summary.sequence_visibility), 1)
            self.assertEqual(summary.sequence_visibility[0].status, "reused")
            self.assertEqual(summary.sequence_visibility[0].collection_id, reg_cid)
            # 確認上傳後已寫入狀態檔
            reloaded_store = PanoUploadStateStore(state_dir)
            self.assertEqual(reloaded_store.get_collection_id(batch.sequence_id), reg_cid)
            # 確認日誌不洩漏 token
            self.assertNotIn(secret_token, "\n".join(log_cap.output))

    async def test_registry_collection_404_creates_new_registers_and_hides(self):
        """2. 序列已被刪除（404）→ 唯一允許建立新序列的情況，寫入註冊表並依設定隱藏"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            images_dir = root / "images"
            state_dir = root / "state"
            images_dir.mkdir()
            batch = self._make_batch(images_dir)

            deleted_cid = "dead4040-0000-0000-0000-000000000404"
            fresh_cid = "fresh999-0000-0000-0000-000000000999"
            PanoCollectionRegistry(state_dir).register_collection(
                collection_id=deleted_cid,
                sequence_id=batch.sequence_id,
                title="__test_360_全景影像巡檢測試",
            )

            def _fake_get(url, headers=None, timeout=None):
                s = str(url)
                if deleted_cid in s:
                    return _mock_http_response(404, text_body="Not Found")
                if "/items/" in s:
                    return _mock_http_response(200, {"properties": {"geovisio:status": "ready", "view:azimuth": 106}})
                return _mock_http_response(200, {**REAL_EMPTY_HIDDEN_COLLECTION, "id": fresh_cid})

            post_n = {"n": 0}

            def _fake_post(*args, **kwargs):
                post_n["n"] += 1
                return _mock_http_response(201, {"id": f"pic-{post_n['n']}"})

            mock_api = MagicMock(base_url="http://192.168.61.1:13000", auth_config=None)
            mock_api.create_collection = AsyncMock(return_value=fresh_cid)
            mock_api.wait_item_ready = AsyncMock(return_value=True)
            mock_api.update_item_metadata = AsyncMock(return_value=True)

            mock_sess = MagicMock()
            mock_sess.get = MagicMock(side_effect=_fake_get)
            mock_sess.patch = MagicMock(
                return_value=_mock_http_response(200, {**REAL_EMPTY_HIDDEN_COLLECTION, "id": fresh_cid})
            )
            mock_sess.post = MagicMock(side_effect=_fake_post)

            store = PanoUploadStateStore(state_dir)
            uploader = PanoImageUploader(mock_api, mock_sess, verified_base_url="http://192.168.61.1:13000")
            runner = PanoUploadRunner(
                mock_api,
                uploader,
                store,
                title_prefix="__test_360_",
                max_concurrent=1,
                hide_new_sequences=True,
                collection_registry=PanoCollectionRegistry(state_dir),
            )

            summary = await runner.run([batch], images_dir)

            mock_api.create_collection.assert_awaited_once_with(title="__test_360_全景影像巡檢測試")
            mock_sess.patch.assert_called_once()
            self.assertEqual(summary.uploaded, 2)
            self.assertEqual(summary.failed, 0)
            self.assertEqual(summary.sequence_visibility[0].status, "hidden")
            self.assertEqual(summary.sequence_visibility[0].collection_id, fresh_cid)
            # 新序列已寫入註冊表成為最新一筆
            self.assertEqual(
                PanoCollectionRegistry(state_dir).get_collection_id_for_sequence(batch.sequence_id),
                fresh_cid,
            )

    async def test_registry_get_http_errors_and_exceptions_abort_without_creating_or_patching(self):
        """3. 401、403、500、逾時、連線例外 → 中止並報告、不建立新序列、不 PATCH、不上傳"""
        cases = [
            ("http_401", _mock_http_response(401, text_body="Unauthorized")),
            ("http_403", _mock_http_response(403, text_body="Forbidden")),
            ("http_500", _mock_http_response(500, text_body="Internal Error")),
            ("timeout", asyncio.TimeoutError()),
            ("client_error", aiohttp.ClientError("conn refused")),
        ]
        for label, outcome in cases:
            with self.subTest(case=label):
                with tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    images_dir = root / "images"
                    state_dir = root / "state"
                    images_dir.mkdir()
                    batch = self._make_batch(images_dir)

                    reg_cid = REAL_EMPTY_HIDDEN_COLLECTION["id"]
                    PanoCollectionRegistry(state_dir).register_collection(
                        collection_id=reg_cid,
                        sequence_id=batch.sequence_id,
                        title="__test_360_全景影像巡檢測試",
                    )

                    mock_api = MagicMock(base_url="http://192.168.61.1:13000", auth_config=None)
                    mock_api.create_collection = AsyncMock(side_effect=AssertionError("非 404 錯誤絕不得建立新序列"))

                    mock_sess = MagicMock()
                    if isinstance(outcome, Exception):
                        mock_sess.get = MagicMock(side_effect=outcome)
                    else:
                        mock_sess.get = MagicMock(return_value=outcome)
                    mock_sess.patch = MagicMock(side_effect=AssertionError("錯誤中止時絕不得 PATCH"))
                    mock_sess.post = MagicMock(side_effect=AssertionError("錯誤中止時絕不得上傳照片"))

                    store = PanoUploadStateStore(state_dir)
                    uploader = PanoImageUploader(mock_api, mock_sess, verified_base_url="http://192.168.61.1:13000")
                    runner = PanoUploadRunner(
                        mock_api,
                        uploader,
                        store,
                        title_prefix="__test_360_",
                        max_concurrent=1,
                        collection_registry=PanoCollectionRegistry(state_dir),
                    )

                    summary = await runner.run([batch], images_dir)

                    mock_api.create_collection.assert_not_awaited()
                    mock_sess.patch.assert_not_called()
                    mock_sess.post.assert_not_called()
                    self.assertEqual(summary.uploaded, 0)
                    self.assertEqual(summary.failed, 2)
                    self.assertEqual(summary.failed_sequences, [batch.sequence_id])
                    self.assertEqual(summary.failed_sequence_collection_ids, {batch.sequence_id: reg_cid})
                    self.assertEqual(summary.sequence_visibility[0].status, "reuse_aborted")

    async def test_registry_title_mismatch_aborts_without_creating_or_patching(self):
        """4. 標題不符 → 中止並報告，不建立新序列、不 PATCH、不上傳"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            images_dir = root / "images"
            state_dir = root / "state"
            images_dir.mkdir()
            batch = self._make_batch(images_dir)

            reg_cid = REAL_EMPTY_HIDDEN_COLLECTION["id"]
            PanoCollectionRegistry(state_dir).register_collection(
                collection_id=reg_cid,
                sequence_id=batch.sequence_id,
                title="__test_360_全景影像巡檢測試",
            )

            mock_api = MagicMock(base_url="http://192.168.61.1:13000", auth_config=None)
            mock_api.create_collection = AsyncMock(side_effect=AssertionError("標題不符絕不得建立新序列"))

            mock_sess = MagicMock()
            mock_sess.get = MagicMock(
                return_value=_mock_http_response(
                    200,
                    {**REAL_EMPTY_HIDDEN_COLLECTION, "title": "被手動改名後的標題"},
                )
            )
            mock_sess.patch = MagicMock(side_effect=AssertionError("標題不符絕不得 PATCH"))
            mock_sess.post = MagicMock(side_effect=AssertionError("標題不符絕不得上傳照片"))

            store = PanoUploadStateStore(state_dir)
            uploader = PanoImageUploader(mock_api, mock_sess, verified_base_url="http://192.168.61.1:13000")
            runner = PanoUploadRunner(
                mock_api,
                uploader,
                store,
                title_prefix="__test_360_",
                max_concurrent=1,
                collection_registry=PanoCollectionRegistry(state_dir),
            )

            summary = await runner.run([batch], images_dir)

            mock_api.create_collection.assert_not_awaited()
            mock_sess.patch.assert_not_called()
            mock_sess.post.assert_not_called()
            self.assertEqual(summary.uploaded, 0)
            self.assertEqual(summary.failed_sequences, [batch.sequence_id])
            self.assertIn("標題與預期不符", summary.sequence_visibility[0].detail)

    async def test_registry_protected_collection_aborts_immediately_without_network(self):
        """5. 序列在受保護清單 → 立即中止（ProtectedCollectionGuardError），不 GET、不建立新序列、不 PATCH"""
        protected_cid = DEFAULT_PROTECTED_COLLECTION_IDS[0]
        mock_sess_direct = MagicMock()
        mock_sess_direct.get = MagicMock(side_effect=AssertionError("受保護序列不應送 GET"))
        mock_sess_direct.patch = MagicMock(side_effect=AssertionError("受保護序列不應送 PATCH"))
        with self.assertRaises(ProtectedCollectionGuardError):
            await inspect_registry_collection_for_reuse(
                session=mock_sess_direct,
                verified_base_url="http://192.168.61.1:13000",
                collection_id=protected_cid,
                sequence_id="pano_reuse_seq",
                expected_title="__test_360_全景影像巡檢測試",
            )
        mock_sess_direct.get.assert_not_called()

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            images_dir = root / "images"
            state_dir = root / "state"
            images_dir.mkdir()
            batch = self._make_batch(images_dir)
            PanoCollectionRegistry(state_dir).register_collection(
                collection_id=protected_cid,
                sequence_id=batch.sequence_id,
                title="__test_360_全景影像巡檢測試",
            )

            mock_api = MagicMock(base_url="http://192.168.61.1:13000", auth_config=None)
            mock_api.create_collection = AsyncMock(side_effect=AssertionError("受保護序列絕不得建立新序列"))
            mock_sess = MagicMock()
            mock_sess.get = MagicMock(side_effect=AssertionError("受保護序列絕不得送 GET"))
            mock_sess.patch = MagicMock(side_effect=AssertionError("受保護序列絕不得送 PATCH"))
            mock_sess.post = MagicMock(side_effect=AssertionError("受保護序列絕不得上傳"))

            store = PanoUploadStateStore(state_dir)
            uploader = PanoImageUploader(mock_api, mock_sess, verified_base_url="http://192.168.61.1:13000")
            runner = PanoUploadRunner(
                mock_api,
                uploader,
                store,
                title_prefix="__test_360_",
                max_concurrent=1,
                collection_registry=PanoCollectionRegistry(state_dir),
            )
            with self.assertRaises(ProtectedCollectionGuardError):
                await runner.run([batch], images_dir)

    async def test_registry_non_hidden_visibility_anyone_and_logged_only_abort_never_patch_or_create(self):
        """6. 最重要測試：序列為 anyone（Peter 已公開）、logged-only、缺失或 None → 中止並報告，不重用、不建立新序列、絕不 PATCH"""
        missing_vis = {k: v for k, v in REAL_EMPTY_HIDDEN_COLLECTION.items() if k != "geovisio:visibility"}
        cases = [
            ("anyone_published_by_peter", {**REAL_EMPTY_HIDDEN_COLLECTION, "geovisio:visibility": "anyone"}, "anyone"),
            ("logged_only", {**REAL_EMPTY_HIDDEN_COLLECTION, "geovisio:visibility": "logged-only"}, "logged-only"),
            ("missing_visibility", missing_vis, "geovisio:visibility"),
            ("visibility_none", {**REAL_EMPTY_HIDDEN_COLLECTION, "geovisio:visibility": None}, "None"),
        ]
        for label, resp_body, expected_substr in cases:
            for hide_flag in (True, False):
                with self.subTest(case=label, hide_new_sequences=hide_flag):
                    with tempfile.TemporaryDirectory() as tmp:
                        root = Path(tmp)
                        images_dir = root / "images"
                        state_dir = root / "state"
                        images_dir.mkdir()
                        batch = self._make_batch(images_dir)

                        reg_cid = REAL_EMPTY_HIDDEN_COLLECTION["id"]
                        PanoCollectionRegistry(state_dir).register_collection(
                            collection_id=reg_cid,
                            sequence_id=batch.sequence_id,
                            title="__test_360_全景影像巡檢測試",
                        )

                        mock_api = MagicMock(base_url="http://192.168.61.1:13000", auth_config=None)
                        mock_api.create_collection = AsyncMock(
                            side_effect=AssertionError("非隱藏註冊表序列絕不得建立新序列")
                        )

                        mock_sess = MagicMock()
                        mock_sess.get = MagicMock(return_value=_mock_http_response(200, resp_body))
                        mock_sess.patch = MagicMock(
                            side_effect=AssertionError("非隱藏註冊表序列絕不得送出任何 PATCH 改變可見度")
                        )
                        mock_sess.post = MagicMock(side_effect=AssertionError("非隱藏註冊表序列絕不得上傳照片"))

                        store = PanoUploadStateStore(state_dir)
                        uploader = PanoImageUploader(mock_api, mock_sess, verified_base_url="http://192.168.61.1:13000")
                        runner = PanoUploadRunner(
                            mock_api,
                            uploader,
                            store,
                            title_prefix="__test_360_",
                            max_concurrent=1,
                            hide_new_sequences=hide_flag,
                            collection_registry=PanoCollectionRegistry(state_dir),
                        )

                        summary = await runner.run([batch], images_dir)

                        mock_api.create_collection.assert_not_awaited()
                        mock_sess.patch.assert_not_called()
                        mock_sess.post.assert_not_called()
                        self.assertEqual(summary.uploaded, 0)
                        self.assertEqual(summary.failed, 2)
                        self.assertEqual(summary.failed_sequences, [batch.sequence_id])
                        self.assertEqual(summary.failed_sequence_collection_ids, {batch.sequence_id: reg_cid})
                        self.assertEqual(summary.sequence_visibility[0].status, "reuse_aborted")
                        self.assertIn("註冊表序列已不是隱藏狀態，需 Peter 決定", summary.sequence_visibility[0].detail)
                        self.assertIn(expected_substr, summary.sequence_visibility[0].detail)

    async def test_registry_non_empty_or_missing_count_aborts_when_state_empty(self):
        """7. 狀態檔無記錄時 stats:items.count > 0 或缺失 → 中止並報告；count == 0 才重用"""
        bad_cases = [
            ("count_5", {**REAL_EMPTY_HIDDEN_COLLECTION, "stats:items": {"count": 5}}),
            ("count_1", {**REAL_EMPTY_HIDDEN_COLLECTION, "stats:items": {"count": 1}}),
            ("missing_stats_items", {k: v for k, v in REAL_EMPTY_HIDDEN_COLLECTION.items() if k != "stats:items"}),
            ("count_bool_false", {**REAL_EMPTY_HIDDEN_COLLECTION, "stats:items": {"count": False}}),
        ]
        for label, resp_body in bad_cases:
            with self.subTest(case=label):
                with tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    images_dir = root / "images"
                    state_dir = root / "state"
                    images_dir.mkdir()
                    batch = self._make_batch(images_dir)

                    reg_cid = REAL_EMPTY_HIDDEN_COLLECTION["id"]
                    PanoCollectionRegistry(state_dir).register_collection(
                        collection_id=reg_cid,
                        sequence_id=batch.sequence_id,
                        title="__test_360_全景影像巡檢測試",
                    )

                    mock_api = MagicMock(base_url="http://192.168.61.1:13000", auth_config=None)
                    mock_api.create_collection = AsyncMock(side_effect=AssertionError("非空序列絕不得建立新序列"))
                    mock_sess = MagicMock()
                    mock_sess.get = MagicMock(return_value=_mock_http_response(200, resp_body))
                    mock_sess.patch = MagicMock(side_effect=AssertionError("非空序列絕不得 PATCH"))
                    mock_sess.post = MagicMock(side_effect=AssertionError("非空序列絕不得上傳照片"))

                    store = PanoUploadStateStore(state_dir)
                    uploader = PanoImageUploader(mock_api, mock_sess, verified_base_url="http://192.168.61.1:13000")
                    runner = PanoUploadRunner(
                        mock_api,
                        uploader,
                        store,
                        title_prefix="__test_360_",
                        max_concurrent=1,
                        collection_registry=PanoCollectionRegistry(state_dir),
                    )

                    summary = await runner.run([batch], images_dir)

                    mock_api.create_collection.assert_not_awaited()
                    mock_sess.patch.assert_not_called()
                    mock_sess.post.assert_not_called()
                    self.assertEqual(summary.uploaded, 0)
                    self.assertEqual(summary.failed_sequences, [batch.sequence_id])
                    self.assertEqual(summary.sequence_visibility[0].status, "reuse_aborted")
                    self.assertIn("stats:items.count", summary.sequence_visibility[0].detail)

    async def test_empty_registry_creates_new_collection_as_before(self):
        """8. 註冊表為空 → 建立新序列（既有行為不變）"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            images_dir = root / "images"
            state_dir = root / "state"
            images_dir.mkdir()
            batch = self._make_batch(images_dir)

            fresh_cid = "fresh111-0000-0000-0000-000000000111"
            post_n = {"n": 0}

            def _fake_post(*args, **kwargs):
                post_n["n"] += 1
                return _mock_http_response(201, {"id": f"pic-{post_n['n']}"})

            def _fake_get(url, headers=None, timeout=None):
                if "/items/" in str(url):
                    return _mock_http_response(200, {"properties": {"geovisio:status": "ready", "view:azimuth": 106}})
                return _mock_http_response(200, {**REAL_EMPTY_HIDDEN_COLLECTION, "id": fresh_cid})

            mock_api = MagicMock(base_url="http://192.168.61.1:13000", auth_config=None)
            mock_api.create_collection = AsyncMock(return_value=fresh_cid)
            mock_api.wait_item_ready = AsyncMock(return_value=True)
            mock_api.update_item_metadata = AsyncMock(return_value=True)

            mock_sess = MagicMock()
            mock_sess.get = MagicMock(side_effect=_fake_get)
            mock_sess.patch = MagicMock(
                return_value=_mock_http_response(200, {**REAL_EMPTY_HIDDEN_COLLECTION, "id": fresh_cid})
            )
            mock_sess.post = MagicMock(side_effect=_fake_post)

            store = PanoUploadStateStore(state_dir)
            uploader = PanoImageUploader(mock_api, mock_sess, verified_base_url="http://192.168.61.1:13000")
            runner = PanoUploadRunner(
                mock_api,
                uploader,
                store,
                title_prefix="__test_360_",
                max_concurrent=1,
                hide_new_sequences=True,
                collection_registry=PanoCollectionRegistry(state_dir),
            )

            summary = await runner.run([batch], images_dir)

            mock_api.create_collection.assert_awaited_once()
            self.assertEqual(summary.uploaded, 2)
            self.assertEqual(summary.sequence_visibility[0].status, "hidden")
            self.assertEqual(summary.sequence_visibility[0].collection_id, fresh_cid)

    async def test_state_store_takes_precedence_over_registry_and_never_changes_visibility(self):
        """9. 狀態檔已有序列時優先使用狀態檔，不查詢註冊表序列、不建立新序列、絕不變更可見度"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            images_dir = root / "images"
            state_dir = root / "state"
            images_dir.mkdir()
            batch = self._make_batch(images_dir)

            state_cid = "state777-0000-0000-0000-000000000777"
            other_reg_cid = "reg88888-0000-0000-0000-000000000888"

            # 狀態檔已有第 1 張記錄（對應 state_cid），註冊表最新一筆是不同的 other_reg_cid
            PanoUploadStateStore(state_dir).record_uploaded(
                keyname=batch.records[0].keyname,
                collection_id=state_cid,
                picture_id="pic-1",
                sequence_id=batch.sequence_id,
            )
            PanoCollectionRegistry(state_dir).register_collection(
                collection_id=other_reg_cid,
                sequence_id=batch.sequence_id,
                title="__test_360_全景影像巡檢測試",
            )

            post_urls: list[str] = []

            def _fake_post(url, data=None, headers=None, timeout=None):
                post_urls.append(str(url))
                return _mock_http_response(201, {"id": "pic-2"})

            mock_api = MagicMock(base_url="http://192.168.61.1:13000", auth_config=None)
            mock_api.create_collection = AsyncMock(side_effect=AssertionError("狀態檔已有序列時絕不得 create_collection"))
            mock_api.wait_item_ready = AsyncMock(return_value=True)
            mock_api.update_item_metadata = AsyncMock(return_value=True)

            mock_sess = MagicMock()
            mock_sess.get = MagicMock(side_effect=AssertionError("狀態檔已有序列時不應發 collection GET"))
            mock_sess.patch = MagicMock(side_effect=AssertionError("狀態檔已有序列時絕不得發 PATCH 改變可見度"))
            mock_sess.post = MagicMock(side_effect=_fake_post)

            store = PanoUploadStateStore(state_dir)
            uploader = PanoImageUploader(mock_api, mock_sess, verified_base_url="http://192.168.61.1:13000")
            runner = PanoUploadRunner(
                mock_api,
                uploader,
                store,
                title_prefix="__test_360_",
                max_concurrent=1,
                hide_new_sequences=True,
                verify_heading_at_end=False,
                collection_registry=PanoCollectionRegistry(state_dir),
            )

            summary = await runner.run([batch], images_dir)

            mock_api.create_collection.assert_not_awaited()
            mock_sess.get.assert_not_called()
            mock_sess.patch.assert_not_called()
            self.assertEqual(len(post_urls), 1)
            self.assertIn(f"/api/collections/{state_cid}/items", post_urls[0])
            self.assertEqual(summary.skipped_state, 1)
            self.assertEqual(summary.uploaded, 1)
            self.assertEqual(summary.sequence_visibility[0].status, "reused")
            self.assertEqual(summary.sequence_visibility[0].collection_id, state_cid)

    def test_cli_returns_nonzero_and_does_not_tell_user_to_delete_published_collection(self):
        """CLI 遇到已公開註冊表序列中止時，回傳非零結束碼、列出原因與序列 ID，且不誤導刪除公開序列"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            jsonl_path, images_dir = _write_sample_dataset(root, seq_id="pano_pub_seq", seq_title="全景影像巡檢測試")
            state_dir = root / "state"
            reg_cid = REAL_EMPTY_HIDDEN_COLLECTION["id"]
            PanoCollectionRegistry(state_dir).register_collection(
                collection_id=reg_cid,
                sequence_id="pano_pub_seq",
                title="__test_360_全景影像巡檢測試",
            )

            stdout_buf = io.StringIO()
            stderr_buf = io.StringIO()

            mock_session = MagicMock()
            mock_session.get = MagicMock(
                return_value=_mock_http_response(
                    200,
                    {**REAL_EMPTY_HIDDEN_COLLECTION, "geovisio:visibility": "anyone"},
                )
            )
            mock_session.patch = MagicMock(side_effect=AssertionError("絕不得送 PATCH"))
            mock_session.post = MagicMock(side_effect=AssertionError("絕不得上傳照片"))
            session_cm = MagicMock()
            session_cm.__aenter__ = AsyncMock(return_value=mock_session)
            session_cm.__aexit__ = AsyncMock(return_value=None)

            mock_api = MagicMock(base_url="http://192.168.61.1:3000", auth_config=None)
            mock_api.create_collection = AsyncMock(side_effect=AssertionError("絕不得建立新序列"))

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
            mock_api.create_collection.assert_not_awaited()
            mock_session.patch.assert_not_called()
            mock_session.post.assert_not_called()
            self.assertIn("reuse_aborted", stdout_buf.getvalue())
            self.assertIn("註冊表序列已不是隱藏狀態，需 Peter 決定", stdout_buf.getvalue())
            self.assertIn(reg_cid, stdout_buf.getvalue())
            self.assertIn(reg_cid, stderr_buf.getvalue())
            self.assertNotIn("請手動清理", stderr_buf.getvalue())

    def test_dry_run_shows_registry_reuse_prefix8_and_offline_mismatch_without_network(self):
        """dry-run 不連線，正確顯示『將重用註冊表序列 <前8碼>』與『無法重用，原因：...』"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            jsonl_path, images_dir = _write_sample_dataset(root, seq_id="pano_dry_reuse", seq_title="全景影像巡檢測試")
            state_dir = root / "state"
            reg_cid = "55a63904-c6ec-41cc-a0ea-b83248cab7e6"
            PanoCollectionRegistry(state_dir).register_collection(
                collection_id=reg_cid,
                sequence_id="pano_dry_reuse",
                title="__test_360_全景影像巡檢測試",
            )

            # (A) 標題相符且未受保護 → 顯示『將重用註冊表序列 55a63904』且不建立 ClientSession
            out_ok = io.StringIO()
            with patch.object(Settings, "TMS_GEOVISIO_URL", "http://192.168.61.1:13000"), \
                 patch.object(Settings, "PANO_STATE_DIR", str(state_dir)), \
                 patch("src.pano.__main__.aiohttp.ClientSession") as mock_sess_cls, \
                 contextlib.redirect_stdout(out_ok):
                rc_ok = main(["--input", str(jsonl_path), "--images", str(images_dir), "--dry-run"])
            self.assertEqual(rc_ok, 0)
            mock_sess_cls.assert_not_called()
            self.assertIn("將重用註冊表序列 55a63904", out_ok.getvalue())
            self.assertIn("執行時會檢查", out_ok.getvalue())

            # (B) 標題前綴改變導致與註冊表紀錄標題不符 → 離線標示『無法重用，原因：...』
            out_mismatch = io.StringIO()
            with patch.object(Settings, "TMS_GEOVISIO_URL", "http://192.168.61.1:13000"), \
                 patch.object(Settings, "PANO_STATE_DIR", str(state_dir)), \
                 patch("src.pano.__main__.aiohttp.ClientSession") as mock_sess_cls2, \
                 contextlib.redirect_stdout(out_mismatch):
                rc_mm = main(
                    [
                        "--input",
                        str(jsonl_path),
                        "--images",
                        str(images_dir),
                        "--title-prefix",
                        "20250527_",
                        "--dry-run",
                    ]
                )
            self.assertEqual(rc_mm, 0)
            mock_sess_cls2.assert_not_called()
            self.assertIn("無法重用，原因：", out_mismatch.getvalue())

            # (C) 註冊表記錄命中受保護清單 → 離線標示『無法重用，原因：...』且不連線
            state_dir_prot = root / "state_prot"
            prot_cid = DEFAULT_PROTECTED_COLLECTION_IDS[0]
            PanoCollectionRegistry(state_dir_prot).register_collection(
                collection_id=prot_cid,
                sequence_id="pano_dry_reuse",
                title="__test_360_全景影像巡檢測試",
            )
            out_prot = io.StringIO()
            with patch.object(Settings, "TMS_GEOVISIO_URL", "http://192.168.61.1:13000"), \
                 patch.object(Settings, "PANO_STATE_DIR", str(state_dir_prot)), \
                 patch("src.pano.__main__.aiohttp.ClientSession") as mock_sess_cls3, \
                 contextlib.redirect_stdout(out_prot):
                rc_prot = main(["--input", str(jsonl_path), "--images", str(images_dir), "--dry-run"])
            self.assertEqual(rc_prot, 0)
            mock_sess_cls3.assert_not_called()
            self.assertIn("無法重用，原因：", out_prot.getvalue())
            self.assertIn(prot_cid[:8], out_prot.getvalue())


if __name__ == "__main__":
    unittest.main()
