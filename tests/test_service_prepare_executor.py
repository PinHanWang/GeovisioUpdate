"""360 前處理執行函式的測試：引數、結束碼對應、安全檢查、進度、取消與鎖（用假的 CLI，不讀真實影片）。"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest.mock import patch

from src.service import prepare
from src.service.errors import (
    INSUFFICIENT_DISK_SPACE,
    PREPARE_OUTPUT_FROZEN,
    PREPARE_PARAMS_MISMATCH,
    PREPARE_TOOLS_MISSING,
    VALIDATION_ERROR,
    ServiceError,
)
from src.service.jobs.executors import build_executors, run_cli
from src.service.jobs.manager import JobManager
from src.service.jobs.models import Job, JobStatus
from src.service.jobs.prepare_executor import (
    OUTCOME_DRY_RUN,
    OUTCOME_GATE,
    OUTCOME_OK,
    build_prepare_argv,
    make_prepare_executor,
    normalized_params,
    resolve_params,
)
from src.service.jobs.progress import NullSink
from src.service.jobs.store import JobStore, new_job_id
from src.service.volume import KINDS, VolumeLayout

# 假的 `python -m src.video.prepare`：依引數與 FAKE_MODE 模擬各種結束情況，並寫出與真實 CLI 相同位置的檔案
FAKE_PREPARE = textwrap.dedent('''
    import json, os, subprocess, sys, time
    from pathlib import Path

    args = sys.argv[1:]

    def arg(name):
        return next(a.split("=", 1)[1] for a in args if a.startswith(name + "="))

    out = Path(arg("--out"))
    mode = os.environ.get("FAKE_MODE", "normal")
    print("ARGS=" + "\\x1f".join(args), flush=True)
    if "--dry-run" in args:
        # 與真實 CLI 相同：預覽到方向確認閘門為止並以結束碼 3 結束；已確認方向時才預覽閘門之後的步驟並以 0 結束
        for step in ("telemetry", "select_frames", "extract", "geo_align"):
            print(f"[預覽] {step}: python -m src.video.{step}", flush=True)
        if "--direction-confirmed" not in args:
            print("已停在方向確認閘門", flush=True)
            sys.exit(3)
        print("[預覽] embed_metadata: python -m src.video.embed_metadata", flush=True)
        print("[預覽] 凍結：記錄 pano_out 內 JSONL 與 JPG 的 SHA-256 → SHA256SUMS.txt", flush=True)
        sys.exit(0)
    if mode == "fail":
        print("步驟 telemetry 失敗（結束碼 1），已停止。", file=sys.stderr, flush=True)
        sys.exit(int(os.environ.get("FAKE_CODE", "1")))
    if mode in ("hang", "grandchild"):
        loop = "import os,time\\nwhile True:\\n    open(os.environ['HEARTBEAT'], 'a').write('x')\\n    time.sleep(0.05)\\n"
        if mode == "grandchild":
            subprocess.Popen([sys.executable, "-c", loop])  # 孫行程：取消時也必須一併結束
        else:
            exec(loop)
        time.sleep(600)

    marker = out / ".prepare_done"
    marker.mkdir(parents=True, exist_ok=True)
    (out / "frame_numbers.txt").write_text("# 影格編號\\n10\\n\\n20\\n30\\n", encoding="utf-8")
    frames = out / "frames"
    frames.mkdir(exist_ok=True)
    for i in (1, 2):
        (frames / f"pano_{i:06d}.jpg").write_bytes(b"\\xff\\xd8x")
    time.sleep(float(os.environ.get("FAKE_SLEEP", "0")))  # 讓背景輪詢看得到 2/3
    (frames / "pano_000003.jpg").write_bytes(b"\\xff\\xd8x")
    for step in ("telemetry", "select_frames", "extract", "geo_align"):
        (marker / step).write_text("ok", encoding="utf-8")
    check = out / "geo" / "direction_check"
    check.mkdir(parents=True, exist_ok=True)
    (check / "pair1_a_front.jpg").write_bytes(b"\\xff\\xd8")
    (out / "prepare_log.json").write_text(json.dumps({"steps": [
        {"step": "telemetry", "status": "ok", "exit_code": 0, "seconds": 1.5, "command": ["python", "secret/path"]},
    ]}), encoding="utf-8")
    if "--direction-confirmed" not in args:
        print("已停在方向確認閘門", flush=True)
        sys.exit(3)
    pano = out / "pano_out"
    pano.mkdir(exist_ok=True)
    (pano / "records.jsonl").write_text("{}\\n", encoding="utf-8")
    for i in (1, 2, 3):
        (pano / f"k{i}.jpg").write_bytes(b"\\xff\\xd8x")
    (marker / "embed_metadata").write_text("ok", encoding="utf-8")
    (out / "SHA256SUMS.txt").write_text("x  pano_out/k1.jpg\\n", encoding="utf-8")
    sys.exit(0)
''')

PARAMS = dict(
    project="p", insv=["a.insv", "b.insv"], mp4="x.mp4", sequence_id="seq1", sequence_title="全景巡檢",
    interval_sec=1.0, direction_confirmed=False,
)


class PrepareCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        for kind in KINDS:
            (self.root / "input" / kind).mkdir(parents=True)
            (self.root / "images" / kind).mkdir(parents=True)
        self.volume = VolumeLayout(self.root)
        self.volume.ensure_structure()
        self.store = JobStore(self.volume)
        project = self.volume.video_root / "p"
        project.mkdir(parents=True)
        for name in ("a.insv", "b.insv", "x.mp4", "t.gpx"):
            (project / name).write_bytes(b"data")
        self.script = self.root / "fake_prepare.py"
        self.script.write_text(FAKE_PREPARE, encoding="utf-8")
        self.prefix = [sys.executable, str(self.script)]
        which = patch("src.service.prepare.shutil.which", return_value="/usr/bin/tool")
        which.start()
        self.addCleanup(which.stop)

    def job(self, **overrides) -> Job:
        params = {**PARAMS, **overrides}
        job = Job(id=new_job_id(), type="pano_prepare", params=params)
        self.store.create(job)
        return job

    def executor(self, **kw):
        return make_prepare_executor(self.volume, self.store, self.prefix, min_free_gib=0.0, poll_seconds=0.05, **kw)

    def run_job(self, job: Job, sink=None, **env) -> dict:
        with patch.dict(os.environ, env):
            return asyncio.run(self.executor()(job, sink or NullSink()))

    def args_of(self, result: dict) -> list[str]:
        line = next(l for l in Path(result["output_log"]).read_text(encoding="utf-8").splitlines() if l.startswith("ARGS="))
        return line[len("ARGS="):].split("\x1f")

    def error_of(self, call, *args, **kwargs) -> ServiceError:
        with self.assertRaises(ServiceError) as ctx:
            call(*args, **kwargs)
        return ctx.exception


class TestExpectedVideoValues(PrepareCase):
    def argv(self, **overrides):
        job = self.job(**overrides)
        inputs = resolve_params(job.params, self.volume)
        return build_prepare_argv(job, self.prefix, inputs, normalized_params(job.params))

    def test_nothing_is_passed_when_not_given_so_the_cli_derives_it_from_the_track(self):
        argv = self.argv()
        self.assertFalse(any(a.startswith(("--expected-", "--duration-")) for a in argv))

    def test_given_values_become_single_key_equals_value_arguments(self):
        argv = self.argv(expected_duration_sec=3621.7, duration_tolerance_sec=5, expected_timecode="08:02:36:29")
        self.assertIn("--expected-duration=3621.7", argv)
        self.assertIn("--duration-tolerance=5.0", argv)
        self.assertIn("--expected-timecode=08:02:36:29", argv)

    def test_bad_values_are_rejected_by_the_execution_layer_too(self):
        for bad in ({"expected_duration_sec": 0}, {"expected_duration_sec": -1}, {"expected_duration_sec": 90000},
                    {"expected_duration_sec": float("inf")}, {"expected_duration_sec": "100"},
                    {"duration_tolerance_sec": 0}, {"expected_timecode": "8:2:36"},
                    {"expected_timecode": "--no-timecode-check"}, {"expected_timecode": 5}):
            with self.subTest(bad=bad):
                self.assertEqual(self.error_of(self.argv, **bad).code, VALIDATION_ERROR)


class Recorder:
    def __init__(self):
        self.events: list[tuple[str, dict]] = []

    def event(self, kind, **data):
        self.events.append((kind, data))


# ------------------------------------------------------------------ 引數

class TestArgv(PrepareCase):
    def argv(self, **overrides):
        job = self.job(**overrides)
        inputs = resolve_params(job.params, self.volume)
        return build_prepare_argv(job, self.prefix, inputs, normalized_params(job.params))

    def test_every_value_is_a_single_key_equals_value_argument(self):
        argv = self.argv(dry_run=False, gpx="t.gpx", min_move_m=2.5, sequence_title="全景 --direction-confirmed", direction_confirmed=False)
        self.assertEqual(argv[:2], self.prefix)
        self.assertIn("--sequence-title=全景 --direction-confirmed", argv)  # 標題裡含選項字樣時，仍只是值
        self.assertNotIn("--direction-confirmed", argv)
        self.assertEqual([a for a in argv if a.startswith("--insv=")][0].split("/")[-1].split("\\")[-1], "a.insv")
        self.assertEqual(sum(a.startswith("--insv=") for a in argv), 2)
        self.assertIn("--min-move-m=2.5", argv)
        self.assertTrue(any(a.startswith("--gpx=") and a.endswith("t.gpx") for a in argv))
        self.assertNotIn("--dry-run", argv)
        self.assertNotIn("--force", argv)  # 重做全部不開放

    def test_output_location_is_fixed_by_the_project_name(self):
        argv = self.argv()
        out = next(a for a in argv if a.startswith("--out="))
        self.assertEqual(Path(out[len("--out="):]), self.volume.prepare_root / "p")

    def test_dry_run_is_the_default_and_confirmation_only_comes_from_params(self):
        self.assertIn("--dry-run", self.argv())
        self.assertIn("--dry-run", self.argv(dry_run=True))
        self.assertIn("--direction-confirmed", self.argv(dry_run=False, direction_confirmed=True))

    def test_unknown_parameters_are_rejected(self):
        for key in ("out", "force", "mandatory_frames_file", "seq_start"):
            with self.subTest(key=key):
                job = self.job(**{key: "x"})
                self.assertEqual(self.error_of(resolve_params, job.params, self.volume).code, VALIDATION_ERROR)
        # state_dir 沿用既有規則：歸為護欄，不是一般的未知參數
        job = self.job(state_dir="x")
        self.assertEqual(self.error_of(resolve_params, job.params, self.volume).code, "GUARD_REJECTED")

    def test_value_validation(self):
        for overrides in (
            {"sequence_id": "bad id"}, {"sequence_id": ""}, {"sequence_id": "a" * 65},
            {"sequence_title": ""}, {"sequence_title": "x" * 201}, {"sequence_title": "含\n換行"},
            {"interval_sec": 0}, {"interval_sec": 61}, {"interval_sec": True}, {"interval_sec": "1"},
            {"min_move_m": -1}, {"min_move_m": "2"},
        ):
            with self.subTest(overrides=overrides):
                self.assertEqual(self.error_of(normalized_params, {**PARAMS, **overrides}).code, VALIDATION_ERROR)

    def test_every_flag_exists_in_the_real_cli(self):
        """服務產生的旗標必須真的存在於 `src.video.prepare --help`；單元測試用假 CLI，拼錯旗標只有這裡會發現。"""
        import subprocess

        help_text = subprocess.run(
            [sys.executable, "-m", "src.video.prepare", "--help"], capture_output=True, text=True,
            encoding="utf-8", env={**os.environ, "PYTHONIOENCODING": "utf-8"},
        ).stdout
        self.assertIn("--insv", help_text)
        argv = self.argv(dry_run=False, gpx="t.gpx", min_move_m=2.5, direction_confirmed=True)
        argv_dry = self.argv()
        flags = {a.split("=", 1)[0] for a in [*argv, *argv_dry] if a.startswith("--")}
        self.assertGreaterEqual(len(flags), 9)  # insv、mp4、out、sequence-id、sequence-title、interval-sec、gpx、min-move-m、direction-confirmed、dry-run
        for flag in flags:
            self.assertIn(flag, help_text, f"src.video.prepare 的 --help 找不到 {flag}")

    def test_defaults_are_filled_in(self):
        params = {k: v for k, v in PARAMS.items() if k != "interval_sec"}
        self.assertEqual(normalized_params(params)["interval_sec"], 1.0)
        self.assertIsNone(normalized_params(params)["min_move_m"])


# ------------------------------------------------------------------ 結束碼與結果

class TestExecutor(PrepareCase):
    def test_dry_run_checks_everything_but_writes_nothing(self):
        result = self.run_job(self.job())
        self.assertEqual(result["outcome"], OUTCOME_DRY_RUN)
        self.assertEqual(len(result["steps"]), 4)  # 預覽到方向確認閘門為止
        self.assertTrue(result["will_stop_at_direction_check"])
        self.assertTrue(result["steps"][0].startswith("[預覽] telemetry"))
        self.assertIn("--dry-run", self.args_of(result))
        pre = result["preflight"]
        self.assertEqual((pre["request"], pre["frozen"], pre["enough_space"]), ("new", False, True))
        self.assertEqual(pre["inputs"]["mp4"], {"name": "x.mp4", "size_bytes": 4})
        self.assertFalse((self.volume.prepare_root / "p").exists())  # 沒有輸出資料夾、沒有指紋

    def test_dry_run_with_confirmation_previews_the_steps_after_the_gate_too(self):
        result = self.run_job(self.job(direction_confirmed=True))
        self.assertEqual(len(result["steps"]), 6)  # 五個步驟加凍結
        self.assertFalse(result["will_stop_at_direction_check"])

    def test_exit_code_3_is_success_awaiting_direction_confirmation(self):
        result = self.run_job(self.job(dry_run=False))
        self.assertEqual(result["outcome"], OUTCOME_GATE)
        self.assertEqual(result["exit_code"], 3)
        self.assertEqual(result["completed_steps"], ["telemetry", "select_frames", "extract", "geo_align"])
        self.assertEqual(result["steps"], [{"step": "telemetry", "status": "ok", "exit_code": 0, "seconds": 1.5}])  # 不含指令全文
        self.assertEqual(result["direction_check"]["list"], "/pano/prepare/p/direction-check")
        self.assertIn("continue", result["next"])
        self.assertTrue((self.volume.prepare_root / "p" / "prepare_request.json").is_file())
        self.assertFalse(prepare.is_frozen(self.volume.prepare_root / "p"))

    def test_confirmed_run_finishes_and_freezes(self):
        self.run_job(self.job(dry_run=False))
        result = self.run_job(self.job(dry_run=False, direction_confirmed=True))
        self.assertEqual(result["outcome"], OUTCOME_OK)
        self.assertTrue(result["frozen"])
        self.assertEqual(result["pano_out"], {"jpg_count": 3, "records": "pano_out/records.jsonl"})
        self.assertEqual(result["upload_batch"], "p")
        self.assertIn("--direction-confirmed", self.args_of(result))
        self.assertIn("embed_metadata", result["completed_steps"])

    def test_failure_exit_codes_become_cli_failed(self):
        for code in (1, 2):
            with self.subTest(code=code):
                with self.assertRaises(ServiceError) as ctx:
                    self.run_job(self.job(dry_run=False), FAKE_MODE="fail", FAKE_CODE=str(code))
                self.assertEqual(ctx.exception.code, "CLI_FAILED")
                self.assertEqual(ctx.exception.details["exit_code"], code)
                self.assertTrue(any("telemetry 失敗" in line for line in ctx.exception.details["tail"]))

    def test_extract_progress_is_reported_from_the_frames_folder(self):
        recorder = Recorder()
        self.run_job(self.job(dry_run=False), recorder, FAKE_SLEEP="0.4")
        progress = [d for kind, d in recorder.events if kind == "pictures_progress"]
        self.assertIn({"done": 2, "total": 3}, progress)  # 預定 3 張（空行與註解不算），已抽出 2 張

    def test_output_log_is_kept_as_an_artifact(self):
        job = self.job(dry_run=False)
        result = self.run_job(job)
        self.assertTrue(Path(result["output_log"]).is_file())
        self.assertEqual(Path(result["output_log"]).parent, self.store.artifacts_dir(job.id))


# ------------------------------------------------------------------ 安全檢查

class TestSafetyChecks(PrepareCase):
    def test_frozen_output_cannot_be_started_again_but_a_dry_run_still_reports_it(self):
        out = self.volume.prepare_root / "p"
        out.mkdir(parents=True)
        (out / "SHA256SUMS.txt").write_text("x", encoding="utf-8")
        self.assertEqual(self.error_of(self.run_job, self.job(dry_run=False)).code, PREPARE_OUTPUT_FROZEN)
        self.assertTrue(self.run_job(self.job())["preflight"]["frozen"])

    def test_changed_input_with_the_same_project_name_is_refused(self):
        self.run_job(self.job(dry_run=False))
        (self.volume.video_root / "p" / "x.mp4").write_bytes(b"another video, longer")
        self.assertEqual(self.error_of(self.run_job, self.job(dry_run=False)).code, PREPARE_PARAMS_MISMATCH)
        self.assertEqual(self.run_job(self.job())["preflight"]["request"], "mismatch")

    def test_changed_parameter_with_the_same_project_name_is_refused(self):
        self.run_job(self.job(dry_run=False))
        self.assertEqual(self.error_of(self.run_job, self.job(dry_run=False, interval_sec=2.0)).code, PREPARE_PARAMS_MISMATCH)

    def test_same_request_resumes_after_the_gate_and_keeps_the_fingerprint(self):
        self.run_job(self.job(dry_run=False))
        result = self.run_job(self.job(dry_run=False, direction_confirmed=True))  # 同樣的輸入與參數：通過
        self.assertEqual(result["outcome"], OUTCOME_OK)

    def test_missing_tools_stop_a_real_run_but_not_a_dry_run(self):
        with patch("src.service.prepare.shutil.which", return_value=None):
            self.assertEqual(self.error_of(self.run_job, self.job(dry_run=False)).code, PREPARE_TOOLS_MISSING)
            result = self.run_job(self.job())
        self.assertEqual(result["preflight"]["tools"], {"ffmpeg": False, "ffprobe": False, "exiftool": False})

    def test_insufficient_disk_space_stops_a_real_run(self):
        executor = make_prepare_executor(self.volume, self.store, self.prefix, min_free_gib=10 ** 9)
        error = self.error_of(lambda: asyncio.run(executor(self.job(dry_run=False), NullSink())))
        self.assertEqual(error.code, INSUFFICIENT_DISK_SPACE)
        self.assertFalse((self.volume.prepare_root / "p" / "prepare_request.json").exists())  # 檢查在寫入之前

    def test_checks_run_before_anything_is_written(self):
        out = self.volume.prepare_root / "p"
        out.mkdir(parents=True)
        (out / "SHA256SUMS.txt").write_text("x", encoding="utf-8")
        self.error_of(self.run_job, self.job(dry_run=False))
        self.assertFalse((out / "prepare_request.json").exists())


# ------------------------------------------------------------------ 取消與鎖

HEARTBEAT_ENV = "HEARTBEAT"


class TestCancel(PrepareCase):
    def cancel_and_measure(self, mode: str) -> tuple[int, int]:
        heartbeat = self.root / "heartbeat.txt"
        job = self.job(dry_run=False)

        async def scenario():
            with patch.dict(os.environ, {"FAKE_MODE": mode, HEARTBEAT_ENV: str(heartbeat)}):
                task = asyncio.create_task(self.executor()(job, NullSink()))
                for _ in range(100):
                    if heartbeat.exists() and heartbeat.stat().st_size > 0:
                        break
                    await asyncio.sleep(0.05)
                self.assertTrue(heartbeat.exists(), "子行程沒有啟動")
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
            await asyncio.sleep(0.5)
            first = heartbeat.stat().st_size
            await asyncio.sleep(0.5)
            return first, heartbeat.stat().st_size

        return asyncio.run(scenario())

    def test_cancel_terminates_the_child_process(self):
        first, second = self.cancel_and_measure("hang")
        self.assertEqual(first, second, "取消後子行程不應繼續寫心跳")

    @unittest.skipIf(sys.platform == "win32", "行程群組終止只在 POSIX 有效（正式環境是 Linux 容器）")
    def test_cancel_also_terminates_grandchild_processes(self):
        first, second = self.cancel_and_measure("grandchild")
        self.assertEqual(first, second, "取消後孫行程（例如 ffmpeg）不應繼續執行")


class TestRunCliCallback(PrepareCase):
    def test_on_line_receives_every_output_line_and_existing_callers_are_unaffected(self):
        script = self.root / "lines.py"
        script.write_text("print('a', flush=True)\nprint('b', flush=True)\n", encoding="utf-8")
        seen: list[str] = []
        log = self.root / "out.log"
        env = dict(os.environ)
        asyncio.run(run_cli([sys.executable, str(script)], env=env, sink=NullSink(), output_log=log, on_line=seen.append))
        self.assertEqual(seen, ["a", "b"])
        asyncio.run(run_cli([sys.executable, str(script)], env=env, sink=NullSink(), output_log=log))  # 不給 on_line 照常執行


class TestLocksAndRegistration(PrepareCase):
    def test_build_executors_covers_all_ten_types(self):
        self.assertIn("pano_prepare", build_executors(self.volume, self.store))
        self.assertEqual(len(build_executors(self.volume, self.store)), 10)

    def concurrency(self, specs: list[tuple[str, dict]]) -> int:
        """依序送出任務，回傳同時在執行的最大數量。"""
        state = {"now": 0, "max": 0}

        async def slow(job, sink):
            state["now"] += 1
            state["max"] = max(state["max"], state["now"])
            await asyncio.sleep(0.15)
            state["now"] -= 1
            return {}

        async def scenario():
            executors = {t: slow for t in ("pano_prepare", "pano_upload", "pano_verify")}
            manager = JobManager(self.store, executors, write_concurrency=1, read_concurrency=2)
            jobs = [manager.submit(job_type, params) for job_type, params in specs]
            for job in jobs:
                await manager.wait(job.id)
            return [manager.get(j.id).status for j in jobs]

        statuses = asyncio.run(scenario())
        self.assertTrue(all(s == JobStatus.SUCCEEDED for s in statuses))
        return state["max"]

    def test_two_real_prepare_jobs_never_run_at_the_same_time(self):
        self.assertEqual(self.concurrency([("pano_prepare", {"dry_run": False})] * 2), 1)

    def test_prepare_and_upload_do_not_queue_behind_each_other(self):
        self.assertEqual(self.concurrency([("pano_prepare", {"dry_run": False}), ("pano_upload", {"dry_run": False})]), 2)

    def test_dry_run_prepare_does_not_take_the_prepare_lock(self):
        self.assertEqual(self.concurrency([("pano_prepare", {"dry_run": True})] * 2), 2)

    def test_job_lock_properties(self):
        real = Job(id="j", type="pano_prepare", params={"dry_run": False})
        self.assertTrue(real.needs_prepare_lock)
        self.assertFalse(real.needs_write_lock)
        self.assertFalse(Job(id="j", type="pano_prepare", params={}).needs_prepare_lock)  # 預設是預演
        self.assertFalse(Job(id="j", type="pano_upload", params={"dry_run": False}).needs_prepare_lock)


if __name__ == "__main__":
    unittest.main()
