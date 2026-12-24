"""
360 全景序列驗證工具：把伺服器上的序列與上傳用的標準 JSONL 逐張比對

為什麼需要：上傳完成後，要確認伺服器上的照片真的都在、都處理好、都被認成 360、方位角與辨識框沒有走樣。
這取代先前放在工作資料夾、未納入專案的驗證腳本（依 docs/guides/360影像上傳操作手冊.md 第四節 5 的規格重寫）。

檢查項目：
    1. 張數：伺服器照片數等於 JSONL 筆數，且無缺漏、無多出的照片
    2. 狀態：每張 geovisio:status = ready
    3. 360：pers:interior_orientation.field_of_view = 360，尺寸 7680x3840
    4. 方位角：view:azimuth 與 JSONL 的 heading 圓周差 <= --heading-tol（預設 1 度）
    5. 辨識框：每張照片的辨識框數與 JSONL 的 annotations 筆數一致
    6. 圖磚：隨機抽 --tile-sample 張，GET /api/pictures/{id}/tiled/0_0.jpg 回 200

安全：全程只發 GET，不寫任何資料；token 取自 Settings（.env），不會印出或寫進報告。
網址同樣取自 Settings，執行時會印出，請確認指向要驗證的環境。
全部通過結束碼為 0，有任何項目失敗為 1，無法執行（讀檔失敗等）為 2。

用法：
    python -m src.tools.verify_pano_sequence --collection-id <序列 ID> --jsonl <records.jsonl> \\
        [--heading-tol 1.0] [--tile-sample 20] [--report <輸出 JSON>]
"""

from __future__ import annotations

import argparse
import asyncio
import json
import random
import sys
from collections import Counter
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List, Optional

import aiohttp

from src.config.app_config import AppConfig

EXPECTED_FOV = 360
EXPECTED_SIZE = [7680, 3840]
PAGE_LIMIT = 1000
MAX_PAGES = 50  # 防止分頁連結循環；1000 張一頁，50 頁足以涵蓋單一序列
SAMPLE_LIMIT = 10  # 報告中每類問題最多列出幾筆

GetJson = Callable[[str], Awaitable[Dict[str, Any]]]


def heading_diff(a: float, b: float) -> float:
    """兩個方位角（度）的圓周差，範圍 0～180。例如 359 與 1 相差 2 度。"""
    d = abs(a - b) % 360.0
    return min(d, 360.0 - d)


def load_expected(path: Path) -> Dict[str, Dict[str, Any]]:
    """讀標準 JSONL，回傳 {keyname: {heading, annotations}}。重複的 keyname 視為資料錯誤。"""
    expected: Dict[str, Dict[str, Any]] = {}
    with open(path, encoding="utf-8") as f:
        for n, line in enumerate(f, start=1):
            line = line.strip()
            if not line:
                continue
            rec = json.loads(line)
            key = rec["keyname"]
            if key in expected:
                raise ValueError(f"{path} 第 {n} 行的 keyname 重複: {key}")
            expected[key] = {
                "heading": rec.get("heading"),
                "annotations": len(rec.get("annotations") or []),
            }
    return expected


async def fetch_all_items(get_json: GetJson, first_url: str) -> List[Dict[str, Any]]:
    """沿著 rel=next 連結取回序列內全部照片；分頁連結重複或超過上限時拋出例外，不靜默截斷。"""
    items: List[Dict[str, Any]] = []
    seen = set()
    url: Optional[str] = first_url
    for _ in range(MAX_PAGES):
        if url is None:
            return items
        if url in seen:
            raise RuntimeError(f"分頁連結重複，可能是伺服器回應異常: {url}")
        seen.add(url)
        page = await get_json(url)
        items.extend(page.get("features") or [])
        url = next((l.get("href") for l in page.get("links", []) if l.get("rel") == "next"), None)
    if url is not None:
        raise RuntimeError(f"分頁超過 {MAX_PAGES} 頁仍未結束，結果可能不完整")
    return items


