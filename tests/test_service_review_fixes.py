"""程式審閱（/code-review）找出的 10 項問題的修正測試。

每個測試對應審閱的一項；編號與審閱回報一致。
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import tempfile
import textwrap
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient
from golden_support import KEYNAME, _STANDARD_RECORD, run_flat_scenario
from service_support import FlakySession, fake_geovisio

from src.config.settings import Settings
from src.reporting.failure_tracker import get_failure_tracker
from src.service.api import create_app
from src.service.errors import ServiceError
from src.service.jobs.executors import build_flat_config, make_flat_executor, make_verify_executor
from src.service.jobs.manager import JobManager
from src.service.jobs.models import JOB_TYPES, Job, JobStatus
from src.service.jobs.progress import JobSink, NullSink
from src.service.jobs.store import JobStore, new_job_id
from src.service.service_config import ServiceConfig
from src.service.volume import KINDS, VolumeLayout

KEY = "test-key-123"
HEADERS = {"X-API-Key": KEY}
P = "/api/v1"
UUID = "a581d3fe-7656-4dd9-a6e7-7ce04d7d2b2d"


class VolumeCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        for kind in KINDS:
            (self.root / "input" / kind).mkdir(parents=True)
            (self.root / "images" / kind).mkdir(parents=True)
        self.volume = VolumeLayout(self.root)
        self.volume.ensure_structure()
        self.store = JobStore(self.volume)

    def tearDown(self):
        self._tmp.cleanup()

    def standard_batch(self, name: str = "b1", sequences: int = 1) -> dict:
        """建立標準批次；每個序列一張照片，序列標題含 `Sequence ID: n`。"""
        folder = self.root / "input" / "standard" / name
        images = self.root / "images" / "standard" / name
        folder.mkdir(parents=True)
        images.mkdir(parents=True)
        lines = []
        for n in range(sequences):
            keyname = KEYNAME if n == 0 else f"2026102202300{n}000_{n:09d}"
            record = dict(_STANDARD_RECORD, keyname=keyname, sequence_id=str(n),
                          sequence_title=f"T Date: 2026-10-22; Sequence ID: {n}",
                          capture_time=f"2026-10-22T02:30:0{n}.000Z", lon=121.5 + n * 0.001)
            lines.append(json.dumps(record))
            (images / f"{keyname}.jpg").write_bytes(b"\xff\xd8fakejpeg\xff\xd9")
        (folder / "records.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")
        return self.volume.resolve_batch("standard", batch=name).to_dict()

    def job(self, job_type: str, resolved: dict, **params) -> Job:
        job = Job(id=new_job_id(), type=job_type, params=params, resolved=resolved)
        self.store.create(job)
        return job


class TestFix01FailureTrackerIsPerJob(VolumeCase):
    def test_injected_pipeline_does_not_touch_the_shared_tracker(self):
        shared = get_failure_tracker()
        shared.upload_failures.append({"KeyName": "from-another-job", "CollectionID": "c", "Error": "e"})
        try:
            asyncio.run(run_flat_scenario("standard_upload", config_overrides={}))
            self.assertEqual([f["KeyName"] for f in shared.upload_failures], ["from-another-job"])
        finally:
            shared.clear()

    def test_cli_without_injection_still_clears_the_shared_tracker(self):
        shared = get_failure_tracker()
        shared.upload_failures.append({"KeyName": "old-run", "CollectionID": "c", "Error": "e"})
        asyncio.run(run_flat_scenario("standard_upload"))
        self.assertEqual(shared.upload_failures, [])


class TestFix02VerifyExitCodes(VolumeCase):
    SCRIPT = textwrap.dedent('''
        import os, sys
        from pathlib import Path
        if os.environ.get("FAKE_REPORT") == "1":
            Path(sys.argv[sys.argv.index("--report") + 1]).write_text('{"passed": false, "failed": 3}', encoding="utf-8")
        print("驗證結果：有項目失敗")
        sys.exit(int(os.environ["FAKE_EXIT"]))
    ''')

    def run_verify(self, exit_code: int, with_report: bool):
        script = self.root / "fake_verify.py"
        script.write_text(self.SCRIPT, encoding="utf-8")
        folder = self.root / "input" / "pano" / "v1"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "records.jsonl").write_text("{}", encoding="utf-8")
        resolved = self.volume.resolve_batch("pano", batch="v1", need_images=False).to_dict()
        job = self.job("pano_verify", resolved, collection_id=UUID)
        executor = make_verify_executor(self.volume, self.store, [os.sys.executable, str(script)])
        env = {"FAKE_EXIT": str(exit_code), "FAKE_REPORT": "1" if with_report else "0"}
        with patch.dict(os.environ, env):
            return asyncio.run(executor(job, NullSink()))

    def test_exit_1_with_report_is_a_finished_verification_that_did_not_pass(self):
        result = self.run_verify(1, with_report=True)
        self.assertFalse(result["passed"])
        self.assertEqual(result["outcome"], "verification_failed")
        self.assertEqual(result["report"], {"passed": False, "failed": 3})

    def test_exit_0_is_passed(self):
        result = self.run_verify(0, with_report=True)
        self.assertEqual((result["passed"], result["outcome"]), (True, "ok"))

    def test_exit_1_without_report_and_other_codes_are_crashes(self):
        for code, with_report in ((1, False), (2, True), (3, False)):
            with self.subTest(code=code, report=with_report):
                with self.assertRaises(ServiceError) as ctx:
                    self.run_verify(code, with_report)
                self.assertEqual(ctx.exception.code, "CLI_FAILED")


class TestFix03Outcome(VolumeCase):
    def run_flat(self, sequences: int, **session):
        job = self.job("standard_upload", self.standard_batch(sequences=sequences), dry_run=False)
        executor = make_flat_executor("standard_upload", self.store)
        with fake_geovisio(self.root, FlakySession(**session)) as fake:
            try:
                return asyncio.run(executor(job, NullSink())), fake, job
            except ServiceError as exc:
                return exc, fake, job

    def test_all_succeed_is_ok(self):
        result, _, _ = self.run_flat(2)
        self.assertEqual((result["outcome"], result["stats"]["failed_sequences"]), ("ok", 0))
        self.assertEqual(result["warnings"], [])

    def test_some_failures_is_partial_and_still_succeeds(self):
        result, _, _ = self.run_flat(2, fail_titles=("Sequence ID: 1",))
        self.assertEqual(result["outcome"], "partial")
        self.assertEqual((result["stats"]["successful_sequences"], result["stats"]["failed_sequences"]), (1, 1))
        self.assertEqual([w["code"] for w in result["warnings"]], ["SEQUENCES_FAILED"])

    def test_all_failures_raises_with_the_result_attached(self):
        error, _, _ = self.run_flat(2, fail_titles=("Sequence ID",))
        self.assertIsInstance(error, ServiceError)
        self.assertEqual(error.code, "ALL_SEQUENCES_FAILED")
        self.assertEqual(error.result["outcome"], "failed")
        self.assertEqual(error.details["stats"]["failed_sequences"], 2)

    def test_manager_marks_the_job_failed_but_keeps_the_result(self):
        async def scenario():
            job = self.job("standard_upload", self.standard_batch(sequences=1), dry_run=False)
            manager = JobManager(self.store, {"standard_upload": make_flat_executor("standard_upload", self.store)})
            with fake_geovisio(self.root, FlakySession(fail_titles=("Sequence ID",))):
                submitted = manager.submit("standard_upload", dict(job.params), dict(job.resolved))
                return await manager.wait(submitted.id)

        finished = asyncio.run(scenario())
        self.assertEqual(finished.status, JobStatus.FAILED)
        self.assertEqual(finished.error["code"], "ALL_SEQUENCES_FAILED")
        self.assertEqual(finished.result["outcome"], "failed")
        self.assertEqual(finished.result["stats"]["failed_sequences"], 1)


class TestFix04PlanWithoutDatabase(VolumeCase):
    def test_plan_warns_that_dedup_was_not_checked(self):
        job = self.job("standard_upload", self.standard_batch())  # dry_run 預設為真
        with fake_geovisio(self.root):
            result = asyncio.run(make_flat_executor("standard_upload", self.store)(job, NullSink()))
        self.assertFalse(result["plan"][0]["dedup_checked"])
        self.assertEqual([w["code"] for w in result["warnings"]], ["DEDUP_NOT_CHECKED"])
        self.assertEqual(result["outcome"], "ok")


class TestFix05EventLoopIsNotBlocked(VolumeCase):
    def test_slow_disk_work_does_not_stall_other_requests(self):
        self.standard_batch()
        config = ServiceConfig(volume_dir=self.root, api_key=KEY, stable_seconds=0.0)
        app = create_app(config, check_mount=False, executors={})

        def slow_summary(*args, **kwargs):
            time.sleep(0.6)  # 模擬掛載資料夾上很慢的磁碟掃描
            return {"has_input": True, "has_images": True}

        async def scenario():
            async with app.router.lifespan_context(app):
                transport = httpx.ASGITransport(app=app)
                async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                    with patch("src.service.api.routers.batches.summarize_batch", slow_summary):
                        slow = asyncio.create_task(client.get(f"{P}/batches/standard/b1", headers=HEADERS))
                        await asyncio.sleep(0.1)
                        started = time.perf_counter()
                        health = await client.get(f"{P}/health")
                        health_seconds = time.perf_counter() - started
                        await slow
            return health.status_code, health_seconds

        status, seconds = asyncio.run(scenario())
        self.assertEqual(status, 200)
        self.assertLess(seconds, 0.3, "慢的磁碟工作卡住了事件迴圈")

    def test_progress_events_do_not_fsync_every_time(self):
        job = self.store.create(Job(id=new_job_id(), type="standard_upload", params={}))
        sink = JobSink(self.store, job)
        with patch("src.service.jobs.store.os.fsync") as fsync:
            for i in range(300):
                sink.event("sequence_finished", sequence_id=str(i), ok=True)
        self.assertEqual(fsync.call_count, 0, "進度事件不應該 fsync")
        self.assertEqual(len(self.store.read_events(job.id)), 300, "事件仍要全部落盤")
        self.assertEqual(job.progress["done_sequences"], 300)

    def test_status_transitions_are_still_durable(self):
        async def scenario():
            async def ok(job, sink):
                return {}

            manager = JobManager(self.store, {"standard_upload": ok})
            with patch("src.service.jobs.store.os.fsync") as fsync:
                job = manager.submit("standard_upload", {})
                await manager.wait(job.id)
            return fsync.call_count

        self.assertGreaterEqual(asyncio.run(scenario()), 3)  # 建立、開始、結束


class TestFix06IdempotencyKeyBinding(VolumeCase):
    def client(self):
        async def capture(job, sink):
            return {}

        config = ServiceConfig(volume_dir=self.root, api_key=KEY, stable_seconds=0.0)
        return TestClient(create_app(config, check_mount=False, executors={t: capture for t in JOB_TYPES}))

    def test_same_key_with_different_content_is_a_conflict(self):
        self.standard_batch()
        with self.client() as client:
            headers = {**HEADERS, "Idempotency-Key": "k1"}
            preview = client.post(f"{P}/standard/uploads", headers=headers, json={"batch": "b1"})
            real = client.post(f"{P}/standard/uploads", headers=headers, json={"batch": "b1", "dry_run": False})
            self.assertEqual(preview.status_code, 202)
            self.assertEqual((real.status_code, real.json()["code"]), (409, "IDEMPOTENCY_CONFLICT"))
            self.assertEqual(real.json()["details"]["existing_job_id"], preview.json()["job_id"])

    def test_same_key_with_same_content_returns_the_same_job(self):
        self.standard_batch()
        with self.client() as client:
            headers = {**HEADERS, "Idempotency-Key": "k2"}
            first = client.post(f"{P}/standard/uploads", headers=headers, json={"batch": "b1"}).json()["job_id"]
            again = client.post(f"{P}/standard/uploads", headers=headers, json={"batch": "b1"}).json()["job_id"]
            self.assertEqual(first, again)

    def test_old_jobs_without_a_fingerprint_are_still_accepted(self):
        """升級前建立的任務沒有指紋；不能因此誤報衝突。"""
        async def scenario():
            async def ok(job, sink):
                return {}

            legacy = Job(id=new_job_id(), type="tms_upload", params={"a": 1}, idempotency_key="old")
            self.store.create(legacy)
            manager = JobManager(self.store, {"tms_upload": ok})
            return manager.submit("tms_upload", {"a": 2}, idempotency_key="old").id == legacy.id

        self.assertTrue(asyncio.run(scenario()))


class TestFix07DatesAreNotInherited(VolumeCase):
    def test_dates_are_cleared_when_the_request_does_not_give_them(self):
        job = self.job("standard_upload", self.standard_batch())
        with patch.object(Settings, "SPECIFIED_DATES", "2025-08-29"), patch.object(Settings, "CUTOFF_DATE", "2025-01-01"):
            config = build_flat_config(job)
        self.assertEqual((config.upload.specified_dates, config.upload.cutoff_date), ("", ""))

    def test_request_dates_still_apply_and_empty_list_clears(self):
        resolved = self.standard_batch()
        with patch.object(Settings, "SPECIFIED_DATES", "2025-08-29"):
            given = build_flat_config(self.job("standard_upload", resolved, specified_dates=["2026-01-02"], cutoff_date="2026-02-01"))
            empty = build_flat_config(self.job("standard_upload", resolved, specified_dates=[]))
        self.assertEqual((given.upload.specified_dates, given.upload.cutoff_date), ("2026-01-02", "2026-02-01"))
        self.assertEqual(empty.upload.specified_dates, "")

    def test_result_shows_the_effective_settings(self):
        job = self.job("standard_upload", self.standard_batch())
        with fake_geovisio(self.root, SPECIFIED_DATES="2025-08-29"):
            result = asyncio.run(make_flat_executor("standard_upload", self.store)(job, NullSink()))
        effective = result["effective"]
        self.assertEqual(effective["specified_dates"], "")
        self.assertEqual((effective["pipeline_mode"], effective["input_adapter"]), ("upload", "standard"))
        self.assertEqual(result["stats"]["successful_sequences"], 1, "不該被 .env 遺留的日期篩掉")


class TestFix08LogIsolation(VolumeCase):
    def test_each_job_log_contains_only_its_own_lines(self):
        async def scenario():
            gate = asyncio.Event()

            async def noisy(job, sink):
                logging.getLogger("src.test.noise").warning("訊息來自 %s", job.params["name"])
                await gate.wait()  # 兩個任務同時在跑
                logging.getLogger("src.test.noise").warning("結束 %s", job.params["name"])
                return {}

            manager = JobManager(self.store, {"tms_upload": noisy}, read_concurrency=2)
            first = manager.submit("tms_upload", {"name": "AAA"})  # dry_run 預設 → 唯讀 → 可並行
            second = manager.submit("tms_upload", {"name": "BBB"})
            await asyncio.sleep(0.1)
            logging.getLogger("src.service.api").warning("來自 API 請求的日誌")  # 不屬於任何任務
            gate.set()
            await manager.wait(first.id)
            await manager.wait(second.id)
            return first.id, second.id

        first, second = asyncio.run(scenario())
        log_a = self.store.log_path(first).read_text(encoding="utf-8")
        log_b = self.store.log_path(second).read_text(encoding="utf-8")
        self.assertIn("AAA", log_a)
        self.assertNotIn("BBB", log_a)
        self.assertIn("BBB", log_b)
        self.assertNotIn("AAA", log_b)
        self.assertNotIn("來自 API 請求", log_a + log_b)


class TestFix09Artifacts(VolumeCase):
    def test_dry_run_writes_result_and_plan(self):
        job = self.job("standard_upload", self.standard_batch())
        with fake_geovisio(self.root):
            result = asyncio.run(make_flat_executor("standard_upload", self.store)(job, NullSink()))
        folder = self.store.artifacts_dir(job.id)
        self.assertEqual(sorted(p.name for p in folder.iterdir()), ["plan.json", "result.json"])
        self.assertEqual(result["artifacts"], ["result.json", "plan.json"])
        self.assertEqual(json.loads((folder / "plan.json").read_text(encoding="utf-8"))[0]["action"], "create")
        self.assertEqual(json.loads((folder / "result.json").read_text(encoding="utf-8"))["outcome"], "ok")

    def test_failures_are_written_per_job(self):
        job = self.job("standard_upload", self.standard_batch(), dry_run=False)
        with fake_geovisio(self.root, FlakySession(fail_items=True)):
            with self.assertRaises(ServiceError):
                asyncio.run(make_flat_executor("standard_upload", self.store)(job, NullSink()))
        csv_path = self.store.artifacts_dir(job.id) / "upload_failures.csv"
        self.assertTrue(csv_path.is_file())
        text = csv_path.read_text(encoding="utf-8-sig")
        self.assertIn(KEYNAME, text)
        self.assertIn("result.json", [p.name for p in self.store.artifacts_dir(job.id).iterdir()])

    def test_two_jobs_do_not_share_artifacts(self):
        resolved = self.standard_batch()
        first, second = self.job("standard_upload", resolved), self.job("standard_upload", resolved)
        with fake_geovisio(self.root):
            for job in (first, second):
                asyncio.run(make_flat_executor("standard_upload", self.store)(job, NullSink()))
        for job in (first, second):
            self.assertTrue((self.store.artifacts_dir(job.id) / "result.json").is_file())
        self.assertNotEqual(self.store.artifacts_dir(first.id), self.store.artifacts_dir(second.id))

    def test_artifacts_are_downloadable_through_the_api(self):
        resolved = self.standard_batch()
        config = ServiceConfig(volume_dir=self.root, api_key=KEY, stable_seconds=0.0)
        with fake_geovisio(self.root):
            with TestClient(create_app(config, check_mount=False, probe=None)) as client:
                job_id = client.post(f"{P}/standard/uploads", headers=HEADERS, json={"batch": "b1"}).json()["job_id"]
                deadline = time.time() + 10
                while time.time() < deadline:
                    body = client.get(f"{P}/jobs/{job_id}", headers=HEADERS).json()
                    if body["status"] in ("succeeded", "failed"):
                        break
                    time.sleep(0.05)
                self.assertEqual(body["status"], "succeeded", body)
                names = [a["name"] for a in client.get(f"{P}/jobs/{job_id}/artifacts", headers=HEADERS).json()]
                self.assertEqual(sorted(names), ["plan.json", "result.json"])
                download = client.get(f"{P}/jobs/{job_id}/artifacts/plan.json", headers=HEADERS)
                self.assertEqual(download.json()[0]["total"], 1)


class TestFix10NameResolutionStaysInsideTheVolume(VolumeCase):
    def link(self, target: Path, link: Path) -> None:
        try:
            os.symlink(target, link, target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("此環境無法建立符號連結（Windows 需要開發人員模式；Linux 容器內會執行）")

    def test_name_pointing_outside_through_a_symlink_is_rejected(self):
        with tempfile.TemporaryDirectory() as outside:
            self.link(Path(outside), self.root / "input" / "tms" / "evil")
            with self.assertRaises(ServiceError) as ctx:
                self.volume.resolve_batch("tms", batch="evil", need_images=False)
            self.assertEqual(ctx.exception.code, "PATH_NOT_ALLOWED")

    def test_images_name_pointing_outside_is_rejected(self):
        with tempfile.TemporaryDirectory() as outside:
            (self.root / "input" / "tms" / "evil").mkdir()
            self.link(Path(outside), self.root / "images" / "tms" / "evil")
            with self.assertRaises(ServiceError) as ctx:
                self.volume.resolve_batch("tms", batch="evil")
            self.assertEqual(ctx.exception.code, "PATH_NOT_ALLOWED")

    def test_normal_names_still_resolve(self):
        (self.root / "input" / "tms" / "ok").mkdir()
        (self.root / "images" / "tms" / "ok").mkdir()
        self.assertEqual(self.volume.resolve_batch("tms", batch="ok").input_path.name, "ok")


if __name__ == "__main__":
    unittest.main()
