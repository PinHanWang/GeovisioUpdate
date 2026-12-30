"""平面上傳的特徵測試（黃金測試）輔助模組。

用假的 aiohttp session 讓管線整條跑完，記錄實際送出的每個 HTTP 請求。
重構設定的各階段都以「請求序列不變」作為驗收。
"""

from __future__ import annotations

import contextlib
import json
import os
import tempfile
from pathlib import Path
from typing import Optional
from unittest.mock import AsyncMock, MagicMock, patch

from src.config.app_config import AppConfig
from src.config.settings import BatchTier, Settings
from src.models.schema import PictureDBRecord, SequenceDBState
from src.upload_pipeline import GeoVisioUploadPipeline

FAKE_HOST = "fake.local:3000"
KEYNAME = "20261022023000000_A"

# 固定的旗標：避免本機 .env 影響結果（本機 .env 的 ENABLE_AI_PERCENTAGE_SEMANTIC=false）
FIXED_FLAGS = dict(
    ENABLE_AUTH=False,
    ENABLE_DEDUPLICATION=False,
    ENABLE_RESOURCE_MONITOR=False,
    ENABLE_SEMANTICS_UPLOAD=True,
    ENABLE_COLLECTION_SEMANTICS_UPLOAD=True,
    ENABLE_KEYNAME_SEMANTIC=True,
    ENABLE_AI_PERCENTAGE_SEMANTIC=True,
    ENABLE_ANNOTATIONS_UPLOAD=True,
    ENABLE_HEADING_CALCULATION=True,
    OVERWRITE_EXISTING_SEMANTICS=True,
    OVERWRITE_EXISTING_ANNOTATIONS=True,
    BACKFILL_DRY_RUN=False,
)

_STANDARD_RECORD = {
    "keyname": KEYNAME,
    "capture_time": "2026-10-22T02:30:00.000Z",
    "lon": 121.5,
    "lat": 25.04,
    "heading": 0.0,
    "sequence_id": "0",
    "sequence_title": "T Date: 2026-10-22; Sequence ID: 0",
    "transport": "car",
    "semantics": [
        {"key": "speed", "value": "35"},
        {"key": "ai_percentage", "value": "85.5"},
    ],
    "annotations": [
        {"bbox_norm": [0.5, 0.5, 0.2, 0.2], "label_key": "detection_label", "label_value": "標線人行道"}
    ],
}

_TMS_CSV = (
    "KeyName,GPS_X,GPS_Y,speed,AIpercentage,xc,yc,w,h,label\n"
    f"{KEYNAME},121.5000,25.0400,35,85.5,0.5,0.5,0.2,0.2,標線人行道\n"
)


class FakeResponse:
    def __init__(self, status: int = 200, body=None):
        self.status = status
        self._body = body if body is not None else {}
        self.headers: dict = {}

    async def json(self, **_):
        return self._body

    async def text(self, **_):
        return json.dumps(self._body)

    async def read(self):
        return b""

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        return False


def _normalize(kwargs: dict) -> dict:
    """把請求內容轉成可比對的結構：JSON 本文、查詢參數、表單欄位（檔案內容以佔位符取代）。"""
    out: dict = {}
    if kwargs.get("json") is not None:
        out["json"] = kwargs["json"]
    if kwargs.get("params"):
        out["params"] = dict(kwargs["params"])
    data = kwargs.get("data")
    if data is not None and hasattr(data, "_fields"):
        fields = []
        for opts, _headers, value in data._fields:
            is_file = isinstance(value, (bytes, bytearray)) or hasattr(value, "read")
            fields.append([opts["name"], "<file>" if is_file else value])
        out["form"] = fields
    return out


class FakeSession:
    """假的 aiohttp.ClientSession：回傳預先安排好的回應，並記錄每個請求。"""

    def __init__(self) -> None:
        self.calls: list[dict] = []
        self.closed = False
        self._picture_seq = 0

    def _route(self, method: str, url: str, kwargs: dict) -> FakeResponse:
        path = url.split(FAKE_HOST, 1)[-1]
        m = method.upper()
        self.calls.append({"method": m, "path": path, **_normalize(kwargs)})
        if m == "GET" and path.startswith("/api/users/me/upload_sets"):
            return FakeResponse(200, {"upload_sets": [], "links": []})
        if m == "POST" and path == "/api/upload_sets":
            return FakeResponse(200, {"id": "us-1"})
        if m == "GET" and path == "/api/upload_sets/us-1/files":
            return FakeResponse(200, {"files": []})
        if m == "POST" and path == "/api/upload_sets/us-1/files":
            return FakeResponse(202, {})
        if m == "POST" and path == "/api/upload_sets/us-1/complete":
            return FakeResponse(200, {"id": "us-1", "completed": True})
        if m == "GET" and path == "/api/upload_sets/us-1":
            return FakeResponse(200, {"id": "us-1", "completed": True, "dispatched": True, "ready": True})
        if m == "GET" and path == "/api/collections":
            return FakeResponse(200, {"collections": [], "links": []})
        if m == "POST" and path == "/api/collections":
            return FakeResponse(200, {"id": "col-1"})
        if m == "POST" and path.endswith("/items"):
            self._picture_seq += 1
            pid = f"pic-{self._picture_seq}"
            return FakeResponse(202, {"picture": {"id": pid}, "id": pid})
        if m == "GET" and "/items/" in path:
            return FakeResponse(200, {
                "id": path.rsplit("/", 1)[-1],
                "properties": {
                    "geovisio:status": "ready",
                    "pers:interior_orientation": {"sensor_array_dimensions": [1920, 1080]},
                },
            })
        if m == "GET" and path.startswith("/api/collections/"):
            return FakeResponse(200, {"id": "col-1", "stats:items": {"count": 1}})
        return FakeResponse(200, {})

    def request(self, method, url, **kw):
        return self._route(method, url, kw)

    def get(self, url, **kw):
        return self._route("GET", url, kw)

    def post(self, url, **kw):
        return self._route("POST", url, kw)

    def patch(self, url, **kw):
        return self._route("PATCH", url, kw)

    async def close(self):
        self.closed = True


