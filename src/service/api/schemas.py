"""回應模型（供 OpenAPI 文件使用）。"""

from __future__ import annotations

from typing import Any, Optional

from pydantic import BaseModel, Field


class ErrorOut(BaseModel):
    """所有錯誤的統一格式。請依 `code` 判斷，不要依 `message` 的文字。"""

    code: str = Field(..., description="穩定的錯誤碼，例如 `BATCH_NOT_FOUND`")
    message: str = Field(..., description="給人看的說明；不含機密")
    details: dict[str, Any] = Field(default_factory=dict, description="補充資訊，內容依錯誤碼而異（例如 `available`、`guard`）")


class JobOut(BaseModel):
    id: str = Field(..., description="任務 ID")
    type: str = Field(..., description="任務類型，例如 `standard_upload`、`pano_verify`")
    status: str = Field(..., description="`queued`、`running`、`succeeded`、`failed`、`cancelled`、`interrupted`")
    params: dict[str, Any] = Field(..., description="建立任務時的請求參數")
    resolved: dict[str, Any] = Field(..., description="實際解析到的輸入與影像位置，請確認是你要的資料夾")
    created_at: str = Field(..., description="建立時間（UTC，ISO 8601）")
    started_at: Optional[str] = Field(None, description="開始執行的時間；還在排隊時為 null")
    finished_at: Optional[str] = Field(None, description="結束時間；還沒結束時為 null")
    progress: dict[str, Any] = Field(..., description="進度：已完成與失敗的序列數、目前的序列；360 另有照片張數")
    result: Optional[dict[str, Any]] = Field(None, description="結果。預演有 `plan`；平面任務有 `stats`、`outcome`、`warnings`、`effective`、`artifacts`")
    error: Optional[dict[str, Any]] = Field(None, description="失敗原因：`code`、`message`、`details`；沒有失敗時為 null")
    resumed_from: Optional[str] = Field(None, description="這是接續哪個任務而建立的；不是接續時為 null")


class JobAccepted(BaseModel):
    """所有寫入類請求（含預演）一律回 202 與這個結構。"""

    job_id: str = Field(..., description="新任務的 ID；用 `GET /jobs/{job_id}` 查進度與結果")
    type: str = Field(..., description="任務類型")
    status: str = Field(..., description="建立當下的狀態，通常是 `queued`")
    dry_run: bool = Field(..., description="是否為預演（只預覽、不寫入）")
    resolved: dict[str, Any] = Field(..., description="實際解析到的輸入與影像位置")
    status_url: str = Field(..., description="查詢這個任務的網址路徑")


class JobList(BaseModel):
    items: list[JobOut] = Field(..., description="這一頁的任務，由新到舊")
    next_cursor: Optional[str] = Field(None, description="下一頁的游標；沒有下一頁時為 null")


class EventsOut(BaseModel):
    job_id: str = Field(..., description="任務 ID")
    events: list[dict[str, Any]] = Field(..., description="進度事件，依序號遞增；每個有 `seq`、`ts`、`kind`、`data`")
    last_seq: int = Field(..., description="本次回傳的最後一個序號；下次輪詢把它當作 `after`")
    has_more: bool = Field(..., description="後面還有沒回傳的事件（超過 `limit`）；為 true 時請立刻用 `last_seq` 再取一次")


class ArtifactOut(BaseModel):
    name: str = Field(..., description="產出檔案的檔名")
    size: int = Field(..., description="檔案大小（位元組）")


class DirectionCheckItem(BaseModel):
    name: str = Field(..., description="檢查圖檔名，格式 `pair<組>_<a|b>_<front|full>.jpg`")
    pair: int = Field(..., description="第幾組：每組是速度最高處、相隔約 3 秒的兩個影格")
    role: str = Field(..., description="`a` 是較早的影格，`b` 是約 3 秒後的影格")
    variant: str = Field(..., description="`front` 是畫面中央 1/4 寬的裁切（看車頭方向用）；`full` 是整張縮成 1920×960")
    size_bytes: int = Field(..., description="檔案大小（位元組）")


class DirectionCheckList(BaseModel):
    project: str = Field(..., description="專案名稱")
    count: int = Field(..., description="檢查圖張數")
    items: list[DirectionCheckItem] = Field(..., description="檢查圖，依組別排序；用 `GET .../direction-check/{name}` 取得圖片")
