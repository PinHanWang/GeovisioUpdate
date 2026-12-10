"""
360 全景上傳 CLI 入口與 dry-run 單元測試（第三批 Task 3 / P5，全 mock，零網路請求）

涵蓋：
1. PanoImageUploader 收緊驗證：verified_base_url 為必填（未傳拋 TypeError、空字串拋 ValueError）
2. dry-run 模式：不建立 ClientSession、不建立 GeoVisioAPIClient、不需要 TMS_GEOVISIO_URL 與 token
3. 護欄順序與兩個預期被擋的非 dry-run 指令證明：
   - 不帶 --confirm-target：在護欄中止，ClientSession 與 GeoVisioAPIClient 皆零次呼叫
   - 帶錯誤 --confirm-target：在護欄中止，ClientSession 與 GeoVisioAPIClient 皆零次呼叫
   - 指向禁用埠 3000：在護欄中止，ClientSession 與 GeoVisioAPIClient 皆零次呼叫
4. 非 dry-run 正常路徑（全 mock ClientSession 與 API）：確認 dry_run=False 與同一個 verified_base_url 被注入
"""

import contextlib
import io
import json
import struct
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from src.config.settings import Settings
from src.pano.__main__ import main
from src.pano.uploader import PanoImageUploader


def _minimal_jpeg(width: int, height: int) -> bytes:
    sof = struct.pack(">BHHB", 8, height, width, 1) + b"\x01\x11\x00"
    return b"\xff\xd8\xff\xc0" + struct.pack(">H", len(sof) + 2) + sof + b"\xff\xd9"


def _write_sample_dataset(root: Path, count: int = 4) -> tuple[Path, Path]:
    images_dir = root / "pano_out"
    images_dir.mkdir(parents=True, exist_ok=True)
    jsonl_path = images_dir / "records.jsonl"
    lines = []
    for i in range(1, count + 1):
        kn = f"202601010000{i:02d}000_{i:09d}"
        (images_dir / f"{kn}.jpg").write_bytes(_minimal_jpeg(7680, 3840))
        lines.append(
            json.dumps(
                {
                    "keyname": kn,
                    "capture_time": f"2026-01-01T00:00:{i:02d}.000Z",
                    "lon": 121.5 + i * 0.0001,
                    "lat": 25.0,
                    "heading": 90.0 + i * 0.4,
                    "sequence_id": "pano_20260101_080000",
                    "semantics": [{"key": "speed", "value": "30"}],
                }
            )
        )
    jsonl_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return jsonl_path, images_dir


