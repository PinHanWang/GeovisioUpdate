"""任務執行函式的測試：平面（進程內管線、預演）、360 與驗證（子行程 CLI）。"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest.mock import patch

from golden_support import FAKE_HOST, FIXED_FLAGS, KEYNAME, FakeSession, _STANDARD_RECORD

from src.config.settings import BatchTier, Settings
from src.service.errors import (
    BATCH_NOT_FOUND,
    GUARD_REJECTED,
    VALIDATION_ERROR,
    ServiceError,
)
from src.service.jobs.executors import (
    FLAT_TYPES,
    PANO_MODES,
    _child_env,
    build_executors,
    build_flat_config,
    build_pano_argv,
    build_verify_argv,
    make_flat_executor,
    make_pano_executor,
    make_verify_executor,
    run_cli,
)
from src.service.jobs.manager import JobManager
from src.service.jobs.models import Job, JobStatus
from src.service.jobs.progress import NullSink
from src.service.jobs.store import JobStore, new_job_id
from src.service.volume import KINDS, VolumeLayout

UUID = "a581d3fe-7656-4dd9-a6e7-7ce04d7d2b2d"


class Recorder:
    def __init__(self):
        self.events: list[tuple[str, dict]] = []

    def event(self, kind, **data):
        self.events.append((kind, data))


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

    def job(self, job_type: str, resolved: dict, **params) -> Job:
        return Job(id=new_job_id(), type=job_type, params=params, resolved=resolved)

    def standard_batch(self) -> dict:
        folder = self.root / "input" / "standard" / "b1"
        folder.mkdir()
        (folder / "records.jsonl").write_text(json.dumps(_STANDARD_RECORD), encoding="utf-8")
        images = self.root / "images" / "standard" / "b1"
        images.mkdir()
        (images / f"{KEYNAME}.jpg").write_bytes(b"\xff\xd8fakejpeg\xff\xd9")
        return self.volume.resolve_batch("standard", batch="b1").to_dict()


class TestBuildFlatConfig(VolumeCase):
    def test_folder_input_sets_folder_and_clears_file(self):
        job = self.job("standard_upload", self.standard_batch(), dry_run=False)
        env = build_flat_config(job).environment
        self.assertEqual(Path(env.csv_folder_path), (self.root / "input" / "standard" / "b1").resolve())
        self.assertEqual(env.csv_file_path, "")
        self.assertEqual(Path(env.image_base_path), (self.root / "images" / "standard" / "b1").resolve())

    def test_file_input_sets_file_and_clears_folder(self):
        file = self.root / "input" / "tms" / "b2.csv"
        file.write_text("KeyName\n", encoding="utf-8")
        job = self.job("tms_upload", {"input": str(file), "images": None})
        env = build_flat_config(job).environment
        self.assertEqual((env.csv_folder_path, env.csv_file_path), ("", str(file)))

    def test_type_decides_adapter_and_mode(self):
        for job_type, (adapter, mode) in FLAT_TYPES.items():
            with self.subTest(job_type=job_type):
                job = self.job(job_type, {"input": str(self.root), "images": None})
                upload = build_flat_config(job).upload
                self.assertEqual((upload.input_adapter, upload.pipeline_mode), (adapter, mode))

    def test_backfill_dry_run_flag_follows_params_but_upload_never_sets_it(self):
        resolved = {"input": str(self.root), "images": None}
        self.assertTrue(build_flat_config(self.job("tms_backfill", resolved, dry_run=True)).features.backfill_dry_run)
        self.assertFalse(build_flat_config(self.job("tms_backfill", resolved, dry_run=False)).features.backfill_dry_run)
        self.assertFalse(build_flat_config(self.job("tms_upload", resolved, dry_run=True)).features.backfill_dry_run)

    def test_optional_params_and_validation(self):
        resolved = {"input": str(self.root), "images": None}
        cfg = build_flat_config(self.job(
            "standard_upload", resolved, specified_dates=["2026-01-02", "2026-01-01"], cutoff_date="2026-02-01",
            use_upload_set=True,
        ))
        self.assertEqual(cfg.upload.specified_dates, "2026-01-02,2026-01-01")
        self.assertEqual(cfg.upload.cutoff_date, "2026-02-01")
        self.assertTrue(cfg.features.use_upload_set_api)
        for bad in ({"specified_dates": ["01/02/2026"]}, {"cutoff_date": "tomorrow"}, {"nope": 1}):
            with self.subTest(bad=bad):
                with self.assertRaises(ServiceError) as ctx:
                    build_flat_config(self.job("standard_upload", resolved, **bad))
                self.assertEqual(ctx.exception.code, VALIDATION_ERROR)

    def test_state_dir_param_is_rejected_as_guard(self):
        with self.assertRaises(ServiceError) as ctx:
            build_flat_config(self.job("tms_upload", {"input": str(self.root)}, state_dir="x"))
        self.assertEqual(ctx.exception.code, GUARD_REJECTED)


class TestFlatExecutor(VolumeCase):
    @contextlib.contextmanager
    def fake_server(self):
        """假的 GeoVisio：回傳 FakeSession 並記錄請求；Settings 補丁讓本機 .env 不影響結果。"""
        fake = FakeSession()
        tiers = tuple(BatchTier(t.name, t.batch_size, 0, t.max_concurrent) for t in Settings.BATCH_TIERS)
        values = dict(
            FIXED_FLAGS, TMS_GEOVISIO_URL=f"http://{FAKE_HOST}", DATABASE_URL=None, PROJECT_NAME="P",
            VEHICLE_TYPE="CAR", RETRY_MIN_WAIT=0, RETRY_MAX_WAIT=0, SEQUENCE_DELAY=0, BATCH_DELAY=0,
            BATCH_TIERS=tiers, ITEM_READY_TIMEOUT=3, SPECIFIED_DATES="", CUTOFF_DATE="",
            UPLOAD_SET_POLL_MIN_SECONDS=5, UPLOAD_SET_POLL_SECONDS_PER_PHOTO=0.0,
        )
        previous = os.getcwd()
        with contextlib.ExitStack() as stack:
            for key, value in values.items():
                stack.enter_context(patch.object(Settings, key, value))
            stack.enter_context(patch("src.upload_pipeline.aiohttp.ClientSession", return_value=fake))
            os.chdir(self.root)  # 管線會在目前資料夾寫 logs/
            try:
                yield fake
            finally:
                os.chdir(previous)

    def test_dry_run_upload_makes_a_plan_and_sends_no_request_at_all(self):
        job = self.job("standard_upload", self.standard_batch())  # dry_run 預設為真
        recorder = Recorder()
        with self.fake_server() as fake:
            result = asyncio.run(make_flat_executor("standard_upload")(job, recorder))
        self.assertEqual(fake.calls, [], "預演不得送出任何請求")
        self.assertTrue(result["dry_run"])
        self.assertEqual(result["stats"]["successful_sequences"], 1)
        self.assertEqual(result["plan_summary"], {"create": 1, "resume": 0, "skip": 0})
        plan = result["plan"][0]
        self.assertEqual((plan["total"], plan["to_upload"], plan["already_uploaded"], plan["action"]), (1, 1, 0, "create"))
        self.assertIn("sequence_finished", [k for k, _ in recorder.events])

    def test_real_upload_sends_requests_and_has_no_plan(self):
        job = self.job("standard_upload", self.standard_batch(), dry_run=False)
        with self.fake_server() as fake:
            result = asyncio.run(make_flat_executor("standard_upload")(job, NullSink()))
        paths = [(c["method"], c["path"]) for c in fake.calls]
        self.assertIn(("POST", "/api/collections"), paths)
        self.assertIn(("POST", "/api/collections/col-1/items"), paths)
        self.assertNotIn("plan", result)
        self.assertEqual(result["stats"]["successful_sequences"], 1)

    def test_use_upload_set_param_switches_flow(self):
        job = self.job("standard_upload", self.standard_batch(), dry_run=False, use_upload_set=True)
        with self.fake_server() as fake:
            asyncio.run(make_flat_executor("standard_upload")(job, NullSink()))
        self.assertIn(("POST", "/api/upload_sets"), [(c["method"], c["path"]) for c in fake.calls])

    def test_settings_are_not_mutated_by_a_job(self):
        before = (Settings.CSV_FOLDER_PATH, Settings.IMAGE_BASE_PATH, Settings.PIPELINE_MODE, Settings.USE_UPLOAD_SET_API)
        job = self.job("standard_upload", self.standard_batch(), dry_run=False, use_upload_set=True)
        with self.fake_server():
            asyncio.run(make_flat_executor("standard_upload")(job, NullSink()))
            during_after = (Settings.CSV_FOLDER_PATH, Settings.IMAGE_BASE_PATH, Settings.PIPELINE_MODE)
        self.assertEqual(during_after, before[:3])
        self.assertEqual(Settings.USE_UPLOAD_SET_API, before[3])

    def test_empty_input_is_reported_as_not_found(self):
        empty = self.root / "input" / "standard" / "empty"
        empty.mkdir()
        resolved = {"input": str(empty), "images": str(self.root / "images" / "standard")}
        with self.fake_server():
            with self.assertRaises(ServiceError) as ctx:
                asyncio.run(make_flat_executor("standard_upload")(self.job("standard_upload", resolved), NullSink()))
        self.assertEqual(ctx.exception.code, BATCH_NOT_FOUND)


class TestPanoArgv(VolumeCase):
    def resolved(self, name="records.jsonl") -> dict:
        folder = self.root / "input" / "pano" / "p1"
        folder.mkdir(exist_ok=True)
        for file_name in {name, "records_annotated.jsonl"}:  # annotate 模式要用後者
            (folder / file_name).write_text("{}", encoding="utf-8")
        (self.root / "images" / "pano" / "p1").mkdir(exist_ok=True)
        return self.volume.resolve_batch("pano", batch="p1").to_dict()

    def argv(self, job_type="pano_upload", **params) -> list[str]:
        return build_pano_argv(self.job(job_type, self.resolved(), **params), ["cli"])

    def test_dry_run_is_the_default_and_needs_no_confirm_target(self):
        argv = self.argv()
        self.assertIn("--dry-run", argv)
        self.assertEqual(argv[:3], ["cli", "--mode", "upload"])
        self.assertTrue(argv[argv.index("--input") + 1].endswith("records.jsonl"))
        self.assertTrue(argv[argv.index("--images") + 1].endswith("p1"))

    def test_real_run_requires_confirm_target_and_passes_it_through(self):
        with self.assertRaises(ServiceError) as ctx:
            self.argv(dry_run=False)
        self.assertEqual(ctx.exception.code, GUARD_REJECTED)
        argv = self.argv(dry_run=False, confirm_target="http://192.168.61.1:3000")
        self.assertNotIn("--dry-run", argv)
        self.assertIn("--confirm-target=http://192.168.61.1:3000", argv)

    def test_every_type_maps_to_its_cli_mode(self):
        for job_type, mode in PANO_MODES.items():
            self.assertEqual(self.argv(job_type)[1:3], ["--mode", mode])

    def test_annotate_picks_the_annotated_file(self):
        folder = self.root / "input" / "pano" / "p2"
        folder.mkdir()
        (folder / "records.jsonl").write_text("{}", encoding="utf-8")
        (folder / "records_annotated.jsonl").write_text("{}", encoding="utf-8")
        (self.root / "images" / "pano" / "p2").mkdir()
        resolved = self.volume.resolve_batch("pano", batch="p2").to_dict()
        argv = build_pano_argv(self.job("pano_annotate", resolved), ["cli"])
        self.assertTrue(argv[argv.index("--input") + 1].endswith("records_annotated.jsonl"))

    def test_folder_without_the_expected_file_lists_what_exists(self):
        folder = self.root / "input" / "pano" / "p3"
        folder.mkdir()
        (folder / "other.jsonl").write_text("{}", encoding="utf-8")
        (self.root / "images" / "pano" / "p3").mkdir()
        resolved = self.volume.resolve_batch("pano", batch="p3").to_dict()
        with self.assertRaises(ServiceError) as ctx:
            build_pano_argv(self.job("pano_upload", resolved), ["cli"])
        self.assertEqual(ctx.exception.details["jsonl_files"], ["other.jsonl"])

    def test_values_are_single_arguments_so_they_cannot_inject_options(self):
        argv = self.argv(title_prefix="--confirm-publish", limit=5, concurrency=2)
        self.assertIn("--title-prefix=--confirm-publish", argv)
        self.assertNotIn("--confirm-publish", argv)
        self.assertIn("--limit=5", argv)

    def test_validation(self):
        for bad in ({"limit": 0}, {"limit": "5"}, {"concurrency": True}, {"collection_id": "not-a-uuid"},
                    {"visible": "yes"}, {"unknown": 1}):
            with self.subTest(bad=bad):
                with self.assertRaises(ServiceError) as ctx:
                    self.argv(**bad)
                self.assertEqual(ctx.exception.code, VALIDATION_ERROR)

    def test_state_dir_cannot_be_chosen_by_the_caller(self):
        with self.assertRaises(ServiceError) as ctx:
            self.argv(state_dir="D:/anywhere")
        self.assertEqual(ctx.exception.code, GUARD_REJECTED)

    def test_visibility_flags(self):
        argv = self.argv("pano_visibility", visible="true", confirm_publish=True, collection_id=UUID, dry_run=True)
        self.assertIn("--visible=true", argv)
        self.assertIn("--confirm-publish", argv)
        self.assertIn(f"--collection-id={UUID}", argv)

    def test_verify_argv(self):
        resolved = self.resolved()
        job = self.job("pano_verify", resolved, collection_id=UUID, tile_sample=5, seed=1, heading_tol=0.5)
        argv = build_verify_argv(job, ["cli"], Path("report.json"))
        self.assertEqual(argv[:2], ["cli", f"--collection-id={UUID}"])
        self.assertIn("--tile-sample=5", argv)
        self.assertIn("--heading-tol=0.5", argv)
        self.assertEqual(argv[argv.index("--report") + 1], "report.json")
        with self.assertRaises(ServiceError):
            build_verify_argv(self.job("pano_verify", resolved), ["cli"], Path("r.json"))

    def test_child_env_fixes_the_state_dir(self):
        with patch.dict(os.environ, {"PANO_STATE_DIR": "D:/evil"}):
            env = _child_env(self.volume)
        self.assertEqual(env["PANO_STATE_DIR"], str(self.volume.pano_state_dir))
        self.assertEqual(env["PYTHONIOENCODING"], "utf-8")

    def test_build_executors_covers_all_ten_types(self):
        executors = build_executors(self.volume, self.store)
        self.assertEqual(len(executors), 10)
        self.assertEqual(set(executors), set(FLAT_TYPES) | set(PANO_MODES) | {"pano_verify", "pano_prepare"})


FAKE_CLI = textwrap.dedent('''
    """假的 CLI：回報環境、輸出進度行；--limit=7 時以結束碼 3 結束；--limit=9 時一直執行（測試取消）。"""
    import os, sys, time
    from pathlib import Path

    print("STATE=" + os.environ.get("PANO_STATE_DIR", ""), flush=True)
    print("ARGS=" + " ".join(sys.argv[1:]), flush=True)
    print("進度: 10/40 張 | 已用 1.0s", flush=True)
    print("進度: 20/40 張 | 已用 2.0s", flush=True)
    if "--limit=7" in sys.argv:
        print("護欄中止：測試用", flush=True)
        sys.exit(3)
    if "--limit=9" in sys.argv:
        heartbeat = Path(os.environ["HEARTBEAT"])
        while True:
            with heartbeat.open("a") as handle:
                handle.write("x")
            time.sleep(0.05)
    if "--report" in sys.argv:
        Path(sys.argv[sys.argv.index("--report") + 1]).write_text('{"ok": true}', encoding="utf-8")
''')


class TestCliSubprocess(VolumeCase):
    def setUp(self):
        super().setUp()
        self.script = self.root / "fake_cli.py"
        self.script.write_text(FAKE_CLI, encoding="utf-8")
        self.prefix = [sys.executable, str(self.script)]

    def pano_job(self, **params) -> Job:
        folder = self.root / "input" / "pano" / "p1"
        folder.mkdir(exist_ok=True)
        (folder / "records.jsonl").write_text("{}", encoding="utf-8")
        (self.root / "images" / "pano" / "p1").mkdir(exist_ok=True)
        resolved = self.volume.resolve_batch("pano", batch="p1").to_dict()
        job = self.job("pano_upload", resolved, **params)
        self.store.create(job)
        return job

    def test_success_parses_progress_and_fixes_state_dir(self):
        job, recorder = self.pano_job(), Recorder()
        result = asyncio.run(make_pano_executor("pano_upload", self.volume, self.store, self.prefix)(job, recorder))
        self.assertEqual(result["exit_code"], 0)
        self.assertTrue(result["dry_run"])
        self.assertIn(f"STATE={self.volume.pano_state_dir}", result["tail"])
        self.assertEqual(
            [d for k, d in recorder.events if k == "pictures_progress"],
            [{"done": 10, "total": 40}, {"done": 20, "total": 40}],
        )
        self.assertIn("ARGS=--mode upload", Path(result["output_log"]).read_text(encoding="utf-8"))
        self.assertTrue(self.volume.pano_state_dir.is_dir())

    def test_nonzero_exit_becomes_cli_failed_with_tail(self):
        job = self.pano_job(limit=7)
        with self.assertRaises(ServiceError) as ctx:
            asyncio.run(make_pano_executor("pano_upload", self.volume, self.store, self.prefix)(job, NullSink()))
        self.assertEqual(ctx.exception.code, "CLI_FAILED")
        self.assertEqual(ctx.exception.details["exit_code"], 3)
        self.assertIn("護欄中止：測試用", ctx.exception.details["tail"])

    def test_verify_returns_the_report_file(self):
        folder = self.root / "input" / "pano" / "v1"
        folder.mkdir()
        (folder / "records.jsonl").write_text("{}", encoding="utf-8")
        (self.root / "images" / "pano" / "v1").mkdir()
        resolved = self.volume.resolve_batch("pano", batch="v1").to_dict()
        job = self.job("pano_verify", resolved, collection_id=UUID)
        self.store.create(job)
        result = asyncio.run(make_verify_executor(self.volume, self.store, self.prefix)(job, NullSink()))
        self.assertEqual(result["report"], {"ok": True})

    def test_cancel_terminates_the_child_process(self):
        heartbeat = self.root / "heartbeat.txt"
        job = self.pano_job(limit=9)

        async def scenario():
            with patch.dict(os.environ, {"HEARTBEAT": str(heartbeat)}):
                executor = make_pano_executor("pano_upload", self.volume, self.store, self.prefix)
                task = asyncio.create_task(executor(job, NullSink()))
                for _ in range(100):  # 等子行程開始寫心跳
                    if heartbeat.exists() and heartbeat.stat().st_size > 0:
                        break
                    await asyncio.sleep(0.05)
                self.assertTrue(heartbeat.exists(), "子行程沒有啟動")
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
            await asyncio.sleep(0.4)
            first = heartbeat.stat().st_size
            await asyncio.sleep(0.4)
            return first, heartbeat.stat().st_size

        first, second = asyncio.run(scenario())
        self.assertEqual(first, second, "取消後子行程不應繼續寫心跳")

    def test_runs_through_the_job_manager_and_records_failure(self):
        async def scenario():
            manager = JobManager(self.store, {"pano_upload": make_pano_executor(
                "pano_upload", self.volume, self.store, self.prefix)})
            ok = manager.submit("pano_upload", {}, self.pano_job().resolved)
            bad = manager.submit("pano_upload", {"limit": 7}, self.pano_job().resolved)
            return await manager.wait(ok.id), await manager.wait(bad.id)

        ok, bad = asyncio.run(scenario())
        self.assertEqual(ok.status, JobStatus.SUCCEEDED)
        self.assertEqual(ok.progress["done_pictures"], 20)
        self.assertEqual(ok.progress["total_pictures"], 40)
        self.assertEqual(bad.status, JobStatus.FAILED)
        self.assertEqual(bad.error["code"], "CLI_FAILED")


if __name__ == "__main__":
    unittest.main()
