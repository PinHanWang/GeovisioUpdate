"""E. 360 前處理（影片 → 照片）。

流程：`POST /pano/prepare` 開始 → 任務停在「方向確認」閘門（結果 `awaiting_direction_confirmation`）→
用兩支 `GET` 看方向檢查圖 → `POST /pano/prepare/{job_id}/continue` 確認後繼續 → 輸出凍結 → 用同一個專案名稱上傳。

安全重點：
1. 沒有任何請求欄位能指定輸出位置或略過方向確認；`direction_confirmed` 只能走 `continue`。
2. 已凍結的專案不能重做（開始上傳後不得重產 JSONL 或 JPG）；輸入或參數與先前不同也拒絕（見 `prepare.request_fingerprint`）。
3. 看圖端點只服務方向檢查圖白名單檔名，且需要金鑰（瀏覽器直接開網址帶不了金鑰，所以只能在 Swagger 內看）。
"""

from __future__ import annotations

import asyncio
from typing import Any, Callable, Optional

from fastapi import APIRouter, Depends, Header
from fastapi.responses import FileResponse

from src.service import prepare
from src.service.api.requests import PanoPrepareContinueIn, PanoPrepareIn
from src.service.api.schemas import DirectionCheckList, JobAccepted
from src.service.api.state import ServiceState, accepted_body, get_state, require_api_key, submit_job
from src.service.errors import GUARD_REJECTED, JOB_STATE_CONFLICT, ServiceError
from src.service.jobs.models import JobStatus
from src.service.jobs.prepare_executor import OUTCOME_GATE, normalized_params, resolve_params

router = APIRouter(tags=["360 前處理"], dependencies=[Depends(require_api_key)])

PREPARE_TYPE = "pano_prepare"


def _resolved(state: ServiceState, inputs: prepare.PrepareInputs) -> dict[str, Any]:
    """寫進任務的 `resolved`：讓使用者確認用了哪個專案、哪些檔案，以及輸出會在哪裡。"""
    return {
        "kind": "video",
        "project": inputs.project,
        "video_dir": str(inputs.project_dir),
        "insv": [p.name for p in inputs.insv],
        "mp4": inputs.mp4.name,
        "gpx": inputs.gpx.name if inputs.gpx else None,
        "output_dir": str(inputs.out_dir),
        "host_output_dir": prepare.host_path(state.config.host_volume_label, "output", "prepare", inputs.project),
    }


def _active_prepare_job(state: ServiceState, project: str) -> Optional[str]:
    """同一個專案已有進行中（排隊或執行）的真正前處理任務就回傳它的 ID（查任務索引，不讀任何 job.json）。"""
    return state.store.find_active(PREPARE_TYPE, project)


def _precheck(state: ServiceState, inputs: prepare.PrepareInputs, params: dict[str, Any], idempotency_key: Optional[str]) -> None:
    """真正執行前的同步檢查，不通過就立刻回錯誤、不建立任務。同一把 Idempotency-Key 的重送略過（交給排程器驗證內容）。"""
    if idempotency_key and state.store.find_by_idempotency_key(idempotency_key) is not None:
        return
    fingerprint = prepare.request_fingerprint(inputs, normalized_params(params))
    prepare.check_not_frozen(inputs.out_dir)
    prepare.check_request_matches(inputs.out_dir, fingerprint)
    if params.get("direction_confirmed"):
        # 確認方向只對「真的停在閘門」的資料夾有意義（資料夾可能被人刪掉重建；沒看過新的檢查圖就不能確認）
        prepare.check_ready_to_continue(inputs.out_dir, fingerprint)
    prepare.check_disk_space(state.volume.prepare_root, state.config.prepare_min_free_gib)
    prepare.check_tools()


def _no_active_guard(state: ServiceState, project: str) -> Callable[[], None]:
    """交給排程器在**提交的鎖內**執行的檢查：同一專案同時只能有一個進行中的前處理。

    放在鎖內才是原子的：只在鎖外先查再提交，兩個同時到達的請求會都通過，第二個之後才在執行時失敗，
    而且錯誤會被記成使用者的問題。冪等重送（同一把 Idempotency-Key）在排程器內早於這個檢查就回傳原任務。
    """

    def guard() -> None:
        active = _active_prepare_job(state, project)
        if active is not None:
            raise ServiceError(
                JOB_STATE_CONFLICT,
                f"專案 {project} 已有進行中的前處理任務 {active}；請等它結束或先取消",
                http_status=409,
                details={"job_id": active},
            )

    return guard