SCENARIOS = ("standard_upload", "standard_uploadset", "standard_backfill", "tms_upload")


async def run_flat_scenario(
    scenario: str, config_overrides: Optional[dict] = None, progress: Optional[object] = None
) -> dict:
    """跑完一個情境，回傳 {"stats": ..., "calls": [...]}（可直接與黃金檔比對）。"""
    if scenario not in SCENARIOS:
        raise ValueError(f"未知的情境: {scenario}")

    adapter = "tms_csv" if scenario.startswith("tms") else "standard"
    mode = "backfill" if scenario.endswith("backfill") else "upload"

    with tempfile.TemporaryDirectory() as tmp_name, contextlib.ExitStack() as stack:
        tmp = Path(tmp_name)
        (tmp / "in").mkdir()
        (tmp / "img").mkdir()
        if adapter == "tms_csv":
            (tmp / "in" / "golden.csv").write_text(_TMS_CSV, encoding="utf-8")
        else:
            (tmp / "in" / "golden.jsonl").write_text(json.dumps(_STANDARD_RECORD), encoding="utf-8")
        (tmp / "img" / f"{KEYNAME}.jpg").write_bytes(b"\xff\xd8fakejpeg\xff\xd9")

        fake = FakeSession()
        tiers = tuple(BatchTier(t.name, t.batch_size, 0, t.max_concurrent) for t in Settings.BATCH_TIERS)
        values = dict(
            FIXED_FLAGS,
            TMS_GEOVISIO_URL=f"http://{FAKE_HOST}",
            CSV_FOLDER_PATH=str(tmp / "in"),
            CSV_FILE_PATH=None,
            IMAGE_BASE_PATH=str(tmp / "img"),
            # 回填模式 validate() 要求有 DATABASE_URL；連線池在下方被取代，不會真的連線
            DATABASE_URL="postgresql://u:p@127.0.0.1:1/db" if mode == "backfill" else None,
            PROJECT_NAME="GoldenProject",
            VEHICLE_TYPE="CAR",
            RETRY_MIN_WAIT=0,
            RETRY_MAX_WAIT=0,
            SEQUENCE_DELAY=0,
            BATCH_DELAY=0,
            BATCH_TIERS=tiers,
            ITEM_READY_TIMEOUT=3,
            SPECIFIED_DATES="",
            CUTOFF_DATE="",
            PIPELINE_MODE=mode,
            USE_UPLOAD_SET_API=scenario.endswith("uploadset"),
            UPLOAD_SET_POLL_MIN_SECONDS=5,
            UPLOAD_SET_POLL_SECONDS_PER_PHOTO=0.0,
        )
        for key, value in values.items():
            stack.enter_context(patch.object(Settings, key, value))
        stack.enter_context(patch("src.upload_pipeline.aiohttp.ClientSession", return_value=fake))

        if mode == "backfill":
            checker = AsyncMock()
            checker.db_pool = object()
            checker.get_sequence_db_state = AsyncMock(return_value=SequenceDBState(
                collection_id="col-9",
                uploaded_pictures={KEYNAME: PictureDBRecord(
                    keyname=KEYNAME, picture_id="pic-9", collection_id="col-9", width=1920, height=1080,
                )},
            ))
            pool = MagicMock()
            pool.close = AsyncMock()
            stack.enter_context(patch("src.upload_pipeline.get_duplicate_checker", return_value=checker))
            stack.enter_context(patch("src.upload_pipeline.asyncpg.create_pool", AsyncMock(return_value=pool)))

        # 管線會在目前工作目錄寫 logs/ 與報告，切到暫存資料夾避免弄髒專案
        previous_cwd = os.getcwd()
        os.chdir(tmp)
        try:
            config = (
                AppConfig.default().with_overrides(**config_overrides)
                if config_overrides is not None
                else None
            )
            pipeline = GeoVisioUploadPipeline(mode=mode, adapter_name=adapter, config=config, progress=progress)
            await pipeline.run()
        finally:
            os.chdir(previous_cwd)

    keys = ("total_csv", "total_dates", "total_sequences", "successful_sequences", "failed_sequences")
    return {"stats": {k: pipeline.stats.get(k) for k in keys}, "calls": fake.calls}
