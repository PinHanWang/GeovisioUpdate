"""第二輪審查（正確性與安全）發現的問題：每一項都有一個在修正前會失敗的測試。

編號對應 docs/reports/2026-12-24-程式審查與效能優化報告.md 第七節。
"""

from __future__ import annotations

import asyncio
import json
import shutil
import threading
import unittest
from contextlib import suppress
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from src.service import prepare
from src.service.errors import (
    JOB_STATE_CONFLICT,
    PATH_NOT_ALLOWED,
    PREPARE_PARAMS_MISMATCH,
    ServiceError,
)
from src.service.jobs.manager import JobManager
from src.service.jobs.models import Job, JobStatus
from src.service.jobs.prepare_executor import normalized_params
from src.service.jobs.store import JobStore
from test_service_performance import StoreCase, make_job
from test_service_prepare import Base as VolumeBase, make_prepared, symlink_or_skip
from test_service_prepare_api import BODY, HEADERS, P, PrepareApiCase
from test_service_prepare_executor import PARAMS, PrepareCase
from test_video_prepare import Base as VideoBase  # noqa: F401  (確保 src.video.prepare 可匯入)


# ------------------------------------------------------------------ 1. 方向確認閘門不可被繞過

class TestGateCannotBeBypassed(PrepareApiCase):
    def test_continue_is_refused_when_the_output_folder_was_wiped_after_the_gate(self):
        with TestClient(self.app) as client:
            gate_job = self.run_to_gate(client)
            shutil.rmtree(self.root / "output" / "prepare" / "專案A")  # 有人為了「重做」把資料夾刪掉
            response = self.continue_(client, gate_job)
        self.assertEqual((response.status_code, response.json()["code"]), (409, JOB_STATE_CONFLICT))
        self.assertTrue(response.json()["details"]["problems"])
        self.assertIn("方向", response.json()["message"])

    def test_continue_is_refused_when_the_folder_has_no_direction_images_anymore(self):
        with TestClient(self.app) as client:
            gate_job = self.run_to_gate(client)
            shutil.rmtree(self.root / "output" / "prepare" / "專案A" / "geo")
            response = self.continue_(client, gate_job)
        self.assertEqual((response.status_code, response.json()["code"]), (409, JOB_STATE_CONFLICT))
        # 只刪 geo/ 時 geo_align 的完成標記還在，所以只有「沒有方向檢查圖」這一項
        self.assertEqual(response.json()["details"]["problems"], ["沒有方向檢查圖可供確認"])

    def test_a_folder_with_markers_but_no_request_fingerprint_is_not_reused(self):
        """用命令列跑過一半的資料夾：標記會讓步驟被略過，把來路不明的舊輸出混進這次。"""
        out = self.root / "output" / "prepare" / "專案A"
        (out / ".prepare_done").mkdir(parents=True)
        (out / ".prepare_done" / "extract").write_text("ok", encoding="utf-8")
        with TestClient(self.app) as client:
            response = self.start(client)
            dry = client.post(f"{P}/pano/prepare", json=BODY, headers=HEADERS)
        self.assertEqual((response.status_code, response.json()["code"]), (409, PREPARE_PARAMS_MISMATCH))
        self.assertEqual(dry.status_code, 202)  # 預演仍可看到狀態（preflight.request 會是 mismatch）

    def test_the_normal_flow_still_passes_the_gate_check(self):
        with TestClient(self.app) as client:
            gate_job = self.run_to_gate(client)
            response = self.continue_(client, gate_job)
            self.assertEqual(response.status_code, 202, response.text)
            self.assertEqual(self.finish(client, response.json()["job_id"])["result"]["outcome"], "ok")


class TestGateAlsoCheckedAtExecution(PrepareCase):
    def test_a_confirmed_job_refuses_to_run_over_a_wiped_folder(self):
        """`POST /jobs/{id}/resume` 不經過 continue 路由：執行函式自己也要擋。"""
        with self.assertRaises(ServiceError) as ctx:
            self.run_job(self.job(dry_run=False, direction_confirmed=True))
        self.assertEqual(ctx.exception.code, JOB_STATE_CONFLICT)
        self.assertFalse((self.volume.prepare_root / "p" / "pano_out").exists())  # CLI 根本沒有執行
        self.assertFalse((self.volume.prepare_root / "p" / "prepare_request.json").exists())

    def test_marker_only_folder_is_a_mismatch_in_the_preview_too(self):
        out = self.volume.prepare_root / "p"
        (out / ".prepare_done").mkdir(parents=True)
        (out / ".prepare_done" / "telemetry").write_text("ok", encoding="utf-8")
        self.assertEqual(self.run_job(self.job())["preflight"]["request"], "mismatch")


