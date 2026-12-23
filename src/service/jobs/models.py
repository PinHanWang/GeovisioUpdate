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
JOB_TYPES = WRITE_TYPES | READ_TYPES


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

    @property
    def needs_write_lock(self) -> bool:
        """寫入類任務要搶寫入鎖。`dry_run`（預設為真）不送寫入請求，視為唯讀。"""
        return self.type in WRITE_TYPES and not self.params.get("dry_run", True)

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
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Job":
        values = dict(data)
        values["status"] = JobStatus(values["status"])
        return cls(**values)
