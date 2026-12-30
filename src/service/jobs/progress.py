"""進度回報。

管線與 360 流程只認 `ProgressSink` 協議（`event(kind, **data)`），不知道任務與檔案的存在。
沒傳 sink 時用 `NullSink`，行為與沒有這個機制時完全相同。

事件種類（管線會送出）：
    run_started        mode
    date_started       date, total_sequences
    sequence_started   sequence_id, index, total
    sequence_finished  sequence_id, ok
    sequence_error     sequence_id, error
    run_finished       stats
    pictures_progress  done, total（360 子行程的進度行）
"""

from __future__ import annotations

import time
from typing import Any, Protocol

from src.service.jobs.models import Job
from src.service.jobs.store import JobStore


class ProgressSink(Protocol):
    def event(self, kind: str, **data: Any) -> None: ...


class NullSink:
    def event(self, kind: str, **data: Any) -> None:
        return None


class JobSink:
    """把事件寫進任務的 `events.jsonl`，並更新 `job.json` 的進度計數。"""

    SAVE_INTERVAL_SECONDS = 0.5  # 進度存盤的最短間隔；事件本身一律即時追加

    def __init__(self, store: JobStore, job: Job) -> None:
        self._store = store
        self._job = job
        self._last_save = 0.0

    def event(self, kind: str, **data: Any) -> None:
        progress = self._job.progress
        if kind == "date_started":
            progress["total_sequences"] += int(data.get("total_sequences", 0))
        elif kind == "sequence_started":
            progress["current_sequence"] = data.get("sequence_id")
        elif kind == "sequence_finished":
            progress["done_sequences"] += 1
            if not data.get("ok", True):
                progress["failed_sequences"] += 1
        elif kind == "sequence_error":
            progress["done_sequences"] += 1
            progress["failed_sequences"] += 1
        elif kind == "pictures_progress":
            progress["done_pictures"] = data.get("done")
            progress["total_pictures"] = data.get("total")
        elif kind == "run_finished":
            progress["current_sequence"] = None
        self._store.append_event(self._job.id, kind, data)
        now = time.monotonic()
        if kind in ("run_started", "run_finished") or now - self._last_save >= self.SAVE_INTERVAL_SECONDS:
            self._store.save(self._job, durable=False)
            self._last_save = now
