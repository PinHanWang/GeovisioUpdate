"""P3 小實驗：用 UploadSet 對正式機上傳 N 張照片，並記錄行為。

用法（在專案根目錄執行）：
    python -m scripts.p3_uploadset_experiment run --count 20
    python -m scripts.p3_uploadset_experiment status
    python -m scripts.p3_uploadset_experiment cleanup      # 刪除本實驗建立的 UploadSet

安全設計：
- 標題固定加前綴 TITLE_PREFIX，visibility 固定 owner-only。
- 循序上傳（並發 1），降低對同機服務的影響。
- 建立的 UploadSet ID 寫入 STATE_FILE，cleanup 只會刪除這個檔案裡的 ID。
- 照片來源是 IMAGE_BASE_PATH 內、已在正式庫的照片，所以刻意傳 no_deduplication=true。
"""
import argparse
import asyncio
import json
import os
import sys
import time
from pathlib import Path

import aiohttp

from src.config.settings import Settings
from src.optimization.duplicate_checker import parse_keyname_time

TITLE_PREFIX = "__test_p3_uploadset"
STATE_FILE = Path("data/p3_experiment_state.json")
TODO_CSV = Path("data/images_115_todo.csv")
CSV_FILE = Path(Settings.CSV_FOLDER_PATH) / "115年路線編碼_新增路段_輸出.csv"


class Counter:
    """記錄每種請求的次數，用來對比 legacy 的請求數。"""

    def __init__(self) -> None:
        self.calls: dict[str, int] = {}

    def hit(self, name: str) -> None:
        self.calls[name] = self.calls.get(name, 0) + 1


def _headers() -> dict:
    token = Settings.GEOVISIO_API_TOKEN
    if not token:
        sys.exit("缺少 GEOVISIO_API_TOKEN，請先在自己的視窗設定")
    return {"Authorization": f"Bearer {token}"}


def _load_gps(keynames: list[str]) -> dict[str, tuple[float, float]]:
    """從 CSV 讀每張照片的經緯度（欄位 GPS_X=經度、GPS_Y=緯度）。"""
    import csv

    want = set(keynames)
    out: dict[str, tuple[float, float]] = {}
    with open(CSV_FILE, encoding="utf-8-sig", newline="") as f:
        for row in csv.DictReader(f):
            k = row.get("KeyName")
            if k in want and k not in out:
                out[k] = (float(row["GPS_X"]), float(row["GPS_Y"]))
    return out


async def run(count: int) -> None:
    if STATE_FILE.exists():
        sys.exit(f"{STATE_FILE} 已存在，請先 cleanup 或確認後手動刪除")
    base = Settings.TMS_GEOVISIO_URL.rstrip("/")
    if not base.endswith(":3000"):
        sys.exit(f"目標不是預期的正式 api-gunicorn(:3000)：{base}")

    keynames = [
        l.strip()
        for l in TODO_CSV.read_text(encoding="utf-8-sig").splitlines()[1 : count + 1]
    ]
    gps = _load_gps(keynames)
    counter = Counter()
    timeout = aiohttp.ClientTimeout(total=Settings.UPLOAD_TIMEOUT if hasattr(Settings, "UPLOAD_TIMEOUT") else 120)

    async with aiohttp.ClientSession(headers=_headers(), timeout=timeout) as s:
        # 1. 建立 UploadSet
        body = {
            "title": f"{TITLE_PREFIX} {time.strftime('%Y%m%d-%H%M%S')}",
            "estimated_nb_files": len(keynames),
            "no_split": True,
            "no_deduplication": True,
            "relative_heading": 0,
            "visibility": "owner-only",
            "semantics": [{"key": "tms:p3_experiment", "value": "true"}],
        }
        counter.hit("POST upload_sets")
        async with s.post(f"{base}/api/upload_sets", json=body) as r:
            text = await r.text()
            print("建立 UploadSet:", r.status, text[:300])
            if r.status not in (200, 201):
                sys.exit("建立失敗，停止")
            us = json.loads(text)
        us_id = us["id"]
        STATE_FILE.write_text(json.dumps({"upload_set_id": us_id, "keynames": keynames}), encoding="utf-8")

        # 2. 逐張上傳（並發 1）
        ok = fail = 0
        for k in keynames:
            path = Path(Settings.IMAGE_BASE_PATH) / f"{k}.jpg"
            if not path.exists() or k not in gps:
                print("跳過（缺檔或缺 GPS）:", k)
                fail += 1
                continue
            lon, lat = gps[k]
            t = parse_keyname_time(k)
            with open(path, "rb") as fh:
                fd = aiohttp.FormData()
                fd.add_field("isBlurred", "true")
                fd.add_field("override_capture_time", t.isoformat())
                fd.add_field("override_latitude", str(lat))
                fd.add_field("override_longitude", str(lon))
                fd.add_field("semantics", json.dumps([{"key": "tms:test", "value": "p3"}]), content_type="application/json")
                fd.add_field("file", fh, filename=path.name, content_type="image/jpeg")
                counter.hit("POST upload_sets/files")
                async with s.post(f"{base}/api/upload_sets/{us_id}/files", data=fd) as r:
                    txt = await r.text()
                    if r.status in (200, 201, 202):
                        ok += 1
                    else:
                        fail += 1
                        print("上傳失敗:", k, r.status, txt[:200])
        print(f"上傳結果：成功 {ok}、失敗 {fail}")

        # 3. complete
        counter.hit("POST upload_sets/complete")
        async with s.post(f"{base}/api/upload_sets/{us_id}/complete") as r:
            print("complete:", r.status, (await r.text())[:300])

        # 4. 輪詢狀態（最多 2 分鐘）
        for _ in range(24):
            counter.hit("GET upload_sets/{id}")
            async with s.get(f"{base}/api/upload_sets/{us_id}") as r:
                info = await r.json()
            if info.get("completed") and info.get("dispatched"):
                break
            await asyncio.sleep(5)
        print("UploadSet 最終狀態:", json.dumps(info, ensure_ascii=False)[:1500])
    print("請求次數:", counter.calls, "合計", sum(counter.calls.values()))


async def status() -> None:
    st = json.loads(STATE_FILE.read_text(encoding="utf-8"))
    base = Settings.TMS_GEOVISIO_URL.rstrip("/")
    async with aiohttp.ClientSession(headers=_headers()) as s:
        async with s.get(f"{base}/api/upload_sets/{st['upload_set_id']}") as r:
            print(r.status, (await r.text())[:2000])
        async with s.get(f"{base}/api/upload_sets/{st['upload_set_id']}/files") as r:
            print("files:", r.status, (await r.text())[:2000])


async def cleanup() -> None:
    st = json.loads(STATE_FILE.read_text(encoding="utf-8"))
    base = Settings.TMS_GEOVISIO_URL.rstrip("/")
    async with aiohttp.ClientSession(headers=_headers()) as s:
        async with s.delete(f"{base}/api/upload_sets/{st['upload_set_id']}") as r:
            print("DELETE upload_set:", r.status, (await r.text())[:300])
    print("請用唯讀 SQL 對帳筆數（pictures/sequences/upload_sets）")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("run")
    p.add_argument("--count", type=int, default=20)
    sub.add_parser("status")
    sub.add_parser("cleanup")
    a = ap.parse_args()
    if a.cmd == "run":
        asyncio.run(run(min(a.count, 20)))
    elif a.cmd == "status":
        asyncio.run(status())
    else:
        asyncio.run(cleanup())
