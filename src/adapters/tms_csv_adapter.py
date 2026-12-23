"""
交工案特定專案 CSV 轉接器 (TmsLegacyCsvAdapter)

將目前交工案的 CSV 檔案格式 (`KeyName, GPSTime, GPS_X, GPS_Y, AIpercentage, xc, yc, w, h, label, speed, url`)
封裝為獨立的專案轉接器，輸出標準化的 `SequenceBatch` 與 `StandardImageRecord` 供固定核心邏輯使用。
"""

from __future__ import annotations

import datetime
import logging
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, Union
import pandas as pd

try:
    from src.adapters.base_adapter import BaseUploadAdapter
    from src.config.app_config import AppConfig, ConfigHolder
    from src.models.schema import (
        SemanticTag,
        SequenceBatch,
        StandardAnnotation,
        StandardImageRecord,
        _clean_str,
        _is_valid_number,
    )
    from src.preprocessing.gps_preprocessor import data_preprocessing
except ImportError:
    from .base_adapter import BaseUploadAdapter
    from ..config.app_config import AppConfig, ConfigHolder
    from ..models.schema import (
        SemanticTag,
        SequenceBatch,
        StandardAnnotation,
        StandardImageRecord,
        _clean_str,
        _is_valid_number,
    )
    from ..preprocessing.gps_preprocessor import data_preprocessing

logger = logging.getLogger(__name__)

# 各運具類型的序列分割閾值（交工案規則）
TMS_VEHICLE_THRESHOLDS: Dict[str, Dict[str, float]] = {
    "CAR":        {"time_threshold": 500, "distance_threshold": 200.0},
    "MOTORCYCLE": {"time_threshold": 300, "distance_threshold": 20.0},
}


def row_to_record(row: Union[pd.Series, Dict[str, Any]], seq: int) -> StandardImageRecord:
    """
    從交工 CSV 預處理後的列（Series 或 dict）解析交工專屬欄位，
    建構標準化的 `StandardImageRecord`。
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

    return StandardImageRecord(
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


def dataframe_to_sequence_batch(
    seq_df: pd.DataFrame,
    seq_id: Union[str, int],
    collection_date: datetime.date,
    project_name: str,
    subproject_name: str = "",
    vehicle_type: str = "CAR",
) -> SequenceBatch:
    """
    從交工 DataFrame 建構標準化 `SequenceBatch`，
    自動依 `GPSTime` 排序、呼叫 `row_to_record` 並產生交工約定格式標題。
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
        records.append(row_to_record(row, seq=rank))

    title = f"{project_name} Date: {collection_date}; Sequence ID: {seq_id}"
    return SequenceBatch(
        sequence_id=str(seq_id),
        collection_date=collection_date,
        title=title,
        project_name=project_name,
        subproject_name=subproject_name,
        vehicle_type=vehicle_type,
        records=records,
    )


class TmsLegacyCsvAdapter(BaseUploadAdapter, ConfigHolder):
    """
    交工案 CSV 格式轉接器

    負責：
    1. 依 `VEHICLE_TYPE` 套用交工案的時間／距離分割閾值
    2. 呼叫 `GPSDataPreprocessor` 解析 `KeyName` 時間、聚合同一張照片的多筆 AI 辨識框 (`xc, yc, w, h, label`)、
       保留 `AIpercentage` 與 `speed`、並計算車頭方位角 (`heading`)
    3. 依日期與 `group_id` 轉換為固定格式的 `SequenceBatch`
    """

    # 資料夾掃描只收 CSV
    input_extensions: Tuple[str, ...] = (".csv",)

    def __init__(
        self,
        project_name: Optional[str] = None,
        vehicle_type: Optional[str] = None,
        config: Optional[AppConfig] = None,
    ):
        self._config = config
        cfg = self.config
        self.project_name = project_name or cfg.upload.project_name
        self.vehicle_type = (vehicle_type or cfg.upload.vehicle_type or "CAR").upper()

    def preprocess_to_dataframe(self, file_path: Path) -> pd.DataFrame:
        """讀取並預處理交工案 CSV 檔案"""
        if not file_path.exists():
            raise FileNotFoundError(f"CSV 檔案不存在: {file_path}")

        params = TMS_VEHICLE_THRESHOLDS.get(self.vehicle_type, {})
        return data_preprocessing(file_path, **params)

    def dataframe_to_batch(
        self,
        df: pd.DataFrame,
        seq_id: Union[str, int],
        collection_date: datetime.date,
        subproject_name: str = "",
    ) -> SequenceBatch:
        """
        將單一序列的 DataFrame 轉為標準化 SequenceBatch
        """
        return dataframe_to_sequence_batch(
            seq_df=df,
            seq_id=seq_id,
            collection_date=collection_date,
            project_name=self.project_name,
            subproject_name=subproject_name,
            vehicle_type=self.vehicle_type,
        )

    def build_date_sequence_batches(
        self,
        df: pd.DataFrame,
        source_path: Path,
    ) -> List[Tuple[datetime.date, List[SequenceBatch]]]:
        """將預處理後的 DataFrame 轉為 `(collection_date, List[SequenceBatch])`"""
        if df.empty:
            return []

        if "GPSTime" not in df.columns:
            raise KeyError("DataFrame 找不到 'GPSTime' 欄位")
        if "group_id" not in df.columns:
            raise ValueError("DataFrame 中找不到 'group_id' 欄位")

        work_df = df.copy()
        work_df["GPSTime_dt"] = pd.to_datetime(work_df["GPSTime"], errors="coerce")
        work_df["Date"] = work_df["GPSTime_dt"].dt.date

        subproject_name = source_path.stem if source_path else ""
        date_batches: List[Tuple[datetime.date, List[SequenceBatch]]] = []

        for collection_date, date_group in work_df.groupby("Date"):
            if pd.isna(collection_date):
                continue

            seq_batches: List[SequenceBatch] = []
            for seq_id, seq_df in date_group.groupby("group_id"):
                batch = self.dataframe_to_batch(
                    df=seq_df,
                    seq_id=seq_id,
                    collection_date=collection_date,
                    subproject_name=subproject_name,
                )
                if batch.records:
                    seq_batches.append(batch)

            date_batches.append((collection_date, seq_batches))

        return date_batches


def get_upload_adapter(adapter_name: Optional[str] = None, config: Optional[AppConfig] = None) -> BaseUploadAdapter:
    """
    依名稱取得對應的資料來源轉接器（支援 `tms_csv` 與 `standard`）
    """
    cfg = config or AppConfig.default()
    name = (adapter_name or cfg.upload.input_adapter or "tms_csv").lower().strip()
    if name in ("tms_csv", "tms", "csv", "default"):
        return TmsLegacyCsvAdapter(config=config)
    if name in ("standard", "standard_json", "jsonl", "json"):
        from src.adapters.standard_adapter import StandardSchemaAdapter
        return StandardSchemaAdapter(config=config)
    raise ValueError(f"不支援的資料來源轉接器類型: {name}")
