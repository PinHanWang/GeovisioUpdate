"""
破損標線辨識結果轉換工具：匯出 JSON → 標準格式 JSONL

把「破損標線」資料庫匯出的 JSON（每列一個辨識框），轉成 `StandardSchemaAdapter` 能讀的標準 JSONL
（每行一張照片、含該照片所有辨識框），供回填模式寫入 GeoVisio 的既有照片。

匯出欄位 → 標準格式
    SignPhotoPath  取檔名（去掉 .jpg）→ keyname，用來比對 GeoVisio 的 originalFileName
    xc, yc, w, h   0~1 正規化外框 → bbox_norm（寫入時才用資料庫的實際寬高換算）
    MarkingName    類別。括號後綴「(破損)」「(未破損)」拆成破損狀態（寫入為「破損」「良好」），類別本身不含後綴
                   → label_value（label_key 固定為 marking_type）
    （破損狀態）   括號後綴；沒有後綴的類別（標線）套用 --default-condition（預設「破損」）
                   → extra_semantics: condition
    FacilityID     設施編號 → extra_semantics: facility_id（可追溯，全部唯一）
    Case           案號 → 轉成「YYYY年第N分案」，預設寫在「照片層級」的 case_no（同一個 key 可有多個值）
                   7 碼（如 2026001）自帶年份；短碼（如 1）套用 --short-case-year（預設 2025）
    LastUpdateTime 與檔名時間一致、無時區；改取自檔名並補 +08:00 → capture_time
    geometry       POINT(經度 緯度) 是「設施位置」不是相機位置 → 只為通過格式要求的 lon、lat，回填不會寫入

模型名稱（來源檔沒有，由使用者指定）：
    預設 TMS_TrafficLine_Broken；交通桿改用 TMS_RoadAssets。可用 --model-name、--model-override 覆蓋。

處理：
    - 指定案號的列直接排除（預設排除 2026000）
    - 同照片、同類別、同破損狀態、同座標的重複外框只保留第一筆（GeoVisio 會把相同外框合併，不去重會混在一起）
    - 資料庫中找不到的照片略過並列入報告
    - 資料庫提供時，以該照片「實際所屬的 GeoVisio 序列」作為 sequence_id

安全：資料庫連線強制唯讀；資料庫位址必須用 --database-url 明確指定，不會預設讀取 .env。

用法：
    python -m src.tools.broken_marking_to_standard \\
        --input data/BrokenMarking.json --output data/broken_marking_standard.jsonl \\
        --database-url postgresql://gvs:密碼@主機:5446/geovisio
"""

from __future__ import annotations

import argparse
import asyncio
import collections
import datetime
import json
import math
import re
import sys
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

KEYNAME_RE = re.compile(r"(\d{17}_[A-Za-z0-9]+)\.jpg$", re.IGNORECASE)
KEYNAME_TIME_RE = re.compile(r"^(\d{4})(\d{2})(\d{2})(\d{2})(\d{2})(\d{2})(\d{3})_")
POINT_RE = re.compile(r"POINT\s*\(\s*(-?\d+(?:\.\d+)?)\s+(-?\d+(?:\.\d+)?)\s*\)", re.IGNORECASE)
CONDITION_SUFFIX_RE = re.compile(r"^(.*?)\s*[\(（](未破損|破損)[\)）]\s*$")
CASE_SEVEN_DIGIT_RE = re.compile(r"^(20\d{2})(\d{3})$")
CASE_SHORT_RE = re.compile(r"^\d{1,2}$")

# 這批資料的產出模型。來源匯出檔本身沒有模型欄位，由使用者指定（2026-10-22）。
# 寫入 GeoVisio 後會成為辨識框的 semantics：detection_model[marking_type=<類別>] = 模型名稱
DEFAULT_MODEL_NAME = "TMS_TrafficLine_Broken"
ROAD_ASSETS_MODEL_NAME = "TMS_RoadAssets"
# 依類別覆蓋模型：交通桿不是標線，使用道路資產模型
DEFAULT_MODEL_BY_CATEGORY: Dict[str, str] = {"交通桿": ROAD_ASSETS_MODEL_NAME}