# ------------------------------------------------------------------ 2. 凍結檔不可寫到一半

class TestFreezeIsAtomic(unittest.TestCase):
    def setUp(self):
        import tempfile

        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.out = Path(self._tmp.name)
        pano = self.out / "pano_out"
        pano.mkdir()
        (pano / "records.jsonl").write_text("{}\n", encoding="utf-8")
        for name in ("a.jpg", "b.jpg", "c.jpg"):
            (pano / name).write_bytes(b"\xff\xd8" + name.encode())

    def test_killed_while_hashing_leaves_no_sha256sums_file(self):
        from src.video import prepare as video_prepare

        real = video_prepare.file_sha256
        calls = []

        def die_on_third(path):
            calls.append(path.name)
            if len(calls) == 3:
                raise KeyboardInterrupt  # 模擬被 SIGTERM／SIGKILL 中斷（雜湊要一分鐘以上）
            return real(path)

        with patch.object(video_prepare, "file_sha256", die_on_third), self.assertRaises(KeyboardInterrupt):
            video_prepare.freeze(self.out)
        self.assertFalse((self.out / "SHA256SUMS.txt").exists())  # 否則整個專案會被永久視為「已凍結」
        self.assertFalse(prepare.is_frozen(self.out))

    def test_a_complete_freeze_leaves_no_partial_file(self):
        from src.video import prepare as video_prepare

        sums = video_prepare.freeze(self.out)
        self.assertEqual(len(sums.read_text(encoding="utf-8").splitlines()), 4)
        self.assertEqual(list(self.out.glob(".SHA256SUMS*")), [])
        self.assertTrue(prepare.is_frozen(self.out))


# ------------------------------------------------------------------ 3、4、6. 提交與收尾

async def _ok(job, sink):
    return {}


