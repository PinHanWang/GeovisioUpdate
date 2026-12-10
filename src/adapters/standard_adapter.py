"""
標準資料格式轉接器 (StandardSchemaAdapter)

負責讀取標準化 JSONL / JSON 格式檔案，輸出標準化的 `[(collection_date, [SequenceBatch, ...]), ...]`。
完全解耦於交工案欄位名稱與特定運具閾值。

輸入契約 (JSONL / JSON)：
- keyname: str (照片唯一識別碼)
- capture_time: str (ISO 8601 格式，必須帶有時區 Z 或 ±hh:mm)
- lon: float (經度 WGS84 -180 ~ 180)
- lat: float (緯度 WGS84 -90 ~ 90)
- heading: Optional[float] (方位角 0 ~ 360)
- position: Optional[int] (序列內位置 1..N)
- image_path: Optional[str] (本機圖片路徑)
- img_url: Optional[str] (遠端圖片 URL)
- is_blurred: Optional[bool] (預設 True)
- transport: Optional[str] (運具模式，選填)
- sequence_id: Optional[str] (顯式序列識別碼，選填)
- sequence_title: Optional[str] (顯式序列標題，選填)
- sequence_semantics: Optional[List[Dict[str, str]]] (序列層級語意標籤，選填)
- semantics: Optional[List[Dict[str, str]]] (照片層級語意標籤，選填)
- annotations: Optional[List[Dict[str, Any]]] (標註物件陣列，支援 bbox_norm 與 shape_px)
"""

from __future__ import annotations

import datetime
import json
import logging
import math
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple, Union
import zoneinfo

try:
    from PIL import Image
    _HAS_PIL = True
except ImportError:
    _HAS_PIL = False

import pandas as pd

try:
    from src.adapters.base_adapter import BaseUploadAdapter
    from src.config.settings import Settings
    from src.models.schema import (
        SemanticTag,
        SequenceBatch,
        StandardAnnotation,
        StandardImageRecord,
    )
except ImportError:
    from .base_adapter import BaseUploadAdapter
    from ..config.settings import Settings
    from ..models.schema import (
        SemanticTag,
        SequenceBatch,
        StandardAnnotation,
        StandardImageRecord,
    )

logger = logging.getLogger(__name__)

# ISO 8601 時區檢查正規表示式 (支援 Z 或 ±HH:MM 或 ±HHMM)
_TIMEZONE_PATTERN = re.compile(r"(Z|[+-]\d{2}:?\d{2})$", re.IGNORECASE)

# 標準支援欄位集合 (出現以外欄位進行單次警告並忽略)
_KNOWN_FIELDS: Set[str] = {
    "keyname",
    "capture_time",
    "lon",
    "lat",
    "heading",
    "position",
    "image_path",
    "img_url",
    "is_blurred",
    "transport",
    "sequence_id",
    "sequence_title",
    "sequence_semantics",
    "semantics",
    "annotations",
}


class StandardSchemaValidationError(Exception):
    """標準格式驗證錯誤"""
    def __init__(self, errors: List[str], file_path: Optional[Path] = None):
        self.errors = errors
        self.file_path = file_path
        prefix = f"檔案 '{file_path}' " if file_path else ""
        msg = f"{prefix}校驗失敗，共發現 {len(errors)} 個錯誤:\n" + "\n".join(f"  - {e}" for e in errors)
        super().__init__(msg)


def haversine_distance(lon1: float, lat1: float, lon2: float, lat2: float) -> float:
    """計算兩點 WGS84 經緯度間的哈弗賽距離 (公尺)"""
    r = 6371000.0  # 地球半徑 (公尺)
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    delta_phi = math.radians(lat2 - lat1)
    delta_lambda = math.radians(lon2 - lon1)

    a = (math.sin(delta_phi / 2.0) ** 2
         + math.cos(phi1) * math.cos(phi2) * (math.sin(delta_lambda / 2.0) ** 2))
    c = 2.0 * math.atan2(math.sqrt(a), math.sqrt(1.0 - a))
    return r * c


