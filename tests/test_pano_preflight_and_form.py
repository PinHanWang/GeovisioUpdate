"""
360 全景表單修正與上傳前中繼資料檢查單元測試（第四批 Task 6，全 mock，零網路請求）

涵蓋完成條件全部要求：
1. send_heading_override 為 keyword-only、函式層預設 True、True/False 表單欄位行為
2. PANO_SEND_GPANO_OVERRIDES 預設 False，PANO_SEND_HEADING_OVERRIDE 預設 True（分數格式）
3. 缺少任一必要標籤（GPSLatitude/GPSLongitude/DateTimeOriginal/ProjectionType/FullPanoWidthPixels/FullPanoHeightPixels/有 heading 時 GPSImgDirection）時拒絕上傳
4. 標籤齊全時放行（含正北 GPSImgDirection=0.0 與無 heading 記錄）
5. FullPanoWidthPixels / FullPanoHeightPixels 與實際圖檔尺寸不一致時拒絕
6. 序列內全部檢查失敗時絕不呼叫 create_collection，並回報 UploadResult(status='failed')
7. 部分失敗時只上傳通過的記錄
8. exiftool 以 asyncio.to_thread(subprocess.run, ...) 非同步執行，不阻塞事件迴圈，帶 -json -n
9. dry-run 執行中繼資料檢查並顯示拒絕原因，絕不建立 ClientSession 與 GeoVisioAPIClient
"""

import contextlib
import datetime
import inspect
import io
import json
import struct
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from src.config.settings import Settings
from src.models.schema import SemanticTag, SequenceBatch, StandardImageRecord
from src.pano import __main__ as pano_main
from src.pano.uploader import (
    PanoImageUploader,
    PanoUploadRunner,
    PanoUploadStateStore,
    build_form_fields,
    read_exiftool_metadata_batch,
    validate_image_metadata_tags,
)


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


def _make_record(keyname: str = "20250527025018003_000000004", seq: int = 1, heading=138.6) -> StandardImageRecord:
    return StandardImageRecord(
        keyname=keyname,
        gps_time="2025-05-27T02:50:18.003Z",
        gps_x=121.50523907,
        gps_y=25.03339946,
        seq=seq,
        heading=heading,
        semantics=(SemanticTag(key="speed", value="11"),),
    )


def _valid_tags(path: Path, width: int = 7680, height: int = 3840, **overrides) -> dict:
    base = {
        "SourceFile": str(path.resolve()),
        "GPSLatitude": 25.03339946,
        "GPSLongitude": 121.50523907,
        "DateTimeOriginal": "2025:05:27 02:50:18",
        "GPSImgDirection": 138.6,
        "ProjectionType": "equirectangular",
        "FullPanoWidthPixels": width,
        "FullPanoHeightPixels": height,
    }
    base.update(overrides)
    return base


