"""任務排程與生命週期。

1. 同一行程內以 asyncio 執行；每個任務一個 `asyncio.Task`。
2. 寫入類任務搶寫入鎖（預設同時 1 個，其餘 FIFO 排隊）；唯讀任務搶讀取鎖（預設上限 2）。
   原因：正式機 api-gunicorn 是單執行緒。
   360 前處理（`pano_prepare`，真正執行時）另有自己的鎖（同時 1 個）：它吃 CPU 與磁碟、不寫 GeoVisio，
   所以不與上傳互相排隊。
3. 取消是協作式的 `asyncio` 取消；上傳可續傳，取消是安全的。
4. 關閉服務（SIGTERM）時停止收新任務、取消進行中的任務並標為 `interrupted`。
5. 啟動時把上次停在 `queued`／`running` 的任務標為 `interrupted`；`resume` 建立新任務接續。
6. 選用的 `Idempotency-Key`：同一個鍵只會建立一個任務。

執行函式（executor）由呼叫端註冊：`async def executor(job, sink) -> dict`，回傳值存進 `job.result`。
"""

from __future__ import annotations

import asyncio
import contextvars
import logging
import threading
from typing import Any, Awaitable, Callable, Mapping, Optional

from src.service.errors import (
    IDEMPOTENCY_CONFLICT,
    JOB_NOT_FOUND,
    JOB_STATE_CONFLICT,
    SERVICE_STOPPING,
    VALIDATION_ERROR,
    ServiceError,
)
from src.service.jobs.models import (
    ACTIVE_STATUSES,
    JOB_TYPES,
    RESUMABLE_STATUSES,
    Job,
    JobStatus,
    request_fingerprint,
    utc_now_iso,
)
from src.service.jobs.progress import JobSink, ProgressSink
from src.service.jobs.store import JobStore, new_job_id

logger = logging.getLogger(__name__)

Executor = Callable[[Job, ProgressSink], Awaitable[dict]]

# 目前正在執行的任務 ID。asyncio 的子任務會繼承它，所以任務內所有日誌都帶得到；
# 每個任務的 `job.log` handler 只收自己的日誌，不會混入並行任務或 API 請求的日誌。
CURRENT_JOB: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar("current_job", default=None)


class _OnlyJob(logging.Filter):
    def __init__(self, job_id: str) -> None:
        super().__init__()
        self._job_id = job_id

    def filter(self, record: logging.LogRecord) -> bool:
        return CURRENT_JOB.get() == self._job_id