# 辨識框 semantics 的鍵名
LABEL_KEY = "marking_type"
FACILITY_KEY = "facility_id"
CONDITION_KEY = "condition"
CASE_KEY = "case_no"

# 破損狀態的值。來源交通桿的括號後綴是「(破損)」「(未破損)」，寫入時統一為「破損」「良好」（2026-10-22 使用者決定）
CONDITION_BROKEN = "破損"
CONDITION_INTACT = "良好"
# 來源括號後綴 → 寫入的值
SOURCE_SUFFIX_TO_CONDITION: Dict[str, str] = {"破損": CONDITION_BROKEN, "未破損": CONDITION_INTACT}

# 預設排除的案號（2026000 僅 1 筆，使用者決定排除）
DEFAULT_EXCLUDED_CASES: Tuple[str, ...] = ("2026000",)
# 短碼案號（1~6）的年份。短碼的拍攝日期全落在 2025 年，推論為 2025 年案號
DEFAULT_SHORT_CASE_YEAR = 2025
# 案號寫在哪一層：photo＝照片、annotation＝辨識框、both＝兩者
CASE_LEVELS = ("photo", "annotation", "both")

# 去重換算像素用的影像尺寸。正式庫副本 452,080 張照片全是 1920x1080；寫入端實際以資料庫尺寸換算
DEFAULT_IMAGE_SIZE = (1920, 1080)

# 檔名時間為台北時間（與交工格式一致）
TAIPEI_OFFSET = "+08:00"

_CN_DIGITS = "零一二三四五六七八九"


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


def box_pixel_key(
    bbox: Tuple[float, float, float, float], image_size: Optional[Tuple[int, int]]
) -> Tuple[Any, ...]:
    """
    去重用的外框鍵。有影像尺寸時，與寫入端 `StandardAnnotation.resolve_shape_px` 相同的
    四捨五入與邊界裁切換算成像素：換算後相同的框，GeoVisio 會合併成一個，必須在這裡先去重。
    沒有影像尺寸時退回正規化座標四捨五入到小數 4 位。
    """
    xc, yc, w, h = bbox
    if image_size is None:
        return tuple(round(v, 4) for v in bbox)
    width, height = image_size
    minx = max(0, min(width, int(round((xc - w / 2.0) * width))))
    miny = max(0, min(height, int(round((yc - h / 2.0) * height))))
    maxx = max(0, min(width, int(round((xc + w / 2.0) * width))))
    maxy = max(0, min(height, int(round((yc + h / 2.0) * height))))
    return minx, miny, maxx, maxy


def split_marking_name(name: Any) -> Tuple[str, Optional[str]]:
    """
    把 `交通桿(破損)` 拆成 (`交通桿`, `破損`)、`交通桿(未破損)` 拆成 (`交通桿`, `良好`)；
    沒有括號後綴時回傳 (原名稱, None)。半形與全形括號都支援。
    """
    text = str(name or "").strip()
    m = CONDITION_SUFFIX_RE.match(text)
    if not m:
        return text, None
    return m.group(1).strip(), SOURCE_SUFFIX_TO_CONDITION[m.group(2)]


def to_chinese_numeral(n: int) -> str:
    """1~99 → 中文數字：1→一、10→十、11→十一、20→二十、21→二十一"""
    if not 1 <= n <= 99:
        raise ValueError(f"僅支援 1~99: {n}")
    if n < 10:
        return _CN_DIGITS[n]
    tens, ones = divmod(n, 10)
    text = ("" if tens == 1 else _CN_DIGITS[tens]) + "十"
    return text + (_CN_DIGITS[ones] if ones else "")


def case_to_label(case: Any, short_case_year: int = DEFAULT_SHORT_CASE_YEAR) -> Optional[str]:
    """
    案號 → `YYYY年第N分案`
        `2026001` → `2026年第一分案`（7 碼自帶年份）
        `1`       → `{short_case_year}年第一分案`（短碼套用指定年份）
    無法辨識（含序號為 0）回傳 None。
    """
    text = str(case or "").strip()
    m = CASE_SEVEN_DIGIT_RE.match(text)
    if m:
        year, number = int(m.group(1)), int(m.group(2))
    elif CASE_SHORT_RE.match(text):
        year, number = short_case_year, int(text)
    else:
        return None
    if number == 0:
        return None
    return f"{year}年第{to_chinese_numeral(number)}分案"


