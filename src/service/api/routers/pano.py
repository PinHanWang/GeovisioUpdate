"""D. 360 全景。

非預演（`dry_run=false`）的請求先在這裡同步過一遍護欄，不通過就立刻回 422（`details.guard` 指出是哪一道）；
通過後才提交任務。任務本身以子行程執行 CLI，CLI 內還有同一套護欄（雙重檢查，護欄邏輯只有 `src/pano/guards.py` 一份）。

沒有任何請求欄位能放寬護欄：欄位模型是 `extra="forbid"`，也沒有 `state_dir`、`allowed_ports` 之類的參數。
"""

from __future__ import annotations

import asyncio
import json
from typing import Any, Optional

from fastapi import APIRouter, Depends, Header
from pydantic import BaseModel

from src.config.app_config import AppConfig
from src.pano import guards
from src.service.api.requests import PanoBackfillIn, PanoUploadIn, PanoVerifyIn, PanoVisibilityIn
from src.service.api.schemas import JobAccepted
from src.service.api.state import ServiceState, get_state, require_api_key, submit_job
from src.service.errors import GUARD_REJECTED, ServiceError

router = APIRouter(tags=["360 全景"], dependencies=[Depends(require_api_key)])

# 護欄例外類別 → 對外的護欄名稱（放進錯誤的 details.guard）
GUARD_NAMES: dict[type, str] = {
    guards.TargetUrlGuardError: "target_url",
    guards.ConfirmTargetGuardError: "confirm_target",
    guards.TitlePrefixGuardError: "title_prefix",
    guards.PictureLimitGuardError: "picture_limit",
    guards.ConcurrencyGuardError: "concurrency",
    guards.ProtectedCollectionGuardError: "protected_collection",
    guards.StateDirGuardError: "state_dir",
    guards.CollectionRegistryGuardError: "collection_registry",
}


def _guard_error(exc: guards.PanoGuardError) -> ServiceError:
    return ServiceError(
        GUARD_REJECTED, str(exc), http_status=422, details={"guard": GUARD_NAMES.get(type(exc), "unknown")}
    )


def precheck_guards(
    body: BaseModel,
    *,
    mode: str,
    limit: Optional[int] = None,
    concurrency: Optional[int] = None,
) -> None:
    """非預演時，同步檢查會被 CLI 擋下的護欄；預演不需要（不連線、不寫入）。"""
    if body.dry_run:  # type: ignore[attr-defined]
        return
    config = AppConfig.default()
    try:
        verified = guards.validate_target_url(config.environment.geovisio_url, config=config)
        guards.validate_confirm_target(verified, getattr(body, "confirm_target", None))
        guards.validate_title_prefix(getattr(body, "title_prefix", None), dry_run=False)
        if limit is not None:
            guards.get_effective_picture_limit(limit, config=config)
        if concurrency is not None:
            guards.validate_concurrency(concurrency, config=config)
        collection_id = getattr(body, "collection_id", None)
        if collection_id:
            guards.validate_not_protected_collection(collection_id, mode=mode, config=config)
    except guards.PanoGuardError as exc:
        raise _guard_error(exc) from exc


def _params(body: BaseModel, **overrides: Any) -> dict[str, Any]:
    params = body.model_dump(exclude_none=True)
    params.update(overrides)
    return params


async def _resolve(state: ServiceState, body: BaseModel, *, need_images: bool) -> dict[str, Any]:
    # 解析批次要列資料夾、逐一 stat（掛載資料夾上很慢），放到執行緒
    resolved = await asyncio.to_thread(
        state.volume.resolve_batch,
        "pano",
        batch=getattr(body, "batch", None),
        input=getattr(body, "input", None),
        images=getattr(body, "images", None),
        need_images=need_images,
    )
    return resolved.to_dict()


@router.post("/pano/uploads", response_model=JobAccepted, status_code=202,
             summary="360 上傳（dry_run=false 需要 confirm_target 與非空 title_prefix）")
