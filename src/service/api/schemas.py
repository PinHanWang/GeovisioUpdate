"""回應模型（供 OpenAPI 文件使用）。"""

from __future__ import annotations

from typing import Any, Optional

from pydantic import BaseModel


class ErrorOut(BaseModel):
    code: str
    message: str
    details: dict[str, Any] = {}


class JobOut(BaseModel):
    id: str
    type: str
    status: str
    params: dict[str, Any]
    resolved: dict[str, Any]
    created_at: str
    started_at: Optional[str] = None
    finished_at: Optional[str] = None
    progress: dict[str, Any]
    result: Optional[dict[str, Any]] = None
    error: Optional[dict[str, Any]] = None
    resumed_from: Optional[str] = None


class JobAccepted(BaseModel):
    """所有寫入類請求（含預演）一律回 202 與這個結構。"""

    job_id: str
    type: str
    status: str
    dry_run: bool
    resolved: dict[str, Any]
    status_url: str


class JobList(BaseModel):
    items: list[JobOut]
    next_cursor: Optional[str] = None


class EventsOut(BaseModel):
    job_id: str
    events: list[dict[str, Any]]
    last_seq: int


class ArtifactOut(BaseModel):
    name: str
    size: int
