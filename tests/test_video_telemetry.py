"""
360 影片內嵌 GPS 讀取模組單元測試（Task 2 / P1，全 mock）

涵蓋：
1. 模擬 003.insv 風格之 exiftool 輸出（含重複 GPS 時間、IMU 筆數與截斷警告）
2. 時間去重、track.csv / track_report.md / start_time.json 產出與起點不校正驗證
3. 品質檢查：時間倒退、>2 秒空洞、>150 km/h 跳點、005/006 銜接與不銜接
4. GPX 解析與時間對齊比對（僅比對不改變軌跡）
5. 安全限制（禁止寫入 D 槽或 repo 內）與 exiftool 逾時中止
"""

import csv
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from src.config.settings import Settings
from src.video.telemetry import (
    GpsPoint,
    InsvTelemetry,
    analyze_track_quality,
    compare_with_gpx,
    deduplicate_gps_points,
    main,
    parse_exiftool_output,
    parse_gpx_file,
    parse_utc_timestamp,
    run_telemetry_pipeline,
    validate_output_dir,
)

# 模擬 VID_20250527_094651_00_003.insv 的 exiftool -ee -n -G3 -s 輸出格式
_MOCK_003_EXIFTOOL_STDOUT = """\
[Doc21173]      GPSDateTime                     : 2025:05:27 02:46:49.998Z
[Doc21174]      GPSDateTime                     : 2025:05:27 02:46:49.998Z
[Doc21175]      GPSDateTime                     : 2025:05:27 02:46:50.998Z
[Doc21176]      GPSDateTime                     : 2025:05:27 02:46:50.998Z
[Doc21177]      GPSDateTime                     : 2025:05:27 02:46:51.998Z
[Doc21173]      GPSLatitude                     : 25.03330630
[Doc21174]      GPSLatitude                     : 25.03330630
[Doc21175]      GPSLatitude                     : 25.03332754
[Doc21176]      GPSLatitude                     : 25.03332754
[Doc21177]      GPSLatitude                     : 25.03334267
[Doc21173]      GPSLongitude                    : 121.50461710
[Doc21174]      GPSLongitude                    : 121.50461710
[Doc21175]      GPSLongitude                    : 121.50456192
[Doc21176]      GPSLongitude                    : 121.50456192
[Doc21177]      GPSLongitude                    : 121.50450103
[Doc21173]      GPSAltitude                     : 14.7021
[Doc21174]      GPSAltitude                     : 14.7021
[Doc21175]      GPSAltitude                     : 14.4945
[Doc21176]      GPSAltitude                     : 14.4945
[Doc21177]      GPSAltitude                     : 14.2384
[Doc21173]      GPSSpeed                        : 26.2735
[Doc21174]      GPSSpeed                        : 26.2735
[Doc21175]      GPSSpeed                        : 21.3651
[Doc21176]      GPSSpeed                        : 21.3651
[Doc21177]      GPSSpeed                        : 19.3328
[Doc21173]      GPSTrack                        : 291.7007
[Doc21174]      GPSTrack                        : 291.7007
[Doc21175]      GPSTrack                        : 291.7007
[Doc21176]      GPSTrack                        : 291.7007
[Doc21177]      GPSTrack                        : 289.6346
[Doc1]          AngularVelocity                 : 0.056 -0.054 -0.148
[Doc2]          AngularVelocity                 : 0.012 -0.020 -0.110
[Doc1]          Accelerometer                   : -1.171 0.813 -0.076
[Doc2]          Accelerometer                   : -1.120 0.800 -0.080
[Main]          Warning                         : [Minor] Insta360 accelerometer data is huge. Processing only the first 20000 records
"""

_MOCK_003_FFPROBE_JSON = json.dumps(
    {
        "format": {
            "duration": "23.390033",
            "tags": {"creation_time": "2025-05-27T02:46:49.000000Z"},
        }
    }
)

_MOCK_GPX_XML = """\
<?xml version="1.0" encoding="UTF-8"?>
<gpx creator="Insta360 Studio" version="1.1" xmlns="http://www.topografix.com/GPX/1/1">
  <trk><trkseg>
    <trkpt lat="25.03330630" lon="121.50461710"><ele>14.70</ele><time>2025-05-27T02:46:50Z</time></trkpt>
    <trkpt lat="25.03332754" lon="121.50456192"><ele>14.49</ele><time>2025-05-27T02:46:51Z</time></trkpt>
    <trkpt lat="25.03334267" lon="121.50450103"><ele>14.24</ele><time>2025-05-27T02:46:52Z</time></trkpt>
  </trkseg></trk>
</gpx>
"""