async def pano_upload(
    body: PanoUploadIn,
    idempotency_key: Optional[str] = Header(None, alias="Idempotency-Key"),
    state: ServiceState = Depends(get_state),
) -> dict:
    resolved = await _resolve(state, body, need_images=True)
    precheck_guards(body, mode="upload", limit=body.limit, concurrency=body.concurrency)
    return await submit_job(state, "pano_upload", _params(body), resolved, idempotency_key)


@router.post("/pano/annotate", response_model=JobAccepted, status_code=202, summary="補寫辨識框")
async def pano_annotate(
    body: PanoBackfillIn,
    idempotency_key: Optional[str] = Header(None, alias="Idempotency-Key"),
    state: ServiceState = Depends(get_state),
) -> dict:
    resolved = await _resolve(state, body, need_images=False)
    precheck_guards(body, mode="annotate")
    return await submit_job(state, "pano_annotate", _params(body), resolved, idempotency_key)


@router.post("/pano/heading", response_model=JobAccepted, status_code=202, summary="修正方位角")
async def pano_heading(
    body: PanoBackfillIn,
    idempotency_key: Optional[str] = Header(None, alias="Idempotency-Key"),
    state: ServiceState = Depends(get_state),
) -> dict:
    resolved = await _resolve(state, body, need_images=False)
    precheck_guards(body, mode="heading")
    return await submit_job(state, "pano_heading", _params(body), resolved, idempotency_key)


@router.post("/pano/visibility", response_model=JobAccepted, status_code=202,
             summary="設定序列可見度（公開須 confirm_publish=true）")
async def pano_visibility(
    body: PanoVisibilityIn,
    idempotency_key: Optional[str] = Header(None, alias="Idempotency-Key"),
    state: ServiceState = Depends(get_state),
) -> dict:
    resolved = await _resolve(state, body, need_images=False)
    if body.visible and not body.confirm_publish and not body.dry_run:
        raise ServiceError(
            GUARD_REJECTED, "公開序列必須明確傳 confirm_publish=true", http_status=422,
            details={"guard": "confirm_publish"},
        )
    precheck_guards(body, mode="visibility")
    # CLI 的 --visible 是字串 'true' / 'false'
    params = _params(body, visible="true" if body.visible else "false")
    return await submit_job(state, "pano_visibility", params, resolved, idempotency_key)


@router.post("/pano/verify", response_model=JobAccepted, status_code=202,
             summary="逐張驗證伺服器上的序列（只發 GET，不寫任何資料）")
async def pano_verify(
    body: PanoVerifyIn,
    idempotency_key: Optional[str] = Header(None, alias="Idempotency-Key"),
    state: ServiceState = Depends(get_state),
) -> dict:
    resolved = await _resolve(state, body, need_images=False)
    return await submit_job(state, "pano_verify", _params(body), resolved, idempotency_key)


@router.get("/pano/collections", summary="本機註冊表登記的 360 序列（含是否受保護；唯讀本機檔）")
async def pano_collections(state: ServiceState = Depends(get_state)) -> dict[str, Any]:
    protected = set(guards.get_protected_collection_ids(config=AppConfig.default()))
    registry = state.volume.pano_state_dir / "pano_collections.jsonl"

    def read_registry() -> tuple[list[dict[str, Any]], int]:
        items: list[dict[str, Any]] = []
        unreadable = 0
        if registry.is_file():
            for line in registry.read_text(encoding="utf-8").splitlines():
                if not line.strip():
                    continue
                try:
                    entry = json.loads(line)
                except json.JSONDecodeError:
                    unreadable += 1
                    continue
                items.append({**entry, "protected": str(entry.get("collection_id", "")).strip().lower() in protected})
        return items, unreadable

    items, unreadable = await asyncio.to_thread(read_registry)  # 註冊表可能有數千行，不在事件迴圈上讀
    return {"items": items, "unreadable_lines": unreadable, "protected_ids": sorted(protected)}
