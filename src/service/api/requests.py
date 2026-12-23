"""請求模型。

一律 `extra="forbid"`：未知欄位直接 422，所以沒有任何方式能夾帶「放寬護欄」的參數
（例如 `state_dir`、`allowed_ports`）。
"""

from __future__ import annotations

from typing import Annotated, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

DateStr = Annotated[str, StringConstraints(pattern=r"^\d{4}-\d{2}-\d{2}$")]
UuidStr = Annotated[
    str, StringConstraints(pattern=r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
]
BATCH_HELP = "批次名稱：同時決定 input 與 images 的預設位置（資料夾名稱，或不含副檔名／含副檔名的檔名）"


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class BatchRef(Strict):
    """至少給 `batch`，或同時給 `input` 與 `images`。名稱或路徑皆可。"""

    batch: Optional[str] = Field(None, description=BATCH_HELP)
    input: Optional[str] = Field(None, description="資料檔或資料夾（名稱或路徑），覆寫 batch 的預設")
    images: Optional[str] = Field(None, description="影像資料夾（名稱或路徑），覆寫 batch 的預設")


class InputRef(Strict):
    """只需要輸入檔的任務（回填、後補、驗證）。"""

    batch: Optional[str] = Field(None, description=BATCH_HELP)
    input: Optional[str] = Field(None, description="資料檔或資料夾（名稱或路徑），覆寫 batch 的預設")


class Features(Strict):
    """只接受白名單內的布林，沒填的維持設定檔的值。"""

    enable_semantics_upload: Optional[bool] = None
    enable_annotations_upload: Optional[bool] = None
    enable_keyname_semantic: Optional[bool] = None
    enable_ai_percentage_semantic: Optional[bool] = None
    enable_heading_calculation: Optional[bool] = None
    enable_collection_semantics_upload: Optional[bool] = None
    overwrite_existing_semantics: Optional[bool] = None
    overwrite_existing_annotations: Optional[bool] = None


DRY_RUN_HELP = "預設 true：只預覽不寫入。要真正執行必須明確傳 false。"


class BatchValidateIn(BatchRef):
    kind: Literal["tms", "standard", "pano"]
    need_images: bool = True


class _FlatUpload(BatchRef):
    project_name: Optional[str] = None
    specified_dates: Optional[list[DateStr]] = Field(None, description="只處理這些日期（YYYY-MM-DD）")
    cutoff_date: Optional[DateStr] = None
    use_upload_set: bool = Field(False, description="使用 UploadSet API（預設關閉）")
    features: Optional[Features] = None
    dry_run: bool = Field(True, description=DRY_RUN_HELP)


class TmsUploadIn(_FlatUpload):
    vehicle_type: Optional[Literal["CAR", "MOTORCYCLE"]] = Field(None, description="決定切序列的閾值；僅交工有此欄位")


class StandardUploadIn(_FlatUpload):
    """標準 JSONL 的序列、屬性與辨識框都寫在檔案內，所以沒有 vehicle_type。"""


class FlatBackfillIn(InputRef):
    features: Optional[Features] = None
    dry_run: bool = Field(True, description=DRY_RUN_HELP)


class PanoUploadIn(BatchRef):
    title_prefix: Optional[str] = Field(None, description="dry_run=false 時必填且非空")
    confirm_target: Optional[str] = Field(None, description="dry_run=false 時必填，須與設定的 GeoVisio 網址相同")
    limit: int = Field(100, ge=1, le=100, description="本次最多處理張數")
    concurrency: Literal[1, 2] = 1
    dry_run: bool = Field(True, description=DRY_RUN_HELP)


class PanoBackfillIn(InputRef):
    title_prefix: Optional[str] = Field(None, description="dry_run=false 時必填且非空")
    confirm_target: Optional[str] = Field(None, description="dry_run=false 時必填")
    collection_id: Optional[UuidStr] = Field(None, description="備援序列 ID（仍須通過護欄：不得是受保護序列）")
    dry_run: bool = Field(True, description=DRY_RUN_HELP)


class PanoVisibilityIn(PanoBackfillIn):
    visible: bool = Field(..., description="目標可見度")
    confirm_publish: bool = Field(False, description="visible=true（公開）時必須為 true")


class PanoVerifyIn(InputRef):
    collection_id: UuidStr
    heading_tol: float = Field(1.0, ge=0, le=180)
    tile_sample: int = Field(20, ge=0, le=500)
