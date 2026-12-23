"""任務模型、持久化、進度回報與排程的測試。"""

from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from golden_support import run_flat_scenario

from src.service.errors import (
    JOB_NOT_FOUND,
    JOB_STATE_CONFLICT,
    SERVICE_STOPPING,
    VALIDATION_ERROR,
    ServiceError,
)
from src.service.jobs.manager import JobManager
from src.service.jobs.models import Job, JobStatus
from src.service.jobs.progress import JobSink, NullSink
from src.service.jobs.store import JobStore, new_job_id
from src.service.volume import VolumeLayout


def _store(root: Path) -> JobStore:
    volume = VolumeLayout(root)
    volume.ensure_structure()
    return JobStore(volume)


def _job(job_type: str = "standard_upload", **params) -> Job:
    return Job(id=new_job_id(), type=job_type, params=params)


class TestModels(unittest.TestCase):
    def test_needs_write_lock(self):
        self.assertTrue(_job("tms_upload", dry_run=False).needs_write_lock)
        self.assertFalse(_job("tms_upload", dry_run=True).needs_write_lock)
        self.assertFalse(_job("tms_upload").needs_write_lock, "dry_run 預設為真，視為唯讀")
        self.assertFalse(_job("pano_verify", dry_run=False).needs_write_lock)

    def test_round_trip(self):
        job = _job("pano_upload", dry_run=False, batch="b1")
        job.status = JobStatus.FAILED
        job.error = {"code": "X", "message": "y"}
        self.assertEqual(Job.from_dict(json.loads(json.dumps(job.to_dict()))), job)


class StoreTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.store = _store(Path(self._tmp.name))

    def tearDown(self):
        self._tmp.cleanup()


class TestStore(StoreTestCase):
    def test_create_and_load(self):
        job = self.store.create(_job(batch="b1"))
        self.assertEqual(self.store.load(job.id), job)
        self.assertTrue((self.store.job_dir(job.id) / "job.json").is_file())

    def test_save_is_atomic_when_replace_fails(self):
        """改名失敗（模擬寫到一半中斷）時，舊的 job.json 必須完好。"""
        job = self.store.create(_job())
        job.status = JobStatus.RUNNING
        with patch("src.service.jobs.store.os.replace", side_effect=OSError("boom")):
            with self.assertRaises(OSError):
                self.store.save(job)
        self.assertEqual(self.store.load(job.id).status, JobStatus.QUEUED)

    def test_invalid_or_traversing_ids_are_not_found(self):
        for bad in ("../x", "job_1", "..", "job_20260101T000000Z_zzzzzzzz", "C:/x"):
            with self.subTest(bad=bad):
                with self.assertRaises(ServiceError) as ctx:
                    self.store.load(bad)
                self.assertEqual(ctx.exception.code, JOB_NOT_FOUND)

    def test_unknown_valid_id_is_not_found(self):
        with self.assertRaises(ServiceError) as ctx:
            self.store.load("job_20260101T000000Z_00000000")
        self.assertEqual(ctx.exception.http_status, 404)

    def test_events_are_append_only_with_sequence_numbers(self):
        job = self.store.create(_job())
        self.store.append_event(job.id, "a", {"n": 1})
        self.store.append_event(job.id, "b", {"n": 2})
        events = self.store.read_events(job.id)
        self.assertEqual([(e["seq"], e["kind"]) for e in events], [(1, "a"), (2, "b")])
        self.assertEqual([e["kind"] for e in self.store.read_events(job.id, after_seq=1)], ["b"])
        # 重新建立 store（模擬重啟）後序號接續
        again = JobStore(self.store.volume)
        self.assertEqual(again.append_event(job.id, "c", {})["seq"], 3)

    def test_list_filters_orders_and_skips_broken_jobs(self):
        first = self.store.create(Job(id="job_20260101T000001Z_aaaaaaaa", type="tms_upload", params={}))
        second = self.store.create(Job(id="job_20260101T000002Z_bbbbbbbb", type="pano_verify", params={}))
        first.created_at, second.created_at = "2026-01-01T00:00:01+00:00", "2026-01-01T00:00:02+00:00"
        self.store.save(first)
        self.store.save(second)
        broken = self.store.volume.jobs_dir / "job_20260101T000003Z_cccccccc"
        broken.mkdir()
        (broken / "job.json").write_text("{not json", encoding="utf-8")
        self.assertEqual([j.id for j in self.store.list_jobs()], [second.id, first.id])
        self.assertEqual([j.id for j in self.store.list_jobs(job_type="tms_upload")], [first.id])
        self.assertEqual(self.store.list_jobs(status=JobStatus.RUNNING), [])
        self.assertEqual(len(self.store.list_jobs(limit=1)), 1)

    def test_mark_interrupted_on_start(self):
        queued, running, done = (self.store.create(_job()) for _ in range(3))
        running.status = JobStatus.RUNNING
        done.status = JobStatus.SUCCEEDED
        for job in (running, done):
            self.store.save(job)
        changed = {j.id for j in self.store.mark_interrupted_on_start()}
        self.assertEqual(changed, {queued.id, running.id})
        self.assertEqual(self.store.load(queued.id).status, JobStatus.INTERRUPTED)
        self.assertEqual(self.store.load(running.id).error["code"], "SERVICE_RESTARTED")
        self.assertEqual(self.store.load(done.id).status, JobStatus.SUCCEEDED)

    def test_find_by_idempotency_key(self):
        job = _job()
        job.idempotency_key = "k1"
        self.store.create(job)
        self.assertEqual(self.store.find_by_idempotency_key("k1").id, job.id)
        self.assertIsNone(self.store.find_by_idempotency_key("other"))