class JobManager:
    def __init__(
        self,
        store: JobStore,
        executors: Mapping[str, Executor],
        *,
        write_concurrency: int = 1,
        read_concurrency: int = 2,
    ) -> None:
        self.store = store
        self._executors = dict(executors)
        self._write_sem = asyncio.Semaphore(write_concurrency)  # asyncio.Semaphore 依等待順序喚醒，即 FIFO
        self._read_sem = asyncio.Semaphore(read_concurrency)
        self._prepare_sem = asyncio.Semaphore(1)
        self._submit_lock = threading.Lock()  # 冪等查詢與建立任務之間不可被另一個請求插入（提交的阻塞部分會在執行緒內執行）
        self._jobs: dict[str, Job] = {}
        self._tasks: dict[str, asyncio.Task] = {}
        self._shutting_down = False

    # ---- 生命週期 ----

    def start(self) -> list[Job]:
        """服務啟動時呼叫一次。回傳被標為 `interrupted` 的任務。"""
        return self.store.mark_interrupted_on_start()

    async def shutdown(self, grace_seconds: float = 60.0) -> None:
        """停止收新任務，取消進行中的任務並等它們寫完狀態（最多 `grace_seconds`）。"""
        self._shutting_down = True
        tasks = [t for t in self._tasks.values() if not t.done()]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.wait(tasks, timeout=grace_seconds)

    # ---- 提交與查詢 ----

    def _register(
        self,
        job_type: str,
        params: dict[str, Any],
        resolved: Optional[dict[str, Any]],
        idempotency_key: Optional[str],
        resumed_from: Optional[str],
    ) -> tuple[Job, bool]:
        """提交的阻塞部分（驗證、冪等查詢、建立任務資料夾與 `job.json`，含 `fsync`）。

        不碰事件迴圈，所以可以放在執行緒內執行。回傳（任務, 是否新建）；冪等重送回傳既有任務與 False。
        """
        if self._shutting_down:
            raise ServiceError(SERVICE_STOPPING, "服務正在關閉，不接受新任務", http_status=503)
        if job_type not in JOB_TYPES or job_type not in self._executors:
            raise ServiceError(VALIDATION_ERROR, f"不支援的任務類型: {job_type}", http_status=422)
        fingerprint = request_fingerprint(job_type, params, resumed_from)
        with self._submit_lock:
            if idempotency_key:
                existing = self.store.find_by_idempotency_key(idempotency_key)
                if existing is not None:
                    if existing.request_hash is not None and existing.request_hash != fingerprint:
                        raise ServiceError(
                            IDEMPOTENCY_CONFLICT,
                            "這個 Idempotency-Key 已用於內容不同的請求；請換一個新的 key",
                            http_status=409,
                            details={"existing_job_id": existing.id},
                        )
                    return self._jobs.get(existing.id, existing), False

            job = Job(
                id=new_job_id(),
                type=job_type,
                params=params,
                resolved=resolved or {},
                resumed_from=resumed_from,
                idempotency_key=idempotency_key,
                request_hash=fingerprint,
            )
            self.store.create(job)
        return job, True

    def _launch(self, job: Job) -> None:
        """在事件迴圈上啟動任務（`asyncio.create_task` 必須在迴圈的執行緒內呼叫）。"""
        self._jobs[job.id] = job
        self._tasks[job.id] = asyncio.create_task(self._run(job))

    def submit(
        self,
        job_type: str,
        params: dict[str, Any],
        resolved: Optional[dict[str, Any]] = None,
        *,
        idempotency_key: Optional[str] = None,
        resumed_from: Optional[str] = None,
    ) -> Job:
        job, created = self._register(job_type, params, resolved, idempotency_key, resumed_from)
        if created:
            self._launch(job)
        return job

    async def submit_async(
        self,
        job_type: str,
        params: dict[str, Any],
        resolved: Optional[dict[str, Any]] = None,
        *,
        idempotency_key: Optional[str] = None,
        resumed_from: Optional[str] = None,
    ) -> Job:
        """與 `submit` 相同，但阻塞的檔案 I/O 在執行緒內做，不卡住事件迴圈（API 端點用這個）。"""
        job, created = await asyncio.to_thread(
            self._register, job_type, params, resolved, idempotency_key, resumed_from
        )
        if created:
            self._launch(job)
        return job

    def get(self, job_id: str) -> Job:
        return self._jobs.get(job_id) or self.store.load(job_id)

    def list_jobs(self, **filters: Any) -> list[Job]:
        listed = self.store.list_jobs(**filters)
        return [self._jobs.get(j.id, j) for j in listed]

    def list_page(self, **filters: Any) -> tuple[list[Job], Optional[str]]:
        jobs, next_cursor = self.store.list_page(**filters)
        return [self._jobs.get(j.id, j) for j in jobs], next_cursor

    async def wait(self, job_id: str) -> Job:
        """等任務結束（給測試與同步呼叫端用）。"""
        task = self._tasks.get(job_id)
        if task is not None:
            await asyncio.wait([task])
        return self.get(job_id)

    # ---- 取消與接續 ----

    def cancel(self, job_id: str) -> Job:
        job = self.get(job_id)
        task = self._tasks.get(job_id)
        if job.status not in ACTIVE_STATUSES or task is None or task.done():
            raise ServiceError(JOB_STATE_CONFLICT, f"任務 {job_id} 狀態為 {job.status.value}，不能取消", http_status=409)
        task.cancel()
        return job

    @staticmethod
    def _check_resumable(old: Job) -> None:
        if old.status not in RESUMABLE_STATUSES:
            raise ServiceError(
                JOB_STATE_CONFLICT,
                f"任務 {old.id} 狀態為 {old.status.value}，不能接續（只有 interrupted、failed、cancelled 可以）",
                http_status=409,
            )

    def resume(self, job_id: str, *, idempotency_key: Optional[str] = None) -> Job:
        """為 `interrupted`／`failed`／`cancelled` 的任務建立新任務接續。

        新任務沿用原本的類型、參數與解析結果，記錄 `resumed_from`。
        依賴既有的去重與 360 狀態檔，已完成的部分不會重傳。
        """
        old = self.get(job_id)
        self._check_resumable(old)
        return self.submit(
            old.type, dict(old.params), dict(old.resolved),
            idempotency_key=idempotency_key, resumed_from=old.id,
        )

    async def resume_async(self, job_id: str, *, idempotency_key: Optional[str] = None) -> Job:
        old = await asyncio.to_thread(self.get, job_id)
        self._check_resumable(old)
        return await self.submit_async(
            old.type, dict(old.params), dict(old.resolved),
            idempotency_key=idempotency_key, resumed_from=old.id,
        )

    # ---- 執行 ----

    async def _run(self, job: Job) -> None:
        if job.needs_write_lock:
            semaphore = self._write_sem
        elif job.needs_prepare_lock:
            semaphore = self._prepare_sem
        else:
            semaphore = self._read_sem
        log_handler: Optional[logging.Handler] = None
        token = CURRENT_JOB.set(job.id)
        try:
            async with semaphore:
                job.status = JobStatus.RUNNING
                job.started_at = utc_now_iso()
                self.store.save(job)
                log_handler = self._attach_log(job)
                result = await self._executors[job.type](job, JobSink(self.store, job))
                job.status = JobStatus.SUCCEEDED
                job.result = result
        except asyncio.CancelledError:
            if self._shutting_down:
                job.status = JobStatus.INTERRUPTED
                job.error = {"code": "SERVICE_STOPPING", "message": "服務關閉時，這個任務尚未完成"}
            else:
                job.status = JobStatus.CANCELLED
                job.error = {"code": "CANCELLED", "message": "任務已被取消"}
        except ServiceError as exc:
            job.status = JobStatus.FAILED
            job.error = exc.to_dict()
            if exc.result is not None:
                job.result = exc.result
        except Exception as exc:  # noqa: BLE001 - 任何未預期錯誤都要記錄成 failed，不能讓任務卡在 running
            logger.error("任務 %s 失敗: %s", job.id, exc, exc_info=True)
            job.status = JobStatus.FAILED
            job.error = {"code": "INTERNAL_ERROR", "message": f"{type(exc).__name__}: {str(exc)[:300]}"}
        finally:
            CURRENT_JOB.reset(token)
            if log_handler is not None:
                logging.getLogger("src").removeHandler(log_handler)
                log_handler.close()
            job.finished_at = utc_now_iso()
            self.store.save(job)
            # 結束的任務不留在記憶體：`result`（預演的整份計畫、驗證報告）可能數 MB，行程可能連續執行數天。
            # 之後要看再從磁碟載入（`get` 會處理）
            self._jobs.pop(job.id, None)
            self._tasks.pop(job.id, None)

    def _attach_log(self, job: Job) -> logging.Handler:
        """執行期間把 `src.*` 的日誌同時寫進該任務的 `job.log`。"""
        handler = logging.FileHandler(self.store.log_path(job.id), encoding="utf-8")
        handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(name)s - %(message)s"))
        handler.addFilter(_OnlyJob(job.id))
        logging.getLogger("src").addHandler(handler)
        return handler
