"""任務（Job）模型。"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Optional


class JobStatus(str, Enum):
    QUEUED = "queued"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"
    INTERRUPTED = "interrupted"


ACTIVE_STATUSES = frozenset({JobStatus.QUEUED, JobStatus.RUNNING})
# 可用 resume 接續的狀態（上傳與 360 流程本來就可續傳，不會重傳）
RESUMABLE_STATUSES = frozenset({JobStatus.INTERRUPTED, JobStatus.FAILED, JobStatus.CANCELLED})

# 會對 GeoVisio 或狀態檔寫入的任務類型；同時只跑 `write_concurrency` 個（預設 1）
WRITE_TYPES = frozenset({
    "tms_upload", "tms_backfill", "standard_upload", "standard_backfill",
    "pano_upload", "pano_annotate", "pano_heading", "pano_visibility",
})
# 唯讀的任務類型，可並行
READ_TYPES = frozenset({"pano_verify"})
# 360 前處理（影片 → 照片）：吃 CPU 與磁碟、不寫 GeoVisio。有自己的鎖（同時只跑 1 個），不與上傳互相排隊
PREPARE_TYPES = frozenset({"pano_prepare"})
JOB_TYPES = WRITE_TYPES | READ_TYPES | PREPARE_TYPES


def request_fingerprint(job_type: str, params: dict[str, Any], resumed_from: Optional[str]) -> str:
    """請求內容的指紋（不含路徑解析結果，因為它是由參數決定的）。"""
    import hashlib
    import json

    payload = json.dumps(
        {"type": job_type, "params": params, "resumed_from": resumed_from},
        sort_keys=True, ensure_ascii=False, default=str,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def default_progress() -> dict[str, Any]:
    return {
        "total_sequences": 0,
        "done_sequences": 0,
        "failed_sequences": 0,
        "current_sequence": None,
        # 照片層級（360 子行程的進度行會更新這兩個欄位；平面任務維持 None）
        "total_pictures": None,
        "done_pictures": None,
    }


@dataclass
class Job:
    id: str
    type: str
    params: dict[str, Any]
    resolved: dict[str, Any] = field(default_factory=dict)
    status: JobStatus = JobStatus.QUEUED
    created_at: str = field(default_factory=utc_now_iso)
    started_at: Optional[str] = None
    finished_at: Optional[str] = None
    progress: dict[str, Any] = field(default_factory=default_progress)
    result: Optional[dict[str, Any]] = None
    error: Optional[dict[str, Any]] = None  # {"code", "message", ...}，不含機密
    resumed_from: Optional[str] = None
    idempotency_key: Optional[str] = None
    # 請求內容（類型、參數、接續來源）的指紋：同一把 Idempotency-Key 必須對應同一份請求
    request_hash: Optional[str] = None

    @property
    def needs_write_lock(self) -> bool:
        """寫入類任務要搶寫入鎖。`dry_run`（預設為真）不送寫入請求，視為唯讀。"""
        return self.type in WRITE_TYPES and not self.params.get("dry_run", True)

    @property
    def needs_prepare_lock(self) -> bool:
        """真正執行的前處理要搶前處理鎖；預演（預設）只做檢查，不搶鎖。"""
        return self.type in PREPARE_TYPES and not self.params.get("dry_run", True)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "type": self.type,
            "params": self.params,
            "resolved": self.resolved,
            "status": self.status.value,
            "created_at": self.created_at,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "progress": self.progress,
            "result": self.result,
            "error": self.error,
            "resumed_from": self.resumed_from,
            "idempotency_key": self.idempotency_key,
            "request_hash": self.request_hash,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Job":
        values = dict(data)
        values["status"] = JobStatus(values["status"])
        return cls(**values)
