"""
360 全景影片抽幀模組單元測試（Task 3 / P2，全 mock，不讀取 38 GB mp4）

涵蓋完成條件要求：
1. 抽幀前四項檢查失敗中止（解析度、影格率、長度、timecode 各一個案例，且不得呼叫 ffmpeg）
2. 影格時間公式精確驗證（含 n=30 時偏移為 30 × 1001 / 30000 = 1.001 秒，及不使用 30 fps）
3. manifest.csv 欄位完整性、起點來源與覆蓋參數記錄
4. ffmpeg 命令使用輸入端 `-ss`、`-frames:v 1`、`-q:v 2`，且單張逾時會中止回報
5. 禁止輸出至 D 槽或 repo 內保護
"""

import csv
import json
import subprocess
import tempfile
import unittest
from fractions import Fraction
from pathlib import Path
from unittest.mock import MagicMock, patch

from src.video.extract import (
    Mp4ValidationError,
    VideoProbeInfo,
    build_frame_plan,
    build_frame_plan_from_numbers,
    compute_frame_index,
    compute_frame_offset_sec,
    compute_frame_utc,
    load_frame_numbers_file,
    main,
    parse_args,
    run_extract_pipeline,
    validate_mp4_before_extract,
)
from src.video.telemetry import format_utc_ms, parse_utc_timestamp


def _valid_probe(**overrides) -> VideoProbeInfo:
    base = dict(
        width=7680,
        height=3840,
        r_frame_rate="30000/1001",
        avg_frame_rate="30000/1001",
        duration_sec=2347.78,
        nb_frames=70363,
        timecode="09:05:56:21",
    )
    base.update(overrides)
    return VideoProbeInfo(**base)


def _ffprobe_json_from_probe(p: VideoProbeInfo) -> str:
    video_tags = {"creation_time": "2025-05-27T02:50:15.000000Z"}
    if p.timecode is not None:
        video_tags["timecode"] = p.timecode
    return json.dumps(
        {
            "streams": [
                {
                    "codec_type": "video",
                    "width": p.width,
                    "height": p.height,
                    "r_frame_rate": p.r_frame_rate,
                    "avg_frame_rate": p.avg_frame_rate,
                    "duration": str(p.duration_sec),
                    "nb_frames": str(p.nb_frames) if p.nb_frames is not None else None,
                    "tags": video_tags,
                }
            ],
            "format": {"duration": str(p.duration_sec)},
        }
    )