@router.post("/pano/prepare", response_model=JobAccepted, status_code=202,
             summary="開始 360 前處理（預設預演；停在方向確認閘門）")
async def pano_prepare(
    body: PanoPrepareIn,
    idempotency_key: Optional[str] = Header(None, alias="Idempotency-Key"),
    state: ServiceState = Depends(get_state),
) -> dict:
    inputs = await asyncio.to_thread(
        prepare.resolve_inputs, state.volume, body.project, body.insv, body.mp4, body.gpx
    )
    params = body.model_dump(exclude_none=True)
    params["direction_confirmed"] = False  # 初次一定是 false；只有 continue 能設成 true
    if not body.dry_run:
        await asyncio.to_thread(_precheck, state, inputs, params, idempotency_key or None)
    guard = None if body.dry_run else _no_active_guard(state, inputs.project)
    return await submit_job(state, PREPARE_TYPE, params, _resolved(state, inputs), idempotency_key, guard=guard)


@router.post("/pano/prepare/{job_id}/continue", response_model=JobAccepted, status_code=202,
             summary="確認方向無誤，繼續前處理（寫入中繼資料並凍結）")
async def pano_prepare_continue(
    job_id: str,
    body: PanoPrepareContinueIn,
    idempotency_key: Optional[str] = Header(None, alias="Idempotency-Key"),
    state: ServiceState = Depends(get_state),
) -> dict:
    if body.direction_confirmed is not True:
        raise ServiceError(
            GUARD_REJECTED,
            "必須明確傳 direction_confirmed=true，表示你已看過方向檢查圖並確認畫面中央是車頭",
            http_status=422,
            details={"guard": "direction_confirmed"},
        )
    old = await asyncio.to_thread(state.manager.get, job_id)
    result = old.result or {}
    if (
        old.type != PREPARE_TYPE
        or old.status != JobStatus.SUCCEEDED
        or result.get("outcome") != OUTCOME_GATE
        or old.params.get("dry_run", True)
    ):
        raise ServiceError(
            JOB_STATE_CONFLICT,
            f"任務 {job_id} 不是停在方向確認的前處理任務（只有結果為 {OUTCOME_GATE} 的任務可以繼續）",
            http_status=409,
            details={"type": old.type, "status": old.status.value, "outcome": result.get("outcome")},
        )
    inputs = await asyncio.to_thread(resolve_params, old.params, state.volume)
    params = {**old.params, "direction_confirmed": True}
    await asyncio.to_thread(_precheck, state, inputs, params, idempotency_key or None)
    job = await state.manager.submit_async(
        PREPARE_TYPE, params, dict(old.resolved), idempotency_key=idempotency_key or None, resumed_from=old.id,
        guard=_no_active_guard(state, inputs.project),
    )
    return accepted_body(job)


@router.get("/pano/prepare/{project}/direction-check", response_model=DirectionCheckList,
            summary="列出方向檢查圖")
async def list_direction_checks(project: str, state: ServiceState = Depends(get_state)) -> dict:
    items = await asyncio.to_thread(prepare.list_direction_checks, state.volume, project)
    return {"project": project, "count": len(items), "items": items}


@router.get(
    "/pano/prepare/{project}/direction-check/{name}",
    summary="取得單張方向檢查圖（image/jpeg）",
    response_class=FileResponse,
    responses={200: {"description": "JPEG 圖片", "content": {"image/jpeg": {"schema": {"type": "string", "format": "binary"}}}}},
)
async def get_direction_check(project: str, name: str, state: ServiceState = Depends(get_state)) -> FileResponse:
    path = await asyncio.to_thread(prepare.direction_check_file, state.volume, project, name)
    # 不快取：重做前處理後同名的圖內容會不同
    return FileResponse(path, media_type="image/jpeg", headers={"Cache-Control": "no-store"})