class TestPanoPreflightAndForm(unittest.IsolatedAsyncioTestCase):
    """第四批 Task 6：表單修正、非同步 exiftool 檢查與 create_collection 順序測試"""

    def setUp(self):
        self._img_patch = patch.object(Settings, "IMAGE_BASE_PATH", None)
        self._img_patch.start()

    def tearDown(self):
        self._img_patch.stop()

    def test_send_heading_override_signature_and_form_fields_behavior(self):
        # 驗證 keyword-only 且函式層預設為 True
        sig = inspect.signature(build_form_fields)
        param = sig.parameters["send_heading_override"]
        self.assertEqual(param.kind, inspect.Parameter.KEYWORD_ONLY)
        self.assertIs(param.default, True)

        # Settings 預設：PANO_SEND_HEADING_OVERRIDE=True（P6c 分數格式定案）、PANO_SEND_GPANO_OVERRIDES=False
        self.assertIs(Settings.PANO_SEND_HEADING_OVERRIDE, True)
        self.assertIs(Settings.PANO_SEND_GPANO_OVERRIDES, False)

        rec = _make_record(heading=138.6)

        # 函式層未傳 send_heading_override 時預設 True（送分數格式 1386/10 + Ref=T）
        fields_default = build_form_fields(rec, Path("a.jpg"), 7680, 3840, send_gpano_overrides=False, is_blurred=True)
        self.assertIn(("override_Exif.GPSInfo.GPSImgDirection", "1386/10"), fields_default)
        self.assertIn(("override_Exif.GPSInfo.GPSImgDirectionRef", "T"), fields_default)

        # send_heading_override=True 時包含分數格式方向覆寫
        fields_true = build_form_fields(
            rec, Path("a.jpg"), 7680, 3840, send_gpano_overrides=False, is_blurred=True, send_heading_override=True
        )
        self.assertIn(("override_Exif.GPSInfo.GPSImgDirection", "1386/10"), fields_true)
        self.assertIn(("override_Exif.GPSInfo.GPSImgDirectionRef", "T"), fields_true)

        # send_heading_override=False 時絕不包含方向覆寫欄位
        fields_false = build_form_fields(
            rec, Path("a.jpg"), 7680, 3840, send_gpano_overrides=False, is_blurred=True, send_heading_override=False
        )
        keys_false = [k for k, _ in fields_false]
        self.assertNotIn("override_Exif.GPSInfo.GPSImgDirection", keys_false)
        self.assertNotIn("override_Exif.GPSInfo.GPSImgDirectionRef", keys_false)
        self.assertNotIn("override_Xmp.GPano.ProjectionType", keys_false)

    def test_validate_image_metadata_tags_all_required_fields_and_size_mismatch(self):
        rec = _make_record(heading=138.6)
        dummy = Path("pano.jpg")

        # 標籤齊全 → 通過（零錯誤）
        self.assertEqual(validate_image_metadata_tags(rec, 7680, 3840, _valid_tags(dummy)), [])

        # 正北 GPSImgDirection=0.0 必須視為有效值（不可被 falsy 誤殺）
        self.assertEqual(
            validate_image_metadata_tags(rec, 7680, 3840, _valid_tags(dummy, GPSImgDirection=0.0)),
            [],
        )

        # 記錄無 heading 時，缺少 GPSImgDirection 仍放行
        rec_no_hdg = _make_record(heading=None)
        tags_no_hdg = _valid_tags(dummy)
        del tags_no_hdg["GPSImgDirection"]
        self.assertEqual(validate_image_metadata_tags(rec_no_hdg, 7680, 3840, tags_no_hdg), [])

        # 缺少任一必要欄位或尺寸／投影不符皆拒絕
        cases = [
            ("missing_lat", {"GPSLatitude": None}, "GPSLatitude"),
            ("missing_lon", {"GPSLongitude": None}, "GPSLongitude"),
            ("missing_dto", {"DateTimeOriginal": ""}, "DateTimeOriginal"),
            ("wrong_proj", {"ProjectionType": "cylindrical"}, "ProjectionType"),
            ("missing_proj", {"ProjectionType": None}, "ProjectionType"),
            ("missing_fpw", {"FullPanoWidthPixels": None}, "FullPanoWidthPixels"),
            ("missing_fph", {"FullPanoHeightPixels": None}, "FullPanoHeightPixels"),
            ("mismatch_w", {"FullPanoWidthPixels": 3840}, "FullPanoWidthPixels"),
            ("mismatch_h", {"FullPanoHeightPixels": 1920}, "FullPanoHeightPixels"),
            ("missing_hdg", {"GPSImgDirection": None}, "GPSImgDirection"),
        ]
        for case_name, patch_dict, expected_keyword in cases:
            with self.subTest(case=case_name):
                errs = validate_image_metadata_tags(rec, 7680, 3840, _valid_tags(dummy, **patch_dict))
                self.assertTrue(errs, f"案例 {case_name} 應回傳錯誤")
                self.assertTrue(any(expected_keyword in e for e in errs), f"錯誤訊息應提及 {expected_keyword}: {errs}")

    async def test_exiftool_runs_via_asyncio_to_thread_with_json_and_numeric_flags(self):
        with tempfile.TemporaryDirectory() as tmp:
            img = Path(tmp) / "p1.jpg"
            img.write_bytes(_minimal_jpeg(7680, 3840))
            fake_json = json.dumps([_valid_tags(img)])
            fake_proc = subprocess.CompletedProcess(args=[], returncode=0, stdout=fake_json, stderr="")

            with patch("src.pano.uploader.asyncio.to_thread", new=AsyncMock(return_value=fake_proc)) as mock_to_thread:
                result = await read_exiftool_metadata_batch([img], exiftool_path="exiftool")

            mock_to_thread.assert_awaited_once()
            call_args = mock_to_thread.await_args.args
            self.assertIs(call_args[0], subprocess.run)
            cmd = call_args[1]
            self.assertEqual(cmd[0], "exiftool")
            self.assertIn("-json", cmd)
            self.assertIn("-n", cmd)
            self.assertIn(str(img.resolve()), cmd)
            self.assertIn(img.resolve(), result)
            self.assertEqual(result[img.resolve()]["ProjectionType"], "equirectangular")

    async def test_runner_does_not_call_create_collection_when_all_images_fail_preflight(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            images_dir = root / "images"
            state_dir = root / "state"
            images_dir.mkdir()
            rec1 = _make_record("20250527025018003_000000004", seq=1)
            img1 = images_dir / f"{rec1.keyname}.jpg"
            img1.write_bytes(_minimal_jpeg(7680, 3840))

            # 模擬無任何 EXIF/XMP 的原始影格（exiftool 只回 SourceFile）
            fake_json = json.dumps([{"SourceFile": str(img1.resolve())}])
            fake_proc = subprocess.CompletedProcess(args=[], returncode=0, stdout=fake_json, stderr="")

            batch = SequenceBatch(
                sequence_id="pano_raw_seq",
                collection_date=datetime.date(2025, 5, 27),
                title="RawOnly",
                project_name="StandardUpload",
                records=[rec1],
            )
            mock_api = MagicMock(base_url="http://192.168.61.1:13000", auth_config=None)
            mock_api.create_collection = AsyncMock(return_value="should-never-be-created")
            mock_session = MagicMock()

            uploader = PanoImageUploader(mock_api, mock_session, verified_base_url="http://192.168.61.1:13000")
            store = PanoUploadStateStore(state_dir)
            runner = PanoUploadRunner(mock_api, uploader, store, title_prefix="__test_360_", max_concurrent=1)

            with patch("src.pano.uploader.asyncio.to_thread", new=AsyncMock(return_value=fake_proc)):
                summary = await runner.run([batch], images_dir)

            # 全部失敗時絕不可呼叫 create_collection，也絕不可 POST
            mock_api.create_collection.assert_not_awaited()
            mock_session.post.assert_not_called()
            self.assertEqual(summary.uploaded, 0)
            self.assertEqual(summary.failed, 1)
            self.assertEqual(summary.failed_sequences, ["pano_raw_seq"])
            self.assertEqual(len(summary.results), 1)
            self.assertEqual(summary.results[0].status, "failed")
            self.assertIn("GPSLatitude", summary.results[0].error or "")

    async def test_runner_uploads_only_passing_images_on_partial_preflight_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            images_dir = root / "images"
            state_dir = root / "state"
            images_dir.mkdir()

            rec_ok = _make_record("20250527025015000_000000001", seq=1)
            rec_bad = _make_record("20250527025016001_000000002", seq=2)
            img_ok = images_dir / f"{rec_ok.keyname}.jpg"
            img_bad = images_dir / f"{rec_bad.keyname}.jpg"
            img_ok.write_bytes(_minimal_jpeg(7680, 3840))
            img_bad.write_bytes(_minimal_jpeg(7680, 3840))

            # img_ok 標籤齊全，img_bad 尺寸不符
            fake_json = json.dumps(
                [
                    _valid_tags(img_ok, width=7680, height=3840),
                    _valid_tags(img_bad, width=3840, height=1920),
                ]
            )
            fake_proc = subprocess.CompletedProcess(args=[], returncode=0, stdout=fake_json, stderr="")

            batch = SequenceBatch(
                sequence_id="pano_partial_seq",
                collection_date=datetime.date(2025, 5, 27),
                title="PartialSeq",
                project_name="StandardUpload",
                records=[rec_ok, rec_bad],
            )

            mock_api = MagicMock(base_url="http://192.168.61.1:13000", auth_config=None)
            mock_api.create_collection = AsyncMock(return_value="col-partial-1")
            mock_api.wait_item_ready = AsyncMock(return_value=True)
            mock_api.update_item_metadata = AsyncMock(return_value=True)
            mock_session = MagicMock()
            mock_session.post = MagicMock(return_value=_mock_post_response(201, {"id": "pic-ok"}))
            mock_session.patch = MagicMock(
                return_value=_mock_post_response(
                    200,
                    {"geovisio:status": "waiting-for-process", "geovisio:visibility": "owner-only"},
                )
            )
            mock_session.get = MagicMock(
                return_value=_mock_post_response(
                    200,
                    {"geovisio:status": "waiting-for-process", "geovisio:visibility": "owner-only"},
                )
            )

            uploader = PanoImageUploader(mock_api, mock_session, verified_base_url="http://192.168.61.1:13000")
            store = PanoUploadStateStore(state_dir)
            runner = PanoUploadRunner(mock_api, uploader, store, title_prefix="__test_360_", max_concurrent=1)

            with patch("src.pano.uploader.asyncio.to_thread", new=AsyncMock(return_value=fake_proc)):
                summary = await runner.run([batch], images_dir)

            # 只建一次 collection，只 POST 通過的那 1 張，未通過者記 failed
            mock_api.create_collection.assert_awaited_once()
            self.assertEqual(mock_session.post.call_count, 1)
            self.assertEqual(summary.uploaded, 1)
            self.assertEqual(summary.failed, 1)
            self.assertEqual(summary.failed_sequences, [])
            by_kn = {r.keyname: r for r in summary.results}
            self.assertEqual(by_kn[rec_ok.keyname].status, "uploaded")
            self.assertEqual(by_kn[rec_bad.keyname].status, "failed")
            self.assertIn("FullPanoWidthPixels", by_kn[rec_bad.keyname].error or "")

    def test_dry_run_rejects_raw_frame_and_makes_zero_network_calls(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            images_dir = root / "raw_check"
            images_dir.mkdir()
            kn = "20250527025018003_000000004"
            img_path = images_dir / f"{kn}.jpg"
            img_path.write_bytes(_minimal_jpeg(7680, 3840))
            jsonl_path = images_dir / "records.jsonl"
            jsonl_path.write_text(
                json.dumps(
                    {
                        "keyname": kn,
                        "capture_time": "2025-05-27T02:50:18.003Z",
                        "lon": 121.50523907,
                        "lat": 25.03339946,
                        "heading": 138.6,
                        "sequence_id": "pano_20250527_105015",
                        "semantics": [{"key": "speed", "value": "11"}],
                    }
                )
                + "\n",
                encoding="utf-8",
            )

            fake_json = json.dumps([{"SourceFile": str(img_path.resolve())}])
            fake_proc = subprocess.CompletedProcess(args=[], returncode=0, stdout=fake_json, stderr="")
            stdout_buf = io.StringIO()

            with patch("src.pano.uploader.asyncio.to_thread", new=AsyncMock(return_value=fake_proc)), \
                 patch("src.pano.__main__.aiohttp.ClientSession") as mock_sess_cls, \
                 patch("src.pano.uploader.GeoVisioAPIClient") as mock_api_cls, \
                 contextlib.redirect_stdout(stdout_buf):
                rc = pano_main.main(["--input", str(jsonl_path), "--images", str(images_dir), "--dry-run"])

            self.assertEqual(rc, 0)
            mock_sess_cls.assert_not_called()
            mock_api_cls.assert_not_called()
            out = stdout_buf.getvalue()
            self.assertIn("通過 0 張 / 拒絕 1 張", out)
            self.assertIn("不會呼叫 create_collection", out)
            self.assertIn("拒絕上傳", out)
            self.assertIn("GPSLatitude", out)


if __name__ == "__main__":
    unittest.main()
