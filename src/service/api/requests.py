"""請求模型。

一律 `extra="forbid"`：未知欄位直接 422，所以沒有任何方式能夾帶「放寬護欄」的參數
（例如 `state_dir`、`allowed_ports`）。
"""

from __future__ import annotations

from typing import Annotated, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator

from src.service.prepare import PROJECT_PATTERN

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

    enable_semantics_upload: Optional[bool] = Field(None, description="寫入照片的語意標籤（速度、AI 信心度等）")
    enable_annotations_upload: Optional[bool] = Field(None, description="寫入辨識框")
    enable_keyname_semantic: Optional[bool] = Field(None, description="在語意標籤中加上 `keyname`")
    enable_ai_percentage_semantic: Optional[bool] = Field(None, description="在語意標籤中加上 AI 信心度")
    enable_heading_calculation: Optional[bool] = Field(None, description="依軌跡計算並寫入方位角")
    enable_collection_semantics_upload: Optional[bool] = Field(None, description="寫入序列層級的語意標籤（專案、車種、日期等）")
    overwrite_existing_semantics: Optional[bool] = Field(None, description="已有的語意標籤與新值不同時，是否覆寫")
    overwrite_existing_annotations: Optional[bool] = Field(None, description="已有的辨識框與新值不同時，是否覆寫")


DRY_RUN_HELP = "預設 true：只預覽不寫入。要真正執行必須明確傳 false。"


class BatchValidateIn(BatchRef):
    kind: Literal["tms", "standard", "pano"] = Field(..., description="批次種類：`tms`（交工 CSV）、`standard`（標準 JSONL）、`pano`（360 全景）")
    need_images: bool = Field(True, description="是否檢查影像。回填與 360 補寫不需要影像時設為 `false`")


class _FlatUpload(BatchRef):
    project_name: Optional[str] = Field(None, description="專案名稱，寫進序列的 `project` 屬性；不填則用設定檔的值")
    specified_dates: Optional[list[DateStr]] = Field(
        None, description="只處理這些日期（YYYY-MM-DD）。優先於 `cutoff_date`；不給（或給空陣列）就不篩日期"
    )
    cutoff_date: Optional[DateStr] = Field(
        None, description="略過比這一天更早的日期，只處理這一天（含）以後的資料（YYYY-MM-DD）；不給就不篩選"
    )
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
    concurrency: Literal[1, 2] = Field(1, description="上傳並行數，只能是 1 或 2（上限由護欄固定）")
    dry_run: bool = Field(True, description=DRY_RUN_HELP)


class PanoBackfillIn(InputRef):
    title_prefix: Optional[str] = Field(None, description="dry_run=false 時必填且非空")
    confirm_target: Optional[str] = Field(None, description="dry_run=false 時必填")
    collection_id: Optional[UuidStr] = Field(None, description="備援序列 ID（仍須通過護欄：不得是受保護序列）")
    dry_run: bool = Field(True, description=DRY_RUN_HELP)


class PanoVisibilityIn(PanoBackfillIn):
    visible: bool = Field(..., description="目標可見度")
    confirm_publish: bool = Field(False, description="真正執行（`dry_run: false`）且 `visible` 為 true（公開）時必須為 true；預演不需要")


class PanoVerifyIn(InputRef):
    collection_id: UuidStr = Field(..., description="伺服器上要驗證的序列 ID（UUID）")
    heading_tol: float = Field(1.0, ge=0, le=180, description="方位角容許的角度誤差（度，已考量 0° 與 360° 相連）")
    tile_sample: int = Field(20, ge=0, le=500, description="抽查幾張照片的圖磚（網頁縮放瀏覽用的小圖塊）是否可讀；0 表示不抽查")


class PanoPrepareIn(Strict):
    """360 前處理：把原始影片抽成全景照片、算位置與方位角、寫入中繼資料並凍結。

    沒有 `direction_confirmed` 欄位：方向確認只能走 `POST /pano/prepare/{job_id}/continue`。
    """

    project: str = Field(
        ..., pattern=PROJECT_PATTERN.pattern,
        description="專案名稱：同時是 `video/<專案>/`（原始影片）與 `output/prepare/<專案>/`（輸出）的資料夾名",
    )
    insv: list[str] = Field(
        ..., min_length=1, max_length=8,
        description="原始 `.insv` 檔名（依時間順序），放在 `video/<專案>/` 內；只收檔名，不收路徑",
    )
    mp4: str = Field(..., description="Studio 匯出的整段全景 `.mp4` 檔名（方向鎖定必須關閉），放在 `video/<專案>/` 內")
    gpx: Optional[str] = Field(None, description="選用：外部 `.gpx` 檔名，只與內嵌 GPS 比對，不參與計算")
    sequence_id: Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_][A-Za-z0-9_.-]{0,63}$")] = Field(
        ...,
        description=(
            "寫進 `records.jsonl` 的序列識別（英數、底線、`.`、`-`，不能以 `.` 或 `-` 開頭）。"
            "上傳後不得重產資料，需要重做就用新的 ID 與新的專案名稱"
        ),
    )
    sequence_title: str = Field(
        ..., min_length=1, max_length=200, description="序列標題，上傳後顯示在平台上；不能以 `-` 開頭"
    )
    interval_sec: float = Field(1.0, gt=0, le=60, allow_inf_nan=False, description="選幀間隔（秒）；預設 1 秒抽一張")
    min_move_m: Optional[float] = Field(
        None, ge=0, allow_inf_nan=False, description="距離上一張不足這個公尺數就略過；不給則用模組預設"
    )
    expected_duration_sec: Optional[float] = Field(
        None, gt=0, le=86400, allow_inf_nan=False,
        description=(
            "選用：預期 `.mp4` 的總長度（秒）。不給就用這批 `.insv` 軌跡的時間跨度推算，"
            "所以換任何影片都不必填；長度差很多（拿錯影片）仍會在抽幀前被擋下"
        ),
    )
    duration_tolerance_sec: Optional[float] = Field(
        None, gt=0, le=3600, allow_inf_nan=False,
        description="選用：長度允許誤差（秒）。不給用 max(30 秒, 長度的 1%)",
    )
    expected_timecode: Optional[Annotated[str, StringConstraints(pattern=r"^\d{2}:\d{2}:\d{2}[:;]\d{2}$")]] = Field(
        None,
        description="選用：預期 `.mp4` 的起始 timecode（`HH:MM:SS:FF`）。不給就不檢查（timecode 無法由軌跡推算）",
    )
    dry_run: bool = Field(True, description="預設 true：只列出將執行的步驟與前置檢查結果，不執行也不寫檔。要真正開始必須明確傳 false。")


    @field_validator("sequence_title")
    @classmethod
    def _title_is_safe(cls, value: str) -> str:
        """標題會以獨立的 argv 項目傳給 `embed_metadata`：以 `-` 開頭會被當成選項，要等到方向確認之後才失敗。
        控制字元（換行等）也不收。"""
        if value.startswith("-"):
            raise ValueError("sequence_title 不能以 - 開頭")
        if any(ord(char) < 32 for char in value):
            raise ValueError("sequence_title 不能含控制字元")
        return value


class PanoPrepareContinueIn(Strict):
    direction_confirmed: bool = Field(
        ...,
        description=(
            "必須明確傳 `true`，表示你已看過方向檢查圖並確認『畫面中央是車頭』（前進時前方物體變大、向兩側擴張）。"
            "方向錯的照片會被寫進檔內中繼資料並上傳"
        ),
    )