def convert_rows(
    rows: List[Dict[str, Any]],
    model_name: Optional[str] = None,
    sequence_lookup: Optional[Callable[[List[str]], Dict[str, Optional[str]]]] = None,
    model_by_category: Optional[Dict[str, str]] = DEFAULT_MODEL_BY_CATEGORY,
    default_condition: Optional[str] = CONDITION_BROKEN,
    excluded_cases: Iterable[str] = DEFAULT_EXCLUDED_CASES,
    case_level: str = "photo",
    include_facility_id: bool = True,
    short_case_year: int = DEFAULT_SHORT_CASE_YEAR,
    image_size: Optional[Tuple[int, int]] = DEFAULT_IMAGE_SIZE,
) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """
    將匯出列轉成標準 JSONL 的記錄清單，並回傳處理報告

    Args:
        rows: 匯出 JSON 的所有列
        model_name: 預設模型名稱。None 表示沒有模型資訊，辨識框不帶 model_name（除非類別有覆蓋）
        sequence_lookup: 傳入 keyname 清單，回傳 `{keyname: GeoVisio 序列 ID}`。
            提供時：不在其中的照片略過並列入報告，並以序列 ID 作為 sequence_id；
            不提供時：不輸出 sequence_id，由標準 Adapter 依時間與距離自動分組
        model_by_category: 依類別覆蓋模型，例如 `{"交通桿": "TMS_RoadAssets"}`
        default_condition: 沒有括號後綴的類別（標線）的破損狀態。None 表示不寫 condition
        excluded_cases: 這些案號的列直接排除
        case_level: 案號寫在哪一層（photo／annotation／both）
        short_case_year: 短碼案號（1~99）所屬年份
        image_size: 去重換算像素用的影像尺寸 (寬, 高)。None 表示改用正規化座標四捨五入

    Returns:
        `(records, report)`，records 依拍攝時間與 keyname 排序（確定性）
    """
    if case_level not in CASE_LEVELS:
        raise ValueError(f"case_level 必須是 {CASE_LEVELS} 之一: {case_level}")
    excluded = {str(c).strip() for c in (excluded_cases or ())}
    overrides = dict(model_by_category or {})

    invalid: List[Dict[str, Any]] = []
    excluded_rows: List[Dict[str, Any]] = []
    duplicates: List[Dict[str, str]] = []
    unrecognized_cases: collections.Counter = collections.Counter()
    case_rows: collections.Counter = collections.Counter()
    case_labels: Dict[str, str] = {}
    seen: Dict[Tuple[Any, ...], str] = {}
    photos: Dict[str, Dict[str, Any]] = {}

    for idx, row in enumerate(rows):
        facility_id = str(row.get("FacilityID") or "").strip()
        ref = {"index": idx, "facility_id": facility_id}
        raw_case = str(row.get("Case") or "").strip()

        # 使用者指定要排除的案號：先於其他檢查，確保一定被記錄為「排除」
        if raw_case and raw_case in excluded:
            excluded_rows.append({"index": idx, "facility_id": facility_id, "case": raw_case})
            continue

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
        category, explicit_condition = split_marking_name(row.get("MarkingName"))
        if not category:
            invalid.append({**ref, "reason": "MarkingName 為空"})
            continue
        condition = explicit_condition or default_condition

        dedup_key = (keyname, category, condition, box_pixel_key(bbox, image_size))
        if dedup_key in seen:
            duplicates.append({"keyname": keyname, "facility_id": facility_id, "kept_facility_id": seen[dedup_key]})
            continue
        seen[dedup_key] = facility_id

        case_label: Optional[str] = None
        if raw_case:
            case_label = case_to_label(raw_case, short_case_year)
            if case_label is None:
                case_label = raw_case  # 無法辨識：保留原值並列入報告，不編造
                unrecognized_cases[raw_case] += 1
            case_labels[raw_case] = case_label
            case_rows[raw_case] += 1

        point = parse_point(row.get("geometry"))
        photo = photos.setdefault(
            keyname, {"capture_time": capture_time, "point": None, "annotations": [], "cases": set()}
        )
        if photo["point"] is None and point is not None:
            photo["point"] = point
        if case_label and case_level in ("photo", "both"):
            photo["cases"].add(case_label)

        extra: List[Dict[str, str]] = []
        if facility_id and include_facility_id:
            extra.append({"key": FACILITY_KEY, "value": facility_id})
        if condition:
            extra.append({"key": CONDITION_KEY, "value": condition})
        if case_label and case_level in ("annotation", "both"):
            extra.append({"key": CASE_KEY, "value": case_label})

        annotation: Dict[str, Any] = {
            "bbox_norm": [bbox[0], bbox[1], bbox[2], bbox[3]],
            "label_key": LABEL_KEY,
            "label_value": category,
        }
        model = overrides.get(category, model_name)
        if model:
            annotation["model_name"] = model
        if extra:
            annotation["extra_semantics"] = extra
        photo["annotations"].append(annotation)

    unique_photos = len(photos)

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
        if photo["cases"]:
            rec["semantics"] = [{"key": CASE_KEY, "value": c} for c in sorted(photo["cases"])]
        rec["annotations"] = photo["annotations"]
        records.append(rec)
    records.sort(key=lambda r: (r["capture_time"], r["keyname"]))

    out_annotations = [a for r in records for a in r["annotations"]]
    category_counts = collections.Counter(a["label_value"] for a in out_annotations)
    condition_counts = collections.Counter(
        f"{a['label_value']}|{e['value']}"
        for a in out_annotations
        for e in a.get("extra_semantics", [])
        if e["key"] == CONDITION_KEY
    )
    model_counts = collections.Counter(a.get("model_name") or "(無)" for a in out_annotations)

    report: Dict[str, Any] = {
        "input_rows": len(rows),
        "invalid_rows": invalid,
        "excluded_by_case": excluded_rows,
        "duplicate_boxes_dropped": duplicates,
        "unique_photos_in_input": unique_photos,
        "photos_not_in_geovisio": sorted(not_found),
        "photos_without_sequence": sorted(no_sequence),
        "annotations_dropped_for_missing_photos": dropped_annotations,
        "output_photos": len(records),
        "output_annotations": len(out_annotations),
        "output_sequences": len(set(sequence_ids.values())),
        "model_name": model_name,
        "model_name_missing": not bool(model_name),
        "model_by_category": overrides,
        "model_counts": dict(model_counts.most_common()),
        "sequence_lookup_used": sequence_lookup is not None,
        "label_counts": dict(category_counts.most_common()),
        "condition_counts": dict(sorted(condition_counts.items())),
        "case_level": case_level,
        "case_mapping": {raw: {"label": case_labels[raw], "rows": case_rows[raw]} for raw in sorted(case_labels)},
        "unrecognized_case_values": dict(unrecognized_cases),
    }
    return records, report


