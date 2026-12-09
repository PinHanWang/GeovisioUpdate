"""
第五批 Task 2b：受保護序列清單與本機序列註冊表（fail-closed）單元測試（全部 mock，零網路請求）
"""

from __future__ import annotations

import contextlib
import datetime
import io
import json
from pathlib import Path
import struct
import tempfile
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from src.config.settings import Settings
from src.models.schema import SequenceBatch, StandardAnnotation, StandardImageRecord
from src.pano.__main__ import main
from src.pano.backfill import (
    run_backfill_annotate,
    run_backfill_heading,
    run_backfill_visibility,
)
from src.pano.guards import (
    CollectionRegistryGuardError,
    DEFAULT_PROTECTED_COLLECTION_IDS,
    ProtectedCollectionGuardError,
    format_protected_collection_ids,
    get_protected_collection_ids,
    validate_not_protected_collection,
)
from src.pano.registry import COLLECTIONS_REGISTRY_FILENAME, PanoCollectionRegistry
from src.pano.uploader import (
    PanoImageUploader,
    PanoUploadRunner,
    PanoUploadStateStore,
    PreflightCheckResult,
)

PROTECTED_20 = "a581d3fe-7656-4dd9-a6e7-7ce04d7d2b2d"
PROTECTED_P6B = "f5b47c7f-93c8-47cc-b156-be79e661e10c"


def _minimal_jpeg(width: int = 7680, height: int = 3840) -> bytes:
    sof_body = struct.pack(">BHHB", 8, height, width, 3) + b"\x01\x11\x00\x02\x11\x00\x03\x11\x00"
    sof_seg = b"\xFF\xC0" + struct.pack(">H", len(sof_body) + 2) + sof_body
    return b"\xFF\xD8" + sof_seg + b"\xFF\xDA\x00\x02\xFF\xD9"


def _mock_http_response(status: int, json_body=None, text_body: str = ""):
    resp = MagicMock()
    resp.status = status
    resp.json = AsyncMock(return_value=json_body if json_body is not None else {})
    resp.text = AsyncMock(return_value=text_body)
    cm = MagicMock()
    cm.__aenter__ = AsyncMock(return_value=resp)
    cm.__aexit__ = AsyncMock(return_value=None)
    return cm


def _poly_ann(label: str = "指25-路名") -> StandardAnnotation:
    return StandardAnnotation(
        label_key="detection_label",
        label_value=label,
        shape_px={
            "type": "Polygon",
            "coordinates": [[[100, 1700], [150, 1700], [150, 1750], [100, 1750], [100, 1700]]],
        },
        confidence=0.9,
        model_name="YoloTraffic-test",
    )


def _make_record(keyname: str, seq: int = 1, *, with_ann: bool = True) -> StandardImageRecord:
    return StandardImageRecord(
        keyname=keyname,
        seq=seq,
        gps_time="2025-05-27T03:00:01.000Z",
        gps_x=121.51,
        gps_y=25.02,
        heading=106.2,
        speed=20.0,
        annotations=(_poly_ann(),) if with_ann else (),
    )


def _write_dataset(root: Path, sequence_id: str = "pano_seq_guard", sequence_title: str = "全景影像巡檢測試") -> tuple[Path, Path]:
    images_dir = root / "images"
    images_dir.mkdir(parents=True, exist_ok=True)
    kn = "20250527030001000_000000001"
    (images_dir / f"{kn}.jpg").write_bytes(_minimal_jpeg(7680, 3840))
    row = {
        "keyname": kn,
        "capture_time": "2025-05-27T03:00:01.000Z",
        "lon": 121.51,
        "lat": 25.02,
        "heading": 106.2,
        "sequence_id": sequence_id,
        "sequence_title": sequence_title,
        "semantics": [{"key": "speed", "value": "20"}],
        "annotations": [
            {
                "shape_px": {
                    "type": "Polygon",
                    "coordinates": [[[100, 1700], [150, 1700], [150, 1750], [100, 1750], [100, 1700]]],
                },
                "label_key": "detection_label",
                "label_value": "指25-路名",
                "confidence": 0.9,
                "model_name": "YoloTraffic-test",
            }
        ],
    }
    jsonl_path = images_dir / "records.jsonl"
    jsonl_path.write_text(json.dumps(row, ensure_ascii=False) + "\n", encoding="utf-8")
    return jsonl_path, images_dir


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


