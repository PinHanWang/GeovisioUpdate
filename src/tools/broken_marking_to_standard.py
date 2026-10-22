"""
破損標線辨識結果轉換工具：匯出 JSON → 標準格式 JSONL

把「破損標線」資料庫匯出的 JSON（每列一個辨識框），轉成 `StandardSchemaAdapter` 能讀的標準 JSONL
（每行一張照片、含該照片所有辨識框），供回填模式寫入 GeoVisio 的既有照片。

匯出欄位 → 標準格式
    SignPhotoPath  取檔名（去掉 .jpg）→ keyname，用來比對 GeoVisio 的 originalFileName
    xc, yc, w, h   0~1 正規化外框 → bbox_norm（寫入時才用資料庫的實際寬高換算）
    MarkingName    標線類別 → label_value（label_key 固定為 marking_type）
    FacilityID     設施編號 → extra_semantics: facility_id（可追溯，全部唯一）
    Case           案號     → extra_semantics: case_no
    LastUpdateTime 與檔名時間一致、無時區；改取自檔名並補 +08:00 → capture_time
    geometry       POINT(經度 緯度) 是「設施位置」不是相機位置 → 只為通過格式要求的 lon、lat，回填不會寫入

處理：
    - 同照片、同類別、同座標的重複外框只保留第一筆（GeoVisio 會把相同外框合併，不去重會混在一起）
    - 資料庫中找不到的照片略過並列入報告
    - 資料庫提供時，以該照片「實際所屬的 GeoVisio 序列」作為 sequence_id

安全：資料庫連線強制唯讀；資料庫位址必須用 --database-url 明確指定，不會預設讀取 .env。

用法：
    python -m src.tools.broken_marking_to_standard \\
        --input data/BrokenMarking.json --output data/broken_marking_standard.jsonl \\
        --database-url postgresql://gvs:密碼@主機:5446/geovisio
    （模型名稱預設為 TMS_TrafficLine_Broken，可用 --model-name 覆蓋）
"""

from __future__ import annotations

import argparse
import asyncio
import collections
import datetime
import json
import re
import sys
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

KEYNAME_RE = re.compile(r"(\d{17}_[A-Za-z0-9]+)\.jpg$", re.IGNORECASE)
KEYNAME_TIME_RE = re.compile(r"^(\d{4})(\d{2})(\d{2})(\d{2})(\d{2})(\d{2})(\d{3})_")
POINT_RE = re.compile(r"POINT\s*\(\s*(-?\d+(?:\.\d+)?)\s+(-?\d+(?:\.\d+)?)\s*\)", re.IGNORECASE)

# 這批資料的產出模型。來源匯出檔本身沒有模型欄位，由使用者指定（2026-10-22）。
# 寫入 GeoVisio 後會成為辨識框的 semantics：detection_model[marking_type=<類別>] = 模型名稱
DEFAULT_MODEL_NAME = "TMS_TrafficLine_Broken"

# 辨識框 semantics 的鍵名
LABEL_KEY = "marking_type"
FACILITY_KEY = "facility_id"
CASE_KEY = "case_no"

# 檔名時間為台北時間（與交工格式一致）
TAIPEI_OFFSET = "+08:00"


def extract_keyname(photo_path: Any) -> Optional[str]:
    """從 SignPhotoPath 取出 keyname（檔名去掉 .jpg）；無法擷取回傳 None"""
    m = KEYNAME_RE.search(str(photo_path or ""))
    return m.group(1) if m else None


def keyname_to_iso(keyname: str, tz_offset: str = TAIPEI_OFFSET) -> str:
    """`20260422103132809_XXXX` → `2026-04-22T10:31:32.809+08:00`；時間不合法拋出 ValueError"""
    m = KEYNAME_TIME_RE.match(keyname)
    if not m:
        raise ValueError(f"檔名不含合法時間: {keyname}")
    y, mo, d, h, mi, s, ms = (int(x) for x in m.groups())
    datetime.datetime(y, mo, d, h, mi, s)  # 驗證日期時間是否存在，不合法會拋 ValueError
    return f"{y:04d}-{mo:02d}-{d:02d}T{h:02d}:{mi:02d}:{s:02d}.{ms:03d}{tz_offset}"


def parse_point(geometry: Any) -> Optional[Tuple[float, float]]:
    """`POINT(經度 緯度)` → (經度, 緯度)；無法解析或超出範圍回傳 None"""
    m = POINT_RE.search(str(geometry or ""))
    if not m:
        return None
    lon, lat = float(m.group(1)), float(m.group(2))
    if not (-180.0 <= lon <= 180.0 and -90.0 <= lat <= 90.0):
        return None
    return lon, lat


