"""
標準化上傳與回填資料契約 (Canonical Upload & Backfill Schema)

此模組定義固定格式的上傳與屬性回填資料結構，讓核心上傳器 (`ImageUploader`)
與流程控制器 (`GeoVisioUploadPipeline`) 與底層資料來源（如交工案 CSV 或未來其他
多模型 AI 辨識格式）完全解耦。
"""

from __future__ import annotations

import datetime
import math
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple, Union
import pandas as pd


def _is_valid_number(val: Any) -> bool:
    """檢查數值是否為有效且非 NaN 的數字"""
    if val is None:
        return False
    try:
        if pd.isna(val):
            return False
        f = float(val)
        return math.isfinite(f)
    except (TypeError, ValueError):
        return False


def _clean_str(val: Any) -> str:
    """將任意值安全轉為去頭尾空白的字串，若為 NaN/None 則回傳空字串"""
    if val is None:
        return ""
    try:
        if pd.isna(val):
            return ""
    except (TypeError, ValueError):
        pass
    s = str(val).strip()
    return "" if s.lower() == "nan" else s


def compute_semantics_upsert_diff(
    existing_pairs: Union[List[Tuple[str, str]], Tuple[Tuple[str, str], ...]],
    desired_items: List[Dict[str, str]],
) -> List[Dict[str, str]]:
    """
    計算語意標籤的「智慧覆蓋更新 (Upsert Diff)」清單：

    針對 `desired_items` 中出現的每一個 `key`：
    1. 若資料庫中該 `key` 已有舊值 `old_val`，且不在本次目標值集合中，
       自動產生 `{"key": key, "value": old_val, "action": "delete"}` 將舊值移除。
    2. 若本次目標 `(key, new_val)` 尚未存在於資料庫中，
       產生 `{"key": key, "value": new_val, "action": "add"}`。
    3. 若資料庫現有值已與目標值完全一致，則回傳空陣列 `[]`（可跳過 API 呼叫）。

    Args:
        existing_pairs: 資料庫中現有的 `[(key, value), ...]`
        desired_items: 目標語意標籤 `[{"key": k, "value": v, "action": "add"|"delete"}, ...]`

    Returns:
        需要送往 GeoVisio `PATCH` 的差異標籤清單
    """
    if not desired_items:
        return []

    existing_set = {(str(k), str(v)) for k, v in (existing_pairs or ())}
    existing_by_key: Dict[str, List[str]] = {}
    for k, v in existing_set:
        existing_by_key.setdefault(k, []).append(v)

    # 收集本次欲寫入 (action == "add") 的目標值
    desired_add_by_key: Dict[str, set[str]] = {}
    explicit_deletes: List[Dict[str, str]] = []

    for item in desired_items:
        k = str(item.get("key", ""))
        v = str(item.get("value", ""))
        act = str(item.get("action", "add"))
        if not k:
            continue
        if act == "delete":
            if (k, v) in existing_set:
                explicit_deletes.append({"key": k, "value": v, "action": "delete"})
        else:
            desired_add_by_key.setdefault(k, set()).add(v)

    diff_ops: List[Dict[str, str]] = list(explicit_deletes)

    # 1. 先針對同一個 key 下不再需要的舊值發出 delete
    for k, target_vals in desired_add_by_key.items():
        for old_v in existing_by_key.get(k, []):
            if old_v not in target_vals:
                diff_ops.append({"key": k, "value": old_v, "action": "delete"})

    # 2. 再針對尚未存在於 DB 的新值發出 add
    for item in desired_items:
        k = str(item.get("key", ""))
        v = str(item.get("value", ""))
        act = str(item.get("action", "add"))
        if act == "add" and k and (k, v) not in existing_set:
            diff_ops.append({"key": k, "value": v, "action": "add"})

    return diff_ops


@dataclass(frozen=True)
class SemanticTag:
    """
    通用語意標籤 (適用於 Sequence / Picture / Annotation 三個層級)

    對應 GeoVisio 2.9.0 `GeoVisioSemanticsUpdateItem` 格式:
    `{"key": "...", "value": "...", "action": "add" | "delete"}`
    """
    key: str
    value: str
    action: str = "add"

    def to_api_dict(self) -> Dict[str, str]:
        """轉換為 GeoVisio API 接受的字典格式（遵守 key<=256, value<=2048 限制）"""
        return {
            "key": str(self.key)[:256],
            "value": str(self.value)[:2048],
            "action": self.action,
        }


