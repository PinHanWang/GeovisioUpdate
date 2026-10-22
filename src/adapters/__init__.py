"""
資料來源轉接器套件 (Input Adapters)

負責將特定專案格式（如交工案 CSV）轉換為標準化的 `SequenceBatch` 與 `StandardImageRecord`，
使核心上傳與回填引擎保持單一固定邏輯。
"""

from .base_adapter import BaseUploadAdapter
from .tms_csv_adapter import TmsLegacyCsvAdapter, get_upload_adapter

__all__ = [
    "BaseUploadAdapter",
    "TmsLegacyCsvAdapter",
    "get_upload_adapter",
]
