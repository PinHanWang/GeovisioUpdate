"""效能相關行為的測試：任務索引、事件位移、日誌尾端、非同步提交與結束後移出記憶體。

效能性質用「呼叫次數」驗證（例如列表只讀一頁的 job.json），不依賴計時，所以不會因為機器快慢而不穩定。
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from src.service.api import create_app
from src.service import batches as batches_module
from src.service.batches import list_directory, summarize_batch
from src.service.errors import BATCH_NOT_FOUND, VALIDATION_ERROR, ServiceError
from src.service.jobs import store as store_module
from src.service.jobs.manager import JobManager
from src.service.jobs.models import Job, JobStatus
from src.service.jobs.store import JobStore, new_job_id, tail_lines
from src.service.service_config import ServiceConfig
from src.service.volume import VolumeLayout

KEY = "perf-key"
HEADERS = {"X-API-Key": KEY}
P = "/api/v1"


def make_job(index: int, **overrides) -> Job:
    job = Job(
        id=f"job_20261224T{index // 3600 % 24:02d}{index // 60 % 60:02d}{index % 60:02d}Z_{index:08x}",
        type=overrides.pop("type", "standard_upload"),
        params=overrides.pop("params", {"batch": "b"}),
        created_at=f"2026-12-24T{index // 3600 % 24:02d}:{index // 60 % 60:02d}:{index % 60:02d}+00:00",
        **overrides,
    )
    return job


class StoreCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.volume = VolumeLayout(self.root)
        self.volume.ensure_structure()
        self.store = JobStore(self.volume)

    def fill(self, count: int, **overrides) -> list[Job]:
        jobs = [make_job(i, **overrides) for i in range(1, count + 1)]
        for job in jobs:
            self.store.create(job)
        return jobs

    def count_loads(self):
        """計算 `JobStore.load`（讀 job.json）被呼叫幾次。"""
        calls = []
        original = JobStore.load

        def counting(store, job_id):
            calls.append(job_id)
            return original(store, job_id)

        return calls, patch.object(JobStore, "load", counting)


class TestJobIndex(StoreCase):
    def test_listing_orders_newest_first_and_filters_by_status_and_type(self):
        jobs = self.fill(6)
        jobs[1].status = JobStatus.FAILED
        self.store.save(jobs[1])
        other = make_job(7, type="pano_upload")
        self.store.create(other)
        self.assertEqual([j.id for j in self.store.list_jobs(limit=3)], [other.id, jobs[5].id, jobs[4].id])
        self.assertEqual([j.id for j in self.store.list_jobs(status=JobStatus.FAILED)], [jobs[1].id])
        self.assertEqual([j.id for j in self.store.list_jobs(job_type="pano_upload")], [other.id])

    def test_status_changes_are_reflected_without_rescanning(self):
        job = self.fill(1)[0]
        self.assertEqual(self.store.list_jobs(status=JobStatus.QUEUED)[0].id, job.id)
        job.status = JobStatus.SUCCEEDED
        self.store.save(job, durable=False)
        self.assertEqual(self.store.list_jobs(status=JobStatus.QUEUED), [])
        self.assertEqual(self.store.list_jobs(status=JobStatus.SUCCEEDED)[0].id, job.id)

    def test_a_page_only_reads_that_pages_job_files(self):
        self.fill(60)
        self.store.list_jobs(limit=1)  # 建立索引（第一次要掃描一次）
        calls, patcher = self.count_loads()
        with patcher:
            jobs, next_cursor = self.store.list_page(limit=5)
        self.assertEqual(len(jobs), 5)
        self.assertEqual(len(calls), 5)  # 不是 60
        self.assertEqual(next_cursor, jobs[-1].id)

    def test_cursor_walks_through_all_pages_without_gaps_or_repeats(self):
        jobs = self.fill(11)
        seen, cursor = [], None
        while True:
            page, cursor = self.store.list_page(limit=4, cursor=cursor)
            seen += [j.id for j in page]
            if cursor is None:
                break
        self.assertEqual(seen, [j.id for j in reversed(jobs)])

    def test_invalid_cursor_is_a_validation_error(self):
        self.fill(2)
        with self.assertRaises(ServiceError) as ctx:
            self.store.list_page(cursor="job_20260101T000000Z_deadbeef")
        self.assertEqual(ctx.exception.code, VALIDATION_ERROR)

    def test_idempotency_lookup_reads_one_file_not_all(self):
        self.fill(40)
        target = make_job(99, idempotency_key="key-1")
        self.store.create(target)
        self.store.list_jobs(limit=1)  # 第一次查詢會建立索引（讀全部一次）；暖機後再計次
        calls, patcher = self.count_loads()
        with patcher:
            found = self.store.find_by_idempotency_key("key-1")
            missing = self.store.find_by_idempotency_key("nope")
        self.assertEqual((found.id, missing), (target.id, None))
        self.assertEqual(calls, [target.id])

    def test_find_active_uses_the_index_and_ignores_dry_runs_and_other_projects(self):
        self.store.create(make_job(1, type="pano_prepare", params={"project": "A", "dry_run": False}))
        dry = make_job(2, type="pano_prepare", params={"project": "A"})  # 預設是預演
        other = make_job(3, type="pano_prepare", params={"project": "B", "dry_run": False})
        done = make_job(4, type="pano_prepare", params={"project": "C", "dry_run": False}, status=JobStatus.SUCCEEDED)
        for job in (dry, other, done):
            self.store.create(job)
        self.store.list_jobs(limit=1)  # 暖機：建立索引
        calls, patcher = self.count_loads()
        with patcher:
            self.assertEqual(self.store.find_active("pano_prepare", "A"), make_job(1).id)
            self.assertEqual(self.store.find_active("pano_prepare", "B"), other.id)
            self.assertIsNone(self.store.find_active("pano_prepare", "C"))  # 已結束
            self.assertIsNone(self.store.find_active("pano_prepare", "Z"))
            self.assertIsNone(self.store.find_active("pano_upload", "A"))
        self.assertEqual(calls, [])  # 完全沒有讀 job.json

    def test_mark_interrupted_on_start_loads_only_active_jobs(self):
        jobs = self.fill(30, status=JobStatus.SUCCEEDED)
        active = make_job(50, status=JobStatus.RUNNING)
        self.store.create(active)
        fresh = JobStore(self.volume)  # 模擬重新啟動：索引要重建
        fresh.list_jobs(limit=1)
        calls, patcher = self.count_loads()
        with patcher:
            changed = fresh.mark_interrupted_on_start()
        self.assertEqual([j.id for j in changed], [active.id])
        self.assertEqual(calls, [active.id])
        self.assertEqual(fresh.load(active.id).status, JobStatus.INTERRUPTED)
        self.assertEqual(len(jobs), 30)

    def test_restart_rebuilds_the_index_from_disk(self):
        jobs = self.fill(5, idempotency_key=None)
        self.store.create(make_job(9, idempotency_key="k"))
        fresh = JobStore(self.volume)
        self.assertEqual(len(fresh.list_jobs(limit=100)), 6)
        self.assertEqual(fresh.find_by_idempotency_key("k").id, make_job(9).id)
        self.assertEqual(jobs[0].id, make_job(1).id)

    def test_jobs_removed_on_the_host_disappear_from_the_listing(self):
        jobs = self.fill(4)
        self.assertEqual(len(self.store.list_jobs(limit=10)), 4)
        shutil.rmtree(self.volume.jobs_dir / jobs[1].id)
        listed = [j.id for j in self.store.list_jobs(limit=10)]
        self.assertNotIn(jobs[1].id, listed)
        self.assertEqual(len(listed), 3)

    def add_from_outside(self) -> Job:
        self.fill(2)
        self.store.list_jobs(limit=1)
        outside = JobStore(self.volume)  # 另一個行程寫入（例如人工複製進來的任務資料夾）
        newcomer = make_job(77)
        outside.create(newcomer)
        return newcomer

    def test_jobs_added_from_outside_are_picked_up_when_the_folder_time_changes(self):
        newcomer = self.add_from_outside()
        stamp = self.volume.jobs_dir.stat().st_mtime_ns + 2_000_000_000
        os.utime(self.volume.jobs_dir, ns=(stamp, stamp))  # 資料夾修改時間確實變了
        self.assertIn(newcomer.id, [j.id for j in self.store.list_jobs(limit=10)])

    def test_jobs_added_from_outside_are_picked_up_even_if_the_folder_time_did_not_change(self):
        """時間戳有粒度、掛載資料夾也不保證即時反映：最久 RESCAN_SECONDS 後一定會看到。"""
        newcomer = self.add_from_outside()
        self.store._dir_mtime = self.volume.jobs_dir.stat().st_mtime_ns  # 模擬：修改時間看起來沒變
        later = time.monotonic() + store_module.RESCAN_SECONDS + 1
        with patch.object(store_module.time, "monotonic", return_value=later):
            self.assertIn(newcomer.id, [j.id for j in self.store.list_jobs(limit=10)])

    def test_listing_does_not_rescan_names_on_every_call(self):
        self.fill(3)
        self.store.list_jobs(limit=1)
        self.store._dir_mtime = self.volume.jobs_dir.stat().st_mtime_ns
        scans = []
        original = JobStore._job_dir_names

        def counting(store):
            scans.append(1)
            return original(store)

        with patch.object(JobStore, "_job_dir_names", counting):
            for _ in range(20):
                self.store.list_jobs(limit=5)
        self.assertEqual(scans, [])  # 時間與修改時間都沒變：不重新列資料夾

    def test_corrupt_job_files_are_skipped_not_fatal(self):
        jobs = self.fill(3)
        (self.volume.jobs_dir / jobs[0].id / "job.json").write_text("{not json", encoding="utf-8")
        fresh = JobStore(self.volume)
        self.assertEqual(len(fresh.list_jobs(limit=10)), 2)

    def test_a_job_deleted_after_indexing_is_dropped_when_loading_fails(self):
        jobs = self.fill(3)
        self.store.list_jobs(limit=10)
        (self.volume.jobs_dir / jobs[2].id / "job.json").unlink()  # 目錄還在、檔案不見
        self.assertEqual(len(self.store.list_jobs(limit=10)), 2)
        self.assertEqual(len(self.store.list_jobs(limit=10)), 2)  # 第二次不會再嘗試載入它


class TestPersistedIndex(StoreCase):
    """索引存檔：重新啟動時只讀一個小檔，不必讀全部 job.json；索引落後或損毀時也安全。"""

    def index_path(self) -> Path:
        return self.volume.jobs_dir / store_module.INDEX_FILE

    def test_restart_reads_one_index_file_instead_of_every_job_file(self):
        self.fill(40)
        self.store.list_jobs(limit=1)
        self.assertTrue(self.index_path().is_file())
        fresh = JobStore(self.volume)  # 模擬重新啟動
        calls, patcher = self.count_loads()
        with patcher:
            jobs = fresh.list_jobs(limit=3)
        self.assertEqual(len(jobs), 3)
        self.assertEqual(len(calls), 3)  # 只讀回傳的那一頁，不是 40

    def test_index_is_updated_on_state_changes_but_not_on_progress_saves(self):
        job = self.fill(1)[0]
        self.store.list_jobs(limit=1)
        before = self.index_path().read_text(encoding="utf-8")
        job.progress["done_sequences"] = 5
        self.store.save(job, durable=False)  # 進度更新：索引內容沒變，不重寫
        self.assertEqual(self.index_path().read_text(encoding="utf-8"), before)
        job.status = JobStatus.SUCCEEDED
        self.store.save(job)  # 狀態轉換：要同步
        self.assertIn('"succeeded"', self.index_path().read_text(encoding="utf-8"))
        self.assertEqual(JobStore(self.volume).list_jobs(status=JobStatus.SUCCEEDED, limit=5)[0].id, job.id)

    def test_a_stale_index_never_hides_or_wrongly_interrupts_a_job(self):
        """當機發生在 job.json 與索引檔之間：索引還說「進行中」，但實際上已經結束。"""
        job = make_job(1, status=JobStatus.RUNNING)
        self.store.create(job)
        self.store.list_jobs(limit=1)
        # 模擬：job.json 已寫成 succeeded，但索引檔還是舊的（running）
        job.status = JobStatus.SUCCEEDED
        directory = self.volume.jobs_dir / job.id
        (directory / "job.json").write_text(json.dumps(job.to_dict(), ensure_ascii=False), encoding="utf-8")
        fresh = JobStore(self.volume)
        self.assertEqual(fresh.mark_interrupted_on_start(), [])  # 不能把已完成的任務標成中斷
        self.assertEqual(fresh.load(job.id).status, JobStatus.SUCCEEDED)
        self.assertEqual(fresh.list_jobs(status=JobStatus.SUCCEEDED, limit=5)[0].id, job.id)  # 索引已被修正
        self.assertEqual(fresh.list_jobs(status=JobStatus.RUNNING, limit=5), [])

    def test_an_index_that_lags_behind_still_finds_active_jobs(self):
        job = self.fill(1)[0]  # queued
        self.store.list_jobs(limit=1)
        job.status = JobStatus.RUNNING
        directory = self.volume.jobs_dir / job.id
        (directory / "job.json").write_text(json.dumps(job.to_dict(), ensure_ascii=False), encoding="utf-8")
        fresh = JobStore(self.volume)  # 索引檔說 queued，實際是 running：兩者都是進行中
        changed = fresh.mark_interrupted_on_start()
        self.assertEqual([j.id for j in changed], [job.id])

    def test_a_corrupt_or_incompatible_index_file_falls_back_to_scanning(self):
        self.fill(5)
        self.store.list_jobs(limit=1)
        for content in ("{not json", json.dumps({"version": 999, "entries": []}), json.dumps({"version": 1, "entries": [["x"]]})):
            with self.subTest(content=content[:20]):
                self.index_path().write_text(content, encoding="utf-8")
                self.assertEqual(len(JobStore(self.volume).list_jobs(limit=100)), 5)

    def test_folders_added_or_removed_while_stopped_are_reconciled(self):
        jobs = self.fill(4)
        self.store.list_jobs(limit=1)
        shutil.rmtree(self.volume.jobs_dir / jobs[0].id)  # 服務停止期間被人刪除
        newcomer = make_job(88)
        JobStore(self.volume).create(newcomer)  # 服務停止期間被人複製進來（索引檔沒有它）
        listed = [j.id for j in JobStore(self.volume).list_jobs(limit=100)]
        self.assertNotIn(jobs[0].id, listed)
        self.assertIn(newcomer.id, listed)
        self.assertEqual(len(listed), 4)

    def test_the_index_file_is_not_mistaken_for_a_job(self):
        self.fill(2)
        self.store.list_jobs(limit=1)
        self.assertEqual(len(JobStore(self.volume).list_jobs(limit=100)), 2)
        self.assertEqual(JobStore(self.volume)._job_dir_names(), {j.id for j in self.store.list_jobs(limit=10)})


class TestEventOffsets(StoreCase):
    def setUp(self):
        super().setUp()
        self.job = self.fill(1)[0]

    def append(self, count: int, store: JobStore | None = None):
        for i in range(count):
            (store or self.store).append_event(self.job.id, "tick", {"i": i})

    def test_sequence_numbers_and_after_filter(self):
        self.append(10)
        self.assertEqual([e["seq"] for e in self.store.read_events(self.job.id)], list(range(1, 11)))
        self.assertEqual([e["seq"] for e in self.store.read_events(self.job.id, after_seq=7)], [8, 9, 10])
        self.assertEqual(self.store.read_events(self.job.id, after_seq=10), [])
        self.assertEqual(self.store.read_events(self.job.id, after_seq=99), [])

    def test_limit_returns_the_first_events_after_the_cursor(self):
        self.append(10)
        self.assertEqual([e["seq"] for e in self.store.read_events(self.job.id, after_seq=2, limit=3)], [3, 4, 5])
        self.assertEqual(self.store.event_count(self.job.id), 10)

    def test_reading_the_tail_does_not_parse_earlier_events(self):
        self.append(300)
        parsed = []
        real = json.loads

        def counting(raw, *args, **kwargs):
            parsed.append(1)
            return real(raw, *args, **kwargs)

        with patch.object(store_module.json, "loads", counting):
            events = self.store.read_events(self.job.id, after_seq=297)
        self.assertEqual([e["seq"] for e in events], [298, 299, 300])
        self.assertEqual(len(parsed), 3)  # 不是 300

    def test_a_new_store_instance_continues_numbering_and_reads_correctly(self):
        self.append(5)
        fresh = JobStore(self.volume)  # 模擬重新啟動
        self.assertEqual(fresh.append_event(self.job.id, "tick", {})["seq"], 6)
        self.assertEqual([e["seq"] for e in fresh.read_events(self.job.id, after_seq=4)], [5, 6])

    def test_non_ascii_payloads_keep_offsets_correct(self):
        for text in ("全景影像巡檢", "專案A", "é" * 5, "x"):
            self.store.append_event(self.job.id, "note", {"text": text})
        self.assertEqual([e["data"]["text"] for e in self.store.read_events(self.job.id, after_seq=1)], ["專案A", "é" * 5, "x"])

    def test_only_a_few_jobs_keep_their_offset_index_in_memory(self):
        with patch.object(store_module, "EVENT_INDEX_CACHE", 3):
            ids = []
            for i in range(10, 16):
                job = make_job(i)
                self.store.create(job)
                self.store.append_event(job.id, "tick", {})
                ids.append(job.id)
            self.assertLessEqual(len(self.store._event_offsets), 3)
            self.assertEqual([e["seq"] for e in self.store.read_events(ids[0])], [1])  # 被擠掉的重新掃描即可

    def test_missing_events_file(self):
        self.assertEqual(self.store.read_events(self.job.id), [])
        self.assertEqual(self.store.event_count(self.job.id), 0)


class TestTailLines(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.path = Path(self._tmp.name) / "job.log"

    def write(self, text: str, *, newline="\n") -> None:
        self.path.write_bytes(text.replace("\n", newline).encode("utf-8"))

    def test_basic_cases(self):
        self.write("a\nb\nc\n")
        self.assertEqual(tail_lines(self.path, 2), "b\nc\n")
        self.assertEqual(tail_lines(self.path, 3), "a\nb\nc\n")
        self.assertEqual(tail_lines(self.path, 99), "a\nb\nc\n")
        self.assertEqual(tail_lines(self.path, 1), "c\n")

    def test_without_a_trailing_newline(self):
        self.write("a\nb\nc")
        self.assertEqual(tail_lines(self.path, 2), "b\nc\n")

    def test_empty_and_missing_file(self):
        self.write("")
        self.assertEqual(tail_lines(self.path, 5), "")
        self.assertEqual(tail_lines(self.path.with_name("none.log"), 5), "")

    def test_windows_line_endings(self):
        self.write("a\nb\nc\n", newline="\r\n")
        self.assertEqual(tail_lines(self.path, 2), "b\nc\n")

    def test_blocks_boundaries_with_multibyte_text_give_the_same_answer_as_reading_everything(self):
        lines = [f"第 {i} 行：全景影像巡檢 {'é' * (i % 7)}" for i in range(400)]
        self.write("\n".join(lines) + "\n")
        for block in (7, 16, 64, 4096):
            with patch.object(store_module, "LOG_TAIL_BLOCK", block):
                for count in (1, 5, 37, 400, 500):
                    with self.subTest(block=block, count=count):
                        expected = "".join(line + "\n" for line in lines[-count:])
                        self.assertEqual(tail_lines(self.path, count), expected)

    def test_a_huge_file_reads_only_the_end(self):
        self.write("x\n" * 200_000)  # 約 400 KB
        reads = []
        real_open = Path.open

        class Spy:
            """包住檔案物件，記錄每次 read 要讀幾個位元組。"""

            def __init__(self, handle):
                self._handle = handle

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return self._handle.__exit__(*exc)

            def read(self, size=-1):
                reads.append(size)
                return self._handle.read(size)

            def __getattr__(self, name):
                return getattr(self._handle, name)

        with patch.object(Path, "open", lambda path, *a, **k: Spy(real_open(path, *a, **k))):
            self.assertEqual(tail_lines(self.path, 3), "x\nx\nx\n")
        self.assertEqual(reads, [store_module.LOG_TAIL_BLOCK])  # 只讀了尾端一個區塊（檔案有 400 KB）


class TestAsyncSubmit(StoreCase):
    def make_manager(self, executor=None):
        async def ok(job, sink):
            return {}

        return JobManager(self.store, {"standard_upload": executor or ok})

    def test_blocking_registration_runs_off_the_event_loop_thread(self):
        threads = []
        original = JobManager._register

        def spy(manager, *args, **kwargs):
            threads.append(threading.current_thread())
            return original(manager, *args, **kwargs)

        async def scenario():
            manager = self.make_manager()
            with patch.object(JobManager, "_register", spy):
                job = await manager.submit_async("standard_upload", {"batch": "b"})
            await manager.wait(job.id)
            return threading.current_thread()

        loop_thread = asyncio.run(scenario())
        self.assertEqual(len(threads), 1)
        self.assertIsNot(threads[0], loop_thread)

    def test_concurrent_submissions_with_one_idempotency_key_make_exactly_one_job(self):
        async def scenario():
            manager = self.make_manager()
            jobs = await asyncio.gather(*[
                manager.submit_async("standard_upload", {"batch": "b"}, idempotency_key="same") for _ in range(8)
            ])
            for job in jobs:
                await manager.wait(job.id)
            return {j.id for j in jobs}

        ids = asyncio.run(scenario())
        self.assertEqual(len(ids), 1)
        self.assertEqual(len(list(self.volume.jobs_dir.glob("job_*"))), 1)

    def test_finished_jobs_leave_memory_but_can_still_be_read_cancelled_and_listed(self):
        async def scenario():
            manager = self.make_manager()
            job = await manager.submit_async("standard_upload", {"batch": "b"})
            done = await manager.wait(job.id)
            return manager, job, done

        async def after():
            manager, job, done = await scenario()
            self.assertEqual(done.status, JobStatus.SUCCEEDED)
            self.assertNotIn(job.id, manager._jobs)
            self.assertNotIn(job.id, manager._tasks)
            self.assertEqual(manager.get(job.id).status, JobStatus.SUCCEEDED)  # 從磁碟載入
            self.assertEqual([j.id for j in manager.list_jobs()], [job.id])
            with self.assertRaises(ServiceError) as ctx:
                manager.cancel(job.id)
            self.assertEqual(ctx.exception.code, "JOB_STATE_CONFLICT")

        asyncio.run(after())

    def test_a_running_job_stays_in_memory_until_it_finishes(self):
        async def scenario():
            gate = asyncio.Event()

            async def slow(job, sink):
                await gate.wait()
                return {}

            manager = self.make_manager(slow)
            job = await manager.submit_async("standard_upload", {"batch": "b"})
            await asyncio.sleep(0.05)
            self.assertIn(job.id, manager._jobs)
            gate.set()
            await manager.wait(job.id)
            self.assertNotIn(job.id, manager._jobs)

        asyncio.run(scenario())


class TestApiPaging(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

        async def ok(job, sink):
            for i in range(25):
                sink.event("tick", i=i)
            return {}

        from src.service.jobs.models import JOB_TYPES

        self.app = create_app(
            ServiceConfig(volume_dir=self.root, api_key=KEY, stable_seconds=0.0), check_mount=False,
            executors={t: ok for t in JOB_TYPES},
        )

    def finish(self, client, job_id):
        for _ in range(250):
            body = client.get(f"{P}/jobs/{job_id}", headers=HEADERS).json()
            if body["status"] in ("succeeded", "failed"):
                return body
            import time
            time.sleep(0.02)
        raise AssertionError("逾時")

    def test_events_limit_and_has_more(self):
        with TestClient(self.app) as client:
            manager = self.app.state.service.manager
            job = client.portal.call(manager.submit_async, "standard_upload", {"batch": "b"})
            self.finish(client, job.id)
            first = client.get(f"{P}/jobs/{job.id}/events", params={"limit": 10}, headers=HEADERS).json()
            self.assertEqual((len(first["events"]), first["has_more"]), (10, True))
            second = client.get(f"{P}/jobs/{job.id}/events", params={"after": first["last_seq"], "limit": 1000}, headers=HEADERS).json()
            self.assertFalse(second["has_more"])
            self.assertEqual(first["events"][-1]["seq"] + 1, second["events"][0]["seq"])
            seqs = [e["seq"] for e in first["events"] + second["events"]]
            self.assertEqual(seqs, list(range(1, len(seqs) + 1)))
            empty = client.get(f"{P}/jobs/{job.id}/events", params={"after": seqs[-1]}, headers=HEADERS).json()
            self.assertEqual((empty["events"], empty["has_more"], empty["last_seq"]), ([], False, seqs[-1]))
            self.assertEqual(client.get(f"{P}/jobs/{job.id}/events", params={"limit": 0}, headers=HEADERS).status_code, 422)

    def test_jobs_list_pages_with_a_cursor(self):
        with TestClient(self.app) as client:
            manager = self.app.state.service.manager
            created = [client.portal.call(manager.submit_async, "standard_upload", {"batch": f"b{i}"}) for i in range(7)]
            for job in created:
                self.finish(client, job.id)
            seen, cursor = [], None
            for _ in range(5):
                params = {"limit": 3, **({"cursor": cursor} if cursor else {})}
                page = client.get(f"{P}/jobs", params=params, headers=HEADERS).json()
                seen += [j["id"] for j in page["items"]]
                cursor = page["next_cursor"]
                if cursor is None:
                    break
            self.assertEqual(sorted(seen), sorted(j.id for j in created))
            self.assertEqual(len(seen), len(set(seen)))
            self.assertEqual(client.get(f"{P}/jobs", params={"cursor": "job_20260101T000000Z_deadbeef"}, headers=HEADERS).status_code, 422)


class TestDedupPreload(unittest.TestCase):
    """預演不預載 KeyName 快取（快取只是加速，未命中一定會回頭查資料庫，所以結果不變）。"""

    def test_preload_can_be_skipped_and_is_on_by_default(self):
        from unittest.mock import AsyncMock

        from src.optimization.duplicate_checker import DuplicateChecker

        with patch.object(DuplicateChecker, "_load_keyname_cache", new=AsyncMock()) as load:
            asyncio.run(DuplicateChecker().initialize(db_pool=object(), preload=False))
            load.assert_not_called()
            asyncio.run(DuplicateChecker().initialize(db_pool=object()))
            load.assert_awaited_once()

    def test_a_cache_miss_still_falls_back_to_the_database(self):
        from src.optimization.duplicate_checker import DuplicateChecker

        class Connection:
            async def fetchval(self, query, filename):
                return filename == "k1.jpg"

        class Acquire:
            async def __aenter__(self):
                return Connection()

            async def __aexit__(self, *exc):
                return False

        class Pool:
            def acquire(self):
                return Acquire()

        async def scenario():
            checker = DuplicateChecker()
            checker.db_pool = Pool()  # 沒有預載：快取是空的
            return await checker.check_keyname_exists("k1"), await checker.check_keyname_exists("k2")

        self.assertEqual(asyncio.run(scenario()), (True, False))


class TestFilesystemAccess(unittest.TestCase):
    """批次與目錄的掃描：不逐項 `stat`、不為了成功的路徑多掃一次（掛載資料夾上每次 `stat` 約 6 毫秒）。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        from src.service.volume import KINDS

        for kind in KINDS:
            (self.root / "input" / kind).mkdir(parents=True)
            (self.root / "images" / kind).mkdir(parents=True)
        self.volume = VolumeLayout(self.root)

    def test_list_directory_truncated_flag_is_exact_at_the_boundary(self):
        folder = self.root / "many"
        folder.mkdir()
        for i in range(5):
            (folder / f"f{i}.txt").write_text("x", encoding="utf-8")
        self.assertFalse(list_directory(folder, limit=5)["truncated"])  # 剛好 5 個：沒有被截斷
        self.assertTrue(list_directory(folder, limit=4)["truncated"])
        self.assertEqual(len(list_directory(folder, limit=4)["entries"]), 4)
        self.assertEqual(len(list_directory(folder, limit=99)["entries"]), 5)

    def test_list_directory_sorts_folders_first_then_by_name_ignoring_case(self):
        folder = self.root / "mix"
        folder.mkdir()
        (folder / "b.txt").write_text("x", encoding="utf-8")
        (folder / "A.txt").write_text("x", encoding="utf-8")
        (folder / "zdir").mkdir()
        (folder / "Cdir").mkdir()
        names = [(e["name"], e["type"]) for e in list_directory(folder)["entries"]]
        self.assertEqual(names, [("Cdir", "dir"), ("zdir", "dir"), ("A.txt", "file"), ("b.txt", "file")])

    def test_list_directory_reads_size_only_for_the_returned_entries(self):
        folder = self.root / "big"
        folder.mkdir()
        for i in range(30):
            (folder / f"f{i:02d}.jpg").write_bytes(b"x" * i)
        stats = []
        real_scandir = batches_module.os.scandir

        class Spy:
            def __init__(self, entry):
                self._entry = entry
                self.name = entry.name

            def is_dir(self):
                return self._entry.is_dir()

            def stat(self):
                stats.append(self.name)
                return self._entry.stat()

        class Scan:
            def __init__(self, path):
                self._scan = real_scandir(path)

            def __enter__(self):
                return (Spy(e) for e in self._scan.__enter__())

            def __exit__(self, *exc):
                return self._scan.__exit__(*exc)

        with patch.object(batches_module.os, "scandir", Scan):
            result = list_directory(folder, limit=5)
        self.assertEqual(len(result["entries"]), 5)
        self.assertEqual(len(stats), 5)  # 30 個項目，只對要回傳的 5 個取大小與時間
        self.assertTrue(result["truncated"])

    def test_summary_size_matches_the_files_and_counts_only_jpegs(self):
        (self.root / "input" / "standard" / "b1").mkdir()
        (self.root / "input" / "standard" / "b1" / "records.jsonl").write_bytes(b'{"keyname": "k"}\n')
        images = self.root / "images" / "standard" / "b1"
        images.mkdir()
        (images / "k.jpg").write_bytes(b"x" * 10)
        (images / "k2.JPG").write_bytes(b"x" * 5)
        (images / "notes.txt").write_bytes(b"x" * 100)
        summary = summarize_batch(self.volume, "standard", "b1", detailed=True)
        self.assertEqual((summary["image_count"], summary["images_size_bytes"]), (2, 15))
        self.assertEqual(summary["input_size_bytes"], len(b'{"keyname": "k"}\n'))

    def test_available_names_are_only_built_when_an_error_is_reported(self):
        for name in ("b1", "b2"):
            (self.root / "input" / "standard" / name).mkdir()
            (self.root / "images" / "standard" / name).mkdir()
        built = []
        original = VolumeLayout._input_names

        def spy(volume, kind):
            built.append(kind)
            return original(volume, kind)

        with patch.object(VolumeLayout, "_input_names", spy):
            self.volume.resolve_batch("standard", batch="b1")
            self.assertEqual(built, [])  # 成功的路徑不必再掃描一次
            with self.assertRaises(ServiceError) as ctx:
                self.volume.resolve_batch("standard", batch="nope")
        self.assertEqual(ctx.exception.code, BATCH_NOT_FOUND)
        self.assertEqual(ctx.exception.details["available"], ["b1", "b2"])
        self.assertEqual(built, ["standard"])

    def test_name_resolution_does_not_stat_every_entry(self):
        for i in range(60):
            (self.root / "input" / "tms" / f"b{i:02d}").mkdir()
            (self.root / "images" / "tms" / f"b{i:02d}").mkdir()
        calls = {"is_dir": 0, "is_file": 0}
        real_is_dir, real_is_file = Path.is_dir, Path.is_file

        def counting_is_dir(path):
            calls["is_dir"] += 1
            return real_is_dir(path)

        def counting_is_file(path):
            calls["is_file"] += 1
            return real_is_file(path)

        with patch.object(Path, "is_dir", counting_is_dir), patch.object(Path, "is_file", counting_is_file):
            resolved = self.volume.resolve_batch("tms", batch="b42")
        self.assertTrue(str(resolved.input_path).endswith("b42"))
        # 60 個項目：原本每個項目至少 1～2 次 stat；現在只有固定幾次（對資料夾本身與解析後的結果）
        self.assertLess(calls["is_dir"] + calls["is_file"], 10)


if __name__ == "__main__":
    unittest.main()