@dataclass(frozen=True)
class StandardAnnotation:
    """
    標準化局部標註 (支援 BBox 物件外框與語意分割 Polygon，以及多模型溯源標籤)

    座標提供方式（二選一）：
    1. `bbox_norm`: `(xc, yc, w, h)` 正規化座標 (0.0 ~ 1.0)，常見於 YOLO 輸出與交工案 CSV
    2. `shape_px`: 像素整數外框 `[minx, miny, maxx, maxy]` 或 GeoJSON Polygon
       `{"type": "Polygon", "coordinates": [[[x1, y1], [x2, y2], ..., [x1, y1]]]}`
    """
    label_key: str = "detection_label"
    label_value: str = ""
    bbox_norm: Optional[Tuple[float, float, float, float]] = None
    shape_px: Optional[Union[List[int], Dict[str, Any]]] = None
    confidence: Optional[float] = None
    model_name: Optional[str] = None
    extra_semantics: Tuple[SemanticTag, ...] = ()

    def resolve_shape_px(
        self,
        img_width: int = 1920,
        img_height: int = 1080,
    ) -> Optional[Union[List[int], Dict[str, Any]]]:
        """
        將標註幾何轉為 GeoVisio 2.9.0 要求的像素整數格式

        Args:
            img_width: 影像寬度（像素，預設 1920）
            img_height: 影像高度（像素，預設 1080）

        Returns:
            `[minx, miny, maxx, maxy]` 整數陣列或 GeoJSON Polygon 字典；若座標無效則回傳 None
        """
        if img_width <= 0:
            img_width = 1920
        if img_height <= 0:
            img_height = 1080

        if self.shape_px is not None:
            if isinstance(self.shape_px, dict):
                return self.shape_px
            if isinstance(self.shape_px, (list, tuple)) and len(self.shape_px) == 4:
                minx = max(0, min(img_width, int(round(float(self.shape_px[0])))))
                miny = max(0, min(img_height, int(round(float(self.shape_px[1])))))
                maxx = max(0, min(img_width, int(round(float(self.shape_px[2])))))
                maxy = max(0, min(img_height, int(round(float(self.shape_px[3])))))
                if maxx > minx and maxy > miny:
                    return [minx, miny, maxx, maxy]
                return None

        if self.bbox_norm is not None and len(self.bbox_norm) == 4:
            xc, yc, w, h = (
                float(self.bbox_norm[0]),
                float(self.bbox_norm[1]),
                float(self.bbox_norm[2]),
                float(self.bbox_norm[3]),
            )
            if w <= 0 or h <= 0:
                return None

            # 若傳入的是 0~1 正規化座標，乘上影像寬高；若已是像素值 (>1.0)，直接使用
            if xc <= 1.0 and yc <= 1.0 and w <= 1.0 and h <= 1.0:
                minx = int(round((xc - w / 2.0) * img_width))
                miny = int(round((yc - h / 2.0) * img_height))
                maxx = int(round((xc + w / 2.0) * img_width))
                maxy = int(round((yc + h / 2.0) * img_height))
            else:
                minx = int(round(xc - w / 2.0))
                miny = int(round(yc - h / 2.0))
                maxx = int(round(xc + w / 2.0))
                maxy = int(round(yc + h / 2.0))

            minx = max(0, min(img_width, minx))
            miny = max(0, min(img_height, miny))
            maxx = max(0, min(img_width, maxx))
            maxy = max(0, min(img_height, maxy))

            if maxx > minx and maxy > miny:
                return [minx, miny, maxx, maxy]

        return None

    def build_semantics(self) -> List[Dict[str, str]]:
        """建立 Annotation 層級的語意標籤陣列（支援多模型 Qualifier 語法）"""
        tags: List[SemanticTag] = []
        clean_label = _clean_str(self.label_value)
        clean_key = _clean_str(self.label_key) or "detection_label"

        if clean_label:
            tags.append(SemanticTag(key=clean_key, value=clean_label))

        if _is_valid_number(self.confidence):
            conf_key = (
                f"confidence[{clean_key}={clean_label}]"
                if clean_label
                else "confidence"
            )
            tags.append(SemanticTag(key=conf_key, value=f"{float(self.confidence):.4f}".rstrip("0").rstrip(".")))

        if self.model_name:
            model_key = (
                f"detection_model[{clean_key}={clean_label}]"
                if clean_label
                else "detection_model"
            )
            tags.append(SemanticTag(key=model_key, value=_clean_str(self.model_name)))

        tags.extend(self.extra_semantics)

        # 去重保持順序
        seen = set()
        result = []
        for t in tags:
            if not t.key or not t.value:
                continue
            pair = (t.key, t.value, t.action)
            if pair not in seen:
                seen.add(pair)
                result.append(t.to_api_dict())
        return result

    def to_api_payload(
        self,
        img_width: int = 1920,
        img_height: int = 1080,
    ) -> Optional[Dict[str, Any]]:
        """
        產生 `POST /api/collections/{cid}/items/{iid}/annotations` 所需之 JSON payload
        """
        shape = self.resolve_shape_px(img_width=img_width, img_height=img_height)
        semantics = self.build_semantics()
        if not shape or not semantics:
            return None
        return {
            "shape": shape,
            "semantics": semantics,
        }