def check_items(
    expected: Dict[str, Dict[str, Any]],
    items: List[Dict[str, Any]],
    heading_tol: float,
) -> Dict[str, Any]:
    """比對伺服器照片與 JSONL，回傳各項檢查的結果。每個 problems 欄位是 {問題: [keyname, ...]}。"""
    problems: Dict[str, List[str]] = {
        "not_ready": [], "not_360": [], "wrong_size": [], "heading_mismatch": [],
        "annotation_mismatch": [], "unmapped_items": [],
    }
    server: Dict[str, Dict[str, Any]] = {}
    duplicates: List[str] = []
    for it in items:
        props = it.get("properties") or {}
        name = props.get("original_file:name")
        if not name:
            problems["unmapped_items"].append(str(it.get("id")))
            continue
        key = name[:-4] if name.lower().endswith(".jpg") else name
        if key in server:
            duplicates.append(key)
        server[key] = {"id": it.get("id"), "props": props}

    missing = sorted(set(expected) - set(server))
    extra = sorted(set(server) - set(expected))

    for key in sorted(set(expected) & set(server)):
        props = server[key]["props"]
        exp = expected[key]
        if props.get("geovisio:status") != "ready":
            problems["not_ready"].append(key)
        io = props.get("pers:interior_orientation") or {}
        if io.get("field_of_view") != EXPECTED_FOV:
            problems["not_360"].append(key)
        if list(io.get("sensor_array_dimensions") or []) != EXPECTED_SIZE:
            problems["wrong_size"].append(key)
        if exp["heading"] is not None:
            az = props.get("view:azimuth")
            if not isinstance(az, (int, float)) or heading_diff(float(az), float(exp["heading"])) > heading_tol:
                problems["heading_mismatch"].append(key)
        if len(props.get("annotations") or []) != exp["annotations"]:
            problems["annotation_mismatch"].append(key)

    return {
        "expected_count": len(expected),
        "server_count": len(items),
        "missing": missing,
        "extra": extra,
        "duplicates": sorted(set(duplicates)),
        "problems": problems,
        "ids": {k: v["id"] for k, v in server.items()},
    }


async def probe_tiles(
    session: aiohttp.ClientSession, base: str, headers: Dict[str, str],
    picture_ids: List[str], concurrency: int,
) -> Dict[str, int]:
    """對抽樣照片 GET 0_0 圖磚，回傳 {picture_id: HTTP 狀態碼}；連線錯誤記為 0。"""
    sem = asyncio.Semaphore(concurrency)
    result: Dict[str, int] = {}

    async def one(pid: str) -> None:
        async with sem:
            try:
                async with session.get(f"{base}/api/pictures/{pid}/tiled/0_0.jpg", headers=headers) as r:
                    await r.read()
                    result[pid] = r.status
            except (aiohttp.ClientError, asyncio.TimeoutError):
                result[pid] = 0

    await asyncio.gather(*(one(p) for p in picture_ids))
    return result


def summarize(result: Dict[str, Any], tiles: Dict[str, int], server_stats_count: Optional[int]) -> Dict[str, Any]:
    """整理成報告。passed 為真代表所有檢查都通過。"""
    p = result["problems"]
    bad_tiles = {k: v for k, v in tiles.items() if v != 200}
    checks = {
        "count_matches": result["expected_count"] == result["server_count"] and not result["missing"] and not result["extra"],
        "no_duplicates": not result["duplicates"],
        "all_ready": not p["not_ready"],
        "all_360": not p["not_360"],
        "size_7680x3840": not p["wrong_size"],
        "heading_within_tol": not p["heading_mismatch"],
        "annotation_counts_match": not p["annotation_mismatch"],
        "no_unmapped_items": not p["unmapped_items"],
        "tiles_ok": not bad_tiles,
    }
    return {
        "passed": all(checks.values()),
        "checks": checks,
        "expected_count": result["expected_count"],
        "server_count": result["server_count"],
        "collection_stats_items": server_stats_count,
        "tiles_checked": len(tiles),
        "samples": {
            "missing": result["missing"][:SAMPLE_LIMIT],
            "extra": result["extra"][:SAMPLE_LIMIT],
            "duplicates": result["duplicates"][:SAMPLE_LIMIT],
            **{k: v[:SAMPLE_LIMIT] for k, v in p.items() if v},
            **({"bad_tiles": dict(list(bad_tiles.items())[:SAMPLE_LIMIT])} if bad_tiles else {}),
        },
        "problem_counts": {
            "missing": len(result["missing"]), "extra": len(result["extra"]),
            **{k: len(v) for k, v in p.items()},
            "bad_tiles": len(bad_tiles),
        },
    }