class TestPanoCliAndTightenedUploader(unittest.TestCase):
    """第三批 Task 3 入口、護欄順序與 dry-run 測試（全 mock）"""

    def setUp(self):
        self._img_patch = patch.object(Settings, "IMAGE_BASE_PATH", None)
        self._img_patch.start()

        async def _valid_exif_batch(paths, exiftool_path=None):
            return {
                Path(p).resolve(): {
                    "SourceFile": str(Path(p).resolve()),
                    "GPSLatitude": 25.0,
                    "GPSLongitude": 121.5,
                    "DateTimeOriginal": "2026:01:01 00:00:01",
                    "GPSImgDirection": 90.4,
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

    def test_uploader_requires_non_empty_verified_base_url(self):
        mock_api = MagicMock(base_url="http://192.168.61.1:13000")
        mock_sess = MagicMock()
        # 未傳 verified_base_url 必拋 TypeError（無預設值，不再退回 api_client.base_url）
        with self.assertRaises(TypeError):
            PanoImageUploader(mock_api, mock_sess)  # type: ignore[call-arg]
        # 傳空字串必拋 ValueError
        with self.assertRaises(ValueError):
            PanoImageUploader(mock_api, mock_sess, verified_base_url="")
        with self.assertRaises(ValueError):
            PanoImageUploader(mock_api, mock_sess, verified_base_url="   ")

    def test_dry_run_creates_no_session_or_client_and_needs_no_url_or_token(self):
        with tempfile.TemporaryDirectory() as tmp:
            jsonl_path, images_dir = _write_sample_dataset(Path(tmp), count=4)
            stdout_buf = io.StringIO()

            with patch.object(Settings, "TMS_GEOVISIO_URL", ""), \
                 patch.object(Settings, "GEOVISIO_API_TOKEN", ""), \
                 patch.object(Settings, "PANO_STATE_DIR", ""), \
                 patch("src.pano.__main__.aiohttp.ClientSession") as mock_session_cls, \
                 patch("src.pano.uploader.GeoVisioAPIClient") as mock_api_cls, \
                 contextlib.redirect_stdout(stdout_buf):
                rc = main(["--input", str(jsonl_path), "--images", str(images_dir), "--dry-run", "--limit", "3"])

            self.assertEqual(rc, 0)
            mock_session_cls.assert_not_called()
            mock_api_cls.assert_not_called()

            out = stdout_buf.getvalue()
            self.assertIn("未設定 TMS_GEOVISIO_URL", out)
            self.assertIn("__test_360_", out)
            self.assertIn("7680x3840", out)
            self.assertIn("2:1 檢查: 通過", out)
            self.assertIn("上傳前中繼資料檢查: 通過", out)
            # Task 3b 後預設 send_gpano_overrides=False、send_heading_override=True（送分數字串 <整數>/10 + Ref=T）
            self.assertIn("send_gpano_overrides        : False", out)
            self.assertIn("send_heading_override       : True", out)
            self.assertNotIn("override_Xmp.GPano.ProjectionType", out)
            self.assertNotIn("override_Xmp.GPano.FullPanoWidthPixels", out)
            self.assertIn("override_Exif.GPSInfo.GPSImgDirection = 904/10", out)
            self.assertIn("override_Exif.GPSInfo.GPSImgDirectionRef = T", out)
            # 第九批預設 hide_new_sequences=False，dry-run 必須明確顯示並加公開提示
            self.assertIn("hide_new_sequences          : False", out)
            self.assertIn("新序列建立後將直接公開", out)

    def test_non_dry_run_blocked_without_confirm_target_makes_zero_network_calls(self):
        with tempfile.TemporaryDirectory() as tmp:
            jsonl_path, images_dir = _write_sample_dataset(Path(tmp), count=3)
            stderr_buf = io.StringIO()

            with patch.object(Settings, "TMS_GEOVISIO_URL", "http://192.168.61.1:3000"), \
                 patch.object(Settings, "PANO_STATE_DIR", str(Path(tmp) / "state")), \
                 patch("src.pano.__main__.aiohttp.ClientSession") as mock_session_cls, \
                 patch("src.pano.uploader.GeoVisioAPIClient") as mock_api_cls, \
                 contextlib.redirect_stderr(stderr_buf):
                rc = main(["--input", str(jsonl_path), "--images", str(images_dir), "--limit", "3"])

            self.assertEqual(rc, 2)
            self.assertIn("--confirm-target", stderr_buf.getvalue())
            mock_session_cls.assert_not_called()
            mock_api_cls.assert_not_called()

    def test_non_dry_run_blocked_with_wrong_confirm_target_makes_zero_network_calls(self):
        with tempfile.TemporaryDirectory() as tmp:
            jsonl_path, images_dir = _write_sample_dataset(Path(tmp), count=3)
            stderr_buf = io.StringIO()

            with patch.object(Settings, "TMS_GEOVISIO_URL", "http://192.168.61.1:3000"), \
                 patch.object(Settings, "PANO_STATE_DIR", str(Path(tmp) / "state")), \
                 patch("src.pano.__main__.aiohttp.ClientSession") as mock_session_cls, \
                 patch("src.pano.uploader.GeoVisioAPIClient") as mock_api_cls, \
                 contextlib.redirect_stderr(stderr_buf):
                rc = main(
                    [
                        "--input",
                        str(jsonl_path),
                        "--images",
                        str(images_dir),
                        "--limit",
                        "3",
                        "--confirm-target",
                        "http://wrong.example:3000",
                    ]
                )

            self.assertEqual(rc, 2)
            self.assertIn("不符", stderr_buf.getvalue())
            mock_session_cls.assert_not_called()
            mock_api_cls.assert_not_called()

    def test_non_dry_run_blocked_on_blocked_port_before_reading_or_session(self):
        with tempfile.TemporaryDirectory() as tmp:
            jsonl_path, images_dir = _write_sample_dataset(Path(tmp), count=2)
            stderr_buf = io.StringIO()

            with patch.object(Settings, "TMS_GEOVISIO_URL", "http://192.168.61.1:5000"), \
                 patch("src.pano.__main__.aiohttp.ClientSession") as mock_session_cls, \
                 patch("src.pano.__main__.StandardSchemaAdapter") as mock_adapter_cls, \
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
                        "http://192.168.61.1:5000",
                    ]
                )

            self.assertEqual(rc, 2)
            self.assertIn("禁用埠", stderr_buf.getvalue())
            mock_session_cls.assert_not_called()
            # 護欄順序：在讀取 JSONL 之前即已中止
            mock_adapter_cls.assert_not_called()

    def test_non_dry_run_mocked_live_path_uses_verified_base_url_and_dry_run_false(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            jsonl_path, images_dir = _write_sample_dataset(root, count=2)
            state_dir = root / "state"
            stdout_buf = io.StringIO()

            mock_resp = MagicMock()
            mock_resp.status = 201
            mock_resp.json = AsyncMock(return_value={"id": "pic-mock-1"})
            mock_resp.text = AsyncMock(return_value="")
            post_cm = MagicMock()
            post_cm.__aenter__ = AsyncMock(return_value=mock_resp)
            post_cm.__aexit__ = AsyncMock(return_value=None)

            mock_patch_resp = MagicMock()
            mock_patch_resp.status = 200
            mock_patch_resp.json = AsyncMock(
                return_value={
                    "id": "col-mock-1",
                    "geovisio:status": "waiting-for-process",
                    "geovisio:visibility": "owner-only",
                }
            )
            mock_patch_resp.text = AsyncMock(return_value="")
            patch_cm = MagicMock()
            patch_cm.__aenter__ = AsyncMock(return_value=mock_patch_resp)
            patch_cm.__aexit__ = AsyncMock(return_value=None)

            mock_get_resp = MagicMock()
            mock_get_resp.status = 200
            mock_get_resp.json = AsyncMock(
                return_value={
                    "id": "col-mock-1",
                    "geovisio:status": "waiting-for-process",
                    "geovisio:visibility": "owner-only",
                }
            )
            mock_get_resp.text = AsyncMock(return_value="")
            get_cm = MagicMock()
            get_cm.__aenter__ = AsyncMock(return_value=mock_get_resp)
            get_cm.__aexit__ = AsyncMock(return_value=None)

            mock_session = MagicMock()
            mock_session.post = MagicMock(return_value=post_cm)
            mock_session.patch = MagicMock(return_value=patch_cm)
            mock_session.get = MagicMock(return_value=get_cm)
            session_cm = MagicMock()
            session_cm.__aenter__ = AsyncMock(return_value=mock_session)
            session_cm.__aexit__ = AsyncMock(return_value=None)

            mock_api = MagicMock(base_url="http://192.168.61.1:3000", auth_config=None)
            mock_api.create_collection = AsyncMock(return_value="col-mock-1")
            mock_api.wait_item_ready = AsyncMock(return_value=True)
            mock_api.update_item_metadata = AsyncMock(return_value=True)

            with patch.object(Settings, "TMS_GEOVISIO_URL", "http://192.168.61.1:3000/"), \
                 patch.object(Settings, "ENABLE_AUTH", False), \
                 patch.object(Settings, "PANO_STATE_DIR", str(state_dir)), \
                 patch("src.pano.__main__.aiohttp.TCPConnector", return_value=MagicMock()), \
                 patch("src.pano.__main__.aiohttp.ClientSession", return_value=session_cm) as mock_sess_cls, \
                 patch("src.pano.uploader.GeoVisioAPIClient", return_value=mock_api) as mock_api_cls, \
                 contextlib.redirect_stdout(stdout_buf):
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

            self.assertEqual(rc, 0)
            mock_sess_cls.assert_called_once()
            # 確認傳入去尾端 / 之已驗證 base_url 且 dry_run=False
            mock_api_cls.assert_called_once_with(
                base_url="http://192.168.61.1:3000",
                session=mock_session,
                auth_config=None,
                dry_run=False,
            )
            self.assertEqual(mock_session.post.call_count, 2)
            self.assertEqual(
                mock_session.post.call_args.args[0],
                "http://192.168.61.1:3000/api/collections/col-mock-1/items",
            )
            self.assertIn("成功=2", stdout_buf.getvalue())


if __name__ == "__main__":
    unittest.main()