@dataclass(frozen=True)
class StandardImageRecord:
    """
    單張影像的標準化上傳與回填資料契約

    統一封裝：
    - 基礎定位資訊 (`keyname`, `gps_time`, `gps_x`, `gps_y`, `seq`, `heading`)
    - 照片全局語意標籤 (`speed`, `ai_percentage`, 以及任意擴充之 `semantics`)
    - 局部物件／語意分割標註 (`annotations`)
    """
    keyname: str
    gps_time: Any
    gps_x: float
    gps_y: float
    seq: int
    speed: Optional[float] = None
    img_url: Optional[str] = None
    heading: Optional[float] = None
    ai_percentage: Optional[float] = None
    is_blurred: bool = True
    semantics: Tuple[SemanticTag, ...] = ()
    annotations: Tuple[StandardAnnotation, ...] = ()

    @property
    def formatted_gps_time(self) -> str:
        """取得格式化後的 ISO 8601 時間字串"""
        if hasattr(self.gps_time, "isoformat"):
            return self.gps_time.isoformat()
        return str(self.gps_time)

    @property
    def normalized_heading(self) -> Optional[int]:
        """
        取得整數方位角 (0 ~ 360)，供 GeoVisio EXIF `GPSImgDirection` 與 `PATCH heading` 使用
        （註：GeoVisio 2.9.0 `PATCH /items/{id}` 的 `heading` 欄位要求 integer 0..360）
        """
        if not _is_valid_number(self.heading):
            return None
        h = int(round(float(self.heading))) % 360
        return h

    def build_picture_semantics(self) -> List[Dict[str, str]]:
        """
        組合單張照片的全局 `semantics` 陣列，供 `PATCH /api/collections/{cid}/items/{iid}` 使用
        """
        tags: List[SemanticTag] = []

        if self.keyname:
            tags.append(SemanticTag(key="keyname", value=str(self.keyname)))

        if _is_valid_number(self.speed):
            spd = float(self.speed)
            spd_str = str(int(spd)) if spd.is_integer() else f"{spd:.2f}".rstrip("0").rstrip(".")
            tags.append(SemanticTag(key="speed", value=spd_str))

        if _is_valid_number(self.ai_percentage):
            ai_pct = float(self.ai_percentage)
            tags.append(
                SemanticTag(
                    key="ai_percentage",
                    value=f"{ai_pct:.2f}".rstrip("0").rstrip("."),
                )
            )

        tags.extend(self.semantics)

        seen = set()
        result: List[Dict[str, str]] = []
        for t in tags:
            if not t.key or not t.value:
                continue
            pair = (t.key, t.value, t.action)
            if pair not in seen:
                seen.add(pair)
                result.append(t.to_api_dict())
        return result

    def build_annotation_payloads(
        self,
        img_width: int = 1920,
        img_height: int = 1080,
    ) -> List[Dict[str, Any]]:
        """
        將所有 `StandardAnnotation` 轉為 GeoVisio API payloads
        """
        payloads: List[Dict[str, Any]] = []
        for ann in self.annotations:
            p = ann.to_api_payload(img_width=img_width, img_height=img_height)
            if p is not None:
                payloads.append(p)
        return payloads

    @classmethod
    def from_row(cls, row: Union[pd.Series, Dict[str, Any]], seq: int) -> "StandardImageRecord":
        """
        從預處理後的 DataFrame 列（或字典）安全建立 `StandardImageRecord`
        """
        getter = row.get if hasattr(row, "get") else lambda k, d=None: row[k] if k in row else d

        keyname = _clean_str(getter("KeyName", ""))
        gps_time = getter("GPSTime")
        gps_x = float(getter("GPS_X", 0.0))
        gps_y = float(getter("GPS_Y", 0.0))

        raw_speed = getter("speed")
        speed = float(raw_speed) if _is_valid_number(raw_speed) else None

        raw_url = getter("url")
        img_url = _clean_str(raw_url) or None

        raw_heading = getter("heading")
        heading = float(raw_heading) if _is_valid_number(raw_heading) else None

        raw_ai_pct = getter("AIpercentage")
        ai_percentage = float(raw_ai_pct) if _is_valid_number(raw_ai_pct) else None

        # 解析預處理階段聚合的 detections 清單，或單列直接帶有的 xc, yc, w, h, label
        annotations_list: List[StandardAnnotation] = []
        raw_detections = getter("detections")
        if isinstance(raw_detections, (list, tuple)):
            for det in raw_detections:
                if isinstance(det, StandardAnnotation):
                    annotations_list.append(det)
                elif isinstance(det, dict):
                    xc, yc, w, h = det.get("xc"), det.get("yc"), det.get("w"), det.get("h")
                    label_val = _clean_str(det.get("label"))
                    label_key = _clean_str(det.get("label_key")) or "detection_label"
                    shape_px = det.get("shape_px")
                    bbox_norm = None
                    if all(_is_valid_number(v) for v in (xc, yc, w, h)):
                        bbox_norm = (float(xc), float(yc), float(w), float(h))
                    if (bbox_norm or shape_px) and label_val:
                        annotations_list.append(
                            StandardAnnotation(
                                label_key=label_key,
                                label_value=label_val,
                                bbox_norm=bbox_norm,
                                shape_px=shape_px,
                                confidence=float(det["confidence"]) if _is_valid_number(det.get("confidence")) else None,
                                model_name=_clean_str(det.get("model_name")) or None,
                            )
                        )
        else:
            # 向下相容：若單列直接含有 xc, yc, w, h, label 且尚未聚合
            xc, yc, w, h = getter("xc"), getter("yc"), getter("w"), getter("h")
            label_val = _clean_str(getter("label"))
            if all(_is_valid_number(v) for v in (xc, yc, w, h)) and label_val:
                annotations_list.append(
                    StandardAnnotation(
                        label_key="detection_label",
                        label_value=label_val,
                        bbox_norm=(float(xc), float(yc), float(w), float(h)),
                    )
                )

        # 解析額外自訂 semantics
        extra_semantics: List[SemanticTag] = []
        raw_semantics = getter("semantics")
        if isinstance(raw_semantics, (list, tuple)):
            for s in raw_semantics:
                if isinstance(s, SemanticTag):
                    extra_semantics.append(s)
                elif isinstance(s, dict) and s.get("key") and s.get("value") is not None:
                    extra_semantics.append(
                        SemanticTag(
                            key=str(s["key"]),
                            value=str(s["value"]),
                            action=str(s.get("action", "add")),
                        )
                    )

        return cls(
            keyname=keyname,
            gps_time=gps_time,
            gps_x=gps_x,
            gps_y=gps_y,
            seq=seq,
            speed=speed,
            img_url=img_url,
            heading=heading,
            ai_percentage=ai_percentage,
            semantics=tuple(extra_semantics),
            annotations=tuple(annotations_list),
        )


