"""FastAPI 應用工廠。

啟動時（lifespan）：檢查服務設定（金鑰未設定就拒絕啟動）、檢查 volume 是掛載點、
建立可寫的資料夾、建立任務管理器並把上次未完成的任務標為 interrupted。
關閉時（SIGTERM）：停止收新任務、取消進行中的任務並寫入狀態。
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from typing import Optional

from fastapi import FastAPI

from src.service.api.errors import register_error_handlers
from src.service.api.openapi_docs import APP_DESCRIPTION, TAGS, apply_docs
from src.service.api.routers import batches, flat, jobs, pano, prepare, system
from src.service.api.state import API_PREFIX, Probe, ServiceState
from src.service.jobs.executors import build_executors
from src.service.jobs.manager import Executor, JobManager
from src.service.jobs.store import JobStore
from src.service.service_config import ServiceConfig
from src.service.volume import VolumeLayout

SHUTDOWN_GRACE_SECONDS = 60.0

def create_app(
    config: Optional[ServiceConfig] = None,
    *,
    check_mount: bool = True,
    executors: Optional[dict[str, Executor]] = None,
    probe: Optional[Probe] = None,
) -> FastAPI:
    """建立應用。`check_mount=False`、`executors`、`probe` 供測試與本機開發注入。"""
    service_config = config or ServiceConfig.from_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        problems = service_config.problems()
        if problems:
            raise RuntimeError("服務設定不完整，拒絕啟動: " + "；".join(problems))
        volume = VolumeLayout(service_config.volume_dir)
        if check_mount:
            volume.check_mount()
        volume.ensure_structure()
        store = JobStore(volume)
        manager = JobManager(
            store,
            executors if executors is not None
            else build_executors(volume, store, prepare_min_free_gib=service_config.prepare_min_free_gib),
            write_concurrency=service_config.write_concurrency,
            read_concurrency=service_config.read_concurrency,
        )
        manager.start()
        app.state.service = ServiceState(
            config=service_config,
            volume=volume,
            store=store,
            manager=manager,
            check_mount=check_mount,
            probe=probe or system.default_probe,
        )
        yield
        await manager.shutdown(SHUTDOWN_GRACE_SECONDS)

    app = FastAPI(
        title="GeoVisio 上傳 API",
        version="1.0.0",
        description=APP_DESCRIPTION,
        openapi_tags=TAGS,
        lifespan=lifespan,
    )
    register_error_handlers(app)
    app.include_router(system.public_router, prefix=API_PREFIX)
    app.include_router(system.router, prefix=API_PREFIX)
    app.include_router(batches.router, prefix=API_PREFIX)
    app.include_router(flat.router, prefix=API_PREFIX)
    app.include_router(pano.router, prefix=API_PREFIX)
    app.include_router(prepare.router, prefix=API_PREFIX)
    app.include_router(jobs.router, prefix=API_PREFIX)

    # 說明文字集中在 openapi_docs.py，產生規格時套用（只套用一次）
    original_openapi = app.openapi
    state = {"applied": False}

    def documented_openapi() -> dict:
        schema = original_openapi()
        if not state["applied"]:
            apply_docs(schema)
            state["applied"] = True
        return schema

    app.openapi = documented_openapi  # type: ignore[method-assign]
    return app
