"""C. 平面：交工（tms）與標準（standard）的上傳與回填。

兩種各有自己的端點與參數欄位，沒有 `adapter` 參數（轉接器由端點決定）。
"""

from __future__ import annotations

import asyncio
from typing import Any, Optional

from fastapi import APIRouter, Depends, Header
from pydantic import BaseModel

from src.service.api.requests import FlatBackfillIn, StandardUploadIn, TmsUploadIn
from src.service.api.schemas import JobAccepted
from src.service.api.state import ServiceState, get_state, require_api_key, submit_job

router = APIRouter(dependencies=[Depends(require_api_key)])


def _params(body: BaseModel) -> dict[str, Any]:
    """請求轉成任務參數：略過沒填的欄位，features 只留有填的旗標。"""
    return body.model_dump(exclude_none=True, exclude={"features"}) | {
        **({"features": body.features.model_dump(exclude_none=True)} if getattr(body, "features", None) else {})
    }


async def _submit(
    state: ServiceState, kind: str, job_type: str, body: BaseModel, idempotency_key: Optional[str], *, need_images: bool
) -> dict[str, Any]:
    # 解析批次要列資料夾、逐一 stat（掛載資料夾上很慢），放到執行緒
    resolved = await asyncio.to_thread(
        state.volume.resolve_batch,
        kind,
        batch=getattr(body, "batch", None),
        input=getattr(body, "input", None),
        images=getattr(body, "images", None),
        need_images=need_images,
    )
    return await submit_job(state, job_type, _params(body), resolved.to_dict(), idempotency_key)


@router.post("/tms/uploads", response_model=JobAccepted, status_code=202, tags=["平面：交工"],
             summary="交工 CSV 上傳（dry_run 預設 true：只產出計畫）")
async def tms_upload(
    body: TmsUploadIn,
    idempotency_key: Optional[str] = Header(None, alias="Idempotency-Key"),
    state: ServiceState = Depends(get_state),
) -> dict:
    return await _submit(state, "tms", "tms_upload", body, idempotency_key, need_images=True)


@router.post("/tms/backfills", response_model=JobAccepted, status_code=202, tags=["平面：交工"],
             summary="交工：為已上傳的照片回填屬性（語意、辨識框、方位角）")
async def tms_backfill(
    body: FlatBackfillIn,
    idempotency_key: Optional[str] = Header(None, alias="Idempotency-Key"),
    state: ServiceState = Depends(get_state),
) -> dict:
    return await _submit(state, "tms", "tms_backfill", body, idempotency_key, need_images=False)


@router.post("/standard/uploads", response_model=JobAccepted, status_code=202, tags=["平面：標準"],
             summary="標準 JSONL 上傳（dry_run 預設 true：只產出計畫）")
async def standard_upload(
    body: StandardUploadIn,
    idempotency_key: Optional[str] = Header(None, alias="Idempotency-Key"),
    state: ServiceState = Depends(get_state),
) -> dict:
    return await _submit(state, "standard", "standard_upload", body, idempotency_key, need_images=True)


@router.post("/standard/backfills", response_model=JobAccepted, status_code=202, tags=["平面：標準"],
             summary="標準：為已上傳的照片回填屬性")
async def standard_backfill(
    body: FlatBackfillIn,
    idempotency_key: Optional[str] = Header(None, alias="Idempotency-Key"),
    state: ServiceState = Depends(get_state),
) -> dict:
    return await _submit(state, "standard", "standard_backfill", body, idempotency_key, need_images=False)