def calculate_heading(lon1: float, lat1: float, lon2: float, lat2: float) -> float:
    """計算自點1至點2的車頭方位角 (0 ~ 360°，真北為 0，順時針)"""
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    delta_lambda = math.radians(lon2 - lon1)
    x = math.sin(delta_lambda) * math.cos(phi2)
    y = math.cos(phi1) * math.sin(phi2) - math.sin(phi1) * math.cos(phi2) * math.cos(delta_lambda)
    initial_bearing = math.atan2(x, y)
    return (math.degrees(initial_bearing) + 360.0) % 360.0


def _get_image_dimensions(image_path: Union[str, Path]) -> Optional[Tuple[int, int]]:
    """嘗試輕量獲取影像檔案寬高 (width, height)"""
    p = Path(image_path)
    if not p.is_file():
        return None
    if _HAS_PIL:
        try:
            with Image.open(p) as img:
                return img.size
        except Exception:
            return None
    return None


class StandardSchemaAdapter(BaseUploadAdapter):
    """
    標準格式資料轉接器

    處理流程：
    1. 前置全面驗證（Fail-fast 收集前 20 筆錯誤）
    2. 全量載入並嚴格按 capture_time (及 keyname) 排序保證確定性
    3. 依顯式 sequence_id 或時間／距離自動切分序列
    4. 輸出標準契約之 [(collection_date, [SequenceBatch])]
    """

    # 資料夾掃描時收 JSONL（每行一張照片）與 JSON 陣列
    input_extensions: Tuple[str, ...] = (".jsonl", ".json")

    def __init__(
        self,
        project_name: Optional[str] = None,
        time_threshold: Optional[float] = None,
        distance_threshold: Optional[float] = None,
        timezone_str: Optional[str] = None,
        transport: Optional[str] = None,
        fallback_image_size: Optional[Tuple[int, int]] = None,
        auto_heading: Optional[bool] = None,
    ):
        self.project_name = project_name or getattr(Settings, "STANDARD_PROJECT_NAME", "StandardUpload")
        self.time_threshold = float(time_threshold if time_threshold is not None else getattr(Settings, "STANDARD_TIME_THRESHOLD", 300.0))
        self.distance_threshold = float(distance_threshold if distance_threshold is not None else getattr(Settings, "STANDARD_DISTANCE_THRESHOLD", 100.0))
        self.timezone_str = timezone_str or getattr(Settings, "STANDARD_TIMEZONE", "Asia/Taipei")
        self.transport = transport
        fallback_cfg = fallback_image_size if fallback_image_size is not None else getattr(Settings, "STANDARD_FALLBACK_IMAGE_SIZE", None)
        self.fallback_image_size = tuple(fallback_cfg) if (fallback_cfg and len(fallback_cfg) == 2) else None
        self.auto_heading = auto_heading if auto_heading is not None else getattr(Settings, "STANDARD_AUTO_HEADING", True)
        self._warned_unknown_fields: Set[str] = set()

        # 嚴格驗證時區合法性：建構時若無法解析即拋出明確繁體中文 ValueError，不得靜默退回 UTC
        try:
            self._tz: datetime.tzinfo = zoneinfo.ZoneInfo(self.timezone_str)
        except Exception as e:
            raise ValueError(
                f"無效的時區名稱: '{self.timezone_str}'，請確認時區名稱是否正確 (例如 'Asia/Taipei')"
            ) from e

    def _get_tz(self) -> datetime.tzinfo:
        """取得已驗證之時區物件"""
        return self._tz

    def preprocess_to_dataframe(self, file_path: Path) -> pd.DataFrame:
        """向下相容 BaseUploadAdapter 抽象方法：將輸入資料載入為平面 DataFrame"""
        date_batches = self.load_batches(file_path)
        rows: List[Dict[str, Any]] = []
        for d, batches in date_batches:
            for b in batches:
                for r in b.records:
                    rows.append({
                        "keyname": r.keyname,
                        "capture_time": r.formatted_gps_time,
                        "lon": r.gps_x,
                        "lat": r.gps_y,
                        "seq": r.seq,
                        "heading": r.heading,
                        "sequence_id": b.sequence_id,
                        "sequence_title": b.title,
                        "Date": d,
                    })
        return pd.DataFrame(rows)

    def build_date_sequence_batches(
        self,
        df: pd.DataFrame,
        source_path: Path,
    ) -> List[Tuple[datetime.date, List[SequenceBatch]]]:
        """向下相容方法"""
        if df.empty:
            return []
        raise NotImplementedError("StandardSchemaAdapter 建議直接調用 load_batches(file_path)")

    def load_batches(
        self,
        file_path: Path,
    ) -> List[Tuple[datetime.date, List[SequenceBatch]]]:
        """
        核心載入入口：從 JSONL / JSON 讀取並轉為標準化的 `[(date, [SequenceBatch, ...]), ...]`
        """
        if not file_path.exists():
            raise FileNotFoundError(f"標準格式檔案不存在: {file_path}")

        # 1. 讀取原始資料列
        raw_items = self._read_items(file_path)
        if not raw_items:
            return []

        # 2. 前置校驗 (Fail-fast 收集前 20 筆錯誤)
        self._validate_items(raw_items, file_path)

        # 3. 排序保證確定性 (依 capture_time, 相同時依 keyname)
        tz = self._get_tz()
        parsed_items: List[Dict[str, Any]] = []
        for item, line_no in raw_items:
            dt_raw = datetime.datetime.fromisoformat(item["capture_time"].replace("Z", "+00:00"))
            dt_local = dt_raw.astimezone(tz)
            parsed_items.append({
                "raw": item,
                "line_no": line_no,
                "dt": dt_raw,
                "dt_local": dt_local,
                "collection_date": dt_local.date(),
                "keyname": str(item["keyname"]).strip(),
            })

        parsed_items.sort(key=lambda x: (x["collection_date"], x["dt"], x["keyname"]))

        # 4. 依日期與序列分組
        subproject_name = file_path.stem
        date_groups: Dict[datetime.date, List[Dict[str, Any]]] = {}
        for it in parsed_items:
            date_groups.setdefault(it["collection_date"], []).append(it)

        result: List[Tuple[datetime.date, List[SequenceBatch]]] = []
        for coll_date in sorted(date_groups.keys()):
            items_for_date = date_groups[coll_date]
            seq_batches = self._group_into_sequence_batches(
                items=items_for_date,
                collection_date=coll_date,
                subproject_name=subproject_name,
                source_dir=file_path.parent,
            )
            if seq_batches:
                result.append((coll_date, seq_batches))

        return result

    def _read_items(self, file_path: Path) -> List[Tuple[Dict[str, Any], int]]:
        """讀取檔案並回傳 [(json_dict, line_no), ...]"""
        items: List[Tuple[Dict[str, Any], int]] = []
        ext = file_path.suffix.lower()

        if ext == ".jsonl":
            with open(file_path, "r", encoding="utf-8") as f:
                for line_no, line in enumerate(f, start=1):
                    line_s = line.strip()
                    if not line_s:
                        continue
                    try:
                        data = json.loads(line_s)
                        if isinstance(data, dict):
                            items.append((data, line_no))
                        else:
                            raise ValueError(f"第 {line_no} 行必須為 JSON 物件 (dict)")
                    except json.JSONDecodeError as e:
                        raise StandardSchemaValidationError([f"第 {line_no} 行 JSON 語法錯誤: {e}"], file_path) from e
        elif ext == ".json":
            with open(file_path, "r", encoding="utf-8") as f:
                try:
                    data = json.load(f)
                except json.JSONDecodeError as e:
                    raise StandardSchemaValidationError([f"JSON 語法錯誤: {e}"], file_path) from e
            if isinstance(data, list):
                for idx, entry in enumerate(data, start=1):
                    if isinstance(entry, dict):
                        items.append((entry, idx))
                    else:
                        raise StandardSchemaValidationError([f"第 {idx} 筆項目必須為 JSON 物件"], file_path)
            elif isinstance(data, dict):
                items.append((data, 1))
            else:
                raise StandardSchemaValidationError(["JSON 最外層必須為陣列或物件"], file_path)
        else:
            raise ValueError(f"不支援的標準格式檔案類型: {ext} (僅支援 .jsonl 或 .json)")

        return items

    def _validate_items(self, items: List[Tuple[Dict[str, Any], int]], file_path: Path) -> None:
        """執行前置結構校驗，最多收集 20 筆錯誤"""
        errors: List[str] = []
        seen_keynames: Set[str] = set()

        for item, line_no in items:
            if len(errors) >= 20:
                break

            # 1. 必填欄位檢查
            for req in ("keyname", "capture_time", "lon", "lat"):
                if req not in item or item[req] is None or str(item[req]).strip() == "":
                    errors.append(f"第 {line_no} 行: 缺少必填欄位 '{req}'")

            keyname = str(item.get("keyname", "")).strip()
            if keyname:
                if keyname in seen_keynames:
                    errors.append(f"第 {line_no} 行: 發現重複的 keyname: '{keyname}'")
                seen_keynames.add(keyname)

            # 2. capture_time 必須帶有時區 (Z 或 ±hh:mm)
            cap_time = str(item.get("capture_time", "")).strip()
            if cap_time:
                if not _TIMEZONE_PATTERN.search(cap_time):
                    errors.append(f"第 {line_no} 行: capture_time 缺少時區資訊 (必須包含 'Z' 或 '±hh:mm'): '{cap_time}'")
                else:
                    try:
                        datetime.datetime.fromisoformat(cap_time.replace("Z", "+00:00"))
                    except Exception as e:
                        errors.append(f"第 {line_no} 行: capture_time 無法解析為合法 ISO 8601: {e}")

            # 3. 座標範圍檢查
            lon, lat = item.get("lon"), item.get("lat")
            if lon is not None:
                try:
                    f_lon = float(lon)
                    if not (-180.0 <= f_lon <= 180.0):
                        errors.append(f"第 {line_no} 行: lon 經度超出範圍 (-180 ~ 180): {f_lon}")
                except (ValueError, TypeError):
                    errors.append(f"第 {line_no} 行: lon 經度非合法數值: {lon}")

            if lat is not None:
                try:
                    f_lat = float(lat)
                    if not (-90.0 <= f_lat <= 90.0):
                        errors.append(f"第 {line_no} 行: lat 緯度超出範圍 (-90 ~ 90): {f_lat}")
                except (ValueError, TypeError):
                    errors.append(f"第 {line_no} 行: lat 緯度非合法數值: {lat}")

            # 4. semantics 欄位長度檢查 (key <= 256, value <= 2048)
            sem_list = item.get("semantics")
            if sem_list is not None:
                if not isinstance(sem_list, (list, tuple)):
                    errors.append(f"第 {line_no} 行: semantics 必須為陣列")
                else:
                    for s_idx, s in enumerate(sem_list):
                        if not isinstance(s, dict):
                            errors.append(f"第 {line_no} 行: semantics[{s_idx}] 必須為字典")
                            continue
                        k, v = str(s.get("key", "")), str(s.get("value", ""))
                        if len(k) > 256:
                            errors.append(f"第 {line_no} 行: semantics key 長度超過 256 字元: {k[:30]}...")
                        if len(v) > 2048:
                            errors.append(f"第 {line_no} 行: semantics value 長度超過 2048 字元: {v[:30]}...")

            # 5. annotations 標註檢查
            ann_list = item.get("annotations")
            if ann_list is not None:
                if not isinstance(ann_list, (list, tuple)):
                    errors.append(f"第 {line_no} 行: annotations 必須為陣列")
                else:
                    for a_idx, ann in enumerate(ann_list):
                        if not isinstance(ann, dict):
                            errors.append(f"第 {line_no} 行: annotations[{a_idx}] 必須為字典")
                            continue

                        # confidence 檢查
                        conf = ann.get("confidence")
                        if conf is not None:
                            try:
                                f_conf = float(conf)
                                if not (0.0 <= f_conf <= 1.0):
                                    errors.append(f"第 {line_no} 行: annotation confidence 必須介於 0~1 之間: {f_conf}")
                            except (ValueError, TypeError):
                                errors.append(f"第 {line_no} 行: annotation confidence 非合法數值: {conf}")

                        # bbox_norm vs shape_px
                        has_bbox = "bbox_norm" in ann and ann["bbox_norm"] is not None
                        has_shape = "shape_px" in ann and ann["shape_px"] is not None
                        if not has_bbox and not has_shape:
                            errors.append(f"第 {line_no} 行: annotations[{a_idx}] 必須提供 bbox_norm 或 shape_px 其中之一")

                        if has_bbox:
                            bb = ann["bbox_norm"]
                            if not (isinstance(bb, (list, tuple)) and len(bb) == 4):
                                errors.append(f"第 {line_no} 行: bbox_norm 必須為 4 元素陣列 [xc, yc, w, h]")
                            else:
                                for val in bb:
                                    try:
                                        fv = float(val)
                                        if not (0.0 <= fv <= 1.0):
                                            errors.append(f"第 {line_no} 行: bbox_norm 數值必須在 0~1 之間: {bb}")
                                            break
                                    except (ValueError, TypeError):
                                        errors.append(f"第 {line_no} 行: bbox_norm 包含非數值: {bb}")
                                        break

                        if has_shape:
                            sp = ann["shape_px"]
                            if isinstance(sp, dict) and sp.get("type") == "Polygon":
                                coords = sp.get("coordinates")
                                if not (isinstance(coords, (list, tuple)) and len(coords) > 0 and isinstance(coords[0], (list, tuple))):
                                    errors.append(f"第 {line_no} 行: Polygon coordinates 格式不正確")
                                else:
                                    ring = coords[0]
                                    if len(ring) < 4:
                                        errors.append(f"第 {line_no} 行: Polygon 環座標點數至少需 4 點 (目前 {len(ring)} 點)")
                                    elif ring[0] != ring[-1]:
                                        errors.append(f"第 {line_no} 行: Polygon 環座標必須首尾閉合 (首點 {ring[0]} != 尾點 {ring[-1]})")

            # 6. 未知欄位檢查 (忽略並記錄警告一次)
            for k in item.keys():
                if k not in _KNOWN_FIELDS and k not in self._warned_unknown_fields:
                    self._warned_unknown_fields.add(k)
                    logger.warning("StandardSchemaAdapter: 發現未支援欄位 '%s' (已忽略，僅警告一次)", k)

        if errors:
            raise StandardSchemaValidationError(errors, file_path)

    def _group_into_sequence_batches(
        self,
        items: List[Dict[str, Any]],
        collection_date: datetime.date,
        subproject_name: str,
        source_dir: Path,
    ) -> List[SequenceBatch]:
        """將單日的項目依 sequence_id 或自動閾值分段切分"""
        if not items:
            return []

        # 讀檔時沒有影像寬高、延後到寫入時才換算的 bbox_norm 數量（結尾彙總成一行日誌）
        deferred_bbox_count = 0

        # 檢查是否帶有 sequence_id
        has_explicit_seq = any("sequence_id" in it["raw"] and it["raw"]["sequence_id"] is not None for it in items)

        clusters: List[List[Dict[str, Any]]] = []

        if has_explicit_seq:
            # 顯式 sequence_id 分組
            seq_map: Dict[str, List[Dict[str, Any]]] = {}
            for it in items:
                sid = str(it["raw"].get("sequence_id", "default_seq")).strip()
                seq_map.setdefault(sid, []).append(it)
            for sid in seq_map:
                clusters.append(seq_map[sid])
        else:
            # 自動分組 (時間差與哈弗賽距離差)
            logger.warning(
                "輸入資料未指定 sequence_id，使用時間 (%.1fs) 與距離 (%.1fm) 自動分組；建議於來源端顯式提供 sequence_id",
                self.time_threshold, self.distance_threshold
            )
            current_cluster: List[Dict[str, Any]] = [items[0]]
            for prev_it, curr_it in zip(items[:-1], items[1:]):
                time_diff = (curr_it["dt"] - prev_it["dt"]).total_seconds()
                dist = haversine_distance(
                    float(prev_it["raw"]["lon"]), float(prev_it["raw"]["lat"]),
                    float(curr_it["raw"]["lon"]), float(curr_it["raw"]["lat"]),
                )
                if time_diff > self.time_threshold or dist > self.distance_threshold:
                    clusters.append(current_cluster)
                    current_cluster = [curr_it]
                else:
                    current_cluster.append(curr_it)
            if current_cluster:
                clusters.append(current_cluster)

        # 針對各 cluster 構建 SequenceBatch
        batches: List[SequenceBatch] = []
        for cluster_idx, cluster in enumerate(clusters, start=1):
            records: List[StandardImageRecord] = []
            first_keyname = cluster[0]["keyname"]

            # 自動補算車頭方位角 (heading)
            for i, it in enumerate(cluster):
                raw = it["raw"]
                curr_heading = raw.get("heading")
                if curr_heading is None and self.auto_heading:
                    if i < len(cluster) - 1:
                        next_raw = cluster[i + 1]["raw"]
                        curr_heading = calculate_heading(
                            float(raw["lon"]), float(raw["lat"]),
                            float(next_raw["lon"]), float(next_raw["lat"]),
                        )
                    elif len(records) > 0 and records[-1].heading is not None:
                        curr_heading = records[-1].heading

                # 寬高獲取與標註建構
                img_path = raw.get("image_path")
                if not img_path:
                    base_path = getattr(Settings, "IMAGE_BASE_PATH", None)
                    if base_path:
                        img_path = str(Path(base_path) / f"{it['keyname']}.jpg")
                    else:
                        img_path = str(source_dir / f"{it['keyname']}.jpg")

                img_dims = _get_image_dimensions(img_path) if img_path else None
                if img_dims is None and self.fallback_image_size:
                    img_dims = self.fallback_image_size

                annotations: List[StandardAnnotation] = []
                for ann in raw.get("annotations", ()) or ():
                    has_shape = "shape_px" in ann and ann["shape_px"] is not None
                    has_bbox = "bbox_norm" in ann and ann["bbox_norm"] is not None
                    shape_px = ann.get("shape_px")
                    bbox_norm = None

                    if has_bbox:
                        if img_dims:
                            w_px, h_px = img_dims
                            xc, yc, w, h = ann["bbox_norm"]
                            minx = int(round((xc - w / 2.0) * w_px))
                            miny = int(round((yc - h / 2.0) * h_px))
                            maxx = int(round((xc + w / 2.0) * w_px))
                            maxy = int(round((yc + h / 2.0) * h_px))
                            shape_px = [minx, miny, maxx, maxy]
                            bbox_norm = tuple(float(x) for x in ann["bbox_norm"])
                        elif not has_shape:
                            # 讀檔時沒有影像寬高（沒有圖檔、也沒設 fallback_image_size）：
                            # 不丟棄，保留 bbox_norm，等寫入時再用伺服器回應或資料庫的實際寬高換算。
                            # 回填模式沒有照片檔，寬高只存在於資料庫，必須走這條路才不會遺失辨識框。
                            bbox_norm = tuple(float(x) for x in ann["bbox_norm"])
                            deferred_bbox_count += 1

                    # extra_semantics
                    extra_sem: List[SemanticTag] = []
                    for es in ann.get("extra_semantics", ()) or ():
                        extra_sem.append(SemanticTag(
                            key=str(es["key"]),
                            value=str(es["value"]),
                            action=str(es.get("action", "add")),
                        ))

                    annotations.append(StandardAnnotation(
                        shape_px=shape_px,
                        bbox_norm=bbox_norm,
                        label_key=str(ann.get("label_key", "detection_label")),
                        label_value=str(ann.get("label_value", "")),
                        confidence=float(ann["confidence"]) if ann.get("confidence") is not None else None,
                        model_name=str(ann["model_name"]) if ann.get("model_name") else None,
                        extra_semantics=tuple(extra_sem),
                    ))

                # 照片層級 semantics
                pic_semantics: List[SemanticTag] = []
                for s in raw.get("semantics", ()) or ():
                    pic_semantics.append(SemanticTag(
                        key=str(s["key"]),
                        value=str(s["value"]),
                        action=str(s.get("action", "add")),
                    ))

                seq_pos = int(raw["position"]) if raw.get("position") is not None else (i + 1)
                rec = StandardImageRecord(
                    keyname=it["keyname"],
                    gps_time=it["raw"]["capture_time"],
                    gps_x=float(raw["lon"]),
                    gps_y=float(raw["lat"]),
                    seq=seq_pos,
                    img_url=raw.get("img_url"),
                    heading=float(curr_heading) if curr_heading is not None else None,
                    is_blurred=bool(raw.get("is_blurred", True)),
                    semantics=tuple(pic_semantics),
                    annotations=tuple(annotations),
                )
                records.append(rec)

            # 序列標題與 ID 決定
            first_raw = cluster[0]["raw"]
            transport_val = str(first_raw.get("transport") or self.transport or "")
            if has_explicit_seq:
                seq_id = str(first_raw.get("sequence_id", cluster_idx))
                if first_raw.get("sequence_title"):
                    title = str(first_raw["sequence_title"])
                else:
                    title = f"{self.project_name} [{collection_date}] Sequence: {seq_id}"
            else:
                seq_id = str(cluster_idx)
                # 自動分組標題格式: {project} [{date}] Auto: {first_keyname}
                title = f"{self.project_name} [{collection_date}] Auto: {first_keyname}"

            # 序列層級 sequence_semantics 檢查
            seq_extra_semantics: List[SemanticTag] = []
            first_seq_sem = first_raw.get("sequence_semantics")
            if first_seq_sem:
                for s in first_seq_sem:
                    seq_extra_semantics.append(SemanticTag(
                        key=str(s["key"]),
                        value=str(s["value"]),
                        action=str(s.get("action", "add")),
                    ))

            # 檢查同序列內 sequence_semantics 是否一致
            for other_it in cluster[1:]:
                other_seq_sem = other_it["raw"].get("sequence_semantics")
                if other_seq_sem != first_seq_sem:
                    raise StandardSchemaValidationError(
                        [f"序列 '{seq_id}' 內部照片帶有不一致的 sequence_semantics (照片: {other_it['keyname']})"]
                    )

            batch = SequenceBatch(
                sequence_id=seq_id,
                collection_date=collection_date,
                title=title,
                project_name=self.project_name,
                subproject_name=subproject_name,
                vehicle_type=transport_val,
                records=records,
                extra_semantics=seq_extra_semantics,
            )
            batches.append(batch)

        if deferred_bbox_count:
            logger.info(
                "StandardSchemaAdapter: %d 個 bbox_norm 辨識框讀檔時無影像寬高，已保留並延後到寫入時換算（日期 %s）",
                deferred_bbox_count,
                collection_date,
            )

        return batches