def _bearing(lon1: float, lat1: float, lon2: float, lat2: float) -> float:
    """兩點之間的方位角（0～360，真北順時針）"""
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dl = math.radians(lon2 - lon1)
    y = math.sin(dl) * math.cos(p2)
    x = math.cos(p1) * math.sin(p2) - math.sin(p1) * math.cos(p2) * math.cos(dl)
    return (math.degrees(math.atan2(y, x)) + 360.0) % 360.0


def _meters(lon1: float, lat1: float, lon2: float, lat2: float) -> float:
    """兩點之間的概略距離（公尺，小範圍近似）"""
    return math.hypot((lon2 - lon1) * 111320.0 * math.cos(math.radians(lat1)), (lat2 - lat1) * 110540.0)


def compute_sequence_headings(
    points: List[Tuple[str, float, float]], min_move_meters: float = 0.5
) -> Dict[str, Optional[int]]:
    """
    依序列內「相鄰照片」的相機位置計算每張照片的車頭方位角（整數 0～359）

    points: 依序列順序排列的 (keyname, lon, lat)。
    與 GPS 預處理器相同的規則：朝向下一張；與下一張距離不足 min_move_meters（停等）
    則沿用前一張；序列最後一張沿用前一張；單張序列無法計算（None）。
    """
    result: Dict[str, Optional[int]] = {}
    prev: Optional[float] = None
    for i, (key, lon, lat) in enumerate(points):
        heading: Optional[float] = prev
        if i + 1 < len(points):
            nxt = points[i + 1]
            if _meters(lon, lat, nxt[1], nxt[2]) >= min_move_meters:
                heading = _bearing(lon, lat, nxt[1], nxt[2])
        result[key] = None if heading is None else int(round(heading)) % 360
        if heading is not None:
            prev = heading
    return result


