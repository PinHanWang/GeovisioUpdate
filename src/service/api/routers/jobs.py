"""E. 任務。"""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
from typing import Optional

from fastapi import APIRouter, Depends, Header, Query
from fastapi.responses import FileResponse, PlainTextResponse

from src.service.api.schemas import ArtifactOut, EventsOut, JobAccepted, JobList, JobOut
from src.service.api.state import ServiceState, accepted_body, get_state, require_api_key
from src.service.errors import JOB_NOT_FOUND, VALIDATION_ERROR, ServiceError
from src.service.jobs.store import tail_lines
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
    # 篩選、排序、分頁都在記憶體索引上做，只讀這一頁的 job.json；放到執行緒
    page, next_cursor = await asyncio.to_thread(
        state.manager.list_page, status=status, job_type=type, limit=limit, cursor=cursor
    )
    return {"items": [j.to_dict() for j in page], "next_cursor": next_cursor}


@router.get("/jobs/{job_id}", response_model=JobOut, summary="任務狀態、解析路徑、進度與結果")
async def get_job(job_id: str, state: ServiceState = Depends(get_state)) -> dict:
    job = await asyncio.to_thread(state.manager.get, job_id)  # 已結束的任務要從磁碟載入，`result` 可能數 MB
    return job.to_dict()


@router.get("/jobs/{job_id}/events", response_model=EventsOut, summary="進度事件（以序號輪詢）")
async def get_events(
    job_id: str,
    after: int = Query(0, ge=0, description="只回傳序號大於此值的事件"),
    limit: int = Query(1000, ge=1, le=5000, description="最多回傳幾筆；還有更多時 `has_more` 為 true，把 `last_seq` 當作下次的 `after`"),
    state: ServiceState = Depends(get_state),
) -> dict:
    def read() -> dict:
        state.manager.get(job_id)  # 不存在就 404
        events = state.store.read_events(job_id, after_seq=after, limit=limit)
        last_seq = events[-1]["seq"] if events else after
        return {"job_id": job_id, "events": events, "last_seq": last_seq, "has_more": last_seq < state.store.event_count(job_id)}

    return await asyncio.to_thread(read)


@router.get("/jobs/{job_id}/logs", response_class=PlainTextResponse, summary="日誌尾端（純文字）")
async def get_logs(
    job_id: str,
    tail: int = Query(200, ge=1, le=5000),
    state: ServiceState = Depends(get_state),
) -> str:
    def read_tail() -> str:
        state.manager.get(job_id)
        return tail_lines(state.store.log_path(job_id), tail)  # 從檔尾往回讀，不讀整個日誌

    return await asyncio.to_thread(read_tail)


@router.get("/jobs/{job_id}/artifacts", response_model=list[ArtifactOut], summary="列出處理結果與失敗清單")
async def list_artifacts(job_id: str, state: ServiceState = Depends(get_state)) -> list[dict]:
    def collect() -> list[dict]:
        state.manager.get(job_id)
        folder = state.store.artifacts_dir(job_id)
        with os.scandir(folder) as entries:
            return sorted(
                ({"name": e.name, "size": e.stat().st_size} for e in entries if e.is_file()), key=lambda item: item["name"]
            )

    return await asyncio.to_thread(collect)


@router.get("/jobs/{job_id}/artifacts/{name}", summary="下載單一產出檔案")
async def download_artifact(job_id: str, name: str, state: ServiceState = Depends(get_state)) -> FileResponse:
    def locate() -> Path:
        state.manager.get(job_id)
        path = state.store.artifacts_dir(job_id) / name
        # 只接受單層檔名：拒絕任何路徑分隔、`..` 與不存在的檔案
        if name in ("", ".", "..") or "/" in name or "\\" in name or not path.is_file():
            raise ServiceError(JOB_NOT_FOUND, f"找不到產出檔案: {name}", http_status=404)
        return path

    return FileResponse(await asyncio.to_thread(locate), filename=name)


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
    job = await state.manager.resume_async(job_id, idempotency_key=idempotency_key or None)
    return accepted_body(job)
