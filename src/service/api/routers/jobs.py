"""E. 任務。"""

from __future__ import annotations

import asyncio
from collections import deque
from typing import Optional

from fastapi import APIRouter, Depends, Header, Query
from fastapi.responses import FileResponse, PlainTextResponse

from src.service.api.schemas import ArtifactOut, EventsOut, JobAccepted, JobList, JobOut
from src.service.api.state import ServiceState, accepted_body, get_state, require_api_key
from src.service.errors import JOB_NOT_FOUND, VALIDATION_ERROR, ServiceError
from src.service.jobs.models import JOB_TYPES, JobStatus

router = APIRouter(tags=["任務"], dependencies=[Depends(require_api_key)])


@router.get("/jobs", response_model=JobList, summary="任務列表（由新到舊）")
async def list_jobs(
    status: Optional[JobStatus] = Query(None),
    type: Optional[str] = Query(None, description="任務類型"),
    limit: int = Query(50, ge=1, le=200),
    cursor: Optional[str] = Query(None, description="上一頁最後一筆的任務 ID"),
    state: ServiceState = Depends(get_state),
) -> dict:
    if type is not None and type not in JOB_TYPES:
        raise ServiceError(VALIDATION_ERROR, f"未知的任務類型: {type}", http_status=422)
    # 讀最多一萬個 job.json，放到執行緒
    jobs = await asyncio.to_thread(state.manager.list_jobs, status=status, job_type=type, limit=10_000)
    if cursor:
        ids = [j.id for j in jobs]
        if cursor not in ids:
            raise ServiceError(VALIDATION_ERROR, "cursor 無效", http_status=422)
        jobs = jobs[ids.index(cursor) + 1:]
    page = jobs[:limit]
    return {
        "items": [j.to_dict() for j in page],
        "next_cursor": page[-1].id if len(jobs) > limit else None,
    }


@router.get("/jobs/{job_id}", response_model=JobOut, summary="任務狀態、解析路徑、進度與結果")
async def get_job(job_id: str, state: ServiceState = Depends(get_state)) -> dict:
    return state.manager.get(job_id).to_dict()


@router.get("/jobs/{job_id}/events", response_model=EventsOut, summary="進度事件（以序號輪詢）")
async def get_events(
    job_id: str,
    after: int = Query(0, ge=0, description="只回傳序號大於此值的事件"),
    state: ServiceState = Depends(get_state),
) -> dict:
    state.manager.get(job_id)  # 不存在就 404
    events = state.store.read_events(job_id, after_seq=after)
    return {"job_id": job_id, "events": events, "last_seq": events[-1]["seq"] if events else after}


@router.get("/jobs/{job_id}/logs", response_class=PlainTextResponse, summary="日誌尾端（純文字）")
async def get_logs(
    job_id: str,
    tail: int = Query(200, ge=1, le=5000),
    state: ServiceState = Depends(get_state),
) -> str:
    state.manager.get(job_id)
    path = state.store.log_path(job_id)

    def read_tail() -> str:
        if not path.is_file():
            return ""
        with path.open(encoding="utf-8", errors="replace") as handle:
            return "".join(deque(handle, maxlen=tail))

    return await asyncio.to_thread(read_tail)


@router.get("/jobs/{job_id}/artifacts", response_model=list[ArtifactOut], summary="列出處理結果與失敗清單")
async def list_artifacts(job_id: str, state: ServiceState = Depends(get_state)) -> list[dict]:
    state.manager.get(job_id)
    folder = state.store.artifacts_dir(job_id)
    return [{"name": p.name, "size": p.stat().st_size} for p in sorted(folder.iterdir()) if p.is_file()]


@router.get("/jobs/{job_id}/artifacts/{name}", summary="下載單一產出檔案")
async def download_artifact(job_id: str, name: str, state: ServiceState = Depends(get_state)) -> FileResponse:
    state.manager.get(job_id)
    folder = state.store.artifacts_dir(job_id)
    path = folder / name
    # 只接受單層檔名：拒絕任何路徑分隔、`..` 與不存在的檔案
    if name in ("", ".", "..") or "/" in name or "\\" in name or not path.is_file():
        raise ServiceError(JOB_NOT_FOUND, f"找不到產出檔案: {name}", http_status=404)
    return FileResponse(path, filename=name)


@router.post("/jobs/{job_id}/cancel", response_model=JobOut, summary="取消任務（協作式；上傳可續傳，取消是安全的）")
async def cancel_job(job_id: str, state: ServiceState = Depends(get_state)) -> dict:
    return state.manager.cancel(job_id).to_dict()


@router.post("/jobs/{job_id}/resume", response_model=JobAccepted, status_code=202,
             summary="接續 interrupted、failed、cancelled 的任務（建立新任務）")
async def resume_job(
    job_id: str,
    idempotency_key: Optional[str] = Header(None, alias="Idempotency-Key"),
    state: ServiceState = Depends(get_state),
) -> dict:
    job = state.manager.resume(job_id, idempotency_key=idempotency_key or None)
    return accepted_body(job)