async def fill_missing_headings(database_url: str, records: List[Dict[str, Any]]) -> Dict[str, Any]:
    """
    只替資料庫中「方位角為空」的照片補上 heading（寫進 records）

    相鄰照片取自 GeoVisio 序列內的「全部」照片（相機位置 pictures.geom，依 rank 排序），
    不是只看辨識檔裡的照片，否則相鄰點太稀疏、方向不準。已有方位角的照片不動。
    """
    import asyncpg

    conn = await asyncpg.connect(
        database_url,
        timeout=15,
        server_settings={"default_transaction_read_only": "on"},
    )
    stats = {"missing": 0, "filled": 0, "not_computable": 0}
    try:
        names = [f"{r['keyname']}.jpg" for r in records]
        missing = {
            row["fn"][:-4]
            for row in await conn.fetch(
                """SELECT metadata->>'originalFileName' AS fn FROM pictures
                   WHERE metadata->>'originalFileName' = ANY($1::text[]) AND heading IS NULL""",
                names,
            )
        }
        stats["missing"] = len(missing)
        seq_ids = sorted({r["sequence_id"] for r in records if r["keyname"] in missing and r.get("sequence_id")})
        headings: Dict[str, Optional[int]] = {}
        for sid in seq_ids:
            rows = await conn.fetch(
                """SELECT p.metadata->>'originalFileName' AS fn,
                          ST_X(p.geom::geometry) AS x, ST_Y(p.geom::geometry) AS y
                   FROM sequences_pictures sp JOIN pictures p ON p.id = sp.pic_id
                   WHERE sp.seq_id = $1::uuid AND p.geom IS NOT NULL
                   ORDER BY sp.rank""",
                sid,
            )
            pts = [(r["fn"][:-4], r["x"], r["y"]) for r in rows if r["fn"]]
            headings.update(compute_sequence_headings(pts))
        for rec in records:
            if rec["keyname"] not in missing:
                continue
            h = headings.get(rec["keyname"])
            if h is None:
                stats["not_computable"] += 1
            else:
                rec["heading"] = h
                stats["filled"] += 1
    finally:
        await conn.close()
    return stats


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
        help=f"預設模型名稱（預設 {DEFAULT_MODEL_NAME}）。指定空字串則辨識框不帶模型溯源欄位（類別覆蓋仍有效）",
    )
    p.add_argument(
        "--model-override",
        action="append",
        metavar="類別=模型",
        help=f"依類別覆蓋模型，可重複指定。預設：{DEFAULT_MODEL_BY_CATEGORY}",
    )
    p.add_argument(
        "--default-condition",
        default=CONDITION_BROKEN,
        help=f"沒有括號後綴的類別（標線）的破損狀態（預設「{CONDITION_BROKEN}」）。指定空字串則不寫 condition",
    )
    p.add_argument("--case-level", choices=CASE_LEVELS, default="photo", help="案號寫在哪一層（預設 photo）")
    p.add_argument(
        "--short-case-year", type=int, default=DEFAULT_SHORT_CASE_YEAR,
        help=f"短碼案號（1~99）所屬年份（預設 {DEFAULT_SHORT_CASE_YEAR}）",
    )
    p.add_argument(
        "--exclude-case", action="append", metavar="案號",
        help=f"排除這個案號的列，可重複指定；指定後取代預設（預設排除 {'、'.join(DEFAULT_EXCLUDED_CASES)}）",
    )
    p.add_argument("--no-exclude-case", action="store_true", help="不排除任何案號")
    p.add_argument("--no-facility-id", action="store_true", help="辨識框不寫 facility_id（預設會寫）")
    p.add_argument(
        "--fill-missing-heading",
        action="store_true",
        help="只替資料庫中方位角為空的照片補 heading（用序列內相鄰照片的相機位置計算；需 --database-url）",
    )
    return p.parse_args(argv)