class TestProgress(StoreTestCase):
    def test_job_sink_updates_counters_and_events(self):
        job = self.store.create(_job())
        sink = JobSink(self.store, job)
        sink.event("run_started", mode="upload")
        sink.event("date_started", date="2026-01-01", total_sequences=3)
        sink.event("sequence_started", sequence_id="s1", index=1, total=3)
        self.assertEqual(job.progress["current_sequence"], "s1")
        sink.event("sequence_finished", sequence_id="s1", ok=True)
        sink.event("sequence_finished", sequence_id="s2", ok=False)
        sink.event("sequence_error", sequence_id="s3", error="x")
        sink.event("run_finished", stats={})
        self.assertEqual(
            job.progress,
            {"total_sequences": 3, "done_sequences": 3, "failed_sequences": 2, "current_sequence": None,
             "total_pictures": None, "done_pictures": None},
        )
        self.assertEqual(self.store.load(job.id).progress, job.progress)
        self.assertEqual(len(self.store.read_events(job.id)), 7)

    def test_null_sink_does_nothing(self):
        self.assertIsNone(NullSink().event("anything", a=1))


class ManagerTestCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.store = _store(Path(self._tmp.name))

    def tearDown(self):
        self._tmp.cleanup()

    def manager(self, executors, **kwargs) -> JobManager:
        return JobManager(self.store, executors, **kwargs)

    @staticmethod
    async def ok(job, sink):
        return {"done": True}


class TestManagerBasics(ManagerTestCase):
    async def test_success_records_result_and_timestamps(self):
        manager = self.manager({"standard_upload": self.ok})
        job = manager.submit("standard_upload", {"dry_run": True}, {"input": "x"})
        finished = await manager.wait(job.id)
        self.assertEqual(finished.status, JobStatus.SUCCEEDED)
        self.assertEqual(finished.result, {"done": True})
        self.assertIsNotNone(finished.started_at)
        self.assertIsNotNone(finished.finished_at)
        self.assertEqual(self.store.load(job.id).status, JobStatus.SUCCEEDED)

    async def test_service_error_becomes_failed_with_code(self):
        async def boom(job, sink):
            raise ServiceError("GUARD_REJECTED", "不可以", http_status=403)

        manager = self.manager({"pano_upload": boom})
        job = await manager.wait(manager.submit("pano_upload", {"dry_run": False}).id)
        self.assertEqual(job.status, JobStatus.FAILED)
        self.assertEqual(job.error["code"], "GUARD_REJECTED")

    async def test_unexpected_exception_becomes_internal_error_without_traceback_leak(self):
        async def boom(job, sink):
            raise RuntimeError("x" * 1000)

        manager = self.manager({"tms_upload": boom})
        job = await manager.wait(manager.submit("tms_upload", {}).id)
        self.assertEqual(job.error["code"], "INTERNAL_ERROR")
        self.assertLessEqual(len(job.error["message"]), 400)
        self.assertNotIn("Traceback", job.error["message"])

    async def test_executor_receives_job_and_sink(self):
        seen = {}

        async def spy(job, sink):
            seen["id"], seen["sink"] = job.id, type(sink).__name__
            sink.event("sequence_finished", sequence_id="s", ok=True)
            return {}

        manager = self.manager({"tms_upload": spy})
        job = await manager.wait(manager.submit("tms_upload", {}).id)
        self.assertEqual(seen, {"id": job.id, "sink": "JobSink"})
        self.assertEqual(job.progress["done_sequences"], 1)

    async def test_job_log_is_written_during_run(self):
        import logging

        async def chatty(job, sink):
            logging.getLogger("src.pano.x").warning("來自管線的訊息")
            return {}

        handlers_before = list(logging.getLogger("src").handlers)
        manager = self.manager({"tms_upload": chatty})
        job = await manager.wait(manager.submit("tms_upload", {}).id)
        self.assertIn("來自管線的訊息", self.store.log_path(job.id).read_text(encoding="utf-8"))
        self.assertEqual(logging.getLogger("src").handlers, handlers_before, "任務結束後要移除該任務的日誌 handler")

    async def test_unknown_type_is_rejected(self):
        manager = self.manager({"tms_upload": self.ok})
        for bad in ("nope", "pano_upload"):  # 不存在的類型、沒註冊執行函式的類型
            with self.subTest(bad=bad):
                with self.assertRaises(ServiceError) as ctx:
                    manager.submit(bad, {})
                self.assertEqual(ctx.exception.code, VALIDATION_ERROR)

    async def test_get_unknown_job(self):
        with self.assertRaises(ServiceError) as ctx:
            self.manager({}).get("job_20260101T000000Z_00000000")
        self.assertEqual(ctx.exception.code, JOB_NOT_FOUND)


