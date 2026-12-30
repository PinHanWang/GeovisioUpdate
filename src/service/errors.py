"""服務層的錯誤型別：每個錯誤有固定的錯誤碼，供 API 層轉成 HTTP 回應。"""

from __future__ import annotations

from typing import Any, Optional


class ServiceError(Exception):
    """可預期的服務錯誤。`code` 是穩定的錯誤碼（呼叫端可依此判斷），訊息不得含機密。"""

    def __init__(
        self,
        code: str,
        message: str,
        http_status: int = 400,
        details: Optional[dict[str, Any]] = None,
        result: Optional[dict[str, Any]] = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.http_status = http_status
        self.details = details or {}
        # 任務失敗時仍要保留的結果（例如全部序列失敗時的統計），由 JobManager 存進 `job.result`
        self.result = result

    def to_dict(self) -> dict[str, Any]:
        return {"code": self.code, "message": self.message, "details": self.details}


# 錯誤碼常數（規格第九節）
PATH_NOT_ALLOWED = "PATH_NOT_ALLOWED"
BATCH_NOT_FOUND = "BATCH_NOT_FOUND"
AMBIGUOUS_NAME = "AMBIGUOUS_NAME"
WRONG_FILE_TYPE = "WRONG_FILE_TYPE"
VALIDATION_ERROR = "VALIDATION_ERROR"
GUARD_REJECTED = "GUARD_REJECTED"
VOLUME_NOT_MOUNTED = "VOLUME_NOT_MOUNTED"
FILES_CHANGING = "FILES_CHANGING"
JOB_NOT_FOUND = "JOB_NOT_FOUND"
JOB_STATE_CONFLICT = "JOB_STATE_CONFLICT"
SERVICE_STOPPING = "SERVICE_STOPPING"
IDEMPOTENCY_CONFLICT = "IDEMPOTENCY_CONFLICT"
# 360 前處理
PREPARE_OUTPUT_FROZEN = "PREPARE_OUTPUT_FROZEN"        # 輸出已凍結（有 SHA256SUMS.txt），不可重做
PREPARE_PARAMS_MISMATCH = "PREPARE_PARAMS_MISMATCH"    # 輸出資料夾是用不同的輸入或參數產生的
PREPARE_NOT_FROZEN = "PREPARE_NOT_FROZEN"              # 前處理輸出尚未凍結，不可當作上傳來源
PREPARE_TOOLS_MISSING = "PREPARE_TOOLS_MISSING"        # 找不到 ffmpeg、ffprobe 或 exiftool
INSUFFICIENT_DISK_SPACE = "INSUFFICIENT_DISK_SPACE"    # 輸出位置的剩餘空間不足