def main(argv=None) -> int:
    args = parse_args(argv)
    in_path = Path(args.input)
    rows = json.loads(in_path.read_text(encoding="utf-8"))
    if not isinstance(rows, list):
        print("錯誤: 輸入檔最外層必須是陣列", file=sys.stderr)
        return 2

    overrides = dict(DEFAULT_MODEL_BY_CATEGORY)
    for item in args.model_override or []:
        category, sep, model = item.partition("=")
        if not sep or not category.strip() or not model.strip():
            print(f"錯誤: --model-override 格式必須是 類別=模型: {item!r}", file=sys.stderr)
            return 2
        overrides[category.strip()] = model.strip()

    excluded: Tuple[str, ...] = () if args.no_exclude_case else tuple(args.exclude_case or DEFAULT_EXCLUDED_CASES)
    default_condition = (args.default_condition or "").strip() or None

    lookup = None
    if args.database_url:
        print(f"唯讀查詢 GeoVisio 序列: {_redact(args.database_url)}")
        lookup = lambda names: asyncio.run(lookup_sequences(args.database_url, names))  # noqa: E731
    else:
        print("警告: 未指定 --database-url，輸出不含 sequence_id，也不會過濾 GeoVisio 中不存在的照片")
    model_name = (args.model_name or "").strip() or None
    if model_name is None:
        print("警告: --model-name 為空，一般類別的辨識框將沒有模型溯源欄位（detection_model）")
    else:
        print(f"模型名稱: {model_name}（類別覆蓋: {overrides}）")
    print(f"排除案號: {list(excluded) or '無'} | 案號層級: {args.case_level} | 預設破損狀態: {default_condition or '不寫'}")

    records, report = convert_rows(
        rows,
        model_name=model_name,
        sequence_lookup=lookup,
        model_by_category=overrides,
        default_condition=default_condition,
        excluded_cases=excluded,
        case_level=args.case_level,
        short_case_year=args.short_case_year,
        include_facility_id=not args.no_facility_id,
    )

    if args.fill_missing_heading:
        if not args.database_url:
            print("錯誤: --fill-missing-heading 需要 --database-url", file=sys.stderr)
            return 2
        hstats = asyncio.run(fill_missing_headings(args.database_url, records))
        report["heading_fill"] = hstats
        print(f"方位角補值: 資料庫為空 {hstats['missing']:,} 張 → 已補 {hstats['filled']:,}、無法計算 {hstats['not_computable']:,}")

    out_path = Path(args.output)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("w", encoding="utf-8", newline="\n") as f:
        for rec in records:
            f.write(json.dumps(rec, ensure_ascii=False, separators=(",", ":")) + "\n")

    report_path = Path(args.report) if args.report else out_path.with_suffix(out_path.suffix + ".report.json")
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    print(f"輸入 {report['input_rows']:,} 列 → 輸出 {report['output_photos']:,} 張照片、{report['output_annotations']:,} 個辨識框"
          f"、{report['output_sequences']:,} 個序列")
    print(f"  無效列 {len(report['invalid_rows']):,} | 案號排除 {len(report['excluded_by_case']):,}"
          f" | 重複外框已去除 {len(report['duplicate_boxes_dropped']):,}"
          f" | GeoVisio 找不到的照片 {len(report['photos_not_in_geovisio']):,}")
    if report["unrecognized_case_values"]:
        print(f"  警告: 無法辨識的案號（已保留原值）: {report['unrecognized_case_values']}")
    print(f"輸出: {out_path}\n報告: {report_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