def _make_pt(iso: str, lat: float, lon: float, src: str = "a.insv") -> GpsPoint:
    dt = parse_utc_timestamp(iso)
    return GpsPoint(
        utc_dt=dt,
        utc_iso=iso,
        lat=lat,
        lon=lon,
        altitude_m=15.0,
        speed_kmh=20.0,
        heading_deg=90.0,
        source_file=src,
    )


class TestVideoTelemetry(unittest.TestCase):
    """Task 2（P1）telemetry.py 單元測試"""

    def test_parse_and_deduplicate_mock_003_output(self):
        raw_pts, ang_cnt, acc_cnt, warns = parse_exiftool_output(
            _MOCK_003_EXIFTOOL_STDOUT, source_file="VID_20250527_094651_00_003.insv"
        )
        self.assertEqual(len(raw_pts), 5)
        self.assertEqual(ang_cnt, 2)
        self.assertEqual(acc_cnt, 2)
        self.assertEqual(len(warns), 1)
        self.assertIn("20000", warns[0])

        dedup = deduplicate_gps_points(raw_pts)
        self.assertEqual(len(dedup), 3)
        self.assertEqual(
            [p.utc_iso for p in dedup],
            [
                "2025-05-27T02:46:49.998Z",
                "2025-05-27T02:46:50.998Z",
                "2025-05-27T02:46:51.998Z",
            ],
        )

    def test_end_to_end_pipeline_mock_003_outputs_and_no_calibration(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_insv = root / "VID_20250527_094651_00_003.insv"
            fake_insv.write_bytes(b"fake")
            fake_gpx = root / "sample.gpx"
            fake_gpx.write_text(_MOCK_GPX_XML, encoding="utf-8")
            out_dir = root / "out"

            def _fake_run(cmd, **kwargs):
                exe = str(cmd[0]).lower()
                if "ffprobe" in exe:
                    return MagicMock(returncode=0, stdout=_MOCK_003_FFPROBE_JSON, stderr="")
                return MagicMock(returncode=0, stdout=_MOCK_003_EXIFTOOL_STDOUT, stderr="")

            with patch("src.video.telemetry.subprocess.run", side_effect=_fake_run):
                res = run_telemetry_pipeline(
                    insv_paths=[fake_insv],
                    out_dir=out_dir,
                    gpx_path=fake_gpx,
                )

            # 檢查三個檔案皆產出
            self.assertTrue((out_dir / "track.csv").is_file())
            self.assertTrue((out_dir / "track_report.md").is_file())
            self.assertTrue((out_dir / "start_time.json").is_file())

            # 檢查 track.csv 筆數與欄位
            with (out_dir / "track.csv").open("r", encoding="utf-8") as f:
                rows = list(csv.DictReader(f))
            self.assertEqual(len(rows), 3)
            self.assertEqual(rows[0]["utc_time"], "2025-05-27T02:46:49.998Z")
            self.assertAlmostEqual(float(rows[0]["latitude"]), 25.03330630, places=6)

            # 檢查 start_time.json：不自行校正起點，只回報差值 0.998 秒
            start_data = json.loads((out_dir / "start_time.json").read_text(encoding="utf-8"))
            self.assertEqual(start_data["creation_time"], "2025-05-27T02:46:49.000Z")
            self.assertEqual(start_data["first_gps_utc"], "2025-05-27T02:46:49.998Z")
            self.assertAlmostEqual(start_data["gps_minus_creation_sec"], 0.998, places=6)
            self.assertIs(start_data["calibration_applied"], False)

            # 檢查 GPX 比對（時間差約 -0.002 秒、距離差 0 公尺）
            self.assertEqual(res["gpx_stats"]["matched_count"], 3)
            self.assertAlmostEqual(res["gpx_stats"]["mean_dist_m"], 0.0, places=3)
            self.assertAlmostEqual(res["gpx_stats"]["time_offset_sec_mean"], -0.002, places=3)

            # 檢查報告包含關鍵資訊
            report_text = (out_dir / "track_report.md").read_text(encoding="utf-8")
            self.assertIn("AngularVelocity", report_text)
            self.assertIn("Accelerometer", report_text)
            self.assertIn("gps_minus_creation_sec", report_text)
            self.assertIn("外部 GPX 比對", report_text)

    def test_quality_checks_detect_regression_gap_jump_and_discontinuity(self):
        p1 = _make_pt("2025-05-27T02:50:15.000Z", 25.0330, 121.5050, "005.insv")
        p2 = _make_pt("2025-05-27T02:50:16.000Z", 25.0331, 121.5050, "005.insv")
        # 倒退
        p3 = _make_pt("2025-05-27T02:50:15.500Z", 25.0332, 121.5050, "005.insv")
        # 空洞 (4.5s) 且跳點 (移動約 1100 公尺 -> > 800 km/h)
        p4 = _make_pt("2025-05-27T02:50:20.000Z", 25.0430, 121.5050, "005.insv")
        # 跨檔不銜接 (隔 10 秒)
        p5 = _make_pt("2025-05-27T02:50:30.000Z", 25.0431, 121.5050, "006.insv")

        f1 = InsvTelemetry(Path("005.insv"), None, None, 10.0, 4, [p1, p2, p3, p4], 0, 0, [], 1.0)
        f2 = InsvTelemetry(Path("006.insv"), None, None, 10.0, 1, [p5], 0, 0, [], 1.0)

        q = analyze_track_quality([p1, p2, p3, p4, p5], [f1, f2])
        self.assertFalse(q["is_strictly_monotonic"])
        self.assertEqual(q["regression_count"], 1)
        self.assertEqual(q["gap_count"], 2)  # p3->p4 (4.5s) 與 p4->p5 (10.0s)
        self.assertEqual(q["jump_count"], 1)  # p3->p4 跳點
        self.assertEqual(len(q["transitions"]), 1)
        self.assertFalse(q["transitions"][0]["contiguous"])
        self.assertAlmostEqual(q["transitions"][0]["dt_sec"], 10.0, places=3)

    def test_contiguous_transition_between_005_and_006(self):
        p_end_005 = _make_pt("2025-05-27T03:20:14.998Z", 25.02000, 121.52000, "005.insv")
        p_beg_006 = _make_pt("2025-05-27T03:20:15.998Z", 25.02005, 121.52000, "006.insv")
        f1 = InsvTelemetry(Path("005.insv"), None, None, 1799.15, 1, [p_end_005], 0, 0, [], 1.0)
        f2 = InsvTelemetry(Path("006.insv"), None, None, 548.61, 1, [p_beg_006], 0, 0, [], 1.0)

        q = analyze_track_quality([p_end_005, p_beg_006], [f1, f2])
        self.assertTrue(q["is_strictly_monotonic"])
        self.assertEqual(q["gap_count"], 0)
        self.assertTrue(q["transitions"][0]["contiguous"])
        self.assertAlmostEqual(q["transitions"][0]["dt_sec"], 1.0, places=3)

    def test_gpx_parser_and_comparison(self):
        with tempfile.TemporaryDirectory() as tmp:
            gpx_path = Path(tmp) / "test.gpx"
            gpx_path.write_text(_MOCK_GPX_XML, encoding="utf-8")
            gpx_pts = parse_gpx_file(gpx_path)
            self.assertEqual(len(gpx_pts), 3)

            gps_pts = [
                _make_pt("2025-05-27T02:46:50.000Z", 25.03330630, 121.50461710),
                _make_pt("2025-05-27T02:46:51.000Z", 25.03332754, 121.50456192),
            ]
            stats = compare_with_gpx(gps_pts, gpx_pts)
            self.assertEqual(stats["matched_count"], 2)
            self.assertAlmostEqual(stats["mean_dist_m"], 0.0, places=3)

    def test_validate_output_dir_blocks_repo_and_d_drive(self):
        repo_sub = Path(__file__).resolve().parent.parent / "output" / "bad"
        with self.assertRaises(ValueError):
            validate_output_dir(repo_sub)
        with self.assertRaises(ValueError):
            validate_output_dir(Path(r"D:\tmp_pano_bad"))

    def test_cli_returns_timeout_exit_code_on_exiftool_timeout(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_insv = root / "a.insv"
            fake_insv.write_bytes(b"x")
            out_dir = root / "out"

            def _fake_run(cmd, **kwargs):
                if "ffprobe" in str(cmd[0]).lower():
                    return MagicMock(returncode=0, stdout=_MOCK_003_FFPROBE_JSON, stderr="")
                raise subprocess.TimeoutExpired(cmd=cmd, timeout=900)

            with patch.object(Settings, "VIDEO_PREP_OUTPUT_DIR", str(out_dir)), patch(
                "src.video.telemetry.subprocess.run", side_effect=_fake_run
            ):
                rc = main(["--insv", str(fake_insv)])
            self.assertEqual(rc, 3)


if __name__ == "__main__":
    unittest.main()
