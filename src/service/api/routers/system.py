"""A. 服務與設定（唯讀）。"""

from __future__ import annotations

import dataclasses
import os
import shutil
import tempfile
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import aiohttp
import asyncpg
from fastapi import APIRouter, Depends
from fastapi.responses import JSONResponse

from src.config.app_config import AppConfig
from src.pano import guards
from src.service import prepare
from src.service.api.state import ServiceState, get_state, require_api_key

public_router = APIRouter(tags=["服務與設定"])
router = APIRouter(tags=["服務與設定"], dependencies=[Depends(require_api_key)])

SECRET_KEYS = frozenset({"api_token", "discord_bot_token"})


def mask_url(url: Any) -> Any:
    """遮蔽網址內的帳號密碼；沒有帳密的網址原樣回傳。"""
    if not isinstance(url, str) or "@" not in url:
        return url
    parts = urlsplit(url)
    if parts.username is None and parts.password is None:
        return url
    host = parts.hostname or ""
    if parts.port:
        host = f"{host}:{parts.port}"
    return urlunsplit((parts.scheme, f"***:***@{host}", parts.path, parts.query, parts.fragment))


def mask_config(node: Any) -> Any:
    """遞迴遮蔽設定中的機密：token 類欄位一律 `***`（有值才遮），網址內的帳密以 `***` 取代。"""
    if isinstance(node, dict):
        masked = {}
        for key, value in node.items():
            if key in SECRET_KEYS:
                masked[key] = "***" if value else ""
            elif key.endswith("_url") or key == "database_url":
                masked[key] = mask_url(value)
            else:
                masked[key] = mask_config(value)
        return masked
    if isinstance(node, (list, tuple)):
        return [mask_config(v) for v in node]
    return node


@public_router.get("/health", summary="健康檢查（免金鑰）")
async def health() -> dict[str, str]:
    return {"status": "ok"}


@router.get("/ready", summary="就緒檢查")
async def ready(state: ServiceState = Depends(get_state)) -> JSONResponse:
    checks: dict[str, dict[str, Any]] = {}

    if state.check_mount:
        mounted = os.path.ismount(state.volume.root)
        checks["volume_mounted"] = {"ok": mounted, "detail": str(state.volume.root)}
    else:
        checks["volume_mounted"] = {"ok": True, "detail": "略過（開發模式）"}

    try:
        with tempfile.NamedTemporaryFile(dir=state.volume.jobs_dir, prefix=".ready_", delete=True):
            pass
        checks["state_writable"] = {"ok": True}
    except OSError as exc:
        checks["state_writable"] = {"ok": False, "detail": type(exc).__name__}

    checks["api_key_set"] = {"ok": bool(state.config.api_key.strip())}

    app_config = AppConfig.default()
    exiftool = app_config.pano.exiftool_path
    found = shutil.which(exiftool) or (exiftool if Path(exiftool).is_file() else None)
    checks["exiftool"] = {"ok": found is not None, "detail": exiftool}
    checks["geovisio_url_set"] = {"ok": bool(app_config.environment.geovisio_url)}

    ok = all(c["ok"] for c in checks.values())
    # 360 前處理的工具（ffmpeg 等）只供參考，不影響 ready：平面與 360 上傳不需要它們
    return JSONResponse(
        status_code=200 if ok else 503,
        content={"ready": ok, "checks": checks, "prepare_tools": prepare.tool_status()},
    )


@router.get("/config", summary="生效設定（已遮蔽機密）與護欄狀態")
async def effective_config(state: ServiceState = Depends(get_state)) -> dict[str, Any]:
    app_config = AppConfig.default()
    data = mask_config(dataclasses.asdict(app_config))
    service = dataclasses.asdict(state.config)
    service.pop("api_key")  # 服務金鑰絕不回傳
    service["volume_dir"] = str(service["volume_dir"])
    return {
        "app": data,
        "service": service,
        "guards": {
            "allowed_ports": list(app_config.pano.allowed_ports),
            "blocked_ports": list(app_config.pano.blocked_ports),
            "protected_collection_ids": list(guards.get_protected_collection_ids(config=app_config)),
            "max_pictures_per_run": guards.get_effective_picture_limit(config=app_config),
            "hard_max_concurrent": guards.HARD_MAX_CONCURRENT,
            "pano_state_dir": str(state.volume.pano_state_dir),
            "pano_state_dir_fixed_by_service": True,
        },
    }


@router.get("/mounts", summary="掛載點與期望結構")
async def mounts(state: ServiceState = Depends(get_state)) -> dict[str, Any]:
    return {
        "root": str(state.volume.root),
        "is_mount": os.path.ismount(state.volume.root),
        "host_label": state.config.host_volume_label,
        "structure": state.volume.expected_structure(),
    }


async def default_probe(config: AppConfig) -> dict[str, Any]:
    """只發 GET 與 `SELECT 1`，不寫入任何資料。錯誤只回例外型別，不回含網址或帳密的訊息。"""
    result: dict[str, Any] = {
        "geovisio": {"reachable": False},
        "auth": {"checked": False},
        "database": {"checked": False},
    }
    base = config.environment.geovisio_url.rstrip("/")
    timeout = aiohttp.ClientTimeout(total=10)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        try:
            async with session.get(f"{base}/api") as resp:
                result["geovisio"] = {"reachable": True, "status": resp.status}
        except Exception as exc:  # noqa: BLE001
            result["geovisio"]["error"] = type(exc).__name__
        auth = config.get_auth_config()
        if auth:
            try:
                headers = {"Authorization": f"Bearer {auth['static_token']}"}
                async with session.get(f"{base}/api/users/me", headers=headers) as resp:
                    result["auth"] = {"checked": True, "valid": resp.status == 200, "status": resp.status}
            except Exception as exc:  # noqa: BLE001
                result["auth"] = {"checked": True, "valid": False, "error": type(exc).__name__}

    database_url = config.environment.database_url
    if database_url:
        try:
            connection = await asyncpg.connect(database_url, timeout=5)
            try:
                await connection.execute("SET default_transaction_read_only = on")
                await connection.fetchval("SELECT 1")
            finally:
                await connection.close()
            result["database"] = {"checked": True, "reachable": True}
        except Exception as exc:  # noqa: BLE001
            result["database"] = {"checked": True, "reachable": False, "error": type(exc).__name__}
    return result


@router.get("/geovisio/status", summary="GeoVisio、認證與資料庫連線（只發 GET）")
async def geovisio_status(state: ServiceState = Depends(get_state)) -> dict[str, Any]:
    return await state.probe(AppConfig.default())
