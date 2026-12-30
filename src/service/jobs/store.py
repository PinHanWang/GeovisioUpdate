"""任務持久化（不用資料庫）。

每個任務一個資料夾 `<volume>/state/jobs/<id>/`：

    job.json       任務狀態；原子寫入（先寫暫存檔再改名），寫到一半中斷不會破壞舊檔
    events.jsonl   進度事件，只追加
    job.log        該任務執行期間的日誌
    artifacts/     處理結果與失敗清單 CSV 等

效能設計（服務只有單一行程會寫這些檔案）：

- **任務索引**：第一次查詢時掃描一次所有 `job.json`，之後只在記憶體維護（`create`／`save` 同步更新）。
  列表、冪等金鑰、同專案進行中的查詢都走索引，只讀「要回傳的那一頁」的 `job.json`；
  任務資料夾可能被人在主機端整理，所以用資料夾的修改時間偵測新增與刪除，載入失敗的項目也會從索引移除。
- **索引存檔（`_index.json`）**：索引同步存成一個小檔，服務啟動時只讀這一個檔，再對照資料夾名稱，
  不必讀全部 `job.json`（任務累積到上千個、掛載資料夾又慢時，啟動會多出數秒到十幾秒，可能超過健康檢查的寬限期）。
  索引落後（當機發生在 `job.json` 與索引檔兩次寫入之間）也安全：先寫 `job.json` 再寫索引，狀態只會往前走，
  所以索引只會「還顯示進行中」，不會把進行中的任務藏起來；載入某個任務時會用它的實際內容修正索引。
- **事件位移索引**：記住每筆事件在 `events.jsonl` 的位元組位置，輪詢時 `seek` 到那裡，不必讀整個檔案。
  索引只保留最近用到的幾個任務，避免記憶體隨任務數成長。
- **日誌尾端**：從檔尾往回讀，成本與要的行數成正比，而不是與日誌大小成正比。
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
import uuid
from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from src.service.errors import JOB_NOT_FOUND, VALIDATION_ERROR, ServiceError
from src.service.jobs.models import ACTIVE_STATUSES, Job, JobStatus, utc_now_iso
from src.service.volume import VolumeLayout

_ID_PATTERN = re.compile(r"^job_\d{8}T\d{6}Z_[0-9a-f]{8}$")
EVENT_INDEX_CACHE = 16          # 同時保留位移索引的任務數
LOG_TAIL_BLOCK = 64 * 1024      # 從日誌尾端往回讀的區塊大小
INDEX_FILE = "_index.json"      # 索引存檔（放在任務資料夾內；不符合任務 ID 格式，列舉時會被略過）
INDEX_VERSION = 1
RESCAN_SECONDS = 5.0            # 即使資料夾修改時間沒變，最久也每隔這麼久重新對照一次任務資料夾名稱


def new_job_id() -> str:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return f"job_{stamp}_{uuid.uuid4().hex[:8]}"


@dataclass
class _EventIndex:
    """某任務事件檔的位移索引：第 n 行（非空白）在 `offsets[n-1]`；`size` 是建立索引時的檔案大小。"""

    offsets: list[int]
    size: int
    ends_with_newline: bool


@dataclass
class _Entry:
    """索引裡的一筆：只放篩選與排序要用的欄位，不放 `result` 等大欄位。"""

    id: str
    type: str
    status: JobStatus
    created_at: str
    idempotency_key: Optional[str]
    project: Optional[str]
    dry_run: bool


def _entry_of(job: Job) -> _Entry:
    return _Entry(
        id=job.id,
        type=job.type,
        status=job.status,
        created_at=job.created_at,
        idempotency_key=job.idempotency_key,
        project=job.params.get("project") if isinstance(job.params, dict) else None,
        dry_run=bool(job.params.get("dry_run", True)) if isinstance(job.params, dict) else True,
    )


def tail_lines(path: Path, count: int) -> str:
    """檔案的最後 `count` 行。從檔尾往回讀區塊，直到湊滿行數；不讀整個檔案。"""
    if count < 1 or not path.is_file():
        return ""
    with path.open("rb") as handle:
        handle.seek(0, os.SEEK_END)
        position = handle.tell()
        data = b""
        while position > 0 and data.count(b"\n") <= count:
            read = min(LOG_TAIL_BLOCK, position)
            position -= read
            handle.seek(position)
            data = handle.read(read) + data
    lines = data.split(b"\n")
    if position > 0:
        lines = lines[1:]  # 第一段可能是被截斷的半行，丟掉
    if lines and lines[-1] == b"":
        lines.pop()  # 檔案以換行結尾時，split 會多出一個空字串
    return "".join(line.decode("utf-8", errors="replace").rstrip("\r") + "\n" for line in lines[-count:])


class JobStore:
    def __init__(self, volume: VolumeLayout) -> None:
        self.volume = volume
        self._lock = threading.RLock()
        self._index: Optional[dict[str, _Entry]] = None  # 第一次需要時才建立
        self._idem: dict[str, str] = {}                   # 冪等金鑰 → 任務 ID
        self._dir_mtime: Optional[int] = None
        self._unpersisted: dict[str, _Entry] = {}  # 最終狀態寫不進磁碟的任務：以記憶體中的真實狀態為準
        self._scanned_at = 0.0  # 上次對照資料夾名稱的時間（monotonic）
        self._event_state: "OrderedDict[str, _EventIndex]" = OrderedDict()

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
        with self._lock:
            self._dir_mtime = self._stat_dir_mtime()  # 這次新增是自己做的，不必讓下次查詢為此重新掃描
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
        with self._lock:
            self._unpersisted.pop(job.id, None)  # 寫進去了，不再需要記憶體中的覆蓋值
            if self._index is not None:
                changed = self._set_entry(_entry_of(job))
                if changed and durable:  # 進度更新（durable=False）不改變索引內容，不重寫索引檔
                    self._persist_index()

    def load(self, job_id: str) -> Job:
        path = self.job_dir(job_id) / "job.json"
        if not path.is_file():
            raise ServiceError(JOB_NOT_FOUND, f"找不到任務: {job_id}", http_status=404)
        return Job.from_dict(json.loads(path.read_text(encoding="utf-8")))

    # ---- 索引 ----

    def _stat_dir_mtime(self) -> Optional[int]:
        try:
            return self.volume.jobs_dir.stat().st_mtime_ns
        except OSError:
            return None

    def _persist_index(self) -> None:
        """把索引存成一個小檔（先寫暫存檔再改名）。只是快取：寫失敗不影響服務。呼叫端要持有鎖。"""
        if self._index is None:
            return
        directory = self.volume.jobs_dir
        body = {
            "version": INDEX_VERSION,
            "entries": [
                [e.id, e.type, e.status.value, e.created_at, e.idempotency_key, e.project, e.dry_run]
                for e in self._index.values()
            ],
        }
        try:
            temp = directory / (INDEX_FILE + ".tmp")
            temp.write_text(json.dumps(body, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
            os.replace(temp, directory / INDEX_FILE)
        except OSError:
            pass

    def _read_persisted_index(self) -> Optional[dict[str, _Entry]]:
        """讀索引檔；不存在、版本不符或損毀就回傳 None（改為掃描全部 job.json）。"""
        try:
            body = json.loads((self.volume.jobs_dir / INDEX_FILE).read_text(encoding="utf-8"))
            if body.get("version") != INDEX_VERSION:
                return None
            entries = {}
            for job_id, job_type, status, created_at, key, project, dry_run in body["entries"]:
                entries[job_id] = _Entry(job_id, job_type, JobStatus(status), created_at, key, project, bool(dry_run))
            return entries
        except (OSError, ValueError, KeyError, TypeError):
            return None

    def _set_entry(self, entry: _Entry) -> bool:
        """寫入索引項目；回傳內容是否有變（沒變就不必重寫索引檔）。"""
        assert self._index is not None
        old = self._index.get(entry.id)
        if old is not None and old.idempotency_key and old.idempotency_key != entry.idempotency_key:
            self._idem.pop(old.idempotency_key, None)
        self._index[entry.id] = entry
        if entry.idempotency_key:
            self._idem[entry.idempotency_key] = entry.id
        return old != entry

    def _drop_entry(self, job_id: str) -> None:
        assert self._index is not None
        entry = self._index.pop(job_id, None)
        if entry is not None and entry.idempotency_key and self._idem.get(entry.idempotency_key) == job_id:
            del self._idem[entry.idempotency_key]

    def _job_dir_names(self) -> set[str]:
        jobs_dir = self.volume.jobs_dir
        if not jobs_dir.is_dir():
            return set()
        with os.scandir(jobs_dir) as entries:
            return {e.name for e in entries if e.is_dir() and _ID_PATTERN.match(e.name)}

    def _ensure_index(self) -> dict[str, _Entry]:
        with self._lock:
            index = self._build_index()
            for entry in self._unpersisted.values():  # 通常是空的
                if entry.id in index:
                    self._set_entry(entry)
            return index

    def _build_index(self) -> dict[str, _Entry]:
        """第一次呼叫時掃描全部任務一次；之後只在資料夾修改時間變了（有人新增或刪除）才對照名稱。"""
        with self._lock:
            if self._index is None:
                self._index, self._idem = {}, {}
                names = self._job_dir_names()
                persisted = self._read_persisted_index()
                if persisted is not None:
                    for job_id, entry in persisted.items():
                        if job_id in names:  # 資料夾已被人刪掉的略過
                            self._set_entry(entry)
                missing = names - set(self._index)  # 索引檔沒有的（索引落後、人工複製進來）：讀 job.json
                for name in missing:
                    self._load_into_index(name)
                if persisted is None or missing or len(self._index) != len(persisted):
                    self._persist_index()
                self._dir_mtime = self._stat_dir_mtime()
                self._scanned_at = time.monotonic()
                return self._index
            mtime = self._stat_dir_mtime()
            # 修改時間變了就對照名稱；另外最久每 RESCAN_SECONDS 也對照一次，不完全依賴修改時間：
            # 時間戳有粒度（同一個刻度內的變動看不出來），Docker Desktop 的掛載資料夾也不保證即時反映主機端的變動
            if mtime != self._dir_mtime or time.monotonic() - self._scanned_at >= RESCAN_SECONDS:
                names = self._job_dir_names()
                gone, new = set(self._index) - names, names - set(self._index)
                for job_id in gone:
                    self._drop_entry(job_id)
                for job_id in new:
                    self._load_into_index(job_id)
                if gone or new:
                    self._persist_index()
                self._dir_mtime = mtime
                self._scanned_at = time.monotonic()
            return self._index

    def _load_into_index(self, job_id: str) -> None:
        try:
            self._set_entry(_entry_of(self.load(job_id)))
        except (ServiceError, ValueError, KeyError, TypeError, OSError):
            pass  # 損毀的任務資料夾略過，不讓一個壞檔拖垮整個列表

    def _select(self, status: Optional[JobStatus], job_type: Optional[str]) -> list[_Entry]:
        with self._lock:
            index = self._ensure_index()
            entries = [
                e for e in index.values()
                if (status is None or e.status == status) and (job_type is None or e.type == job_type)
            ]
        entries.sort(key=lambda e: (e.created_at, e.id), reverse=True)
        return entries

    def _load_many(self, entries: list[_Entry]) -> list[Job]:
        jobs = []
        for entry in entries:
            try:
                job = self.load(entry.id)
            except (ServiceError, ValueError, KeyError, TypeError, OSError):
                with self._lock:  # 被人從主機端刪掉或損毀：從索引移除
                    if self._index is not None:
                        self._drop_entry(entry.id)
                        self._persist_index()
                continue
            fresh = _entry_of(job)
            if fresh != entry:  # 索引落後（例如上次當機）：用這個任務的實際內容修正
                with self._lock:
                    # 讀檔是在鎖外做的：這段時間內 `save()` 可能已經把索引推進到更新的狀態（例如 running 到 succeeded）。
                    # 只有索引項目仍是當初的快照時才修正，否則會把新狀態蓋回舊狀態，已結束的任務又變成「進行中」
                    if self._index is not None and self._index.get(entry.id) == entry and self._set_entry(fresh):
                        self._persist_index()
            jobs.append(job)
        return jobs

    def update_index(self, job: Job) -> None:
        """只更新記憶體中的索引（不寫檔）。`job.json` 寫不進去時用：讓「是否進行中」的判斷反映真實狀態。"""
        with self._lock:
            entry = _entry_of(job)
            # 索引可能還沒建好：之後建立時會讀到磁碟上舊的「進行中」，所以要另外記下，建好後覆蓋回來
            self._unpersisted[job.id] = entry
            if self._index is not None:
                self._set_entry(entry)

    # ---- 查詢 ----

    def list_page(
        self,
        *,
        status: Optional[JobStatus] = None,
        job_type: Optional[str] = None,
        limit: int = 50,
        cursor: Optional[str] = None,
    ) -> tuple[list[Job], Optional[str]]:
        """由新到舊的一頁任務與下一頁游標（上一頁最後一筆的 ID）。只讀這一頁的 `job.json`。"""
        entries = self._select(status, job_type)
        if cursor:
            ids = [e.id for e in entries]
            if cursor not in ids:
                raise ServiceError(VALIDATION_ERROR, "cursor 無效", http_status=422)
            entries = entries[ids.index(cursor) + 1:]
        page = entries[:limit]
        next_cursor = page[-1].id if len(entries) > limit and page else None
        return self._load_many(page), next_cursor

    def list_jobs(
        self,
        *,
        status: Optional[JobStatus] = None,
        job_type: Optional[str] = None,
        limit: int = 50,
    ) -> list[Job]:
        """依建立時間由新到舊。損毀的任務資料夾略過。"""
        return self._load_many(self._select(status, job_type)[:limit])

    def find_by_idempotency_key(self, key: str) -> Optional[Job]:
        with self._lock:
            index = self._ensure_index()
            entry = index.get(self._idem.get(key, ""))
        loaded = self._load_many([entry]) if entry is not None else []
        return loaded[0] if loaded else None

    def find_active(self, job_type: str, project: str) -> Optional[str]:
        """同一個專案已有進行中（排隊或執行）的真正執行任務就回傳它的 ID（預演不算）。"""
        with self._lock:
            for entry in self._ensure_index().values():
                if (
                    entry.type == job_type and entry.status in ACTIVE_STATUSES
                    and entry.project == project and not entry.dry_run
                ):
                    return entry.id
        return None

    # ---- 事件 ----

    def _event_index(self, job_id: str, path: Path) -> _EventIndex:
        """某任務的事件位移索引。

        每次呼叫都用檔案大小驗證快取：大小與記錄的不同（檔案被人在主機端截斷、整理，或另一個行程寫過），
        就重新掃描一次，不會拿過期的位移去 `seek`。呼叫端要持有鎖。
        """
        try:
            size = path.stat().st_size
        except OSError:
            size = 0
        state = self._event_state.get(job_id)
        if state is None or state.size != size:
            state = _EventIndex([], size, True)
            if size:
                position = 0
                with path.open("rb") as handle:
                    for line in handle:
                        if line.strip():
                            state.offsets.append(position)
                        position += len(line)
                        state.ends_with_newline = line.endswith(b"\n")
            self._event_state[job_id] = state
            while len(self._event_state) > EVENT_INDEX_CACHE:
                self._event_state.popitem(last=False)
        else:
            self._event_state.move_to_end(job_id)
        return state

    def append_event(self, job_id: str, kind: str, data: dict[str, Any]) -> dict[str, Any]:
        path = self.job_dir(job_id) / "events.jsonl"
        with self._lock:
            state = self._event_index(job_id, path)
            event = {"seq": len(state.offsets) + 1, "ts": utc_now_iso(), "kind": kind, "data": data}
            line = (json.dumps(event, ensure_ascii=False, default=str) + "\n").encode("utf-8")
            # 上次寫到一半被中斷會留下沒有換行的半行；先補一個換行，新事件才不會接在半行後面變成一行壞資料
            prefix = b"" if state.ends_with_newline else b"\n"
            with path.open("ab") as handle:
                start = handle.tell() + len(prefix)  # 追加模式一開始就在檔尾
                handle.write(prefix + line)
            state.offsets.append(start)
            state.size = start + len(line)
            state.ends_with_newline = True
        return event

    def event_count(self, job_id: str) -> int:
        path = self.job_dir(job_id) / "events.jsonl"
        with self._lock:
            return len(self._event_index(job_id, path).offsets)

    def read_events_page(
        self, job_id: str, after_seq: int = 0, limit: Optional[int] = None
    ) -> tuple[list[dict[str, Any]], int]:
        """序號大於 `after_seq` 的事件（最多 `limit` 行）與「讀到的最後一行的序號」。

        用位移 `seek`，不讀前面已看過的部分。無法解析的行（半行、被改壞）略過，但仍算讀過，
        所以回傳的序號一定會往前走，輪詢的人不會因為壞行而卡在原地。
        """
        path = self.job_dir(job_id) / "events.jsonl"
        if not path.is_file():
            return [], after_seq
        with self._lock:
            offsets = self._event_index(job_id, path).offsets
            if after_seq >= len(offsets):
                return [], after_seq
            start = offsets[after_seq]
            wanted = len(offsets) - after_seq if limit is None else min(limit, len(offsets) - after_seq)
        events: list[dict[str, Any]] = []
        consumed = 0
        with path.open("rb") as handle:
            handle.seek(start)
            for raw in handle:
                if not raw.strip():
                    continue
                consumed += 1
                try:
                    events.append(json.loads(raw))
                except ValueError:
                    pass
                if consumed >= wanted:
                    break
        return events, after_seq + consumed

    def read_events(self, job_id: str, after_seq: int = 0, limit: Optional[int] = None) -> list[dict[str, Any]]:
        return self.read_events_page(job_id, after_seq, limit)[0]

    # ---- 啟動 ----

    def mark_interrupted_on_start(self) -> list[Job]:
        """服務啟動時，上次停在 `queued` 或 `running` 的任務一律標為 `interrupted`。"""
        with self._lock:
            active = [e for e in self._ensure_index().values() if e.status in ACTIVE_STATUSES]
        changed = []
        for job in self._load_many(active):
            if job.status not in ACTIVE_STATUSES:
                continue  # 索引落後：實際上已經結束，不能標成中斷
            job.status = JobStatus.INTERRUPTED
            job.finished_at = utc_now_iso()
            job.error = {"code": "SERVICE_RESTARTED", "message": "服務重新啟動時，這個任務尚未完成"}
            self.save(job)
            changed.append(job)
        return changed
