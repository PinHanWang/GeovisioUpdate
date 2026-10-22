"""
交工案特定專案 CSV 轉接器 (TmsLegacyCsvAdapter)

將目前交工案的 CSV 檔案格式 (`KeyName, GPSTime, GPS_X, GPS_Y, AIpercentage, xc, yc, w, h, label, speed, url`)
封裝為獨立的專案轉接器，輸出標準化的 `SequenceBatch` 與 `StandardImageRecord` 供固定核心邏輯使用。
"""

from __future__ import annotations

import datetime
import logging
from pathlib import Path
from typing import Dict, List, Optional, Tuple, Union
import pandas as pd

try:
    from src.adapters.base_adapter import BaseUploadAdapter
    from src.config.settings import Settings
    from src.models.schema import SequenceBatch
    from src.preprocessing.gps_preprocessor import data_preprocessing
except ImportError:
    from .base_adapter import BaseUploadAdapter
    from ..config.settings import Settings
    from ..models.schema import SequenceBatch
    from ..preprocessing.gps_preprocessor import data_preprocessing

logger = logging.getLogger(__name__)

# 各運具類型的序列分割閾值（交工案規則）
TMS_VEHICLE_THRESHOLDS: Dict[str, Dict[str, float]] = {
    "CAR":        {"time_threshold": 500, "distance_threshold": 200.0},
    "MOTORCYCLE": {"time_threshold": 300, "distance_threshold": 20.0},
}


class TmsLegacyCsvAdapter(BaseUploadAdapter):
    """
    交工案 CSV 格式轉接器

    負責：
    1. 依 `VEHICLE_TYPE` 套用交工案的時間／距離分割閾值
    2. 呼叫 `GPSDataPreprocessor` 解析 `KeyName` 時間、聚合同一張照片的多筆 AI 辨識框 (`xc, yc, w, h, label`)、
       保留 `AIpercentage` 與 `speed`、並計算車頭方位角 (`heading`)
    3. 依日期與 `group_id` 轉換為固定格式的 `SequenceBatch`
    """

    def __init__(
        self,
        project_name: Optional[str] = None,
        vehicle_type: Optional[str] = None,
    ):
        self.project_name = project_name or Settings.PROJECT_NAME
        self.vehicle_type = (vehicle_type or Settings.VEHICLE_TYPE or "CAR").upper()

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
        return SequenceBatch.from_dataframe(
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


def get_upload_adapter(adapter_name: Optional[str] = None) -> BaseUploadAdapter:
    """
    依名稱取得對應的資料來源轉接器（預設為 `tms_csv`）
    """
    name = (adapter_name or getattr(Settings, "INPUT_ADAPTER", "tms_csv")).lower().strip()
    if name in ("tms_csv", "tms", "csv", "default"):
        return TmsLegacyCsvAdapter()
    raise ValueError(f"不支援的資料來源轉接器類型: {name}")
