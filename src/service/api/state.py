"""服務執行期的共用狀態、認證與提交任務的共用函式。"""

from __future__ import annotations

import secrets
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Optional

from fastapi import Depends, Request, Security
from fastapi.security import APIKeyHeader

from src.config.app_config import AppConfig
from src.service.errors import ServiceError
from src.service.jobs.manager import JobManager
from src.service.jobs.models import Job
from src.service.jobs.store import JobStore
from src.service.service_config import ServiceConfig
from src.service.volume import VolumeLayout

API_PREFIX = "/api/v1"
UNAUTHORIZED = "UNAUTHORIZED"

Probe = Callable[[AppConfig], Awaitable[dict]]


@dataclass
class ServiceState:
    config: ServiceConfig
    volume: VolumeLayout
    store: JobStore
    manager: JobManager
    check_mount: bool
    probe: Probe


def get_state(request: Request) -> ServiceState:
    return request.app.state.service


api_key_header = APIKeyHeader(
    name="X-API-Key",
    auto_error=False,
    description="服務金鑰（環境變數 SERVICE_API_KEY）。與 GeoVisio 的 token 無關。",
)


async def require_api_key(
    key: Optional[str] = Security(api_key_header),
    state: ServiceState = Depends(get_state),
) -> None:
    """金鑰以固定時間比對，避免從回應時間推測金鑰內容。"""
    if not key or not secrets.compare_digest(key.encode("utf-8"), state.config.api_key.encode("utf-8")):
        raise ServiceError(UNAUTHORIZED, "缺少或錯誤的 X-API-Key", http_status=401)


def accepted_body(job: Job) -> dict[str, Any]:
    """所有寫入類請求的回應：任務 ID 與實際解析的位置（使用者可確認用了哪個資料夾）。"""
    return {
        "job_id": job.id,
        "type": job.type,
        "status": job.status.value,
        "dry_run": bool(job.params.get("dry_run", True)),
        "resolved": job.resolved,
        "status_url": f"{API_PREFIX}/jobs/{job.id}",
    }


async def submit_job(
    state: ServiceState,
    job_type: str,
    params: dict[str, Any],
    resolved: dict[str, Any],
    idempotency_key: Optional[str],
    *,
    guard: Optional[Callable[[], None]] = None,
) -> dict[str, Any]:
    """提交任務。建立任務資料夾與 `fsync` 在執行緒內做，不卡住事件迴圈（健康檢查與進度輪詢在同一個迴圈）。

    `guard` 會在提交的鎖內、建立任務之前執行（冪等重送不會執行它），用來做必須與建立任務原子的檢查。
    """
    job = await state.manager.submit_async(
        job_type, params, resolved, idempotency_key=idempotency_key or None, guard=guard
    )
    return accepted_body(job)
