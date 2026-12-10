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
from scripts.p3_tools import _keynames
from src.optimization.duplicate_checker import parse_keyname_time
from src.models.schema import StandardAnnotation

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


def _load_speeds(keynames: list[str]) -> dict[str, str]:
    """從 CSV 讀每張照片的 speed，供 --full-semantics 使用。"""
    import csv

    want = set(keynames)
    out: dict[str, str] = {}
    with open(CSV_FILE, encoding="utf-8-sig", newline="") as f:
        for row in csv.DictReader(f):
            k = row.get("KeyName")
            if k in want and k not in out:
                out[k] = str(row.get("speed", "")).strip()
    return out


def _backup_semantics(path: str) -> tuple[list[dict], dict[str, list[dict]]]:
    """從 p3_tools backup 的檔案取出原本的序列 semantics 與各照片 semantics。"""
    bk = json.loads(Path(path).read_text(encoding="utf-8"))
    seq = [{"key": x["key"], "value": x["value"]} for x in bk["related"]["sequences_semantics.sequence_id"]]
    fn_by_id = {p["id"]: p["metadata"]["originalFileName"][:-4] for p in bk["pictures"]}
    per: dict[str, list[dict]] = {}
    for x in bk["related"]["pictures_semantics.picture_id"]:
        per.setdefault(fn_by_id[x["picture_id"]], []).append({"key": x["key"], "value": x["value"]})
    return seq, per


def _seq_semantics(keynames: list[str]) -> list[dict]:
    """序列層級 semantics，欄位與值比照 legacy 寫入的五項。"""
    d = parse_keyname_time(keynames[0]).date().isoformat()
    return [
        {"key": "capture_date", "value": d},
        {"key": "project", "value": Settings.PROJECT_NAME},
        {"key": "sequence_id", "value": "0"},
        {"key": "subproject", "value": CSV_FILE.stem},
        {"key": "transport", "value": Settings.VEHICLE_TYPE.lower()},
    ]


async def run(count: int, full: bool = False, backup: str | None = None, with_annotation: bool = False) -> None:
    if STATE_FILE.exists():
        sys.exit(f"{STATE_FILE} 已存在，請先 cleanup 或確認後手動刪除")
    base = Settings.TMS_GEOVISIO_URL.rstrip("/")
    if not base.endswith(":3000"):
        sys.exit(f"目標不是預期的正式 api-gunicorn(:3000)：{base}")

    keynames = _keynames()[:count]
    gps = _load_gps(keynames)
    speeds = _load_speeds(keynames)
    bk_seq, bk_file = _backup_semantics(backup) if backup else (None, {})
    full = full or bool(backup)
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
            "semantics": (bk_seq if bk_seq is not None else _seq_semantics(keynames)) if full else [{"key": "tms:p3_experiment", "value": "true"}],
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
        for idx, k in enumerate(keynames):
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
                tags = bk_file.get(k) or [{"key": "keyname", "value": k}, {"key": "speed", "value": speeds.get(k, "")}] if full else [{"key": "tms:test", "value": "p3"}]
                fd.add_field("semantics", json.dumps([t for t in tags if t["value"] != ""]), content_type="application/json")
                if with_annotation and idx == 0:
                    ann = StandardAnnotation(
                        label_key="osm|traffic_sign",
                        label_value="test_sign",
                        shape_px=[100, 200, 300, 400],
                        confidence=0.95,
                        model_name="test_model_v1",
                    )
                    fd.add_field("annotations", json.dumps([ann.to_api_payload()]), content_type="application/json")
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


async def _post_file(s, base, us_id, k, gps) -> tuple[int, str]:
    """上傳單張照片到 UploadSet，回傳 (狀態碼, 回應文字)。"""
    path = Path(Settings.IMAGE_BASE_PATH) / f"{k}.jpg"
    lon, lat = gps[k]
    with open(path, "rb") as fh:
        fd = aiohttp.FormData()
        fd.add_field("isBlurred", "true")
        fd.add_field("override_capture_time", parse_keyname_time(k).isoformat())
        fd.add_field("override_latitude", str(lat))
        fd.add_field("override_longitude", str(lon))
        fd.add_field("file", fh, filename=path.name, content_type="image/jpeg")
        async with s.post(f"{base}/api/upload_sets/{us_id}/files", data=fd) as r:
            return r.status, (await r.text())[:300]


