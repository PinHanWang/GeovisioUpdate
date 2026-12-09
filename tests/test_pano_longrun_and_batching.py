"""
第五批 Task 4：長時間執行保護、單次上限 100 與 --limit 待處理張數分批單元測試（全部 mock，零網路請求）
"""

from __future__ import annotations

import asyncio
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
from src.models.schema import SequenceBatch, StandardImageRecord
from src.pano.__main__ import main
from src.pano.guards import HARD_MAX_PICTURES_PER_RUN, PictureLimitGuardError, validate_picture_count
from src.pano.uploader import (
    PanoImageUploader,
    PanoUploadRunner,
    PanoUploadStateStore,
    PreflightCheckResult,
)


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


def _make_record(idx: int) -> StandardImageRecord:
    mm, ss = divmod(idx, 60)
    hh, mm = divmod(mm, 60)
    kn = f"20250527{hh:02d}{mm:02d}{ss:02d}000_{idx:09d}"
    return StandardImageRecord(
        keyname=kn,
        seq=idx,
        gps_time=f"2025-05-27T{hh:02d}:{mm:02d}:{ss:02d}.000Z",
        gps_x=121.50 + idx * 0.00001,
        gps_y=25.03,
        heading=106.2,
        speed=20.0,
    )


def _write_jsonl_dataset(root: Path, count: int, *, create_images: bool = True, sequence_id: str = "pano_batch_seq") -> tuple[Path, Path, list[str]]:
    images_dir = root / "images"
    images_dir.mkdir(parents=True, exist_ok=True)
    jpeg_bytes = _minimal_jpeg(7680, 3840)
    rows = []
    keynames = []
    for i in range(1, count + 1):
        mm, ss = divmod(i, 60)
        hh, mm = divmod(mm, 60)
        kn = f"20250527{hh:02d}{mm:02d}{ss:02d}000_{i:09d}"
        keynames.append(kn)
        if create_images:
            (images_dir / f"{kn}.jpg").write_bytes(jpeg_bytes)
        rows.append(
            {
                "keyname": kn,
                "capture_time": f"2025-05-27T{hh:02d}:{mm:02d}:{ss:02d}.000Z",
                "lon": 121.50 + i * 0.00001,
                "lat": 25.03,
                "heading": 106.2,
                "sequence_id": sequence_id,
                "semantics": [{"key": "speed", "value": "20"}],
            }
        )
    jsonl_path = root / "records.jsonl"
    jsonl_path.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8")
    return jsonl_path, images_dir, keynames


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


