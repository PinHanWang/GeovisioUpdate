"""
資料來源轉接器抽象基底類別 (BaseUploadAdapter)

定義所有資料來源轉接器必須實作的標準介面：
將外部資料源轉為標準化的 `(collection_date, List[SequenceBatch])`。
"""

from __future__ import annotations

import datetime
from abc import ABC, abstractmethod
from pathlib import Path
from typing import List, Tuple, Union
import pandas as pd

try:
    from src.models.schema import SequenceBatch
except ImportError:
    from ..models.schema import SequenceBatch


class BaseUploadAdapter(ABC):
    """
    抽象上傳資料轉接器

    任何專案的資料來源（例如交工案 CSV、未來其他標案或多模型辨識輸出）
    只要繼承此類別並轉出標準 `SequenceBatch`，即可直接使用核心上傳與回填管線。
    """

    # 此 Adapter 能處理的輸入檔副檔名（小寫，含點）。
    # 管線以 `CSV_FOLDER_PATH` 掃描資料夾時，只收這些副檔名；單檔模式（`CSV_FILE_PATH`）不受限。
    input_extensions: Tuple[str, ...] = (".csv",)

    @abstractmethod
    def preprocess_to_dataframe(self, file_path: Path) -> pd.DataFrame:
        """將原始檔案讀取並預處理為標準化 DataFrame"""
        raise NotImplementedError

    @abstractmethod
    def build_date_sequence_batches(
        self,
        df: pd.DataFrame,
        source_path: Path,
    ) -> List[Tuple[datetime.date, List[SequenceBatch]]]:
        """
        將預處理後的 DataFrame 依日期與序列分組，封裝成標準化的 `SequenceBatch` 清單

        Returns:
            依日期排序的 `[(collection_date, [SequenceBatch, ...]), ...]`
        """
        raise NotImplementedError

    def load_batches(
        self,
        file_path: Path,
    ) -> List[Tuple[datetime.date, List[SequenceBatch]]]:
        """
        從輸入檔案讀取並建構標準化的 `[(collection_date, [SequenceBatch, ...]), ...]`

        預設實作串接 preprocess_to_dataframe 與 build_date_sequence_batches。
        其他格式轉接器（例如 StandardSchemaAdapter）可直接覆寫以避開 DataFrame。
        """
        df = self.preprocess_to_dataframe(file_path)
        return self.build_date_sequence_batches(df, source_path=file_path)

    def dataframe_to_batch(
        self,
        df: pd.DataFrame,
        seq_id: Union[str, int],
        collection_date: datetime.date,
        subproject_name: str = "",
    ) -> SequenceBatch:
        """
        將單一序列的 DataFrame 轉為 SequenceBatch（向下相容與輔助方法）
        """
        raise NotImplementedError
