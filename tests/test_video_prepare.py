"""
360 一鍵前處理測試

不執行任何真正的前處理（沒有 ffmpeg、沒有大檔），用假的 runner 驗證：
- 指令組裝與手冊一致，檔案銜接正確
- 契約：組出的每個旗標都真的存在於對應模組的 --help（模組改參數時這裡會先失敗）
- 人工確認閘門：預設停在 geo_align 之後；加 --direction-confirmed 才繼續；全部完成後重跑不被擋
- 續跑：已完成的步驟被略過，--force 全部重做
- 失敗即停止且不寫完成標記；dry-run 不執行也不寫檔
- 事前檢查：輸出位置、缺少的輸入檔、辨識轉換參數必須成組
- 凍結：SHA256SUMS.txt 含 JSONL 與 JPG
"""

import hashlib
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from src.video import prepare as p

class Base(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.insv_a = self.root / "a.insv"
        self.insv_b = self.root / "b.insv"
        self.mp4 = self.root / "x.mp4"
        for f in (self.insv_a, self.insv_b, self.mp4):
            f.write_bytes(b"x")
        self.out = self.root / "out"

    def argv(self, *extra):
        return [
            "--insv", str(self.insv_a), "--insv", str(self.insv_b), "--mp4", str(self.mp4),
            "--out", str(self.out), "--sequence-id", "pano_t", "--sequence-title", "標題", *extra,
        ]

    def args(self, *extra):
        return p.parse_args(self.argv(*extra))


class ExtractExpectationTests(Base):
    """影片檢查的預期值：預設由軌跡推算，不再沿用 extract 寫死的範例值。"""

    def extract_cmd(self, *extra):
        step = [s for s in p.build_steps(self.args(*extra)) if s.name == "extract"][0]
        return step.args

    def test_default_derives_duration_from_the_track_and_skips_the_timecode_check(self):
        cmd = self.extract_cmd()
        self.assertIn("--expected-duration-from-track", cmd)
        self.assertEqual(Path(cmd[cmd.index("--expected-duration-from-track") + 1]), self.out / "track.csv")
        self.assertIn("--no-timecode-check", cmd)
        for flag in ("--expected-duration", "--expected-timecode", "--duration-tolerance"):
            self.assertNotIn(flag, cmd)

    def test_explicit_values_are_forwarded_and_replace_the_derived_ones(self):
        cmd = self.extract_cmd(
            "--expected-duration", "3621.7", "--duration-tolerance", "5", "--expected-timecode", "08:02:36:29",
        )
        self.assertEqual(cmd[cmd.index("--expected-duration") + 1], "3621.7")
        self.assertEqual(cmd[cmd.index("--duration-tolerance") + 1], "5.0")
        self.assertEqual(cmd[cmd.index("--expected-timecode") + 1], "08:02:36:29")
        self.assertNotIn("--expected-duration-from-track", cmd)
        self.assertNotIn("--no-timecode-check", cmd)


class FakeRunner:
    """記錄被呼叫的指令；可指定某一步回傳失敗，並模擬各模組的產出檔。"""

    def __init__(self, fail_on=None):
        self.calls = []
        self.fail_on = fail_on

    def __call__(self, cmd, env):
        module = cmd[2].split(".")[-1]
        self.calls.append((module, cmd, env))
        return 7 if module == self.fail_on else 0

    @property
    def modules(self):
        return [m for m, _, _ in self.calls]


class BuildStepsTests(Base):
    def test_order_and_wiring_without_detections(self):
        steps = p.build_steps(self.args())
        self.assertEqual([s.name for s in steps],
                         ["telemetry", "select_frames", "extract", "geo_align", "embed_metadata"])
        by = {s.name: s.args for s in steps}
        out = self.out
        tele = by["telemetry"]
        start = tele.index("--insv") + 1
        self.assertEqual(tele[start:start + 2], [str(self.insv_a), str(self.insv_b)])  # 依序且都帶入
        self.assertIn(str(out / "track.csv"), by["select_frames"])
        self.assertIn(str(out / "frame_numbers.txt"), by["extract"])
        self.assertIn(str(out / "frames" / "manifest.csv"), by["geo_align"])
        self.assertIn(str(out / "geo" / "geo.csv"), by["embed_metadata"])
        self.assertTrue(steps[3].gate_after)
        self.assertFalse(any(s.gate_after for s in steps if s.name != "geo_align"))

    def test_optional_arguments_are_passed_only_when_given(self):
        plain = {s.name: s.args for s in p.build_steps(self.args())}
        self.assertNotIn("--gpx", plain["telemetry"])
        self.assertNotIn("--seq-start", plain["extract"])
        self.assertNotIn("--mandatory-frames-file", plain["select_frames"])
        gpx = self.root / "t.gpx"
        gpx.write_bytes(b"x")
        mand = self.root / "m.txt"
        mand.write_text("1\n")
        full = {s.name: s.args for s in p.build_steps(
            self.args("--gpx", str(gpx), "--seq-start", "201", "--mandatory-frames-file", str(mand),
                      "--interval-sec", "2", "--min-move-m", "3"))}
        self.assertIn(str(gpx), full["telemetry"])
        self.assertEqual(full["extract"][full["extract"].index("--seq-start") + 1], "201")
        self.assertIn(str(mand), full["select_frames"])
        self.assertEqual(full["select_frames"][full["select_frames"].index("--interval-sec") + 1], "2.0")
        self.assertEqual(full["select_frames"][full["select_frames"].index("--min-move-m") + 1], "3.0")

    def test_detections_step_appended_with_all_arguments(self):
        det, cmap = self.root / "d.jsonl", self.root / "c.csv"
        det.write_text("{}\n")
        cmap.write_text("a,b\n")
        steps = p.build_steps(self.args("--detections", str(det), "--class-map", str(cmap),
                                        "--frame-offset", "18934", "--model-name", "正式模型"))
        self.assertEqual(steps[-1].name, "convert_detections")
        a = steps[-1].args
        self.assertEqual(a[a.index("--frame-offset") + 1], "18934")
        self.assertEqual(a[a.index("--model-name") + 1], "正式模型")
        self.assertEqual(a[a.index("--out") + 1], str(self.out / "pano_out" / "records_annotated.jsonl"))


class ContractTests(Base):
    """每個旗標都必須真的存在於對應模組；模組改參數時，這裡先失敗，而不是跑到一半才發現。"""

    def test_every_flag_exists_in_module_help(self):
        det, cmap, gpx, mand = (self.root / n for n in ("d.jsonl", "c.csv", "t.gpx", "m.txt"))
        for f in (det, cmap, gpx, mand):
            f.write_text("x")
        steps = p.build_steps(self.args(
            "--gpx", str(gpx), "--seq-start", "1", "--mandatory-frames-file", str(mand), "--min-move-m", "2",
            "--detections", str(det), "--class-map", str(cmap), "--frame-offset", "1", "--model-name", "m",
        ))
        for st in steps:
            module = st.args[1]
            helptext = subprocess.run(
                [sys.executable, "-m", module, "--help"], capture_output=True, text=True, encoding="utf-8"
            ).stdout
            for flag in {a for a in st.args if a.startswith("--")}:
                self.assertIn(flag, helptext, f"{module} 的 --help 找不到 {flag}")

    def test_force_is_passed_to_extract_only_when_requested(self):
        """抽幀預設會續跑，所以 prepare --force（全部重做）要讓抽幀也忽略既有紀錄；沒給 --force 時不能多傳。"""
        def extract_args(*extra):
            return next(st for st in p.build_steps(self.args(*extra)) if st.name == "extract").args

        self.assertNotIn("--force", extract_args())
        self.assertIn("--force", extract_args("--force"))
        others = [st for st in p.build_steps(self.args("--force")) if st.name != "extract"]
        self.assertTrue(all("--force" not in st.args for st in others))


class RunPipelineTests(Base):
    def run_pipe(self, *extra, runner=None):
        runner = runner or FakeRunner()
        code = p.run_pipeline(self.args(*extra), runner=runner)
        return code, runner

    def make_pano_out(self):
        pano = self.out / "pano_out"
        pano.mkdir(parents=True, exist_ok=True)
        (pano / "records.jsonl").write_text('{"keyname":"k1"}\n', encoding="utf-8")
        (pano / "k1.jpg").write_bytes(b"jpgdata")

    def test_stops_at_direction_gate_by_default(self):
        code, r = self.run_pipe()
        self.assertEqual(code, p.EXIT_GATE)
        self.assertEqual(r.modules, ["telemetry", "select_frames", "extract", "geo_align"])
        self.assertFalse((self.out / "SHA256SUMS.txt").exists())

    def test_continues_past_gate_when_confirmed_and_freezes(self):
        self.make_pano_out()
        code, r = self.run_pipe("--direction-confirmed")
        self.assertEqual(code, p.EXIT_OK)
        self.assertEqual(r.modules[-1], "embed_metadata")
        sums = (self.out / "SHA256SUMS.txt").read_text(encoding="utf-8")
        self.assertIn(hashlib.sha256(b"jpgdata").hexdigest() + "  pano_out/k1.jpg", sums)
        self.assertIn("pano_out/records.jsonl", sums)

    def test_resume_after_gate_skips_finished_steps(self):
        self.run_pipe()
        self.make_pano_out()
        code, r = self.run_pipe("--direction-confirmed")
        self.assertEqual(code, p.EXIT_OK)
        self.assertEqual(r.modules, ["embed_metadata"])  # 前四步已有完成標記

    def test_rerun_after_everything_done_is_not_blocked_by_gate(self):
        self.make_pano_out()
        self.run_pipe("--direction-confirmed")
        code, r = self.run_pipe()  # 沒帶 --direction-confirmed
        self.assertEqual(code, p.EXIT_OK)
        self.assertEqual(r.modules, [])

    def test_force_reruns_everything(self):
        self.make_pano_out()
        self.run_pipe("--direction-confirmed")
        code, r = self.run_pipe("--direction-confirmed", "--force")
        self.assertEqual(code, p.EXIT_OK)
        self.assertEqual(len(r.modules), 5)

    def test_failure_stops_and_leaves_no_marker(self):
        code, r = self.run_pipe(runner=FakeRunner(fail_on="extract"))
        self.assertEqual(code, p.EXIT_STEP_FAILED)
        self.assertEqual(r.modules, ["telemetry", "select_frames", "extract"])
        done = {f.name for f in (self.out / p.MARKER_DIR).iterdir()}
        self.assertEqual(done, {"telemetry", "select_frames"})  # 失敗的步驟下次要重做

    def test_failed_step_is_retried_on_rerun(self):
        self.run_pipe(runner=FakeRunner(fail_on="extract"))
        code, r = self.run_pipe()
        self.assertEqual(r.modules[0], "extract")
        self.assertEqual(code, p.EXIT_GATE)

    def test_child_env_points_output_dir_at_out(self):
        _, r = self.run_pipe()
        self.assertEqual(r.calls[0][2]["VIDEO_PREP_OUTPUT_DIR"], str(self.out))

    def test_dry_run_executes_nothing_and_writes_nothing(self):
        code, r = self.run_pipe("--dry-run", "--direction-confirmed")
        self.assertEqual(code, p.EXIT_OK)
        self.assertEqual(r.calls, [])
        self.assertFalse(self.out.exists())

    def test_log_records_each_step(self):
        self.run_pipe()
        log = (self.out / "prepare_log.json").read_text(encoding="utf-8")
        for name in ("telemetry", "select_frames", "extract", "geo_align"):
            self.assertIn(name, log)


class ValidateTests(Base):
    def test_valid_arguments_pass(self):
        self.assertEqual(p.validate_args(self.args()), [])

    def test_missing_inputs_are_reported(self):
        self.mp4.unlink()
        problems = p.validate_args(self.args())
        self.assertTrue(any("mp4" in x for x in problems))

    def test_output_inside_repo_is_rejected(self):
        a = self.args()
        a.out = str(Path(__file__).resolve().parent / "no_such_out")  # 專案資料夾內
        self.assertTrue(any("輸出位置" in x for x in p.validate_args(a)))

    def test_detection_arguments_must_come_together(self):
        det = self.root / "d.jsonl"
        det.write_text("{}")
        problems = p.validate_args(self.args("--detections", str(det)))
        self.assertTrue(any("缺少" in x for x in problems))

    def test_main_returns_bad_args_code(self):
        self.mp4.unlink()
        self.assertEqual(p.main(self.argv("--dry-run")), p.EXIT_BAD_ARGS)


class FreezeTests(Base):
    def test_freeze_requires_a_jsonl(self):
        (self.out / "pano_out").mkdir(parents=True)
        (self.out / "pano_out" / "a.jpg").write_bytes(b"x")
        with self.assertRaises(FileNotFoundError):
            p.freeze(self.out)


if __name__ == "__main__":
    unittest.main()