def parse_bbox(row: Dict[str, Any]) -> Optional[Tuple[float, float, float, float]]:
    """讀取 xc, yc, w, h（字串）；任一無法解析、中心點不在 0~1、寬高不在 (0, 1] 回傳 None"""
    try:
        xc, yc, w, h = (float(row[k]) for k in ("xc", "yc", "w", "h"))
    except (KeyError, TypeError, ValueError):
        return None
    if not (0.0 <= xc <= 1.0 and 0.0 <= yc <= 1.0):
        return None
    if not (0.0 < w <= 1.0 and 0.0 < h <= 1.0):
        return None
    return xc, yc, w, h


def convert_rows(
    rows: List[Dict[str, Any]],
    model_name: Optional[str] = None,
    sequence_lookup: Optional[Callable[[List[str]], Dict[str, Optional[str]]]] = None,
) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """
    將匯出列轉成標準 JSONL 的記錄清單，並回傳處理報告

    Args:
        rows: 匯出 JSON 的所有列
        model_name: 模型名稱與版本（例如 `YOLOv11/1.0`）。None 表示來源沒有模型資訊，辨識框不帶模型溯源欄位
        sequence_lookup: 傳入 keyname 清單，回傳 `{keyname: GeoVisio 序列 ID}`。
            提供時：不在其中的照片略過並列入報告，並以序列 ID 作為 sequence_id；
            不提供時：不輸出 sequence_id，由標準 Adapter 依時間與距離自動分組

    Returns:
        `(records, report)`，records 依拍攝時間與 keyname 排序（確定性）
    """
    invalid: List[Dict[str, Any]] = []
    duplicates: List[Dict[str, str]] = []
    seen: Dict[Tuple[Any, ...], str] = {}
    photos: Dict[str, Dict[str, Any]] = {}

    for idx, row in enumerate(rows):
        facility_id = str(row.get("FacilityID") or "").strip()
        ref = {"index": idx, "facility_id": facility_id}

        keyname = extract_keyname(row.get("SignPhotoPath"))
        if keyname is None:
            invalid.append({**ref, "reason": "SignPhotoPath 無法擷取 KeyName"})
            continue
        try:
            capture_time = keyname_to_iso(keyname)
        except ValueError as e:
            invalid.append({**ref, "reason": str(e)})
            continue
        bbox = parse_bbox(row)
        if bbox is None:
            invalid.append({**ref, "reason": "xc/yc/w/h 無法解析或超出範圍"})
            continue
        label = str(row.get("MarkingName") or "").strip()
        if not label:
            invalid.append({**ref, "reason": "MarkingName 為空"})
            continue

        dedup_key = (keyname, label, tuple(round(v, 4) for v in bbox))
        if dedup_key in seen:
            duplicates.append({"keyname": keyname, "facility_id": facility_id, "kept_facility_id": seen[dedup_key]})
            continue
        seen[dedup_key] = facility_id

        point = parse_point(row.get("geometry"))
        photo = photos.setdefault(keyname, {"capture_time": capture_time, "point": None, "annotations": []})
        if photo["point"] is None and point is not None:
            photo["point"] = point

        extra: List[Dict[str, str]] = []
        if facility_id:
            extra.append({"key": FACILITY_KEY, "value": facility_id})
        case_no = str(row.get("Case") or "").strip()
        if case_no:
            extra.append({"key": CASE_KEY, "value": case_no})

        annotation: Dict[str, Any] = {
            "bbox_norm": [bbox[0], bbox[1], bbox[2], bbox[3]],
            "label_key": LABEL_KEY,
            "label_value": label,
        }
        if model_name:
            annotation["model_name"] = model_name
        if extra:
            annotation["extra_semantics"] = extra
        photo["annotations"].append(annotation)

    unique_photos = len(photos)
    labels = collections.Counter(a["label_value"] for p in photos.values() for a in p["annotations"])

    # 沒有任何有效位置的照片無法通過標準格式的必填欄位檢查
    no_point = [k for k, p in photos.items() if p["point"] is None]
    for k in no_point:
        invalid.append({"index": None, "facility_id": "", "reason": f"照片 {k} 沒有任何可解析的 geometry"})
        del photos[k]

    not_found: List[str] = []
    no_sequence: List[str] = []
    sequence_ids: Dict[str, str] = {}
    dropped_annotations = 0
    if sequence_lookup is not None:
        mapping = sequence_lookup(list(photos))
        for k in list(photos):
            if k not in mapping:
                not_found.append(k)
            elif not mapping[k]:
                no_sequence.append(k)
            else:
                sequence_ids[k] = str(mapping[k])
                continue
            dropped_annotations += len(photos[k]["annotations"])
            del photos[k]

    records: List[Dict[str, Any]] = []
    for keyname, photo in photos.items():
        lon, lat = photo["point"]
        rec: Dict[str, Any] = {
            "keyname": keyname,
            "capture_time": photo["capture_time"],
            "lon": lon,
            "lat": lat,
        }
        if keyname in sequence_ids:
            rec["sequence_id"] = sequence_ids[keyname]
        rec["annotations"] = photo["annotations"]
        records.append(rec)
    records.sort(key=lambda r: (r["capture_time"], r["keyname"]))

    report: Dict[str, Any] = {
        "input_rows": len(rows),
        "invalid_rows": invalid,
        "duplicate_boxes_dropped": duplicates,
        "unique_photos_in_input": unique_photos,
        "photos_not_in_geovisio": sorted(not_found),
        "photos_without_sequence": sorted(no_sequence),
        "annotations_dropped_for_missing_photos": dropped_annotations,
        "output_photos": len(records),
        "output_annotations": sum(len(r["annotations"]) for r in records),
        "output_sequences": len(set(sequence_ids.values())),
        "model_name": model_name,
        "model_name_missing": not bool(model_name),
        "sequence_lookup_used": sequence_lookup is not None,
        "label_counts": dict(labels.most_common()),
    }
    return records, report


