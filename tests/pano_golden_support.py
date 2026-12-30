"""360 上傳 live 路徑（全 mock）的特徵測試輔助模組。

用 mock 的 aiohttp session 與 GeoVisioAPIClient 跑完整個 `python -m src.pano` 上傳流程，
記錄實際送出的呼叫。重構設定時以「呼叫序列不變」作為驗收。
"""

from __future__ import annotations

import contextlib
import io
import json
import struct
import tempfile
from pathlib import Path
from typing import Optional
from unittest.mock import AsyncMock, MagicMock, patch

from src.config.app_config import AppConfig
from src.config.settings import Settings
from src.pano.__main__ import main

VERIFIED_URL = "http://192.168.61.1:3000"


def _minimal_jpeg(width: int, height: int) -> bytes:
    sof = struct.pack(">BHHB", 8, height, width, 1) + b"\x01\x11\x00"
    return b"\xff\xd8\xff\xc0" + struct.pack(">H", len(sof) + 2) + sof + b"\xff\xd9"


def _normalize_form(data) -> Optional[list]:
    """表單欄位轉成可比對的結構（檔案內容以佔位符取代）。"""
    if data is None or not hasattr(data, "_fields"):
        return None
    out = []
    for opts, _headers, value in data._fields:
        is_file = isinstance(value, (bytes, bytearray)) or hasattr(value, "read")
        out.append([opts["name"], "<file>" if is_file else value])
    return out


def _plain(value):
    return value if isinstance(value, (str, int, float, bool, type(None), list, dict)) else "<obj>"


def _response_cm(status: int, body: dict):
    resp = MagicMock()
    resp.status = status
    resp.json = AsyncMock(return_value=body)
    resp.text = AsyncMock(return_value="")
    cm = MagicMock()
    cm.__aenter__ = AsyncMock(return_value=resp)
    cm.__aexit__ = AsyncMock(return_value=None)
    return cm


def _calls(mock) -> list:
    out = []
    for call in mock.call_args_list:
        kwargs = {}
        for key, value in call.kwargs.items():
            if key == "timeout":
                continue
            kwargs[key] = _normalize_form(value) if key == "data" else _plain(value)
        out.append({"args": [_plain(a) for a in call.args], "kwargs": kwargs})
    return out


def run_pano_upload(config: Optional[AppConfig] = None, settings_overrides: Optional[dict] = None) -> dict:
    """跑一次 360 上傳（2 張），回傳可與黃金檔比對的呼叫記錄。

    config: 傳給 `main(argv, config=...)`；階段 3 批次 B 之後才有此參數，之前傳 None。
    settings_overrides: 額外 patch 的 Settings 屬性（例如 {"PANO_TITLE_PREFIX": "__x_"}）。
    """
    with tempfile.TemporaryDirectory() as tmp, contextlib.ExitStack() as stack:
        root = Path(tmp)
        images_dir = root / "pano_out"
        images_dir.mkdir()
        lines = []
        for i in (1, 2):
            keyname = f"202601010000{i:02d}000_{i:09d}"
            (images_dir / f"{keyname}.jpg").write_bytes(_minimal_jpeg(7680, 3840))
            lines.append(json.dumps({
                "keyname": keyname,
                "capture_time": f"2026-01-01T00:00:{i:02d}.000Z",
                "lon": 121.5 + i * 0.0001,
                "lat": 25.0,
                "heading": 90.0 + i * 0.4,
                "sequence_id": "pano_20260101_080000",
                "semantics": [{"key": "speed", "value": "30"}],
            }))
        jsonl_path = images_dir / "records.jsonl"
        jsonl_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        state_dir = root / "state"

        collection = {"id": "col-mock-1", "geovisio:status": "waiting-for-process", "geovisio:visibility": "owner-only"}
        session = MagicMock()
        session.post = MagicMock(return_value=_response_cm(201, {"id": "pic-mock-1"}))
        session.patch = MagicMock(return_value=_response_cm(200, collection))
        session.get = MagicMock(return_value=_response_cm(200, collection))
        session_cm = MagicMock()
        session_cm.__aenter__ = AsyncMock(return_value=session)
        session_cm.__aexit__ = AsyncMock(return_value=None)

        api = MagicMock(base_url=VERIFIED_URL, auth_config=None)
        api.create_collection = AsyncMock(return_value="col-mock-1")
        api.wait_item_ready = AsyncMock(return_value=True)
        api.update_item_metadata = AsyncMock(return_value=True)

        async def fake_exif(paths, exiftool_path=None):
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

        values = {
            "IMAGE_BASE_PATH": None,
            "TMS_GEOVISIO_URL": VERIFIED_URL + "/",
            "ENABLE_AUTH": False,
            "PANO_STATE_DIR": str(state_dir),
        }
        values.update(settings_overrides or {})
        for key, value in values.items():
            stack.enter_context(patch.object(Settings, key, value))
        stack.enter_context(patch("src.pano.uploader.read_exiftool_metadata_batch", side_effect=fake_exif))
        stack.enter_context(patch("src.pano.__main__.aiohttp.TCPConnector", return_value=MagicMock()))
        stack.enter_context(patch("src.pano.__main__.aiohttp.ClientSession", return_value=session_cm))
        api_cls = stack.enter_context(patch("src.pano.uploader.GeoVisioAPIClient", return_value=api))
        stack.enter_context(contextlib.redirect_stdout(io.StringIO()))

        argv = ["--input", str(jsonl_path), "--images", str(images_dir), "--limit", "2",
                "--confirm-target", VERIFIED_URL]
        if config is not None:
            # 確保注入設定也使用本測試沙盒的暫存狀態資料夾與假環境值，不碰本機 .env 或 F 槽
            effective_config = config.with_overrides(
                environment={
                    "image_base_path": None,
                    "geovisio_url": VERIFIED_URL + "/",
                    "enable_auth": False,
                },
                pano={"state_dir": str(state_dir)},
            )
            rc = main(argv, config=effective_config)
        else:
            rc = main(argv)

        return {
            "rc": rc,
            "api_cls_kwargs": {k: ("<session>" if k == "session" else _plain(v)) for k, v in api_cls.call_args.kwargs.items()},
            "post": _calls(session.post),
            "patch": _calls(session.patch),
            "get": _calls(session.get),
            "create_collection": [dict(c.kwargs) for c in api.create_collection.call_args_list],
            "update_item_metadata_calls": len(api.update_item_metadata.call_args_list),
            "state_files": sorted(p.name for p in state_dir.rglob("*") if p.is_file()),
        }