class TestManagerConcurrency(ManagerTestCase):
    async def test_write_jobs_run_one_at_a_time_in_fifo_order(self):
        order: list[str] = []
        gate = asyncio.Event()

        async def work(job, sink):
            order.append(f"start:{job.params['n']}")
            if job.params["n"] == 1:
                await gate.wait()
            order.append(f"end:{job.params['n']}")
            return {}

        manager = self.manager({"tms_upload": work})
        jobs = [manager.submit("tms_upload", {"dry_run": False, "n": n}) for n in (1, 2, 3)]
        await asyncio.sleep(0.05)
        self.assertEqual(order, ["start:1"], "第一個還在跑時，其餘要排隊")
        self.assertEqual(manager.get(jobs[1].id).status, JobStatus.QUEUED)
        gate.set()
        for job in jobs:
            await manager.wait(job.id)
        self.assertEqual(order, ["start:1", "end:1", "start:2", "end:2", "start:3", "end:3"])

    async def test_dry_run_does_not_take_the_write_lock(self):
        gate = asyncio.Event()
        started: list[str] = []

        async def work(job, sink):
            started.append(job.params["name"])
            await gate.wait()
            return {}

        manager = self.manager({"tms_upload": work})
        manager.submit("tms_upload", {"dry_run": False, "name": "write"})
        manager.submit("tms_upload", {"dry_run": True, "name": "preview"})
        await asyncio.sleep(0.05)
        self.assertEqual(sorted(started), ["preview", "write"])
        gate.set()
        await asyncio.sleep(0.05)

    async def test_read_jobs_are_limited_by_read_concurrency(self):
        running = peak = 0
        gate = asyncio.Event()

        async def verify(job, sink):
            nonlocal running, peak
            running += 1
            peak = max(peak, running)
            await gate.wait()
            running -= 1
            return {}

        manager = self.manager({"pano_verify": verify}, read_concurrency=2)
        jobs = [manager.submit("pano_verify", {}) for _ in range(4)]
        await asyncio.sleep(0.05)
        self.assertEqual(peak, 2)
        gate.set()
        for job in jobs:
            await manager.wait(job.id)
        self.assertEqual(peak, 2)


class TestManagerCancelAndShutdown(ManagerTestCase):
    async def test_cancel_running_job(self):
        started = asyncio.Event()

        async def slow(job, sink):
            started.set()
            await asyncio.sleep(30)

        manager = self.manager({"tms_upload": slow})
        job = manager.submit("tms_upload", {"dry_run": False})
        await started.wait()
        manager.cancel(job.id)
        finished = await manager.wait(job.id)
        self.assertEqual(finished.status, JobStatus.CANCELLED)
        self.assertEqual(finished.error["code"], "CANCELLED")

    async def test_cancel_queued_job_never_runs_it(self):
        ran: list[int] = []
        gate = asyncio.Event()

        async def work(job, sink):
            ran.append(job.params["n"])
            await gate.wait()
            return {}

        manager = self.manager({"tms_upload": work})
        first = manager.submit("tms_upload", {"dry_run": False, "n": 1})
        second = manager.submit("tms_upload", {"dry_run": False, "n": 2})
        await asyncio.sleep(0.05)
        manager.cancel(second.id)
        gate.set()
        await manager.wait(first.id)
        self.assertEqual((await manager.wait(second.id)).status, JobStatus.CANCELLED)
        self.assertEqual(ran, [1])

    async def test_cancel_finished_job_conflicts(self):
        manager = self.manager({"tms_upload": self.ok})
        job = await manager.wait(manager.submit("tms_upload", {}).id)
        with self.assertRaises(ServiceError) as ctx:
            manager.cancel(job.id)
        self.assertEqual(ctx.exception.code, JOB_STATE_CONFLICT)

    async def test_shutdown_marks_running_and_queued_interrupted_and_refuses_new_jobs(self):
        started = asyncio.Event()

        async def slow(job, sink):
            started.set()
            await asyncio.sleep(30)

        manager = self.manager({"tms_upload": slow})
        running = manager.submit("tms_upload", {"dry_run": False})
        queued = manager.submit("tms_upload", {"dry_run": False})
        await started.wait()
        await manager.shutdown(grace_seconds=5)
        for job_id in (running.id, queued.id):
            self.assertEqual(self.store.load(job_id).status, JobStatus.INTERRUPTED)
            self.assertEqual(self.store.load(job_id).error["code"], "SERVICE_STOPPING")
        with self.assertRaises(ServiceError) as ctx:
            manager.submit("tms_upload", {})
        self.assertEqual(ctx.exception.code, SERVICE_STOPPING)