# 向下相容別名
ImageRecord = StandardImageRecord


@dataclass
class SequenceBatch:
    """
    單一序列的標準化封裝（同時供 Upload 與 Backfill 引擎使用）
    """
    sequence_id: str
    collection_date: datetime.date
    title: str
    project_name: str = ""
    subproject_name: str = ""
    vehicle_type: str = ""
    records: List[StandardImageRecord] = field(default_factory=list)
    extra_semantics: List[SemanticTag] = field(default_factory=list)

    def build_collection_semantics(self) -> List[Dict[str, str]]:
        """
        產生序列層級（Collection）的 `semantics` 陣列，供 `PATCH /api/collections/{cid}` 使用
        """
        tags: List[SemanticTag] = []
        if self.project_name:
            tags.append(SemanticTag(key="project", value=str(self.project_name)))
        if self.subproject_name:
            tags.append(SemanticTag(key="subproject", value=str(self.subproject_name)))
        if self.vehicle_type:
            transport_map = {
                "CAR": "car",
                "MOTORCYCLE": "motorcycle",
                "BIKE": "bike",
                "FOOT": "foot",
            }
            transport_val = transport_map.get(self.vehicle_type.upper(), self.vehicle_type.lower())
            tags.append(SemanticTag(key="transport", value=transport_val))
        if self.collection_date:
            tags.append(SemanticTag(key="capture_date", value=str(self.collection_date)))
        if self.sequence_id is not None:
            tags.append(SemanticTag(key="sequence_id", value=str(self.sequence_id)))

        tags.extend(self.extra_semantics)

        seen = set()
        result: List[Dict[str, str]] = []
        for t in tags:
            if not t.key or not t.value:
                continue
            pair = (t.key, t.value, t.action)
            if pair not in seen:
                seen.add(pair)
                result.append(t.to_api_dict())
        return result

    @classmethod
    def from_dataframe(
        cls,
        seq_df: pd.DataFrame,
        seq_id: Union[str, int],
        collection_date: datetime.date,
        project_name: str,
        subproject_name: str = "",
        vehicle_type: str = "CAR",
    ) -> "SequenceBatch":
        """
        從單一序列的 DataFrame 建立標準化的 `SequenceBatch`
        自動依 `GPSTime` 排序並賦予連續的 `1..N` 序列內 `position` 編號。
        """
        sorted_df = seq_df.sort_values(by="GPSTime").copy()
        if pd.api.types.is_datetime64_any_dtype(sorted_df["GPSTime"]):
            sorted_df["GPSTime"] = (
                sorted_df["GPSTime"].dt.strftime("%Y-%m-%dT%H:%M:%S.%f").str[:-3]
            )

        records: List[StandardImageRecord] = []
        for rank, (_, row) in enumerate(sorted_df.iterrows(), start=1):
            if pd.isna(row.get("KeyName")) or pd.isna(row.get("GPSTime")):
                continue
            records.append(StandardImageRecord.from_row(row, seq=rank))

        title = f"{project_name} Date: {collection_date}; Sequence ID: {seq_id}"
        return cls(
            sequence_id=str(seq_id),
            collection_date=collection_date,
            title=title,
            project_name=project_name,
            subproject_name=subproject_name,
            vehicle_type=vehicle_type,
            records=records,
        )