class TestVideoExtract(unittest.TestCase):
    """Task 3（P2）extract.py 單元測試"""

    # ------------------------------------------------------------------
    # 1. 四項檢查失敗必中止（解析度、影格率、長度、timecode 各一個案例）
    # ------------------------------------------------------------------
    def test_validation_fails_on_wrong_resolution(self):
        with self.assertRaises(Mp4ValidationError) as ctx:
            validate_mp4_before_extract(_valid_probe(width=3840, height=1920))
        self.assertIn("解析度不符", str(ctx.exception))

    def test_validation_fails_on_wrong_frame_rate(self):
        with self.assertRaises(Mp4ValidationError) as ctx:
            validate_mp4_before_extract(_valid_probe(r_frame_rate="30/1", avg_frame_rate="30/1"))
        self.assertIn("影格率不符", str(ctx.exception))

    def test_validation_fails_on_wrong_duration(self):
        with self.assertRaises(Mp4ValidationError) as ctx:
            validate_mp4_before_extract(_valid_probe(duration_sec=2340.0))
        self.assertIn("總長度不符", str(ctx.exception))

    def test_validation_fails_on_wrong_timecode(self):
        with self.assertRaises(Mp4ValidationError) as ctx:
            validate_mp4_before_extract(_valid_probe(timecode="00:00:00:00"), check_timecode=True)
        self.assertIn("timecode 不符", str(ctx.exception))

    def test_validation_passes_on_verified_sample_facts(self):
        validate_mp4_before_extract(_valid_probe())

    # ------------------------------------------------------------------
    # 2. 影格時間公式（已知數值斷言：n=30 -> 30 * 1001 / 30000 = 1.001 秒）
    # ------------------------------------------------------------------
    def test_frame_time_formula_exact_values(self):
        self.assertEqual(compute_frame_index(0, 1.0, 30000, 1001), 0)
        self.assertEqual(compute_frame_index(1, 1.0, 30000, 1001), 30)
        self.assertEqual(compute_frame_index(2, 1.0, 30000, 1001), 60)

        offset_30 = compute_frame_offset_sec(30, 30000, 1001)
        self.assertEqual(offset_30, Fraction(30 * 1001, 30000))
        self.assertAlmostEqual(float(offset_30), 1.001, places=9)

        start_dt = parse_utc_timestamp("2025-05-27T02:50:15.000Z")
        dt_30, off_30 = compute_frame_utc(start_dt, 30, 30000, 1001)
        self.assertAlmostEqual(off_30, 1.001, places=9)
        self.assertEqual(format_utc_ms(dt_30), "2025-05-27T02:50:16.001Z")

        # 驗證 n=30000 時偏移應為 1001.0 秒而非 1000.0 秒（確認未誤用 30 fps）
        dt_30000, off_30000 = compute_frame_utc(start_dt, 30000, 30000, 1001)
        self.assertAlmostEqual(off_30000, 1001.0, places=9)
        self.assertEqual(format_utc_ms(dt_30000), "2025-05-27T03:06:56.000Z")

    # ------------------------------------------------------------------
    # 3. 端對端 mock：清單欄位、輸入端 -ss、檢查失敗不呼叫 ffmpeg
    # ------------------------------------------------------------------
    def test_pipeline_writes_manifest_and_uses_input_side_ss(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_mp4 = root / "sample.mp4"
            fake_mp4.write_bytes(b"mp4")
            start_json = root / "start_time.json"
            start_json.write_text(
                json.dumps(
                    {
                        "source_insv": "VID_20250527_105015_00_005.insv",
                        "creation_time": "2025-05-27T02:50:15.000Z",
                        "first_gps_utc": "2025-05-27T02:50:13.999Z",
                        "gps_minus_creation_sec": -1.001,
                    }
                ),
                encoding="utf-8",
            )
            out_dir = root / "frames"
            ffmpeg_cmds = []

            def _fake_run(cmd, **kwargs):
                exe = str(cmd[0]).lower()
                if "ffprobe" in exe:
                    return MagicMock(returncode=0, stdout=_ffprobe_json_from_probe(_valid_probe()), stderr="")
                ffmpeg_cmds.append(list(cmd))
                out_jpg = Path(cmd[-1])
                out_jpg.write_bytes(b"\xff\xd8\xff\xe0FAKEJPG")
                return MagicMock(returncode=0, stdout="", stderr="")

            with patch("src.video.extract.subprocess.run", side_effect=_fake_run):
                res = run_extract_pipeline(
                    mp4_path=fake_mp4,
                    start_json_path=start_json,
                    out_dir=out_dir,
                    count=3,
                )

            self.assertEqual(res["count"], 3)
            self.assertEqual(len(ffmpeg_cmds), 3)

            # 驗證輸入端 -ss 在 -i 之前，且含 -frames:v 1 與 -q:v 2
            for cmd in ffmpeg_cmds:
                self.assertLess(cmd.index("-ss"), cmd.index("-i"))
                self.assertEqual(cmd[cmd.index("-frames:v") + 1], "1")
                self.assertEqual(cmd[cmd.index("-q:v") + 1], "2")

            # 驗證 manifest.csv 欄位與值
            with (out_dir / "manifest.csv").open("r", encoding="utf-8") as f:
                rows = list(csv.DictReader(f))
            self.assertEqual(len(rows), 3)
            self.assertEqual(
                list(rows[0].keys()),
                [
                    "filename",
                    "seq",
                    "frame_index",
                    "utc_time",
                    "offset_sec",
                    "start_time_source",
                    "start_time_utc",
                    "validation_overrides",
                ],
            )
            self.assertEqual(rows[0]["filename"], "pano_000001.jpg")
            self.assertEqual(rows[0]["seq"], "1")
            self.assertEqual(rows[0]["frame_index"], "0")
            self.assertEqual(rows[0]["utc_time"], "2025-05-27T02:50:15.000Z")
            self.assertEqual(rows[1]["frame_index"], "30")
            self.assertEqual(rows[1]["utc_time"], "2025-05-27T02:50:16.001Z")
            self.assertIn("start_time.json:creation_time", rows[0]["start_time_source"])
            self.assertEqual(rows[0]["start_time_utc"], "2025-05-27T02:50:15.000Z")

    def test_validation_failure_aborts_before_calling_ffmpeg(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_mp4 = root / "bad.mp4"
            fake_mp4.write_bytes(b"mp4")
            start_json = root / "start_time.json"
            start_json.write_text(json.dumps({"creation_time": "2025-05-27T02:50:15.000Z"}), encoding="utf-8")
            out_dir = root / "frames"
            called_ffmpeg = False

            def _fake_run(cmd, **kwargs):
                nonlocal called_ffmpeg
                if "ffprobe" in str(cmd[0]).lower():
                    return MagicMock(
                        returncode=0,
                        stdout=_ffprobe_json_from_probe(_valid_probe(width=1920, height=1080)),
                        stderr="",
                    )
                called_ffmpeg = True
                return MagicMock(returncode=0, stdout="", stderr="")

            with patch("src.video.extract.subprocess.run", side_effect=_fake_run):
                rc = main(["--mp4", str(fake_mp4), "--start-json", str(start_json), "--out", str(out_dir), "--count", "2"])

            self.assertEqual(rc, 2)
            self.assertFalse(called_ffmpeg)
            self.assertFalse((out_dir / "manifest.csv").exists())

    def test_cli_blocks_d_drive_and_handles_per_frame_timeout(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_mp4 = root / "ok.mp4"
            fake_mp4.write_bytes(b"mp4")
            start_json = root / "start_time.json"
            start_json.write_text(json.dumps({"creation_time": "2025-05-27T02:50:15.000Z"}), encoding="utf-8")

            # D 槽輸出直接被拒
            rc_d = main(["--mp4", str(fake_mp4), "--start-json", str(start_json), "--out", r"D:\bad_frames", "--count", "1"])
            self.assertEqual(rc_d, 1)

            # 單張 ffmpeg 逾時回傳 exit code 3
            def _timeout_run(cmd, **kwargs):
                if "ffprobe" in str(cmd[0]).lower():
                    return MagicMock(returncode=0, stdout=_ffprobe_json_from_probe(_valid_probe()), stderr="")
                raise subprocess.TimeoutExpired(cmd=cmd, timeout=60)

            with patch("src.video.extract.subprocess.run", side_effect=_timeout_run):
                rc_to = main(
                    ["--mp4", str(fake_mp4), "--start-json", str(start_json), "--out", str(root / "out"), "--count", "1"]
                )
            self.assertEqual(rc_to, 3)

    def test_override_flags_recorded_in_manifest(self):
        start_dt = parse_utc_timestamp("2025-05-27T02:50:15.000Z")
        specs = build_frame_plan(
            count=2,
            start_dt=start_dt,
            start_iso="2025-05-27T02:50:15.000Z",
            start_source="start_time.json:creation_time",
            validation_overrides="expected_duration_sec=100.0±1.0",
        )
        self.assertEqual(specs[0].validation_overrides, "expected_duration_sec=100.0±1.0")

    # ------------------------------------------------------------------
    # 4. 第四批 Task 1：--frame-numbers-file 模式與既有行為不變驗證
    # ------------------------------------------------------------------
    def test_cli_frame_numbers_file_mutually_exclusive_with_count(self):
        # 同時提供 --count 與 --frame-numbers-file 必須被 argparse 拒絕
        with self.assertRaises(SystemExit) as ctx:
            parse_args(
                [
                    "--mp4",
                    "sample.mp4",
                    "--start-json",
                    "start.json",
                    "--count",
                    "10",
                    "--frame-numbers-file",
                    "frames.txt",
                ]
            )
        self.assertEqual(ctx.exception.code, 2)

        # 不提供 --frame-numbers-file 也不提供 --count 時，預設維持 count=60
        args_default = parse_args(["--mp4", "sample.mp4", "--start-json", "start.json"])
        self.assertEqual(args_default.count, 60)
        self.assertIsNone(args_default.frame_numbers_file)

        # 僅提供 --frame-numbers-file 時，count 為 None
        args_file = parse_args(
            ["--mp4", "sample.mp4", "--start-json", "start.json", "--frame-numbers-file", "frames.txt"]
        )
        self.assertIsNone(args_file.count)
        self.assertEqual(args_file.frame_numbers_file, "frames.txt")

    def test_load_frame_numbers_file_ignores_blank_and_comments(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "frame_numbers.txt"
            p.write_text(
                "\ufeff# 這是註解行\n"
                "\n"
                "  # 帶縮排的註解\n"
                "18934\n"
                "   \n"
                "  19234  \n"
                "19534\n",
                encoding="utf-8",
            )
            nums = load_frame_numbers_file(p)
            self.assertEqual(nums, [18934, 19234, 19534])

            # 只有空行與註解應報錯
            empty_p = Path(tmp) / "empty.txt"
            empty_p.write_text("# only comment\n\n   \n", encoding="utf-8")
            with self.assertRaises(ValueError):
                load_frame_numbers_file(empty_p)

            # 非整數應報錯
            bad_p = Path(tmp) / "bad.txt"
            bad_p.write_text("18934\nnot_an_int\n", encoding="utf-8")
            with self.assertRaises(ValueError):
                load_frame_numbers_file(bad_p)

            # 負數應報錯
            neg_p = Path(tmp) / "neg.txt"
            neg_p.write_text("-1\n", encoding="utf-8")
            with self.assertRaises(ValueError):
                load_frame_numbers_file(neg_p)

    def test_frame_number_18934_exact_offset_and_continuous_seq(self):
        start_dt = parse_utc_timestamp("2025-05-27T02:50:15.000Z")
        expected_offset = Fraction(18934 * 1001, 30000)
        self.assertEqual(compute_frame_offset_sec(18934, 30000, 1001), expected_offset)

        specs = build_frame_plan_from_numbers(
            frame_numbers=[18934, 19234, 35734],
            start_dt=start_dt,
            start_iso="2025-05-27T02:50:15.000Z",
            start_source="start_time.json:creation_time",
        )
        self.assertEqual([s.seq for s in specs], [1, 2, 3])
        self.assertEqual([s.filename for s in specs], ["pano_000001.jpg", "pano_000002.jpg", "pano_000003.jpg"])
        self.assertEqual([s.frame_index for s in specs], [18934, 19234, 35734])
        self.assertAlmostEqual(specs[0].offset_sec, float(expected_offset), places=9)
        # 18934 * 1001 / 30000 = 631.764466... 秒 = 10 分 31.764 秒 -> 03:00:46.764Z
        self.assertEqual(specs[0].utc_iso, "2025-05-27T03:00:46.764Z")

    def test_frame_numbers_file_out_of_range_aborts_before_ffmpeg(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_mp4 = root / "sample.mp4"
            fake_mp4.write_bytes(b"mp4")
            start_json = root / "start_time.json"
            start_json.write_text(json.dumps({"creation_time": "2025-05-27T02:50:15.000Z"}), encoding="utf-8")
            # 總影格數 nb_frames=70363，有效範圍 0..70362；70363 已超出範圍
            fn_file = root / "frames_bad.txt"
            fn_file.write_text("18934\n70363\n", encoding="utf-8")
            out_dir = root / "out_bad"
            called_ffmpeg = False

            def _fake_run(cmd, **kwargs):
                nonlocal called_ffmpeg
                if "ffprobe" in str(cmd[0]).lower():
                    return MagicMock(returncode=0, stdout=_ffprobe_json_from_probe(_valid_probe()), stderr="")
                called_ffmpeg = True
                return MagicMock(returncode=0, stdout="", stderr="")

            with patch("src.video.extract.subprocess.run", side_effect=_fake_run):
                rc = main(
                    [
                        "--mp4",
                        str(fake_mp4),
                        "--start-json",
                        str(start_json),
                        "--out",
                        str(out_dir),
                        "--frame-numbers-file",
                        str(fn_file),
                    ]
                )

            self.assertEqual(rc, 2)
            self.assertFalse(called_ffmpeg)
            self.assertFalse((out_dir / "manifest.csv").exists())

    def test_frame_numbers_file_still_runs_mp4_validation_checks(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_mp4 = root / "bad.mp4"
            fake_mp4.write_bytes(b"mp4")
            start_json = root / "start_time.json"
            start_json.write_text(json.dumps({"creation_time": "2025-05-27T02:50:15.000Z"}), encoding="utf-8")
            fn_file = root / "frames_ok.txt"
            fn_file.write_text("18934\n", encoding="utf-8")
            out_dir = root / "out_bad_mp4"
            called_ffmpeg = False

            def _fake_run(cmd, **kwargs):
                nonlocal called_ffmpeg
                if "ffprobe" in str(cmd[0]).lower():
                    return MagicMock(
                        returncode=0,
                        stdout=_ffprobe_json_from_probe(_valid_probe(timecode="00:00:00:00")),
                        stderr="",
                    )
                called_ffmpeg = True
                return MagicMock(returncode=0, stdout="", stderr="")

            with patch("src.video.extract.subprocess.run", side_effect=_fake_run):
                rc = main(
                    [
                        "--mp4",
                        str(fake_mp4),
                        "--start-json",
                        str(start_json),
                        "--out",
                        str(out_dir),
                        "--frame-numbers-file",
                        str(fn_file),
                    ]
                )

            self.assertEqual(rc, 2)
            self.assertFalse(called_ffmpeg)
            self.assertFalse((out_dir / "manifest.csv").exists())

    def test_frame_numbers_file_end_to_end_and_legacy_mode_unchanged(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_mp4 = root / "sample.mp4"
            fake_mp4.write_bytes(b"mp4")
            start_json = root / "start_time.json"
            start_json.write_text(
                json.dumps(
                    {
                        "source_insv": "VID_20250527_105015_00_005.insv",
                        "creation_time": "2025-05-27T02:50:15.000Z",
                    }
                ),
                encoding="utf-8",
            )
            fn_file = root / "frames_ann.txt"
            fn_file.write_text("# 註解\n\n18934\n19234\n70362\n", encoding="utf-8")
            out_new = root / "out_new"
            out_legacy = root / "out_legacy"
            ffmpeg_cmds_new = []
            ffmpeg_cmds_legacy = []

            def _make_fake_run(collector):
                def _fake_run(cmd, **kwargs):
                    if "ffprobe" in str(cmd[0]).lower():
                        return MagicMock(returncode=0, stdout=_ffprobe_json_from_probe(_valid_probe()), stderr="")
                    collector.append(list(cmd))
                    Path(cmd[-1]).write_bytes(b"\xff\xd8\xff\xe0FAKEJPG")
                    return MagicMock(returncode=0, stdout="", stderr="")
                return _fake_run

            # (A) 新模式：--frame-numbers-file
            with patch("src.video.extract.subprocess.run", side_effect=_make_fake_run(ffmpeg_cmds_new)):
                rc_new = main(
                    [
                        "--mp4",
                        str(fake_mp4),
                        "--start-json",
                        str(start_json),
                        "--out",
                        str(out_new),
                        "--frame-numbers-file",
                        str(fn_file),
                    ]
                )
            self.assertEqual(rc_new, 0)
            self.assertEqual(len(ffmpeg_cmds_new), 3)
            with (out_new / "manifest.csv").open("r", encoding="utf-8") as f:
                rows_new = list(csv.DictReader(f))
            expected_headers = [
                "filename",
                "seq",
                "frame_index",
                "utc_time",
                "offset_sec",
                "start_time_source",
                "start_time_utc",
                "validation_overrides",
            ]
            self.assertEqual(list(rows_new[0].keys()), expected_headers)
            self.assertEqual([r["seq"] for r in rows_new], ["1", "2", "3"])
            self.assertEqual([r["filename"] for r in rows_new], ["pano_000001.jpg", "pano_000002.jpg", "pano_000003.jpg"])
            self.assertEqual([r["frame_index"] for r in rows_new], ["18934", "19234", "70362"])
            self.assertEqual(rows_new[0]["utc_time"], "2025-05-27T03:00:46.764Z")
            self.assertEqual(rows_new[0]["offset_sec"], f"{float(Fraction(18934 * 1001, 30000)):.6f}")

            # (B) 舊模式：不帶 --frame-numbers-file，透過 main() 使用 --count 3，驗證行為與欄位完全不變
            with patch("src.video.extract.subprocess.run", side_effect=_make_fake_run(ffmpeg_cmds_legacy)):
                rc_legacy = main(
                    [
                        "--mp4",
                        str(fake_mp4),
                        "--start-json",
                        str(start_json),
                        "--out",
                        str(out_legacy),
                        "--count",
                        "3",
                    ]
                )
            self.assertEqual(rc_legacy, 0)
            self.assertEqual(len(ffmpeg_cmds_legacy), 3)
            with (out_legacy / "manifest.csv").open("r", encoding="utf-8") as f:
                rows_legacy = list(csv.DictReader(f))
            self.assertEqual(list(rows_legacy[0].keys()), expected_headers)
            self.assertEqual([r["seq"] for r in rows_legacy], ["1", "2", "3"])
            self.assertEqual([r["frame_index"] for r in rows_legacy], ["0", "30", "60"])
            self.assertEqual(rows_legacy[0]["utc_time"], "2025-05-27T02:50:15.000Z")
            self.assertEqual(rows_legacy[1]["utc_time"], "2025-05-27T02:50:16.001Z")
            self.assertEqual(rows_legacy[2]["utc_time"], "2025-05-27T02:50:17.002Z")


class TestExtractResume(unittest.TestCase):
    """抽幀中途續跑：略過簽名相符且有效的影格，其餘一律重抽（全 mock，不讀真實 mp4）"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.mp4 = self.root / "sample.mp4"
        self.mp4.write_bytes(b"mp4")
        self.start_json = self.root / "start_time.json"
        self.start_json.write_text(
            json.dumps({"source_insv": "a.insv", "creation_time": "2025-05-27T02:50:15.000Z",
                        "first_gps_utc": "2025-05-27T02:50:13.999Z", "gps_minus_creation_sec": -1.001}),
            encoding="utf-8",
        )
        self.out = self.root / "frames"

    def run_pipe(self, count=3, fail_on_call=None, **kw):
        """跑一次抽幀；回傳（結果或例外, 各次 ffmpeg 指令）。fail_on_call 指第幾次 ffmpeg 呼叫失敗（從 1 起算）。"""
        cmds = []

        def fake_run(cmd, **kwargs):
            if "ffprobe" in str(cmd[0]).lower():
                return MagicMock(returncode=0, stdout=_ffprobe_json_from_probe(_valid_probe()), stderr="")
            cmds.append(list(cmd))
            if fail_on_call == len(cmds):
                return MagicMock(returncode=1, stdout="", stderr="boom")
            Path(cmd[-1]).write_bytes(b"\xff\xd8\xff\xe0FAKEJPG")
            return MagicMock(returncode=0, stdout="", stderr="")

        with patch("src.video.extract.subprocess.run", side_effect=fake_run):
            try:
                res = run_extract_pipeline(self.mp4, self.start_json, self.out, count=count, **kw)
            except RuntimeError as exc:
                return exc, cmds
        return res, cmds

    def test_rerun_after_complete_run_skips_every_frame(self):
        self.run_pipe()
        res, cmds = self.run_pipe()
        self.assertEqual(cmds, [])
        self.assertEqual((res["count"], res["skipped_count"], res["extracted_count"]), (3, 3, 0))
        self.assertEqual(len(res["file_sizes_bytes"]), 3)
        self.assertEqual(res["per_frame_elapsed_sec"], [])
        self.assertTrue((self.out / "manifest.csv").is_file())  # 全部略過時仍要產出清單

    def test_interrupted_run_only_extracts_the_remaining_frames(self):
        err, first_cmds = self.run_pipe(fail_on_call=3)
        self.assertIsInstance(err, RuntimeError)
        self.assertEqual(len(first_cmds), 3)
        self.assertEqual(sorted(p.name for p in self.out.glob("pano_*.jpg")), ["pano_000001.jpg", "pano_000002.jpg"])

        res, cmds = self.run_pipe()
        self.assertEqual(len(cmds), 1)
        self.assertEqual(Path(cmds[0][-1]).name, ".partial_pano_000003.jpg")
        self.assertEqual((res["skipped_count"], res["extracted_count"]), (2, 1))
        self.assertEqual(len(list(self.out.glob("pano_*.jpg"))), 3)

    def test_failed_frame_leaves_no_partial_or_final_file(self):
        self.run_pipe(fail_on_call=1)
        self.assertEqual(list(self.out.glob("*.jpg")), [])
        self.assertEqual(list(self.out.glob(".partial_*")), [])

    def test_ffmpeg_writes_to_partial_name_then_renames(self):
        _, cmds = self.run_pipe(count=1)
        self.assertTrue(Path(cmds[0][-1]).name.startswith(".partial_"))
        self.assertTrue(cmds[0][-1].endswith(".jpg"))  # ffmpeg 靠副檔名判斷輸出格式
        self.assertTrue((self.out / "pano_000001.jpg").is_file())
        self.assertEqual(list(self.out.glob(".partial_*")), [])

    def test_stale_partial_files_are_removed_at_start(self):
        self.out.mkdir()
        stale = self.out / ".partial_pano_000002.jpg"
        stale.write_bytes(b"half")
        self.run_pipe()
        self.assertFalse(stale.exists())

    def test_zero_byte_or_non_jpeg_frame_is_extracted_again(self):
        self.run_pipe()
        (self.out / "pano_000001.jpg").write_bytes(b"")
        (self.out / "pano_000002.jpg").write_bytes(b"not a jpeg")
        res, cmds = self.run_pipe()
        self.assertEqual(sorted(Path(c[-1]).name for c in cmds), [".partial_pano_000001.jpg", ".partial_pano_000002.jpg"])
        self.assertEqual(res["skipped_count"], 1)

    def test_missing_file_is_extracted_again_even_if_logged(self):
        self.run_pipe()
        (self.out / "pano_000002.jpg").unlink()
        res, cmds = self.run_pipe()
        self.assertEqual(len(cmds), 1)
        self.assertEqual(res["extracted_count"], 1)

    def test_changed_video_invalidates_all_frames(self):
        self.run_pipe()
        self.mp4.write_bytes(b"a different video")  # 大小改變，影片身分不同
        res, cmds = self.run_pipe()
        self.assertEqual(len(cmds), 3)
        self.assertEqual(res["skipped_count"], 0)

    def test_changed_interval_does_not_reuse_frames_at_other_offsets(self):
        self.run_pipe(interval_sec=1.0)
        res, cmds = self.run_pipe(interval_sec=2.0)  # 第 2、3 張的偏移不同，第 1 張（偏移 0）相同
        self.assertEqual(res["skipped_count"], 1)
        self.assertEqual(len(cmds), 2)

    def test_force_ignores_existing_frames_and_rewrites_the_log(self):
        self.run_pipe()
        res, cmds = self.run_pipe(resume=False)
        self.assertEqual(len(cmds), 3)
        self.assertEqual(res["skipped_count"], 0)
        lines = (self.out / ".extract_done.jsonl").read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), 3)  # 舊紀錄已清除，只剩這次的 3 筆
        _, cmds2 = self.run_pipe()
        self.assertEqual(cmds2, [])  # 之後仍可續跑

    def test_truncated_last_log_line_is_ignored(self):
        self.run_pipe()
        log = self.out / ".extract_done.jsonl"
        log.write_text(log.read_text(encoding="utf-8") + '{"file": "pano_0000', encoding="utf-8")
        res, cmds = self.run_pipe()
        self.assertEqual(cmds, [])
        self.assertEqual(res["skipped_count"], 3)

    def test_two_segments_in_one_folder_resume_independently(self):
        self.run_pipe(count=2, seq_start=1)
        self.run_pipe(count=2, seq_start=10)
        res, cmds = self.run_pipe(count=2, seq_start=1)
        self.assertEqual((cmds, res["skipped_count"]), ([], 2))
        res, cmds = self.run_pipe(count=2, seq_start=10)
        self.assertEqual((cmds, res["skipped_count"]), ([], 2))

    def test_resumed_output_matches_uninterrupted_output(self):
        """中斷再續跑的清單與影格內容，必須和一次跑完完全一致。"""
        self.run_pipe(fail_on_call=2)
        self.run_pipe()
        resumed = (self.out / "manifest.csv").read_text(encoding="utf-8")
        resumed_files = {p.name: p.read_bytes() for p in self.out.glob("pano_*.jpg")}

        self.out = self.root / "frames_clean"
        self.run_pipe()
        self.assertEqual((self.out / "manifest.csv").read_text(encoding="utf-8"), resumed)
        self.assertEqual({p.name: p.read_bytes() for p in self.out.glob("pano_*.jpg")}, resumed_files)

    def test_resuming_a_complete_run_does_not_stat_every_frame(self):
        """續跑一個已完成的 100 張：影片身分只量一次、影格大小來自單次 scandir，不逐張 stat（掛載資料夾上每次約 6 毫秒）。"""
        self.run_pipe(count=100)
        stats = []
        real_stat = Path.stat

        def counting(path, *args, **kwargs):
            stats.append(path.name)
            return real_stat(path, *args, **kwargs)

        with patch.object(Path, "stat", counting):
            res, cmds = self.run_pipe(count=100)
        self.assertEqual((cmds, res["skipped_count"], res["extracted_count"]), ([], 100, 0))
        self.assertEqual(len(res["file_sizes_bytes"]), 100)
        self.assertLess(len(stats), 20, f"stat 次數 {len(stats)}，不應隨影格數成長")

    def test_cli_force_flag_and_resume_message(self):
        argv = ["--mp4", str(self.mp4), "--start-json", str(self.start_json), "--out", str(self.out), "--count", "2"]
        self.assertFalse(parse_args(argv).force)
        self.assertTrue(parse_args(argv + ["--force"]).force)

        def fake_run(cmd, **kwargs):
            if "ffprobe" in str(cmd[0]).lower():
                return MagicMock(returncode=0, stdout=_ffprobe_json_from_probe(_valid_probe()), stderr="")
            Path(cmd[-1]).write_bytes(b"\xff\xd8\xff\xe0FAKEJPG")
            return MagicMock(returncode=0, stdout="", stderr="")

        import contextlib
        import io
        with patch("src.video.extract.subprocess.run", side_effect=fake_run):
            self.assertEqual(main(argv), 0)
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                self.assertEqual(main(argv), 0)  # 全部略過：不能因為沒有耗時資料而當掉
        self.assertIn("續跑：略過已完成的 2 張，本次新抽 0 張", buf.getvalue())


if __name__ == "__main__":
    unittest.main()