class TestPanoLongRunAndBatching(unittest.IsolatedAsyncioTestCase):
    """第五批 Task 4：單次上限 100、--limit 新語意與長時間執行保護單元測試（全 mock）"""

    def setUp(self):
        self._img_patch = patch.object(Settings, "IMAGE_BASE_PATH", None)
        self._img_patch.start()
        self._pf_patch = patch("src.pano.uploader.preflight_check_images", side_effect=_fake_preflight_pass)
        self._pf_patch.start()
        self._main_pf_patch = patch("src.pano.__main__.preflight_check_images", side_effect=_fake_preflight_pass)
        self._main_pf_patch.start()

    def tearDown(self):
        self._main_pf_patch.stop()
        self._pf_patch.stop()
        self._img_patch.stop()

    def test_single_run_limit_100_full_1255_blocked_without_limit_and_dry_run_matches(self):
        self.assertEqual(HARD_MAX_PICTURES_PER_RUN, 100)
        self.assertEqual(Settings.PANO_MAX_PICTURES_PER_RUN, 100)
        # 500 截為 100；50 以 50 為準；0/負數被擋
        self.assertEqual(validate_picture_count(100, max_pictures_per_run=500), 100)
        with self.assertRaises(PictureLimitGuardError):
            validate_picture_count(101, max_pictures_per_run=500)
        self.assertEqual(validate_picture_count(50, max_pictures_per_run=50), 50)
        with self.assertRaises(PictureLimitGuardError):
            validate_picture_count(51, max_pictures_per_run=50)
        for bad_lim in (0, -1, -50):
            with self.assertRaises(PictureLimitGuardError):
                validate_picture_count(10, limit=bad_lim)

        # 整段 1255 筆（全部待處理）不帶 --limit：非 dry-run 必須被擋（不默默截取前 100 筆），dry-run 亦標 [BLOCK]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            jsonl_path, images_dir, _kns = _write_jsonl_dataset(root, count=1255, create_images=False)
            state_dir = root / "state"

            # (A) 非 dry-run：被護欄擋下（exit 2），零 ClientSession
            err_live = io.StringIO()
            with patch.object(Settings, "TMS_GEOVISIO_URL", "http://192.168.61.1:13000"), \
                 patch.object(Settings, "ENABLE_AUTH", False), \
                 patch.object(Settings, "PANO_STATE_DIR", str(state_dir)), \
                 patch("src.pano.__main__.aiohttp.ClientSession") as mock_sess_cls, \
                 contextlib.redirect_stderr(err_live):
                rc_live = main(
                    [
                        "--input",
                        str(jsonl_path),
                        "--images",
                        str(images_dir),
                        "--confirm-target",
                        "http://192.168.61.1:13000",
                    ]
                )
            self.assertEqual(rc_live, 2)
            self.assertIn("1255", err_live.getvalue())
            self.assertIn("100", err_live.getvalue())
            mock_sess_cls.assert_not_called()

            # (B) dry-run：護欄同樣顯示 [BLOCK] 單次張數上限（1255 > 100），零 ClientSession
            out_dry = io.StringIO()
            with patch.object(Settings, "TMS_GEOVISIO_URL", "http://192.168.61.1:13000"), \
                 patch.object(Settings, "PANO_STATE_DIR", str(state_dir)), \
                 patch("src.pano.__main__.aiohttp.ClientSession") as mock_sess_cls, \
                 contextlib.redirect_stdout(out_dry):
                rc_dry = main(
                    [
                        "--input",
                        str(jsonl_path),
                        "--images",
                        str(images_dir),
                        "--dry-run",
                    ]
                )
            self.assertEqual(rc_dry, 0)
            mock_sess_cls.assert_not_called()
            self.assertIn("[BLOCK] 單次張數上限", out_dry.getvalue())
            self.assertIn("1255", out_dry.getvalue())

            # (C) --limit 0 / -1 / 101 於 dry-run 與非 dry-run 皆被擋（exit 2）
            for bad_arg in ("0", "-1", "101"):
                err_bad = io.StringIO()
                with patch("src.pano.__main__.aiohttp.ClientSession") as mock_sess_cls, \
                     contextlib.redirect_stderr(err_bad):
                    rc_bad = main(
                        [
                            "--input",
                            str(jsonl_path),
                            "--images",
                            str(images_dir),
                            "--dry-run",
                            "--limit",
                            bad_arg,
                        ]
                    )
                self.assertEqual(rc_bad, 2)
                mock_sess_cls.assert_not_called()

    def test_limit_advances_past_completed_records_and_pending_count_passes_under_cap(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            jsonl_path, images_dir, keynames = _write_jsonl_dataset(root, count=5, create_images=True)
            state_dir = root / "state"

            uploaded_order: list[str] = []

            def _make_mock_session():
                def _fake_post(url, data=None, headers=None, timeout=None):
                    idx = len(uploaded_order) + 1
                    uploaded_order.append(f"post#{idx}")
                    return _mock_http_response(201, {"id": f"pic-{idx}"})

                sess = MagicMock()
                sess.post = MagicMock(side_effect=_fake_post)
                sess.patch = MagicMock(
                    return_value=_mock_http_response(
                        200,
                        {"geovisio:status": "waiting-for-process", "geovisio:visibility": "owner-only"},
                    )
                )
                sess.get = MagicMock(
                    return_value=_mock_http_response(
                        200,
                        {"geovisio:status": "waiting-for-process", "geovisio:visibility": "owner-only"},
                    )
                )
                cm = MagicMock()
                cm.__aenter__ = AsyncMock(return_value=sess)
                cm.__aexit__ = AsyncMock(return_value=None)
                return cm

            mock_api = MagicMock(base_url="http://192.168.61.1:13000", auth_config=None)
            mock_api.create_collection = AsyncMock(return_value="col-advance-1")
            mock_api.wait_item_ready = AsyncMock(return_value=True)
            mock_api.update_item_metadata = AsyncMock(return_value=True)

            base_argv = [
                "--input",
                str(jsonl_path),
                "--images",
                str(images_dir),
                "--confirm-target",
                "http://192.168.61.1:13000",
            ]

            def _run_once(extra_args):
                out = io.StringIO()
                with patch.object(Settings, "TMS_GEOVISIO_URL", "http://192.168.61.1:13000"), \
                     patch.object(Settings, "ENABLE_AUTH", False), \
                     patch.object(Settings, "PANO_STATE_DIR", str(state_dir)), \
                     patch("src.pano.__main__.aiohttp.TCPConnector", return_value=MagicMock()), \
                     patch("src.pano.__main__.aiohttp.ClientSession", return_value=_make_mock_session()), \
                     patch("src.pano.uploader.GeoVisioAPIClient", return_value=mock_api), \
                     contextlib.redirect_stdout(out):
                    rc = main(base_argv + extra_args)
                return rc, out.getvalue()

            # 第 1 輪 --limit 2：處理前 2 張
            rc1, _ = _run_once(["--limit", "2"])
            self.assertEqual(rc1, 0)
            self.assertEqual(PanoUploadStateStore(state_dir).uploaded_keynames, set(keynames[:2]))

            # 第 2 輪同 JSONL --limit 2：自動排除前 2 張，往後推進處理第 3、4 張
            rc2, _ = _run_once(["--limit", "2"])
            self.assertEqual(rc2, 0)
            self.assertEqual(PanoUploadStateStore(state_dir).uploaded_keynames, set(keynames[:4]))

            # 第 3 輪不帶 --limit：僅剩第 5 張待處理
            rc3, _ = _run_once([])
            self.assertEqual(rc3, 0)
            self.assertEqual(PanoUploadStateStore(state_dir).uploaded_keynames, set(keynames))
            self.assertEqual(len(uploaded_order), 5)

            # 第 4 輪全部已完成：不建 ClientSession 直接結束
            out4 = io.StringIO()
            with patch.object(Settings, "TMS_GEOVISIO_URL", "http://192.168.61.1:13000"), \
                 patch.object(Settings, "ENABLE_AUTH", False), \
                 patch.object(Settings, "PANO_STATE_DIR", str(state_dir)), \
                 patch("src.pano.__main__.aiohttp.ClientSession") as mock_sess_cls, \
                 contextlib.redirect_stdout(out4):
                rc4 = main(base_argv)
            self.assertEqual(rc4, 0)
            mock_sess_cls.assert_not_called()
            self.assertIn("無待處理記錄", out4.getvalue())

        # 驗證 120 筆 JSONL 中有 115 筆已完成、只剩 5 筆待處理時，不帶 --limit 可通過上限檢查（5 <= 100）
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            jsonl_path, images_dir, keynames = _write_jsonl_dataset(root, count=120, create_images=False)
            state_dir = root / "state"
            st = PanoUploadStateStore(state_dir)
            for idx, kn in enumerate(keynames[:115], start=1):
                st.record_uploaded(keyname=kn, collection_id="col-120", picture_id=f"p-{idx}", sequence_id="pano_batch_seq")

            out_dry = io.StringIO()
            with patch.object(Settings, "TMS_GEOVISIO_URL", "http://192.168.61.1:13000"), \
                 patch.object(Settings, "PANO_STATE_DIR", str(state_dir)), \
                 contextlib.redirect_stdout(out_dry):
                rc = main(["--input", str(jsonl_path), "--images", str(images_dir), "--dry-run"])
            self.assertEqual(rc, 0)
            self.assertIn("[PASS]  單次張數上限: 通過（本次 5 張 / 待處理共 5 張，上限 100）", out_dry.getvalue())

    async def test_consecutive_failures_abort_and_success_resets_and_409_does_not_count(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            images_dir = root / "images"
            state_dir = root / "state"
            images_dir.mkdir()
            recs = [_make_record(i) for i in range(1, 10)]
            for r in recs:
                (images_dir / f"{r.keyname}.jpg").write_bytes(_minimal_jpeg(7680, 3840))

            batch = SequenceBatch(
                sequence_id="pano_fail_seq",
                collection_date=datetime.date(2025, 5, 27),
                title="FailStreak",
                project_name="StandardUpload",
                records=recs,
            )

            # 劇本（上限=3）：
            # 1: 400 failed (streak=1)
            # 2: 400 failed (streak=2)
            # 3: 201 uploaded (重置 streak=0)
            # 4: 400 failed (streak=1)
            # 5: 409 skipped_409 (不含 409，streak 仍=1)
            # 6: 400 failed (streak=2)
            # 7: 400 failed (streak=3 -> 達上限立即停止，第 8、9 張絕不發出 POST！)
            responses = [
                _mock_http_response(400, text_body="bad1"),
                _mock_http_response(400, text_body="bad2"),
                _mock_http_response(201, {"id": "pic-3"}),
                _mock_http_response(400, text_body="bad4"),
                _mock_http_response(409, text_body="dup5"),
                _mock_http_response(400, text_body="bad6"),
                _mock_http_response(400, text_body="bad7"),
            ]

            mock_api = MagicMock(base_url="http://192.168.61.1:13000", auth_config=None)
            mock_api.create_collection = AsyncMock(return_value="col-streak-1")
            mock_api.wait_item_ready = AsyncMock(return_value=True)
            mock_api.update_item_metadata = AsyncMock(return_value=True)

            mock_sess = MagicMock()
            mock_sess.patch = MagicMock(
                return_value=_mock_http_response(
                    200,
                    {"geovisio:status": "waiting-for-process", "geovisio:visibility": "owner-only"},
                )
            )
            mock_sess.get = MagicMock(
                return_value=_mock_http_response(
                    200,
                    {"geovisio:status": "waiting-for-process", "geovisio:visibility": "owner-only"},
                )
            )
            mock_sess.post = MagicMock(side_effect=responses)

            store = PanoUploadStateStore(state_dir)
            uploader = PanoImageUploader(mock_api, mock_sess, verified_base_url="http://192.168.61.1:13000")
            runner = PanoUploadRunner(
                mock_api,
                uploader,
                store,
                title_prefix="__test_360_",
                max_concurrent=1,
                max_consecutive_failures=3,
            )

            summary = await runner.run([batch], images_dir)

            self.assertEqual(mock_sess.post.call_count, 7)
            self.assertEqual(summary.uploaded, 1)
            self.assertEqual(summary.skipped_409, 1)
            self.assertEqual(summary.failed, 5)
            self.assertIsNotNone(summary.stopped_reason)
            self.assertIn("連續上傳失敗達上限", summary.stopped_reason or "")
            self.assertEqual(summary.remaining_unprocessed, 2)
            # 已成功的第 3 張狀態已落盤
            self.assertTrue(PanoUploadStateStore(state_dir).has_uploaded(recs[2].keyname))

    async def test_inter_picture_delay_and_periodic_pause_and_progress_every_10(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            images_dir = root / "images"
            state_dir = root / "state"
            images_dir.mkdir()
            recs = [_make_record(i) for i in range(1, 23)]  # 22 張 → 進度於第 10、20 張各輸出 1 行
            for r in recs:
                (images_dir / f"{r.keyname}.jpg").write_bytes(_minimal_jpeg(7680, 3840))

            batch = SequenceBatch(
                sequence_id="pano_pace_seq",
                collection_date=datetime.date(2025, 5, 27),
                title="PaceSeq",
                project_name="StandardUpload",
                records=recs,
            )
            mock_api = MagicMock(base_url="http://192.168.61.1:13000", auth_config=None)
            mock_api.create_collection = AsyncMock(return_value="col-pace-1")
            mock_api.wait_item_ready = AsyncMock(return_value=True)
            mock_api.update_item_metadata = AsyncMock(return_value=True)

            counter = {"n": 0}

            def _fake_post(*args, **kwargs):
                counter["n"] += 1
                return _mock_http_response(201, {"id": f"pic-{counter['n']}"})

            mock_sess = MagicMock()
            mock_sess.patch = MagicMock(
                return_value=_mock_http_response(
                    200,
                    {"geovisio:status": "waiting-for-process", "geovisio:visibility": "owner-only"},
                )
            )
            mock_sess.get = MagicMock(
                return_value=_mock_http_response(
                    200,
                    {"geovisio:status": "waiting-for-process", "geovisio:visibility": "owner-only"},
                )
            )
            mock_sess.post = MagicMock(side_effect=_fake_post)

            progress_msgs: list[str] = []
            store = PanoUploadStateStore(state_dir)
            uploader = PanoImageUploader(mock_api, mock_sess, verified_base_url="http://192.168.61.1:13000")
            runner = PanoUploadRunner(
                mock_api,
                uploader,
                store,
                title_prefix="__test_360_",
                max_concurrent=1,
                inter_picture_delay_sec=0.5,
                pause_every_n=10,
                pause_sec=3.0,
                progress_callback=progress_msgs.append,
            )

            with patch("src.pano.uploader.asyncio.sleep", new=AsyncMock()) as mock_sleep:
                summary = await runner.run([batch], images_dir)

            self.assertEqual(summary.uploaded, 22)
            self.assertEqual(summary.remaining_unprocessed, 0)
            # 前 21 張後各有 0.5s 間隔，第 10、20 張後另各有 3.0s 定期暫停
            sleep_args = [call.args[0] for call in mock_sleep.await_args_list]
            self.assertEqual(sleep_args.count(0.5), 21)
            self.assertEqual(sleep_args.count(3.0), 2)
            # 進度每 10 張輸出一行（10/22 與 20/22）
            self.assertEqual(len(summary.progress_lines), 2)
            self.assertEqual(len(progress_msgs), 2)
            self.assertIn("10/22", progress_msgs[0])
            self.assertIn("20/22", progress_msgs[1])
            self.assertIn("預估剩餘", progress_msgs[0])

    async def test_keyboard_interrupt_persists_current_picture_and_stops_gracefully(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            images_dir = root / "images"
            state_dir = root / "state"
            images_dir.mkdir()
            recs = [_make_record(i) for i in range(1, 6)]
            for r in recs:
                (images_dir / f"{r.keyname}.jpg").write_bytes(_minimal_jpeg(7680, 3840))

            batch = SequenceBatch(
                sequence_id="pano_ctrlc_seq",
                collection_date=datetime.date(2025, 5, 27),
                title="CtrlCSeq",
                project_name="StandardUpload",
                records=recs,
            )
            mock_api = MagicMock(base_url="http://192.168.61.1:13000", auth_config=None)
            mock_api.create_collection = AsyncMock(return_value="col-ctrlc-1")
            mock_api.wait_item_ready = AsyncMock(return_value=True)
            mock_api.update_item_metadata = AsyncMock(return_value=True)

            mock_sess = MagicMock()
            mock_sess.patch = MagicMock(
                return_value=_mock_http_response(
                    200,
                    {"geovisio:status": "waiting-for-process", "geovisio:visibility": "owner-only"},
                )
            )
            mock_sess.get = MagicMock(
                return_value=_mock_http_response(
                    200,
                    {"geovisio:status": "waiting-for-process", "geovisio:visibility": "owner-only"},
                )
            )
            mock_sess.post = MagicMock(return_value=_mock_http_response(201, {"id": "pic-1"}))

            store = PanoUploadStateStore(state_dir)
            uploader = PanoImageUploader(mock_api, mock_sess, verified_base_url="http://192.168.61.1:13000")
            runner = PanoUploadRunner(
                mock_api,
                uploader,
                store,
                title_prefix="__test_360_",
                max_concurrent=1,
                inter_picture_delay_sec=1.0,
            )

            # 模擬第 1 張剛完成並落盤後，在 asyncio.wait 模擬等待中收到 KeyboardInterrupt
            real_wait = asyncio.wait
            call_count = {"n": 0}

            async def _interrupt_on_first_wait(fs, **kwargs):
                call_count["n"] += 1
                if call_count["n"] == 1:
                    raise KeyboardInterrupt()
                return await real_wait(fs, **kwargs)

            with patch("src.pano.uploader.asyncio.wait", side_effect=_interrupt_on_first_wait):
                summary = await runner.run([batch], images_dir)

            # 等第 1 張完成並寫入狀態檔，後續 4 張不再發出請求
            self.assertEqual(mock_sess.post.call_count, 1)
            self.assertEqual(summary.uploaded, 1)
            self.assertTrue(summary.interrupted)
            self.assertIn("因中斷而停止", summary.stopped_reason or "")
            self.assertEqual(summary.remaining_unprocessed, 4)
            self.assertTrue(PanoUploadStateStore(state_dir).has_uploaded(recs[0].keyname))

    async def test_default_longrun_settings_do_not_call_sleep(self):
        self.assertEqual(Settings.PANO_INTER_PICTURE_DELAY_SEC, 0.0)
        self.assertEqual(Settings.PANO_PAUSE_EVERY_N, 0)
        self.assertEqual(Settings.PANO_PAUSE_SEC, 0.0)
        self.assertEqual(Settings.PANO_MAX_CONSECUTIVE_FAILURES, 5)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            images_dir = root / "images"
            state_dir = root / "state"
            images_dir.mkdir()
            recs = [_make_record(1), _make_record(2)]
            for r in recs:
                (images_dir / f"{r.keyname}.jpg").write_bytes(_minimal_jpeg(7680, 3840))

            batch = SequenceBatch(
                sequence_id="pano_default_seq",
                collection_date=datetime.date(2025, 5, 27),
                title="DefaultSeq",
                project_name="StandardUpload",
                records=recs,
            )
            mock_api = MagicMock(base_url="http://192.168.61.1:13000", auth_config=None)
            mock_api.create_collection = AsyncMock(return_value="col-def-1")
            mock_api.wait_item_ready = AsyncMock(return_value=True)
            mock_api.update_item_metadata = AsyncMock(return_value=True)

            mock_sess = MagicMock()
            mock_sess.patch = MagicMock(
                return_value=_mock_http_response(
                    200,
                    {"geovisio:status": "waiting-for-process", "geovisio:visibility": "owner-only"},
                )
            )
            mock_sess.get = MagicMock(
                return_value=_mock_http_response(
                    200,
                    {"geovisio:status": "waiting-for-process", "geovisio:visibility": "owner-only"},
                )
            )
            mock_sess.post = MagicMock(
                side_effect=[
                    _mock_http_response(201, {"id": "pic-1"}),
                    _mock_http_response(201, {"id": "pic-2"}),
                ]
            )
            store = PanoUploadStateStore(state_dir)
            uploader = PanoImageUploader(mock_api, mock_sess, verified_base_url="http://192.168.61.1:13000")
            runner = PanoUploadRunner(mock_api, uploader, store, title_prefix="__test_360_", max_concurrent=1)

            with patch("src.pano.uploader.asyncio.sleep", new=AsyncMock()) as mock_sleep:
                summary = await runner.run([batch], images_dir)

            self.assertEqual(summary.uploaded, 2)
            self.assertIsNone(summary.stopped_reason)
            mock_sleep.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
