"""服務層測試共用輔助：假的 GeoVisio 環境與會失敗的假 session。"""

from __future__ import annotations

import contextlib
import os
from pathlib import Path
from unittest.mock import patch

from golden_support import FAKE_HOST, FIXED_FLAGS, FakeResponse, FakeSession

from src.config.settings import BatchTier, Settings


class FlakySession(FakeSession):
    """可指定「建立序列失敗」或「上傳照片失敗」的假 session。"""

    def __init__(self, fail_titles: tuple[str, ...] = (), fail_items: bool = False) -> None:
        super().__init__()
        self.fail_titles = fail_titles
        self.fail_items = fail_items

    def _route(self, method, url, kwargs):
        response = super()._route(method, url, kwargs)  # 先記錄請求
        path = url.split(FAKE_HOST, 1)[-1]
        verb = method.upper()
        title = str((kwargs.get("json") or {}).get("title", ""))
        if verb == "POST" and path == "/api/collections" and any(t in title for t in self.fail_titles):
            return FakeResponse(500, {"error": "boom"})
        if self.fail_items and verb == "POST" and path.endswith("/items"):
            return FakeResponse(500, {"error": "boom"})
        return response


@contextlib.contextmanager
def fake_geovisio(cwd: Path, fake: FakeSession | None = None, **settings):
    """讓平面管線打到假的 GeoVisio；補丁蓋掉本機 .env 的影響；切換到 `cwd`（管線會寫 logs/）。"""
    fake = fake or FakeSession()
    tiers = tuple(BatchTier(t.name, t.batch_size, 0, t.max_concurrent) for t in Settings.BATCH_TIERS)
    values = dict(
        FIXED_FLAGS, TMS_GEOVISIO_URL=f"http://{FAKE_HOST}", DATABASE_URL=None, PROJECT_NAME="P",
        VEHICLE_TYPE="CAR", RETRY_MIN_WAIT=0, RETRY_MAX_WAIT=0, SEQUENCE_DELAY=0, BATCH_DELAY=0,
        BATCH_TIERS=tiers, ITEM_READY_TIMEOUT=3, SPECIFIED_DATES="", CUTOFF_DATE="",
        UPLOAD_SET_POLL_MIN_SECONDS=5, UPLOAD_SET_POLL_SECONDS_PER_PHOTO=0.0,
    )
    values.update(settings)
    previous = os.getcwd()
    with contextlib.ExitStack() as stack:
        for key, value in values.items():
            stack.enter_context(patch.object(Settings, key, value))
        stack.enter_context(patch("src.upload_pipeline.aiohttp.ClientSession", return_value=fake))
        os.chdir(cwd)
        try:
            yield fake
        finally:
            os.chdir(previous)