class TestSubmitIsAtomicAndCancelSafe(StoreCase):
    def manager(self, executor=_ok, types=("standard_upload", "pano_prepare")):
        return JobManager(self.store, {t: executor for t in types})

    def test_cancelling_the_request_during_registration_still_launches_the_job(self):
        """客戶端斷線：登記（在執行緒內）照樣完成，任務也必須啟動，不能留下沒有任務在跑的 QUEUED。"""

        async def scenario():
            manager = self.manager()
            gate = threading.Event()
            original = JobManager._register

            def slow(self_, *args, **kwargs):
                gate.wait(5)
                return original(self_, *args, **kwargs)

            with patch.object(JobManager, "_register", slow):
                request = asyncio.create_task(manager.submit_async("standard_upload", {"batch": "b"}))
                await asyncio.sleep(0.05)
                request.cancel()  # 客戶端斷線
                gate.set()
                with suppress(asyncio.CancelledError):
                    await request
                for _ in range(100):
                    jobs = manager.list_jobs()
                    if jobs and jobs[0].status == JobStatus.SUCCEEDED:
                        break
                    await asyncio.sleep(0.05)
            return manager.list_jobs()

        jobs = asyncio.run(scenario())
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0].status, JobStatus.SUCCEEDED)  # 不是永遠停在 QUEUED

    def test_a_job_registered_while_shutting_down_is_marked_interrupted_not_started(self):
        ran = []

        async def executor(job, sink):
            ran.append(job.id)
            return {}

        async def scenario():
            manager = self.manager(executor)
            original = JobManager._register

            def register_then_shutdown(self_, *args, **kwargs):
                result = original(self_, *args, **kwargs)
                self_._shutting_down = True  # 登記完成與啟動之間，服務開始關閉
                return result

            with patch.object(JobManager, "_register", register_then_shutdown):
                job = await manager.submit_async("standard_upload", {"batch": "b"})
            await asyncio.sleep(0.1)
            return job

        job = asyncio.run(scenario())
        self.assertEqual(ran, [])  # 沒有啟動
        self.assertEqual(self.store.load(job.id).status, JobStatus.INTERRUPTED)
        self.assertEqual(self.store.load(job.id).error["code"], "SERVICE_STOPPING")

    def test_the_guard_runs_inside_the_lock_so_only_one_of_many_concurrent_requests_passes(self):
        manager = self.manager()
        results = []
        barrier = threading.Barrier(8)

        def guard():
            if self.store.find_active("pano_prepare", "A"):
                raise ServiceError(JOB_STATE_CONFLICT, "已有進行中的任務", http_status=409)

        def submit():
            barrier.wait()
            try:
                job, created = manager._register(
                    "pano_prepare", {"project": "A", "dry_run": False}, {}, None, None, guard
                )
                results.append(("ok", created))
            except ServiceError as exc:
                results.append(("refused", exc.code))

        threads = [threading.Thread(target=submit) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(sorted(r[0] for r in results), ["ok"] + ["refused"] * 7)
        self.assertEqual(len(list(self.volume.jobs_dir.glob("job_*"))), 1)

    def test_an_idempotent_replay_does_not_run_the_guard(self):
        manager = self.manager()
        guard_calls = []
        first, _ = manager._register("standard_upload", {"batch": "b"}, {}, "same", None, lambda: guard_calls.append(1))
        again, created = manager._register("standard_upload", {"batch": "b"}, {}, "same", None, lambda: guard_calls.append(1))
        self.assertEqual((again.id, created, len(guard_calls)), (first.id, False, 1))

    def test_a_failing_final_save_still_clears_the_active_state_and_does_not_leak(self):
        """最終狀態寫不進磁碟（磁碟滿、資料夾被移走）：收尾不能中斷，同專案也不能被永遠擋住。"""

        async def scenario():
            manager = self.manager()
            real_save = JobStore.save

            def failing_save(store, job, *, durable=True):
                if job.status in (JobStatus.SUCCEEDED, JobStatus.FAILED):
                    raise OSError("disk full")
                return real_save(store, job, durable=durable)

            with patch.object(JobStore, "save", failing_save):
                job = await manager.submit_async("pano_prepare", {"project": "A", "dry_run": False})
                await manager.wait(job.id)
            return manager, job

        manager, job = asyncio.run(scenario())
        self.assertIsNone(self.store.find_active("pano_prepare", "A"))  # 索引反映真實狀態：已結束
        self.assertEqual(manager.get(job.id).status, JobStatus.SUCCEEDED)  # 任務留在記憶體，API 看得到真實狀態
        self.assertNotIn(job.id, manager._tasks)  # 沒有殘留的任務物件


# ------------------------------------------------------------------ 5. 輸入驗證

class TestInputValidation(PrepareApiCase):
    def test_values_that_would_fail_after_the_expensive_steps_are_rejected_up_front(self):
        bad = (
            {"sequence_id": "-run1"}, {"sequence_id": ".hidden"}, {"sequence_title": "-x"}, {"sequence_title": "含\n換行"},
        )
        with TestClient(self.app) as client:
            for overrides in bad:
                with self.subTest(overrides=overrides):
                    response = client.post(f"{P}/pano/prepare", json={**BODY, **overrides}, headers=HEADERS)
                    self.assertEqual((response.status_code, response.json()["code"]), (422, "VALIDATION_ERROR"))
            self.assertEqual(self.seen, [])

    def test_infinity_and_nan_are_rejected(self):
        with TestClient(self.app) as client:
            for field in ("min_move_m", "interval_sec"):
                for token in ("Infinity", "-Infinity", "NaN"):
                    with self.subTest(field=field, token=token):
                        raw = json.dumps(BODY)[:-1] + f', "{field}": {token}}}'
                        response = client.post(
                            f"{P}/pano/prepare", content=raw.encode("utf-8"),
                            headers={**HEADERS, "Content-Type": "application/json"},
                        )
                        self.assertEqual(response.status_code, 422)

    def test_the_executor_rejects_them_too_in_case_the_model_is_bypassed(self):
        for overrides in ({"sequence_id": "-x"}, {"sequence_title": "-x"}, {"min_move_m": float("inf")}, {"interval_sec": float("nan")}):
            with self.subTest(overrides=overrides):
                with self.assertRaises(ServiceError):
                    normalized_params({**PARAMS, **overrides})
        normalized_params({**PARAMS, "sequence_id": "a-b_c.d", "sequence_title": "全景-巡檢 -x"})  # 中間有 - 沒問題


# ------------------------------------------------------------------ 7. 索引不可被舊的讀取蓋回舊狀態

class TestIndexCannotRegress(StoreCase):
    def test_a_stale_read_does_not_overwrite_a_newer_index_entry(self):
        job = make_job(1, status=JobStatus.QUEUED, type="pano_prepare", params={"project": "A", "dry_run": False})
        self.store.create(job)
        self.store.list_jobs(limit=1)
        snapshot = self.store._select(None, None)  # 讀取者先取得的索引快照：queued
        self.assertEqual(snapshot[0].status, JobStatus.QUEUED)

        real_load = JobStore.load
        running = Job.from_dict({**job.to_dict(), "status": "running"})
        finished = Job.from_dict({**job.to_dict(), "status": "succeeded"})

        def racing_load(store, job_id):
            loaded = running  # 讀到的是 running 的內容……
            store.save(finished)  # ……但在讀檔與取鎖之間，任務已經結束，索引被推進到 succeeded
            return loaded

        with patch.object(JobStore, "load", racing_load):
            self.store._load_many(snapshot)
        self.assertIsNone(self.store.find_active("pano_prepare", "A"))  # 不能把已結束的任務又變成「進行中」
        self.assertEqual([e.status for e in self.store._select(None, None)], [JobStatus.SUCCEEDED])
        self.assertIs(real_load, JobStore.load)


# ------------------------------------------------------------------ 8. 事件檔被中斷或被改動

class TestEventFileRobustness(StoreCase):
    def setUp(self):
        super().setUp()
        self.job = self.fill(1)[0]
        self.path = self.volume.jobs_dir / self.job.id / "events.jsonl"

    def test_a_torn_last_line_is_repaired_not_glued_to_the_next_event(self):
        for i in range(3):
            self.store.append_event(self.job.id, "tick", {"i": i})
        with self.path.open("ab") as handle:
            handle.write(b'{"seq": 4, "kind": "tick", "da')  # 服務在寫到一半時被殺
        fresh = JobStore(self.volume)
        event = fresh.append_event(self.job.id, "tick", {"i": 99})
        self.assertEqual(event["seq"], 5)  # 半行佔一個序號，新事件接在後面，不會接在半行上
        lines = self.path.read_bytes().split(b"\n")
        self.assertEqual(json.loads(lines[-2])["data"], {"i": 99})  # 最後一個完整的行就是新事件
        events, last_seq = fresh.read_events_page(self.job.id, 0)
        self.assertEqual([e["data"]["i"] for e in events], [0, 1, 2, 99])  # 壞行略過
        self.assertEqual(last_seq, 5)

    def test_a_trailing_bad_line_cannot_make_the_poller_loop_forever(self):
        self.store.append_event(self.job.id, "tick", {})
        with self.path.open("ab") as handle:
            handle.write(b"this is not json\n")
        fresh = JobStore(self.volume)
        events, last_seq = fresh.read_events_page(self.job.id, after_seq=1)
        self.assertEqual((events, last_seq), ([], 2))  # 序號往前走了，has_more 會是 false
        self.assertEqual(fresh.event_count(self.job.id), 2)
        again, last_again = fresh.read_events_page(self.job.id, after_seq=last_seq)
        self.assertEqual((again, last_again), ([], 2))

    def test_the_cache_is_rebuilt_when_the_file_is_truncated_on_the_host(self):
        for i in range(6):
            self.store.append_event(self.job.id, "tick", {"i": i})
        self.assertEqual(self.store.event_count(self.job.id), 6)
        lines = self.path.read_bytes().splitlines(keepends=True)
        self.path.write_bytes(b"".join(lines[:2]))  # 有人在主機端整理，只留前兩筆
        self.assertEqual(self.store.event_count(self.job.id), 2)
        self.assertEqual([e["seq"] for e in self.store.read_events(self.job.id)], [1, 2])
        self.assertEqual(self.store.append_event(self.job.id, "tick", {})["seq"], 3)  # 序號不會重複
        self.assertEqual(self.store.read_events_page(self.job.id, after_seq=99), ([], 99))  # 不會 seek 到檔案之外

    def test_events_endpoint_has_more_is_false_after_a_bad_line(self):
        self.store.append_event(self.job.id, "tick", {})
        with self.path.open("ab") as handle:
            handle.write(b"garbage\n")
        events, last_seq = JobStore(self.volume).read_events_page(self.job.id, 0)
        self.assertEqual((len(events), last_seq), (1, 2))


# ------------------------------------------------------------------ 9. 監看器不可蓋掉 CLI 的結果

class TestWatcherCannotMaskTheResult(PrepareCase):
    def test_a_sink_that_fails_on_progress_events_does_not_fail_a_successful_run(self):
        class FailingSink:
            def event(self, kind, **data):
                if kind == "pictures_progress":
                    raise OSError("disk full")

        result = self.run_job(self.job(dry_run=False), FailingSink(), FAKE_SLEEP="0.4")
        self.assertEqual(result["outcome"], "awaiting_direction_confirmation")  # CLI 成功，不能變成失敗


# ------------------------------------------------------------------ 10. 前處理來源的範圍

class TestPreparedSourceScope(VolumeBase):
    def setUp(self):
        super().setUp()
        self.pano_out = make_prepared(self.volume, "P")
        (self.volume.prepare_root / "P" / "frames").mkdir()
        (self.volume.prepare_root / "P" / "geo").mkdir()
        (self.volume.prepare_root / "P" / "geo" / "geo.csv").write_text("x", encoding="utf-8")

    def test_only_pano_out_inside_a_project_can_be_an_upload_source(self):
        for field, path in (("images", "output/prepare/P/frames"), ("input", "output/prepare/P/geo/geo.csv")):
            with self.subTest(path=path):
                kwargs = {"input": "output/prepare/P/pano_out", "images": "output/prepare/P/pano_out", field: path}
                self.assertEqual(self.code_of(self.volume.resolve_batch, "pano", **kwargs), PATH_NOT_ALLOWED)
        ok = self.volume.resolve_batch("pano", input="output/prepare/P/pano_out", images="output/prepare/P/pano_out")
        self.assertEqual(ok.images_dir, self.pano_out.resolve())

    def test_a_file_inside_pano_out_is_still_accepted_as_the_input(self):
        ok = self.volume.resolve_batch(
            "pano", input="output/prepare/P/pano_out/records.jsonl", images="output/prepare/P/pano_out"
        )
        self.assertTrue(str(ok.input_path).endswith("records.jsonl"))

    def test_flat_kinds_cannot_reach_output_prepare_through_a_symlink(self):
        (self.root / "input" / "tms").mkdir(parents=True, exist_ok=True)
        symlink_or_skip(self, self.root / "input" / "tms" / "sneaky", self.volume.prepare_root / "P" / "pano_out", directory=True)
        (self.root / "images" / "tms" / "sneaky").mkdir(parents=True)
        self.assertEqual(self.code_of(self.volume.resolve_batch, "tms", batch="sneaky"), PATH_NOT_ALLOWED)

    def test_a_project_folder_that_is_a_symlink_to_a_sibling_is_not_a_source_or_a_viewable_project(self):
        symlink_or_skip(self, self.volume.prepare_root / "alias", self.volume.prepare_root / "P", directory=True)
        self.assertNotIn("alias", self.volume.prepared_names())
        self.assertEqual(self.volume.prepared_names(), ["P"])
        (self.volume.prepare_root / "P" / "geo" / "direction_check").mkdir()
        (self.volume.prepare_root / "P" / "geo" / "direction_check" / "pair1_a_front.jpg").write_bytes(b"\xff\xd8")
        self.assertEqual(self.code_of(prepare.list_direction_checks, self.volume, "alias"), PATH_NOT_ALLOWED)
        self.assertEqual(len(prepare.list_direction_checks(self.volume, "P")), 1)

    def test_an_output_folder_that_is_a_symlink_is_refused_for_a_new_run(self):
        (self.volume.video_root / "Q").mkdir(parents=True)
        for name in ("a.insv", "x.mp4"):
            (self.volume.video_root / "Q" / name).write_bytes(b"data")
        symlink_or_skip(self, self.volume.prepare_root / "Q", self.volume.prepare_root / "P", directory=True)
        self.assertEqual(self.code_of(prepare.resolve_inputs, self.volume, "Q", ["a.insv"], "x.mp4"), PATH_NOT_ALLOWED)


if __name__ == "__main__":
    unittest.main()
