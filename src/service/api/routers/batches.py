"""B. 批次與檔案（唯讀）。"""

from __future__ import annotations

import asyncio
from typing import Any, Literal, Optional

from fastapi import APIRouter, Depends, Query

from src.service.api.requests import BatchValidateIn
from src.service.api.state import ServiceState, get_state, require_api_key
from src.service.batches import list_directory, summarize_batch, validate_batch
from src.service.errors import BATCH_NOT_FOUND, PATH_NOT_ALLOWED, VALIDATION_ERROR, ServiceError
from src.service.volume import KINDS

router = APIRouter(tags=["批次與檔案"], dependencies=[Depends(require_api_key)])

Kind = Literal["tms", "standard", "pano"]

# `GET /files` 可以瀏覽的根（唯讀）。`video/` 是 360 前處理的原始影片，要看有哪些專案、檔案有沒有放對位置
BROWSABLE = ("input", "images", "video")


def _names(state: ServiceState, kind: str) -> list[str]:
    listed = state.volume.list_batches(kind)
    return sorted(set(listed["input"]) | set(listed["images"]))


@router.get("/batches", summary="批次名稱、有無輸入檔、影像張數、大小、修改時間")
async def list_batches(
    kind: Optional[Kind] = Query(None, description="不填則列出三種"),
    state: ServiceState = Depends(get_state),
) -> dict[str, Any]:
    def collect() -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        for each in ([kind] if kind else list(KINDS)):
            for name in _names(state, each):
                try:
                    items.append(summarize_batch(state.volume, each, name))
                except ServiceError as exc:  # 例如同名衝突：標示出來，不讓整個列表失敗
                    items.append({"kind": each, "name": name, "error": exc.to_dict()})
        return items

    # 掃描掛載資料夾很慢（每個檔案約 6 毫秒），放到執行緒，不卡住事件迴圈（上傳與健康檢查都在同一個迴圈）
    return {"items": await asyncio.to_thread(collect)}


@router.get("/batches/{kind}/{name}", summary="單一批次詳情")
async def get_batch(kind: Kind, name: str, state: ServiceState = Depends(get_state)) -> dict[str, Any]:
    summary = await asyncio.to_thread(summarize_batch, state.volume, kind, name, detailed=True)
    if not summary["has_input"] and not summary["has_images"]:
        raise ServiceError(
            BATCH_NOT_FOUND, f"找不到批次: {name}", http_status=404,
            details={"available": await asyncio.to_thread(_names, state, kind)},
        )
    return summary


@router.post("/batches/validate", summary="預檢（同步回傳，不上傳）")
async def validate(body: BatchValidateIn, state: ServiceState = Depends(get_state)) -> dict[str, Any]:
    """檢查副檔名與種類相符、輸入可解析、keyname 與影像對得上、子資料夾、檔案是否仍在複製。"""
    resolved = await asyncio.to_thread(
        lambda: state.volume.resolve_batch(
            body.kind, batch=body.batch, input=body.input, images=body.images, need_images=body.need_images
        )
    )
    report = await validate_batch(resolved, stable_seconds=state.config.stable_seconds)
    return {"resolved": resolved.to_dict(), **report.to_dict()}


@router.get("/files", summary="唯讀列出 input/、images/ 與 video/ 下的資料夾")
async def list_files(
    path: str = Query("", description="相對於 volume 根目錄，例如 input/tms；空白則列出可瀏覽的根"),
    state: ServiceState = Depends(get_state),
) -> dict[str, Any]:
    if not path.strip():
        return {"path": "", "roots": list(BROWSABLE)}
    roots = {"input": state.volume.input_root, "images": state.volume.images_root, "video": state.volume.video_root}
    resolved = None
    errors: list[ServiceError] = []
    for root in roots.values():
        try:
            resolved = state.volume.resolve_path(path, root)
            break
        except ServiceError as exc:
            errors.append(exc)
    if resolved is None:
        # 路徑含 `..` 時 resolve_path 的訊息最具體，照原樣回；其他情況列出所有能瀏覽的位置，
        # 不要只顯示「最後試的那一個」（原本會誤導成只能看 images/）
        specific = next((e for e in errors if ".." in e.message), None)
        raise specific or ServiceError(
            PATH_NOT_ALLOWED,
            "只能瀏覽 " + "、".join(f"{name}/" for name in BROWSABLE) + f" 之下的路徑: {path}",
            http_status=403,
            details={"allowed": list(BROWSABLE)},
        )
    if not await asyncio.to_thread(resolved.exists):
        raise ServiceError(BATCH_NOT_FOUND, f"找不到: {path}", http_status=404)
    if not await asyncio.to_thread(resolved.is_dir):
        raise ServiceError(VALIDATION_ERROR, f"不是資料夾: {path}", http_status=422)
    listing = await asyncio.to_thread(list_directory, resolved)
    return {"path": resolved.relative_to(state.volume.root).as_posix(), **listing}