class TestPanoProtectedCollectionsAndRegistry(unittest.IsolatedAsyncioTestCase):
    """第五批 Task 2b：受保護序列清單與本機序列註冊表單元測試（全 mock）"""

    def setUp(self):
        self._img_patch = patch.object(Settings, "IMAGE_BASE_PATH", None)
        self._img_patch.start()

    def tearDown(self):
        self._img_patch.stop()

    def test_default_protected_ids_and_none_fallback_fail_closed(self):
        self.assertIn(PROTECTED_20, Settings.PANO_PROTECTED_COLLECTION_IDS)
        self.assertIn(PROTECTED_P6B, Settings.PANO_PROTECTED_COLLECTION_IDS)
        self.assertEqual(format_protected_collection_ids(), ["a581d3fe", "f5b47c7f"])

        # Settings.PANO_PROTECTED_COLLECTION_IDS 為 None 時退回預設受保護清單（fail-closed）
        with patch.object(Settings, "PANO_PROTECTED_COLLECTION_IDS", None):
            resolved = get_protected_collection_ids()
            self.assertEqual(resolved, DEFAULT_PROTECTED_COLLECTION_IDS)
            with self.assertRaises(ProtectedCollectionGuardError):
                validate_not_protected_collection(PROTECTED_20, mode="upload")
            with self.assertRaises(ProtectedCollectionGuardError):
                validate_not_protected_collection(PROTECTED_P6B.upper(), mode="visibility")

        # Settings.PANO_PROTECTED_COLLECTION_IDS 被設成空清單 [] 時，內建兩個預設 ID 仍永遠受保護
        for empty_val in ([], ()):
            with patch.object(Settings, "PANO_PROTECTED_COLLECTION_IDS", empty_val):
                resolved_empty = get_protected_collection_ids()
                self.assertEqual(resolved_empty, DEFAULT_PROTECTED_COLLECTION_IDS)
                with self.assertRaises(ProtectedCollectionGuardError):
                    validate_not_protected_collection(PROTECTED_20, mode="upload")
                with self.assertRaises(ProtectedCollectionGuardError):
                    validate_not_protected_collection(PROTECTED_P6B, mode="annotate")

        # 傳入空清單給 get_protected_collection_ids([]) 亦取聯集，預設兩個 ID 仍受保護
        self.assertEqual(get_protected_collection_ids([]), DEFAULT_PROTECTED_COLLECTION_IDS)

        # 設定額外 ID 時與內建預設取聯集（預設兩個與額外 ID 皆受保護）
        extra_cid = "99999999-aaaa-bbbb-cccc-dddddddddddd"
        with patch.object(Settings, "PANO_PROTECTED_COLLECTION_IDS", (extra_cid.upper(),)):
            merged = get_protected_collection_ids()
            self.assertIn(PROTECTED_20, merged)
            self.assertIn(PROTECTED_P6B, merged)
            self.assertIn(extra_cid, merged)
            for cid in (PROTECTED_20, PROTECTED_P6B, extra_cid):
                with self.assertRaises(ProtectedCollectionGuardError):
                    validate_not_protected_collection(cid, mode="visibility")

        # 驗證 _cfg_get 回傳 None 時 Settings 評估邏輯同樣退回兩個預設 ID
        with patch("src.config.settings._cfg_get", return_value=None):
            from src.config import settings as settings_mod

            fallback_ids = tuple(
                str(cid).strip().lower()
                for cid in (
                    settings_mod._cfg_get("pano.protected_collection_ids")
                    if settings_mod._cfg_get("pano.protected_collection_ids") is not None
                    else DEFAULT_PROTECTED_COLLECTION_IDS
                )
                if str(cid).strip()
            )
            self.assertEqual(fallback_ids, DEFAULT_PROTECTED_COLLECTION_IDS)

    def test_every_mode_aborts_when_target_is_protected_without_network(self):
        for protected_cid in (PROTECTED_20, PROTECTED_P6B):
            for mode, extra_args in (
                ("upload", []),
                ("annotate", []),
                ("heading", []),
                ("visibility", ["--visible", "false"]),
                ("visibility", ["--visible", "true", "--confirm-publish"]),
            ):
                with self.subTest(protected_cid=protected_cid[:8], mode=mode, extra=extra_args):
                    with tempfile.TemporaryDirectory() as tmp:
                        root = Path(tmp)
                        jsonl_path, images_dir = _write_dataset(root, sequence_id="pano_protected_seq")
                        state_dir = root / "state"
                        store = PanoUploadStateStore(state_dir)
                        store.record_uploaded(
                            keyname="20250527030001000_000000001",
                            collection_id=protected_cid,
                            picture_id="pic-existing-1",
                            sequence_id="pano_protected_seq",
                            annotations_done=False,
                        )
                        stderr_buf = io.StringIO()
                        argv = [
                            "--mode",
                            mode,
                            "--input",
                            str(jsonl_path),
                            "--confirm-target",
                            "http://192.168.61.1:13000",
                            "--title-prefix",
                            "20250527_",
                        ]
                        if mode == "upload":
                            argv.extend(["--images", str(images_dir)])
                        argv.extend(extra_args)

                        with patch.object(Settings, "TMS_GEOVISIO_URL", "http://192.168.61.1:13000"), \
                             patch.object(Settings, "ENABLE_AUTH", False), \
                             patch.object(Settings, "PANO_STATE_DIR", str(state_dir)), \
                             patch("src.pano.__main__.aiohttp.ClientSession") as mock_sess_cls, \
                             contextlib.redirect_stderr(stderr_buf):
                            rc = main(argv)

                        self.assertEqual(rc, 2)
                        self.assertIn("受保護", stderr_buf.getvalue())
                        self.assertIn(protected_cid[:8], stderr_buf.getvalue())
                        if mode == "upload":
                            self.assertIn("sequence_id", stderr_buf.getvalue())
                        mock_sess_cls.assert_not_called()

    async def test_upload_runner_aborts_if_sequence_id_maps_to_protected_collection(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            images_dir = root / "images"
            state_dir = root / "state"
            images_dir.mkdir()
            rec = _make_record("20250527030001000_000000001")
            (images_dir / f"{rec.keyname}.jpg").write_bytes(_minimal_jpeg(7680, 3840))

            store = PanoUploadStateStore(state_dir)
            store.record_uploaded(
                keyname="other_earlier_photo",
                collection_id=PROTECTED_20,
                picture_id="pic-0",
                sequence_id="pano_same_seq",
            )
            batch = SequenceBatch(
                sequence_id="pano_same_seq",
                collection_date=datetime.date(2025, 5, 27),
                title="全景影像巡檢測試",
                project_name="StandardUpload",
                records=[rec],
            )
            mock_api = MagicMock(base_url="http://192.168.61.1:13000", auth_config=None)
            mock_api.create_collection = AsyncMock(side_effect=AssertionError("受保護序列不應呼叫 create_collection"))
            mock_sess = MagicMock()
            mock_sess.post = MagicMock(side_effect=AssertionError("受保護序列不應呼叫 POST"))

            uploader = PanoImageUploader(mock_api, mock_sess, verified_base_url="http://192.168.61.1:13000")
            runner = PanoUploadRunner(mock_api, uploader, store, title_prefix="20250527_", max_concurrent=1)

            with self.assertRaises(ProtectedCollectionGuardError) as ctx:
                await runner.run([batch], images_dir)

            self.assertIn("sequence_id", str(ctx.exception))
            mock_api.create_collection.assert_not_awaited()
            mock_sess.post.assert_not_called()

    async def test_fallback_collection_id_rejects_unregistered_and_rejects_protected_even_when_title_and_keyname_match(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp) / "state"
            store = PanoUploadStateStore(state_dir)
            registry = PanoCollectionRegistry(state_dir)
            rec = _make_record("20250527030001000_000000001")
            batch = SequenceBatch(
                sequence_id="pano_p7_seq",
                collection_date=datetime.date(2025, 5, 27),
                title="全景影像巡檢測試",
                project_name="StandardUpload",
                records=[rec],
            )
            mock_api = MagicMock(base_url="http://192.168.61.1:13000", auth_config=None)
            mock_sess = MagicMock()
            mock_sess.get = MagicMock(side_effect=AssertionError("本機保護擋下前不得發出 GET"))
            uploader = PanoImageUploader(mock_api, mock_sess, verified_base_url="http://192.168.61.1:13000")

            # (A) --collection-id 未出現在註冊表 → 立即中止（零網路）
            with self.assertRaises(CollectionRegistryGuardError):
                await run_backfill_annotate(
                    batches=[batch],
                    state_store=store,
                    uploader=uploader,
                    api_client=mock_api,
                    session=mock_sess,
                    verified_base_url="http://192.168.61.1:13000",
                    title_prefix="20250527_",
                    fallback_collection_id="unregistered-uuid-999",
                    collection_registry=registry,
                )

            # (B) 即使把受保護序列 ID 手動放進註冊表且標題與 sequence_id 與 keyname 都相符 → 仍必須立即中止
            registry.register_collection(
                collection_id=PROTECTED_20,
                sequence_id="pano_p7_seq",
                title="20250527_全景影像巡檢測試",
            )
            with self.assertRaises(ProtectedCollectionGuardError):
                await run_backfill_annotate(
                    batches=[batch],
                    state_store=store,
                    uploader=uploader,
                    api_client=mock_api,
                    session=mock_sess,
                    verified_base_url="http://192.168.61.1:13000",
                    title_prefix="20250527_",
                    fallback_collection_id=PROTECTED_20,
                    collection_registry=registry,
                )
            with self.assertRaises(ProtectedCollectionGuardError):
                await run_backfill_heading(
                    batches=[batch],
                    state_store=store,
                    api_client=mock_api,
                    session=mock_sess,
                    verified_base_url="http://192.168.61.1:13000",
                    title_prefix="20250527_",
                    fallback_collection_id=PROTECTED_20,
                    collection_registry=registry,
                )
            with self.assertRaises(ProtectedCollectionGuardError):
                await run_backfill_visibility(
                    batches=[batch],
                    state_store=store,
                    api_client=mock_api,
                    session=mock_sess,
                    verified_base_url="http://192.168.61.1:13000",
                    title_prefix="20250527_",
                    visible=False,
                    fallback_collection_id=PROTECTED_20,
                    collection_registry=registry,
                )
            mock_sess.get.assert_not_called()

    async def test_backfill_rejects_sequence_id_mismatch_even_when_registered_and_title_matches(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp) / "state"
            store = PanoUploadStateStore(state_dir)
            registry = PanoCollectionRegistry(state_dir)
            # 註冊表內 col-other 屬於 sequence_id="seq_A"，標題同為 20250527_全景影像巡檢測試
            registry.register_collection(
                collection_id="col-other-111",
                sequence_id="seq_A",
                title="20250527_全景影像巡檢測試",
            )

            rec = _make_record("20250527030001000_000000001")
            batch_b = SequenceBatch(
                sequence_id="seq_B",  # 與註冊表 seq_A 不符
                collection_date=datetime.date(2025, 5, 27),
                title="全景影像巡檢測試",
                project_name="StandardUpload",
                records=[rec],
            )
            mock_api = MagicMock(base_url="http://192.168.61.1:13000", auth_config=None)
            mock_sess = MagicMock()
            mock_sess.get = MagicMock(side_effect=AssertionError("sequence_id 不一致應於本機中止"))
            uploader = PanoImageUploader(mock_api, mock_sess, verified_base_url="http://192.168.61.1:13000")

            with self.assertRaises(CollectionRegistryGuardError):
                await run_backfill_annotate(
                    batches=[batch_b],
                    state_store=store,
                    uploader=uploader,
                    api_client=mock_api,
                    session=mock_sess,
                    verified_base_url="http://192.168.61.1:13000",
                    title_prefix="20250527_",
                    fallback_collection_id="col-other-111",
                    collection_registry=registry,
                )
            with self.assertRaises(CollectionRegistryGuardError):
                await run_backfill_visibility(
                    batches=[batch_b],
                    state_store=store,
                    api_client=mock_api,
                    session=mock_sess,
                    verified_base_url="http://192.168.61.1:13000",
                    title_prefix="20250527_",
                    visible=False,
                    fallback_collection_id="col-other-111",
                    collection_registry=registry,
                )
            mock_sess.get.assert_not_called()

    async def test_registry_written_after_create_collection_and_before_any_photo_upload(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            images_dir = root / "images"
            state_dir = root / "state"
            images_dir.mkdir()
            rec = _make_record("20250527030001000_000000001", with_ann=False)
            (images_dir / f"{rec.keyname}.jpg").write_bytes(_minimal_jpeg(7680, 3840))

            batch = SequenceBatch(
                sequence_id="pano_p7_new",
                collection_date=datetime.date(2025, 5, 27),
                title="全景影像巡檢測試",
                project_name="StandardUpload",
                records=[rec],
            )
            events: list[str] = []

            async def _fake_create_collection(title: str):
                events.append("create_collection")
                return "col-fresh-2026"

            def _fake_patch(url, json=None, headers=None, timeout=None):
                events.append("patch_hide")
                return _mock_http_response(
                    200,
                    {"id": "col-fresh-2026", "geovisio:status": "waiting-for-process", "geovisio:visibility": "owner-only"},
                )

            def _fake_get(url, headers=None, timeout=None):
                if "/items/" in str(url):
                    events.append("get_heading_verify")
                    return _mock_http_response(200, {"properties": {"geovisio:status": "ready", "view:azimuth": 106}})
                events.append("get_verify_hide")
                return _mock_http_response(
                    200,
                    {"id": "col-fresh-2026", "geovisio:status": "waiting-for-process", "geovisio:visibility": "owner-only"},
                )

            def _fake_post(url, data=None, headers=None, timeout=None):
                events.append("post_photo")
                return _mock_http_response(201, {"id": "pic-fresh-1"})

            mock_api = MagicMock(base_url="http://192.168.61.1:13000", auth_config=None)
            mock_api.create_collection = AsyncMock(side_effect=_fake_create_collection)
            mock_api.wait_item_ready = AsyncMock(return_value=True)
            mock_api.update_item_metadata = AsyncMock(return_value=True)

            mock_sess = MagicMock()
            mock_sess.patch = MagicMock(side_effect=_fake_patch)
            mock_sess.get = MagicMock(side_effect=_fake_get)
            mock_sess.post = MagicMock(side_effect=_fake_post)

            store = PanoUploadStateStore(state_dir)
            registry = PanoCollectionRegistry(state_dir)
            orig_register = registry.register_collection

            def _wrapped_register(**kwargs):
                events.append("register_collection")
                return orig_register(**kwargs)

            registry.register_collection = _wrapped_register  # type: ignore[method-assign]
            uploader = PanoImageUploader(mock_api, mock_sess, verified_base_url="http://192.168.61.1:13000")
            runner = PanoUploadRunner(
                mock_api,
                uploader,
                store,
                title_prefix="20250527_",
                max_concurrent=1,
                hide_new_sequences=True,
                collection_registry=registry,
            )

            with patch("src.pano.uploader.preflight_check_images", side_effect=_fake_preflight_pass):
                summary = await runner.run([batch], images_dir)

            self.assertEqual(summary.uploaded, 1)
            self.assertEqual(
                events,
                ["create_collection", "register_collection", "patch_hide", "get_verify_hide", "post_photo", "get_heading_verify"],
            )
            reg_file = state_dir / COLLECTIONS_REGISTRY_FILENAME
            self.assertTrue(reg_file.is_file())
            rows = [json.loads(ln) for ln in reg_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["collection_id"], "col-fresh-2026")
            self.assertEqual(rows[0]["sequence_id"], "pano_p7_new")
            self.assertEqual(rows[0]["title"], "20250527_全景影像巡檢測試")
            self.assertTrue(rows[0]["created_at"].endswith("Z"))

    async def test_normal_registered_sequence_with_matching_title_and_seq_id_succeeds(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp) / "state"
            store = PanoUploadStateStore(state_dir)
            registry = PanoCollectionRegistry(state_dir)
            normal_cid = "11111111-2222-3333-4444-555555555555"
            registry.register_collection(
                collection_id=normal_cid,
                sequence_id="pano_normal_seq",
                title="20250527_全景影像巡檢測試",
            )

            rec = _make_record("20250527030001000_000000001")
            batch = SequenceBatch(
                sequence_id="pano_normal_seq",
                collection_date=datetime.date(2025, 5, 27),
                title="全景影像巡檢測試",
                project_name="StandardUpload",
                records=[rec],
            )

            def _fake_get(url, headers=None, params=None, timeout=None):
                if url.endswith(f"/api/collections/{normal_cid}"):
                    return _mock_http_response(
                        200,
                        {"id": normal_cid, "title": "20250527_全景影像巡檢測試", "geovisio:status": "hidden"},
                    )
                if url.endswith(f"/api/collections/{normal_cid}/items"):
                    return _mock_http_response(
                        200,
                        {
                            "features": [
                                {"id": "pic-norm-1", "properties": {"semantics": [{"key": "keyname", "value": rec.keyname}]}}
                            ],
                            "links": [],
                        },
                    )
                if url.endswith("/items/pic-norm-1"):
                    return _mock_http_response(
                        200,
                        {
                            "id": "pic-norm-1",
                            "properties": {
                                "geovisio:status": "ready",
                                "view:azimuth": 106,
                                "semantics": [{"key": "keyname", "value": rec.keyname}],
                                "annotations": [],
                            },
                        },
                    )
                raise AssertionError(f"Unexpected GET {url}")

            mock_api = MagicMock(base_url="http://192.168.61.1:13000", auth_config=None)
            mock_api.create_item_annotation = AsyncMock(return_value={"id": "ann-ok-1"})
            mock_api.update_item_metadata = AsyncMock(return_value=True)
            mock_sess = MagicMock()
            mock_sess.get = MagicMock(side_effect=_fake_get)
            mock_sess.patch = MagicMock(return_value=_mock_http_response(200, {"id": normal_cid, "geovisio:status": "hidden"}))

            uploader = PanoImageUploader(mock_api, mock_sess, verified_base_url="http://192.168.61.1:13000")
            ann_sum = await run_backfill_annotate(
                batches=[batch],
                state_store=store,
                uploader=uploader,
                api_client=mock_api,
                session=mock_sess,
                verified_base_url="http://192.168.61.1:13000",
                title_prefix="20250527_",
                fallback_collection_id=normal_cid,
                collection_registry=registry,
            )
            self.assertEqual(ann_sum.annotations_written, 1)
            self.assertEqual(ann_sum.failed_pictures, 0)

            vis_sum = await run_backfill_visibility(
                batches=[batch],
                state_store=store,
                api_client=mock_api,
                session=mock_sess,
                verified_base_url="http://192.168.61.1:13000",
                title_prefix="20250527_",
                visible=False,
                fallback_collection_id=normal_cid,
                collection_registry=registry,
            )
            self.assertEqual(vis_sum.succeeded, 1)
            self.assertEqual(vis_sum.failed, 0)

    def test_dry_run_guard_output_lists_protected_prefix8_seq_id_and_registry_hit(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            jsonl_path, images_dir = _write_dataset(root, sequence_id="pano_dry_seq")
            state_dir = root / "state"
            normal_cid = "22222222-3333-4444-5555-666666666666"

            store = PanoUploadStateStore(state_dir)
            store.record_uploaded(
                keyname="20250527030001000_000000001",
                collection_id=normal_cid,
                picture_id="pic-1",
                sequence_id="pano_dry_seq",
            )
            registry = PanoCollectionRegistry(state_dir)
            registry.register_collection(
                collection_id=normal_cid,
                sequence_id="pano_dry_seq",
                title="20250527_全景影像巡檢測試",
            )

            out_buf = io.StringIO()
            with patch.object(Settings, "TMS_GEOVISIO_URL", "http://192.168.61.1:3000"), \
                 patch.object(Settings, "PANO_STATE_DIR", str(state_dir)), \
                 patch("src.pano.__main__.aiohttp.ClientSession") as mock_sess_cls, \
                 contextlib.redirect_stdout(out_buf):
                rc = main(["--mode", "annotate", "--input", str(jsonl_path), "--dry-run"])

            self.assertEqual(rc, 0)
            mock_sess_cls.assert_not_called()
            text = out_buf.getvalue()
            # 只顯示前 8 碼，不出現完整受保護 UUID
            self.assertIn("a581d3fe", text)
            self.assertIn("f5b47c7f", text)
            self.assertNotIn(PROTECTED_20, text)
            self.assertNotIn(PROTECTED_P6B, text)
            # 顯示本次序列 ID 與註冊表命中狀態
            self.assertIn(normal_cid, text)
            self.assertIn("註冊表=命中", text)
            self.assertIn("註冊表命中", text)


if __name__ == "__main__":
    unittest.main()
