"""任務持久化（不用資料庫）。

每個任務一個資料夾 `<volume>/state/jobs/<id>/`：

    job.json       任務狀態；原子寫入（先寫暫存檔再改名），寫到一半中斷不會破壞舊檔
    events.jsonl   進度事件，只追加
    job.log        該任務執行期間的日誌
    artifacts/     處理結果與失敗清單 CSV 等
"""

from __future__ import annotations

import json
import os
import re
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from src.service.errors import JOB_NOT_FOUND, ServiceError
from src.service.jobs.models import ACTIVE_STATUSES, Job, JobStatus, utc_now_iso
from src.service.volume import VolumeLayout

_ID_PATTERN = re.compile(r"^job_\d{8}T\d{6}Z_[0-9a-f]{8}$")


def new_job_id() -> str:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return f"job_{stamp}_{uuid.uuid4().hex[:8]}"


class JobStore:
    def __init__(self, volume: VolumeLayout) -> None:
        self.volume = volume
        self._event_counts: dict[str, int] = {}

    # ---- 路徑 ----

    def job_dir(self, job_id: str) -> Path:
        """只接受本服務產生的任務 ID 格式，避免透過 ID 逃出任務資料夾。"""
        if not _ID_PATTERN.match(job_id):
            raise ServiceError(JOB_NOT_FOUND, f"找不到任務: {job_id}", http_status=404)
        return self.volume.jobs_dir / job_id

    def log_path(self, job_id: str) -> Path:
        return self.job_dir(job_id) / "job.log"

    def artifacts_dir(self, job_id: str) -> Path:
        path = self.job_dir(job_id) / "artifacts"
        path.mkdir(parents=True, exist_ok=True)
        return path

    # ---- 讀寫 ----

    def create(self, job: Job) -> Job:
        directory = self.job_dir(job.id)
        directory.mkdir(parents=True, exist_ok=False)
        self.save(job)
        return job

    def save(self, job: Job, *, durable: bool = True) -> None:
        """原子寫入：寫暫存檔、（`durable` 時）同步到磁碟、再改名覆蓋。

        狀態轉換（開始、結束、取消）一律 `durable=True`；進度更新用 `durable=False`，
        避免上千張的任務對每個事件都 `fsync` 而卡住事件迴圈。改名本身仍是原子的。
        """
        directory = self.job_dir(job.id)
        target = directory / "job.json"
        temp = directory / "job.json.tmp"
        with temp.open("w", encoding="utf-8", newline="\n") as handle:
            json.dump(job.to_dict(), handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.flush()
            if durable:
                os.fsync(handle.fileno())
        os.replace(temp, target)

    def load(self, job_id: str) -> Job:
        path = self.job_dir(job_id) / "job.json"
        if not path.is_file():
            raise ServiceError(JOB_NOT_FOUND, f"找不到任務: {job_id}", http_status=404)
        return Job.from_dict(json.loads(path.read_text(encoding="utf-8")))

    def list_jobs(
        self,
        *,
        status: Optional[JobStatus] = None,
        job_type: Optional[str] = None,
        limit: int = 50,
    ) -> list[Job]:
        """依建立時間由新到舊。損毀的任務資料夾略過，不讓一個壞檔拖垮整個列表。"""
        jobs: list[Job] = []
        if not self.volume.jobs_dir.is_dir():
            return jobs
        for directory in self.volume.jobs_dir.iterdir():
            if not directory.is_dir() or not _ID_PATTERN.match(directory.name):
                continue
            try:
                job = self.load(directory.name)
            except (ServiceError, ValueError, KeyError, TypeError):
                continue
            if status is not None and job.status != status:
                continue
            if job_type is not None and job.type != job_type:
                continue
            jobs.append(job)
        jobs.sort(key=lambda j: (j.created_at, j.id), reverse=True)
        return jobs[:limit]

    def find_by_idempotency_key(self, key: str) -> Optional[Job]:
        for job in self.list_jobs(limit=10_000):
            if job.idempotency_key == key:
                return job
        return None

    # ---- 事件 ----

    def append_event(self, job_id: str, kind: str, data: dict[str, Any]) -> dict[str, Any]:
        path = self.job_dir(job_id) / "events.jsonl"
        if job_id not in self._event_counts:
            self._event_counts[job_id] = sum(1 for _ in path.open(encoding="utf-8")) if path.is_file() else 0
        self._event_counts[job_id] += 1
        event = {"seq": self._event_counts[job_id], "ts": utc_now_iso(), "kind": kind, "data": data}
        with path.open("a", encoding="utf-8", newline="\n") as handle:
            handle.write(json.dumps(event, ensure_ascii=False, default=str) + "\n")
        return event

    def read_events(self, job_id: str, after_seq: int = 0) -> list[dict[str, Any]]:
        path = self.job_dir(job_id) / "events.jsonl"
        if not path.is_file():
            return []
        events = []
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                event = json.loads(line)
                if event["seq"] > after_seq:
                    events.append(event)
        return events

    # ---- 啟動 ----

    def mark_interrupted_on_start(self) -> list[Job]:
        """服務啟動時，上次停在 `queued` 或 `running` 的任務一律標為 `interrupted`。"""
        changed = []
        for job in self.list_jobs(limit=10_000):
            if job.status in ACTIVE_STATUSES:
                job.status = JobStatus.INTERRUPTED
                job.finished_at = utc_now_iso()
                job.error = {"code": "SERVICE_RESTARTED", "message": "服務重新啟動時，這個任務尚未完成"}
                self.save(job)
                changed.append(job)
        return changed