async def run(args: argparse.Namespace, config: Optional[AppConfig] = None) -> int:
    cfg = config or AppConfig.default()
    try:
        expected = load_expected(Path(args.jsonl))
    except (OSError, ValueError, KeyError, json.JSONDecodeError) as exc:
        print(f"讀取 JSONL 失敗: {exc}", file=sys.stderr)
        return 2

    base = cfg.environment.geovisio_url.rstrip("/")
    print(f"驗證目標：{base}（序列 {args.collection_id}）；JSONL {len(expected)} 筆")
    headers = (
        {"Authorization": f"Bearer {cfg.environment.api_token}"}
        if cfg.environment.enable_auth and cfg.environment.api_token
        else {}
    )
    timeout = aiohttp.ClientTimeout(total=120)
    async with aiohttp.ClientSession(timeout=timeout) as session:

        async def get_json(url: str) -> Dict[str, Any]:
            async with session.get(url, headers=headers) as r:
                if r.status != 200:
                    raise RuntimeError(f"GET {url} 回應 HTTP {r.status}")
                return await r.json()

        try:
            collection = await get_json(f"{base}/api/collections/{args.collection_id}")
            items = await fetch_all_items(
                get_json, f"{base}/api/collections/{args.collection_id}/items?limit={PAGE_LIMIT}"
            )
        except (RuntimeError, aiohttp.ClientError, asyncio.TimeoutError) as exc:
            print(f"查詢伺服器失敗: {exc}", file=sys.stderr)
            return 2

        result = check_items(expected, items, args.heading_tol)
        ids = sorted(str(v) for v in result["ids"].values() if v)
        sample = random.Random(args.seed).sample(ids, min(args.tile_sample, len(ids)))
        tiles = await probe_tiles(session, base, headers, sample, args.concurrency)

    stats = (collection.get("stats:items") or {}).get("count")
    report = summarize(result, tiles, stats)
    report["collection_id"] = args.collection_id

    for name, ok in report["checks"].items():
        print(f"  {'通過' if ok else '失敗'}  {name}")
    print(f"伺服器 {report['server_count']} 張／JSONL {report['expected_count']} 筆；圖磚抽查 {report['tiles_checked']} 張")
    if not report["passed"]:
        print("問題數量：" + "、".join(f"{k}={v}" for k, v in report["problem_counts"].items() if v))
        for k, v in report["samples"].items():
            print(f"  {k}: {v}")
    print("驗證結果：" + ("全部通過" if report["passed"] else "有項目失敗"))

    if args.report:
        Path(args.report).write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return 0 if report["passed"] else 1


def main(config: Optional[AppConfig] = None) -> int:
    ap = argparse.ArgumentParser(description="360 全景序列驗證工具（只發 GET）")
    ap.add_argument("--collection-id", required=True, help="伺服器上的序列 ID")
    ap.add_argument("--jsonl", required=True, help="上傳用的標準 JSONL（含 keyname、heading、annotations）")
    ap.add_argument("--heading-tol", type=float, default=1.0, help="方位角容許圓周差（度），預設 1")
    ap.add_argument("--tile-sample", type=int, default=20, help="圖磚抽查張數，預設 20；0 表示不抽查")
    ap.add_argument("--seed", type=int, default=42, help="圖磚抽樣的亂數種子")
    ap.add_argument("--concurrency", type=int, default=2, help="圖磚查詢並發數，預設 2")
    ap.add_argument("--report", help="另存 JSON 報告的路徑")
    return asyncio.run(run(ap.parse_args(), config=config))


if __name__ == "__main__":
    sys.exit(main())