@dataclass(frozen=True)
class AnnotationDBRecord:
    """PostgreSQL 中已存在之單一 Annotation 標註記錄"""
    annotation_id: str
    shape: Any  # GeoJSON Polygon dict 或 [minx, miny, maxx, maxy]
    semantics: Tuple[Tuple[str, str], ...] = ()


@dataclass(frozen=True)
class PictureDBRecord:
    """
    PostgreSQL 中已存在照片的查詢結果（供續傳與智慧覆蓋回填 Upsert 使用）

    包含：
    - `existing_heading`: 資料庫中現有的 `pictures.heading`
    - `existing_semantics`: 資料庫 `pictures_semantics` 中現有的 `((key, value), ...)`
    - `existing_annotations`: 資料庫 `annotations` + `annotations_semantics` 中現有的標註清單
    """
    keyname: str
    picture_id: str
    collection_id: Optional[str] = None
    width: int = 1920
    height: int = 1080
    existing_heading: Optional[int] = None
    existing_semantics: Tuple[Tuple[str, str], ...] = ()
    existing_annotations: Tuple[AnnotationDBRecord, ...] = ()


@dataclass
class SequenceDBState:
    """單一序列在 PostgreSQL 中的既有狀態（供毫秒級續傳與智慧覆蓋回填使用）"""
    collection_id: Optional[str] = None
    collection_semantics: List[Tuple[str, str]] = field(default_factory=list)
    uploaded_pictures: Dict[str, PictureDBRecord] = field(default_factory=dict)

    @property
    def uploaded_keynames(self) -> set[str]:
        return set(self.uploaded_pictures.keys())

    @property
    def uploaded_count(self) -> int:
        return len(self.uploaded_pictures)