class TestManagerResumeAndIdempotency(ManagerTestCase):
    async def test_start_marks_leftover_jobs_interrupted(self):
        leftover = self.store.create(_job())
        leftover.status = JobStatus.RUNNING
        self.store.save(leftover)
        manager = self.manager({"standard_upload": self.ok})
        self.assertEqual([j.id for j in manager.start()], [leftover.id])
        self.assertEqual(manager.get(leftover.id).status, JobStatus.INTERRUPTED)

    async def test_resume_creates_new_job_with_same_parameters(self):
        old = self.store.create(Job(id=new_job_id(), type="standard_upload", params={"dry_run": False, "batch": "b1"},
                                    resolved={"input": "/volume/input/standard/b1"}))
        old.status = JobStatus.INTERRUPTED
        self.store.save(old)
        manager = self.manager({"standard_upload": self.ok})
        new = manager.resume(old.id)
        self.assertNotEqual(new.id, old.id)
        self.assertEqual((new.type, new.params, new.resolved), (old.type, old.params, old.resolved))
        self.assertEqual(new.resumed_from, old.id)
        self.assertEqual((await manager.wait(new.id)).status, JobStatus.SUCCEEDED)
        self.assertEqual(self.store.load(old.id).status, JobStatus.INTERRUPTED, "舊任務保持原樣")

    async def test_resume_rejects_jobs_that_cannot_be_resumed(self):
        manager = self.manager({"tms_upload": self.ok})
        done = await manager.wait(manager.submit("tms_upload", {}).id)
        with self.assertRaises(ServiceError) as ctx:
            manager.resume(done.id)
        self.assertEqual(ctx.exception.code, JOB_STATE_CONFLICT)

    async def test_idempotency_key_returns_the_same_job(self):
        manager = self.manager({"tms_upload": self.ok})
        first = manager.submit("tms_upload", {}, idempotency_key="click-1")
        again = manager.submit("tms_upload", {}, idempotency_key="click-1")
        other = manager.submit("tms_upload", {}, idempotency_key="click-2")
        self.assertEqual(first.id, again.id)
        self.assertNotEqual(first.id, other.id)
        self.assertEqual(len(self.store.list_jobs()), 2)
        for job in (first, other):
            await manager.wait(job.id)


class TestPipelineProgress(unittest.IsolatedAsyncioTestCase):
    """管線的進度回報：事件順序正確、沒傳 sink 時行為不變、sink 出錯不影響上傳。"""

    class Recorder:
        def __init__(self):
            self.events: list[tuple[str, dict]] = []

        def event(self, kind, **data):
            self.events.append((kind, data))

    class Broken:
        def event(self, kind, **data):
            raise RuntimeError("sink 壞了")

    async def test_events_for_a_successful_upload(self):
        recorder = self.Recorder()
        result = await run_flat_scenario("standard_upload", progress=recorder)
        kinds = [k for k, _ in recorder.events]
        self.assertEqual(kinds, ["run_started", "date_started", "sequence_started", "sequence_finished", "run_finished"])
        self.assertEqual(dict(recorder.events)["date_started"]["total_sequences"], 1)
        self.assertTrue(dict(recorder.events)["sequence_finished"]["ok"])
        self.assertEqual(dict(recorder.events)["run_finished"]["stats"]["successful_sequences"], 1)
        self.assertEqual(result["stats"]["successful_sequences"], 1)

    async def test_progress_does_not_change_requests(self):
        golden = json.loads((Path(__file__).parent / "golden" / "standard_upload.json").read_text(encoding="utf-8"))
        self.assertEqual(await run_flat_scenario("standard_upload", progress=self.Recorder()), golden)

    async def test_broken_sink_does_not_break_the_upload(self):
        golden = json.loads((Path(__file__).parent / "golden" / "standard_upload.json").read_text(encoding="utf-8"))
        self.assertEqual(await run_flat_scenario("standard_upload", progress=self.Broken()), golden)


if __name__ == "__main__":
    unittest.main()