async def b_partial(count: int, send: int) -> None:
    """實驗 B 步驟 1：建立 UploadSet，只傳前 send 張，不 complete，模擬中斷。"""
    if STATE_FILE.exists():
        sys.exit(f"{STATE_FILE} 已存在，請先 cleanup 並刪除狀態檔")
    base = Settings.TMS_GEOVISIO_URL.rstrip("/")
    if not base.endswith(":3000"):
        sys.exit(f"目標不是預期的正式 api-gunicorn(:3000)：{base}")
    keynames = _keynames()[:count]
    gps = _load_gps(keynames)
    async with aiohttp.ClientSession(headers=_headers()) as s:
        body = {
            "title": f"{TITLE_PREFIX}_B {time.strftime('%Y%m%d-%H%M%S')}",
            "estimated_nb_files": len(keynames),
            "no_split": True, "no_deduplication": True,
            "relative_heading": 0, "visibility": "owner-only",
        }
        async with s.post(f"{base}/api/upload_sets", json=body) as r:
            us = await r.json()
            print("建立 UploadSet:", r.status)
        us_id = us["id"]
        STATE_FILE.write_text(json.dumps({"upload_set_id": us_id, "keynames": keynames}), encoding="utf-8")
        for k in keynames[:send]:
            print("傳", k[:20], *(await _post_file(s, base, us_id, k, gps))[:1])
        async with s.get(f"{base}/api/upload_sets/{us_id}/files") as r:
            files = (await r.json()).get("files", [])
        print(f"中斷點：已傳 {send} 張，伺服器記錄 {len(files)} 張")


async def b_resume() -> None:
    """實驗 B 步驟 2：以伺服器端清單接續補傳、重傳測試、重複 complete。"""
    st = json.loads(STATE_FILE.read_text(encoding="utf-8"))
    us_id, keynames = st["upload_set_id"], st["keynames"]
    base = Settings.TMS_GEOVISIO_URL.rstrip("/")
    gps = _load_gps(keynames)
    async with aiohttp.ClientSession(headers=_headers()) as s:
        async with s.get(f"{base}/api/upload_sets/{us_id}/files") as r:
            got = {f["file_name"] for f in (await r.json()).get("files", [])}
        missing = [k for k in keynames if f"{k}.jpg" not in got]
        print(f"伺服器已有 {len(got)} 張，需補傳 {len(missing)} 張")
        for k in missing:
            print("補傳", k[:20], (await _post_file(s, base, us_id, k, gps))[0])
        # 重傳一張已收的檔案，記錄行為
        print("重傳已收檔案:", await _post_file(s, base, us_id, keynames[0], gps))
        # complete 兩次，記錄行為
        for i in (1, 2):
            async with s.post(f"{base}/api/upload_sets/{us_id}/complete") as r:
                print(f"complete 第{i}次:", r.status, (await r.text())[:120])
        for _ in range(24):
            async with s.get(f"{base}/api/upload_sets/{us_id}") as r:
                info = await r.json()
            if info.get("completed") and info.get("dispatched") and info.get("ready"):
                break
            await asyncio.sleep(5)
        print("最終: nb_items", info.get("nb_items"), "items_status", info.get("items_status"),
              "序列數", len(info.get("associated_collections", [])),
              "序列ID", [c["id"] for c in info.get("associated_collections", [])])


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
    p.add_argument("--backup", help="p3_tools backup 產生的檔案；帶入原本的序列與照片 semantics")
    p.add_argument("--full-semantics", action="store_true", help="帶 keyname/speed 與序列 semantics，與 legacy 對齊")
    p.add_argument("--with-annotation", action="store_true", help="只對第一張照片帶 1 個合成辨識框")
    sub.add_parser("status")
    sub.add_parser("cleanup")
    bp = sub.add_parser("b-partial")
    bp.add_argument("--count", type=int, default=9)
    bp.add_argument("--send", type=int, default=5)
    sub.add_parser("b-resume")
    a = ap.parse_args()
    if a.cmd == "run":
        asyncio.run(run(min(a.count, 100), a.full_semantics, a.backup, a.with_annotation))
    elif a.cmd == "b-partial":
        asyncio.run(b_partial(min(a.count, 100), a.send))
    elif a.cmd == "b-resume":
        asyncio.run(b_resume())
    elif a.cmd == "status":
        asyncio.run(status())
    else:
        asyncio.run(cleanup())
