"""
第五批 Task 3b：方位角覆寫分數格式與序列結束唯讀驗證單元測試（全部 mock，零網路請求）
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
from src.models.schema import SequenceBatch, StandardImageRecord
from src.pano import backfill as pano_backfill
from src.pano.__main__ import main
from src.pano.uploader import (
    PanoImageUploader,
    PanoUploadRunner,
    PanoUploadStateStore,
    PreflightCheckResult,
    build_form_fields,
    format_heading_rational,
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


def _make_record(keyname: str, seq: int, heading: float | None) -> StandardImageRecord:
    return StandardImageRecord(
        keyname=keyname,
        seq=seq,
        gps_time=f"2025-05-27T03:00:{seq:02d}.000Z",
        gps_x=121.50 + seq * 0.0001,
        gps_y=25.03,
        heading=heading,
        speed=20.0,
    )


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


class TestPanoHeadingRationalAndVerify(unittest.IsolatedAsyncioTestCase):
    """第五批 Task 3b：方位角分數格式與序列結束唯讀驗證單元測試（全 mock）"""

    def setUp(self):
        self._img_patch = patch.object(Settings, "IMAGE_BASE_PATH", None)
        self._img_patch.start()
        self._pf_patch = patch("src.pano.uploader.preflight_check_images", side_effect=_fake_preflight_pass)
        self._pf_patch.start()

    def tearDown(self):
        self._pf_patch.stop()
        self._img_patch.stop()

    def test_settings_defaults_for_task_3b(self):
        self.assertIs(Settings.PANO_SEND_HEADING_OVERRIDE, True)
        self.assertIs(Settings.PANO_VERIFY_HEADING_AT_END, True)
        self.assertAlmostEqual(Settings.PANO_HEADING_TOLERANCE_DEG, 1.0, places=6)

    def test_format_heading_rational_and_build_form_fields_cases(self):
        cases = [
            (141.3, "1413/10"),
            (142.4, "1424/10"),
            (359.96, "0/10"),
            (0, "0/10"),
            (0.0, "0/10"),
            (359.9, "3599/10"),
        ]
        for heading_val, expected_str in cases:
            with self.subTest(heading=heading_val):
                self.assertEqual(format_heading_rational(heading_val), expected_str)
                rec = _make_record("20250527030001000_000000001", 1, heading_val)
                fields = build_form_fields(
                    rec,
                    Path("a.jpg"),
                    7680,
                    3840,
                    send_gpano_overrides=False,
                    is_blurred=True,
                )
                field_map = dict(fields)
                self.assertEqual(field_map.get("override_Exif.GPSInfo.GPSImgDirection"), expected_str)
                self.assertEqual(field_map.get("override_Exif.GPSInfo.GPSImgDirectionRef"), "T")
                # 確認必含 "/" 且不得為整數或小數格式
                self.assertIn("/10", field_map["override_Exif.GPSInfo.GPSImgDirection"])
                self.assertNotIn(".", field_map["override_Exif.GPSInfo.GPSImgDirection"])

    def test_send_heading_override_false_and_missing_heading_omit_fields(self):
        rec_with = _make_record("20250527030001000_000000001", 1, 141.3)
        fields_off = build_form_fields(
            rec_with,
            Path("a.jpg"),
            7680,
            3840,
            send_gpano_overrides=False,
            is_blurred=True,
            send_heading_override=False,
        )
        keys_off = [k for k, _ in fields_off]
        self.assertNotIn("override_Exif.GPSInfo.GPSImgDirection", keys_off)
        self.assertNotIn("override_Exif.GPSInfo.GPSImgDirectionRef", keys_off)

        rec_none = _make_record("20250527030002000_000000002", 2, None)
        fields_none = build_form_fields(
            rec_none,
            Path("b.jpg"),
            7680,
            3840,
            send_gpano_overrides=False,
            is_blurred=True,
            send_heading_override=True,
        )
        keys_none = [k for k, _ in fields_none]
        self.assertNotIn("override_Exif.GPSInfo.GPSImgDirection", keys_none)
        self.assertNotIn("override_Exif.GPSInfo.GPSImgDirectionRef", keys_none)

    def test_sequence_end_readonly_verification_circular_diff_tolerance_no_patch_and_zero_exit(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            images_dir = root / "images"
            state_dir = root / "state"
            images_dir.mkdir()

            # 4 張測試圓周差與容差邊界（容差 1.0°）：
            # pic-1: 預期 359, 伺服器 0   -> 圓周差 1.0 <= 1.0 (一致)
            # pic-2: 預期 0,   伺服器 359 -> 圓周差 1.0 <= 1.0 (一致)
            # pic-3: 預期 100, 伺服器 101 -> 圓周差 1.0 <= 1.0 (容差邊界一致)
            # pic-4: 預期 100, 伺服器 101.1 -> 圓周差 1.1 > 1.0 (不一致警示，但只讀不 PATCH)
            recs = [
                _make_record("20250527030001000_000000001", 1, 359.0),
                _make_record("20250527030002000_000000002", 2, 0.0),
                _make_record("20250527030003000_000000003", 3, 100.0),
                _make_record("20250527030004000_000000004", 4, 100.0),
            ]
            rows = []
            for r in recs:
                (images_dir / f"{r.keyname}.jpg").write_bytes(_minimal_jpeg(7680, 3840))
                rows.append(
                    {
                        "keyname": r.keyname,
                        "capture_time": r.gps_time,
                        "lon": r.gps_x,
                        "lat": r.gps_y,
                        "heading": r.heading,
                        "sequence_id": "pano_verify_seq",
                        "semantics": [{"key": "speed", "value": "20"}],
                    }
                )
            jsonl_path = root / "records.jsonl"
            jsonl_path.write_text("\n".join(json.dumps(x, ensure_ascii=False) for x in rows) + "\n", encoding="utf-8")

            az_by_pid = {
                "pic-1": 0.0,
                "pic-2": 359.0,
                "pic-3": 101.0,
                "pic-4": 101.1,
            }
            post_n = {"n": 0}

            def _fake_post(*args, **kwargs):
                post_n["n"] += 1
                return _mock_http_response(201, {"id": f"pic-{post_n['n']}"})

            def _fake_get(url, headers=None, timeout=None):
                if "/items/" not in url:
                    return _mock_http_response(
                        200,
                        {"id": "col-ver-1", "geovisio:status": "waiting-for-process", "geovisio:visibility": "owner-only"},
                    )
                pid = url.rsplit("/", 1)[-1]
                return _mock_http_response(
                    200,
                    {"id": pid, "properties": {"geovisio:status": "ready", "view:azimuth": az_by_pid[pid]}},
                )

            mock_sess = MagicMock()
            mock_sess.post = MagicMock(side_effect=_fake_post)
            mock_sess.patch = MagicMock(
                return_value=_mock_http_response(
                    200,
                    {"geovisio:status": "waiting-for-process", "geovisio:visibility": "owner-only"},
                )
            )
            mock_sess.get = MagicMock(side_effect=_fake_get)
            sess_cm = MagicMock()
            sess_cm.__aenter__ = AsyncMock(return_value=mock_sess)
            sess_cm.__aexit__ = AsyncMock(return_value=None)

            mock_api = MagicMock(base_url="http://192.168.61.1:13000", auth_config=None)
            mock_api.create_collection = AsyncMock(return_value="col-ver-1")
            mock_api.wait_item_ready = AsyncMock(return_value=True)
            mock_api.update_item_metadata = AsyncMock(return_value=True)

            out_buf = io.StringIO()
            with patch.object(Settings, "TMS_GEOVISIO_URL", "http://192.168.61.1:13000"), \
                 patch.object(Settings, "ENABLE_AUTH", False), \
                 patch.object(Settings, "PANO_STATE_DIR", str(state_dir)), \
                 patch.object(Settings, "PANO_VERIFY_HEADING_AT_END", True), \
                 patch.object(Settings, "PANO_HEADING_TOLERANCE_DEG", 1.0), \
                 patch("src.pano.__main__.aiohttp.TCPConnector", return_value=MagicMock()), \
                 patch("src.pano.__main__.aiohttp.ClientSession", return_value=sess_cm), \
                 patch("src.pano.uploader.GeoVisioAPIClient", return_value=mock_api), \
                 patch("src.pano.backfill.circular_heading_diff_deg", wraps=pano_backfill.circular_heading_diff_deg) as spy_diff, \
                 contextlib.redirect_stdout(out_buf):
                rc = main(
                    [
                        "--input",
                        str(jsonl_path),
                        "--images",
                        str(images_dir),
                        "--confirm-target",
                        "http://192.168.61.1:13000",
                    ]
                )

            # 不一致只警示，絕不影響結束碼（必須仍為 0）
            self.assertEqual(rc, 0)
            # 確認共用 backfill.circular_heading_diff_deg（4 張各呼 1 次）
            self.assertEqual(spy_diff.call_count, 4)
            # 只讀驗證絕不送任何 heading PATCH（session.patch 僅開頭隱藏序列 1 次；update_item_metadata 未曾傳 heading）
            self.assertEqual(mock_sess.patch.call_count, 1)
            for call in mock_api.update_item_metadata.await_args_list:
                self.assertNotIn("heading", call.kwargs)

            out = out_buf.getvalue()
            self.assertIn("序列結束方位角唯讀驗證", out)
            self.assertIn("檢查=4, 一致=3, 不一致=1", out)
            self.assertIn("20250527030004000_000000004", out)
            self.assertIn("伺服器=101.1", out)
            self.assertIn("我們的值=100", out)

    async def test_verify_heading_at_end_false_does_not_query_items(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            images_dir = root / "images"
            state_dir = root / "state"
            images_dir.mkdir()
            rec = _make_record("20250527030001000_000000001", 1, 141.3)
            (images_dir / f"{rec.keyname}.jpg").write_bytes(_minimal_jpeg(7680, 3840))
            batch = SequenceBatch(
                sequence_id="pano_noverify_seq",
                collection_date=datetime.date(2025, 5, 27),
                title="NoVerify",
                project_name="StandardUpload",
                records=[rec],
            )
            item_gets: list[str] = []

            def _fake_get(url, headers=None, timeout=None):
                if "/items/" in url:
                    item_gets.append(url)
                return _mock_http_response(
                    200,
                    {"id": "col-nv-1", "geovisio:status": "waiting-for-process", "geovisio:visibility": "owner-only"},
                )

            mock_api = MagicMock(base_url="http://192.168.61.1:13000", auth_config=None)
            mock_api.create_collection = AsyncMock(return_value="col-nv-1")
            mock_api.wait_item_ready = AsyncMock(return_value=True)
            mock_api.update_item_metadata = AsyncMock(return_value=True)
            mock_sess = MagicMock()
            mock_sess.post = MagicMock(return_value=_mock_http_response(201, {"id": "pic-1"}))
            mock_sess.patch = MagicMock(
                return_value=_mock_http_response(
                    200,
                    {"geovisio:status": "waiting-for-process", "geovisio:visibility": "owner-only"},
                )
            )
            mock_sess.get = MagicMock(side_effect=_fake_get)

            store = PanoUploadStateStore(state_dir)
            uploader = PanoImageUploader(mock_api, mock_sess, verified_base_url="http://192.168.61.1:13000")
            runner = PanoUploadRunner(
                mock_api,
                uploader,
                store,
                title_prefix="__test_360_",
                max_concurrent=1,
                verify_heading_at_end=False,
            )
            summary = await runner.run([batch], images_dir)
            self.assertEqual(summary.uploaded, 1)
            self.assertEqual(summary.heading_verifications, [])
            self.assertEqual(item_gets, [])

    async def test_verify_heading_runs_only_on_last_batch_and_checks_all_sequence_photos(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            images_dir = root / "images"
            state_dir = root / "state"
            images_dir.mkdir()
            recs = [
                _make_record("20250527030001000_000000001", 1, 141.3),
                _make_record("20250527030002000_000000002", 2, 142.4),
                _make_record("20250527030003000_000000003", 3, 143.2),
            ]
            for r in recs:
                (images_dir / f"{r.keyname}.jpg").write_bytes(_minimal_jpeg(7680, 3840))

            full_batch = SequenceBatch(
                sequence_id="pano_split_seq",
                collection_date=datetime.date(2025, 5, 27),
                title="SplitSeq",
                project_name="StandardUpload",
                records=recs,
            )
            part1 = SequenceBatch(
                sequence_id="pano_split_seq",
                collection_date=datetime.date(2025, 5, 27),
                title="SplitSeq",
                project_name="StandardUpload",
                records=recs[:2],
            )
            part2 = SequenceBatch(
                sequence_id="pano_split_seq",
                collection_date=datetime.date(2025, 5, 27),
                title="SplitSeq",
                project_name="StandardUpload",
                records=recs[2:],
            )

            az_map = {"pic-1": 141.0, "pic-2": 142.0, "pic-3": 143.0}
            item_gets: list[str] = []
            post_n = {"n": 0}

            def _fake_post(*args, **kwargs):
                post_n["n"] += 1
                return _mock_http_response(201, {"id": f"pic-{post_n['n']}"})

            def _fake_get(url, headers=None, timeout=None):
                if "/items/" in url:
                    pid = url.rsplit("/", 1)[-1]
                    item_gets.append(pid)
                    return _mock_http_response(
                        200,
                        {"id": pid, "properties": {"geovisio:status": "ready", "view:azimuth": az_map[pid]}},
                    )
                return _mock_http_response(
                    200,
                    {"id": "col-split-1", "geovisio:status": "waiting-for-process", "geovisio:visibility": "owner-only"},
                )

            mock_api = MagicMock(base_url="http://192.168.61.1:13000", auth_config=None)
            mock_api.create_collection = AsyncMock(return_value="col-split-1")
            mock_api.wait_item_ready = AsyncMock(return_value=True)
            mock_api.update_item_metadata = AsyncMock(return_value=True)
            mock_sess = MagicMock()
            mock_sess.post = MagicMock(side_effect=_fake_post)
            mock_sess.patch = MagicMock(
                return_value=_mock_http_response(
                    200,
                    {"geovisio:status": "waiting-for-process", "geovisio:visibility": "owner-only"},
                )
            )
            mock_sess.get = MagicMock(side_effect=_fake_get)

            # 第 1 批（前 2 張，尚有第 3 張未完成）：不觸發序列結束驗證
            store1 = PanoUploadStateStore(state_dir)
            uploader1 = PanoImageUploader(mock_api, mock_sess, verified_base_url="http://192.168.61.1:13000")
            runner1 = PanoUploadRunner(mock_api, uploader1, store1, title_prefix="__test_360_", max_concurrent=1)
            sum1 = await runner1.run([part1], images_dir, full_batches=[full_batch])
            self.assertEqual(sum1.uploaded, 2)
            self.assertEqual(sum1.heading_verifications, [])
            self.assertEqual(item_gets, [])

            # 第 2 批（最後第 3 張完成）：序列已無未完成記錄，一次驗證狀態檔內全部 3 張
            store2 = PanoUploadStateStore(state_dir)
            uploader2 = PanoImageUploader(mock_api, mock_sess, verified_base_url="http://192.168.61.1:13000")
            runner2 = PanoUploadRunner(mock_api, uploader2, store2, title_prefix="__test_360_", max_concurrent=1)
            sum2 = await runner2.run([part2], images_dir, full_batches=[full_batch])
            self.assertEqual(sum2.uploaded, 1)
            self.assertEqual(len(sum2.heading_verifications), 1)
            ver = sum2.heading_verifications[0]
            self.assertEqual(ver.total_checked, 3)
            self.assertEqual(ver.matched, 3)
            self.assertEqual(ver.mismatched, [])
            self.assertEqual(item_gets, ["pic-1", "pic-2", "pic-3"])


if __name__ == "__main__":
    unittest.main()
