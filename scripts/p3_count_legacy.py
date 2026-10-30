"""包裝現有 legacy 上傳流程，統計對 GeoVisio API 發出的 HTTP 請求數與總時間。

用法（先設定 CSV_FOLDER_PATH 指向 p3_tools make-restore-csv 產生的資料夾）：
    python -m scripts.p3_count_legacy

做法：攔截 aiohttp.ClientSession._request，只統計目標主機（TMS_GEOVISIO_URL）的請求，
再以 runpy 執行 src.main，不修改 src/。結束後印出每種「方法 + 路徑類型」的次數。
"""
import re
import runpy
import sys
import time
from collections import Counter
from urllib.parse import urlparse

import aiohttp

from src.config.settings import Settings

COUNTS: Counter = Counter()
_HOST = urlparse(Settings.TMS_GEOVISIO_URL).netloc
_orig = aiohttp.ClientSession._request


def _kind(method: str, path: str) -> str:
    """把路徑中的 UUID 換成 {id}，合併同類請求。"""
    return f"{method} " + re.sub(r"[0-9a-f]{8}-[0-9a-f-]{27}", "{id}", path)


async def _counted(self, method, str_or_url, *args, **kwargs):
    u = urlparse(str(str_or_url))
    if u.netloc == _HOST:
        COUNTS[_kind(method, u.path)] += 1
    return await _orig(self, method, str_or_url, *args, **kwargs)


aiohttp.ClientSession._request = _counted

if __name__ == "__main__":
    t0 = time.time()
    sys.argv = ["src.main", "--mode", "upload", "--adapter", "tms_csv"]
    try:
        runpy.run_module("src.main", run_name="__main__")
    finally:
        print("\n===== legacy 請求統計 =====")
        for k, v in sorted(COUNTS.items()):
            print(f"{v:5d}  {k}")
        print(f"合計 {sum(COUNTS.values())} 次｜總時間 {time.time() - t0:.1f} 秒")