async def lookup_sequences(database_url: str, keynames: List[str], chunk_size: int = 5000) -> Dict[str, Optional[str]]:
    """以「唯讀」連線，查每張照片在 GeoVisio 所屬的序列 ID；找不到的照片不會出現在回傳結果中"""
    import asyncpg

    conn = await asyncpg.connect(
        database_url,
        timeout=15,
        server_settings={"default_transaction_read_only": "on"},
    )
    result: Dict[str, Optional[str]] = {}
    try:
        for i in range(0, len(keynames), chunk_size):
            chunk = [f"{k}.jpg" for k in keynames[i:i + chunk_size]]
            rows = await conn.fetch(
                """SELECT p.metadata->>'originalFileName' AS fn, sp.seq_id::text AS sid
                   FROM pictures p LEFT JOIN sequences_pictures sp ON sp.pic_id = p.id
                   WHERE p.metadata->>'originalFileName' = ANY($1::text[])""",
                chunk,
            )
            for r in rows:
                result[r["fn"][:-4]] = r["sid"]
    finally:
        await conn.close()
    return result


def _redact(url: str) -> str:
    """顯示用：只保留主機與連接埠，不顯示帳號密碼"""
    m = re.search(r"@([^/]+)/", url)
    return m.group(1) if m else "(未顯示)"


def parse_args(argv=None):
    p = argparse.ArgumentParser(description="破損標線辨識結果 JSON → 標準格式 JSONL")
    p.add_argument("--input", required=True, help="匯出的 JSON 檔（最外層為陣列）")
    p.add_argument("--output", required=True, help="輸出的標準格式 JSONL 檔")
    p.add_argument("--report", help="處理報告 JSON 檔（預設為輸出檔名加 .report.json）")
    p.add_argument("--database-url", help="GeoVisio 資料庫位址（唯讀查詢序列；必須明確指定，不會讀 .env）")
    p.add_argument(
        "--model-name",
        default=DEFAULT_MODEL_NAME,
        help=f"模型名稱（預設 {DEFAULT_MODEL_NAME}）。指定空字串則辨識框不帶模型溯源欄位",
    )
    return p.parse_args(argv)


def main(argv=None) -> int:
    args = parse_args(argv)
    in_path = Path(args.input)
    rows = json.loads(in_path.read_text(encoding="utf-8"))
    if not isinstance(rows, list):
        print("錯誤: 輸入檔最外層必須是陣列", file=sys.stderr)
        return 2

    lookup = None
    if args.database_url:
        print(f"唯讀查詢 GeoVisio 序列: {_redact(args.database_url)}")
        lookup = lambda names: asyncio.run(lookup_sequences(args.database_url, names))  # noqa: E731
    else:
        print("警告: 未指定 --database-url，輸出不含 sequence_id，也不會過濾 GeoVisio 中不存在的照片")
    model_name = (args.model_name or "").strip() or None
    if model_name is None:
        print("警告: --model-name 為空，辨識框將沒有模型溯源欄位（detection_model）")
    else:
        print(f"模型名稱: {model_name}")

    records, report = convert_rows(rows, model_name=model_name, sequence_lookup=lookup)

    out_path = Path(args.output)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("w", encoding="utf-8", newline="\n") as f:
        for rec in records:
            f.write(json.dumps(rec, ensure_ascii=False, separators=(",", ":")) + "\n")

    report_path = Path(args.report) if args.report else out_path.with_suffix(out_path.suffix + ".report.json")
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    print(f"輸入 {report['input_rows']:,} 列 → 輸出 {report['output_photos']:,} 張照片、{report['output_annotations']:,} 個辨識框"
          f"、{report['output_sequences']:,} 個序列")
    print(f"  無效列 {len(report['invalid_rows']):,} | 重複外框已去除 {len(report['duplicate_boxes_dropped']):,}"
          f" | GeoVisio 找不到的照片 {len(report['photos_not_in_geovisio']):,}")
    print(f"輸出: {out_path}\n報告: {report_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
