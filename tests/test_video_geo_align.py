"""
360 影格位置內插與方位角計算單元測試（第二批 Task 1 / P3，全 mock 與小型合成資料）

涵蓋完成條件：
1. 線性內插（已知兩點中點）
2. 影格時間落在軌跡範圍外中止報錯（不得外插）
3. 方位角計算：正北（0°）、正東（90°）、跨 0°/360° 情況
4. 方位角偏移與正規化（含負偏移與超過 360°）
5. 停車低速沿用（中途低速沿用前值、開頭低速沿用後值、全段低速輸出空值）
6. 軌跡邊界不足 W 秒時視窗縮短
7. VIDEO_PREP_HEADING_MIN_SPEED_KMH 設定預設值與覆蓋
8. 方向驗證素材 ffmpeg 濾鏡參數與禁止輸出至 D 槽／repo 內
"""

import csv
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from src.config.settings import Settings
from src.video.geo_align import (
    ManifestFrame,
    OutOfTrackRangeError,
    TrackSample,
    align_frames_to_track,
    analyze_geo_alignment,
    circular_diff_deg,
    compute_bearing_deg,
    interpolate_angle_deg,
    interpolate_track_at,
    main,
    normalize_heading_deg,
    run_geo_align_pipeline,
)
from src.video.telemetry import parse_utc_timestamp


def _track_pt(
    iso: str,
    lat: float,
    lon: float,
    alt: float = 10.0,
    spd: float = 20.0,
    hdg: float = 0.0,
) -> TrackSample:
    dt = parse_utc_timestamp(iso)
    return TrackSample(
        utc_dt=dt,
        ts=dt.timestamp(),
        lat=lat,
        lon=lon,
        altitude_m=alt,
        speed_kmh=spd,
        heading_deg=hdg,
    )


def _frame_pt(seq: int, iso: str) -> ManifestFrame:
    dt = parse_utc_timestamp(iso)
    return ManifestFrame(
        filename=f"pano_{seq:06d}.jpg",
        seq=seq,
        utc_dt=dt,
        utc_iso=iso,
        ts=dt.timestamp(),
    )


class TestVideoGeoAlign(unittest.TestCase):
    """第二批 Task 1（P3）geo_align.py 單元測試"""

    def test_settings_has_heading_min_speed_default(self):
        self.assertTrue(hasattr(Settings, "VIDEO_PREP_HEADING_MIN_SPEED_KMH"))
        self.assertIsInstance(Settings.VIDEO_PREP_HEADING_MIN_SPEED_KMH, float)
        self.assertEqual(Settings.VIDEO_PREP_HEADING_MIN_SPEED_KMH, 2.0)

    def test_linear_interpolation_midpoint(self):
        track = [
            _track_pt("2025-05-27T02:50:10.000Z", 25.0000, 121.5000, alt=10.0, spd=20.0, hdg=350.0),
            _track_pt("2025-05-27T02:50:20.000Z", 25.0020, 121.5040, alt=20.0, spd=40.0, hdg=10.0),
        ]
        ts_list = [p.ts for p in track]
        mid_ts = parse_utc_timestamp("2025-05-27T02:50:15.000Z").timestamp()
        lat, lon, alt, spd, trk_h = interpolate_track_at(track, ts_list, mid_ts)

        self.assertAlmostEqual(lat, 25.0010, places=7)
        self.assertAlmostEqual(lon, 121.5020, places=7)
        self.assertAlmostEqual(alt, 15.0, places=6)
        self.assertAlmostEqual(spd, 30.0, places=6)
        # 350° 與 10° 的圓周中點應為 0°（不是 180°）
        self.assertAlmostEqual(trk_h, 0.0, places=6)

    def test_out_of_track_range_aborts_without_extrapolation(self):
        track = [
            _track_pt("2025-05-27T02:50:10.000Z", 25.0, 121.5),
            _track_pt("2025-05-27T02:50:20.000Z", 25.001, 121.5),
        ]
        ts_list = [p.ts for p in track]
        with self.assertRaises(OutOfTrackRangeError):
            interpolate_track_at(track, ts_list, parse_utc_timestamp("2025-05-27T02:50:09.999Z").timestamp())
        with self.assertRaises(OutOfTrackRangeError):
            interpolate_track_at(track, ts_list, parse_utc_timestamp("2025-05-27T02:50:20.001Z").timestamp())

    def test_bearing_north_east_and_wraparound(self):
        # 正北：緯度增加、經度不變 -> 0°
        b_north = compute_bearing_deg(25.0, 121.5, 25.001, 121.5)
        self.assertIsNotNone(b_north)
        self.assertAlmostEqual(b_north, 0.0, places=3)

        # 正東：緯度不變、經度增加 -> 約 90°
        b_east = compute_bearing_deg(25.0, 121.5, 25.0, 121.501)
        self.assertIsNotNone(b_east)
        self.assertAlmostEqual(b_east, 90.0, places=2)

        # 跨 0°/360° 圓周差與內插
        self.assertAlmostEqual(circular_diff_deg(359.0, 1.0), 2.0, places=6)
        self.assertAlmostEqual(circular_diff_deg(1.0, 359.0), 2.0, places=6)
        self.assertAlmostEqual(interpolate_angle_deg(355.0, 5.0, 0.5), 0.0, places=6)

        # 略偏西的北行（約 359°）加 +2° 偏移後跨 360° 正規化到 ~1°
        self.assertAlmostEqual(normalize_heading_deg(359.0 + 2.0), 1.0, places=6)
        self.assertAlmostEqual(normalize_heading_deg(1.0 - 3.0), 358.0, places=6)

    def test_heading_offset_and_window_shrink_at_boundaries(self):
        # 軌跡只從 t=0 到 t=4（總長 4 秒，小於雙邊 ±3 秒視窗），向正東移動
        track = [
            _track_pt("2025-05-27T02:50:00.000Z", 25.0, 121.5000, spd=30.0),
            _track_pt("2025-05-27T02:50:02.000Z", 25.0, 121.5002, spd=30.0),
            _track_pt("2025-05-27T02:50:04.000Z", 25.0, 121.5004, spd=30.0),
        ]
        # 影格正好落在開頭邊界 t=0 與結尾邊界 t=4，視窗自動縮到邊界仍可算出正東 + offset
        frames = [
            _frame_pt(1, "2025-05-27T02:50:00.000Z"),
            _frame_pt(2, "2025-05-27T02:50:04.000Z"),
        ]
        rows = align_frames_to_track(
            track=track,
            frames=frames,
            heading_window_sec=3.0,
            heading_offset_deg=280.0,  # 90 + 280 = 370 -> 10°
            min_speed_kmh=2.0,
        )
        self.assertEqual(rows[0].heading_source, "computed")
        self.assertEqual(rows[1].heading_source, "computed")
        self.assertAlmostEqual(rows[0].heading_deg, 10.0, places=1)
        self.assertAlmostEqual(rows[1].heading_deg, 10.0, places=1)

    def test_low_speed_hold_start_middle_and_all_stationary(self):
        # 0s~1s 低速（停車），2s~3s 往正北行駛，4s 再次停車
        track = [
            _track_pt("2025-05-27T02:50:00.000Z", 25.0000, 121.5, spd=0.5),
            _track_pt("2025-05-27T02:50:01.000Z", 25.0000, 121.5, spd=0.5),
            _track_pt("2025-05-27T02:50:02.000Z", 25.0002, 121.5, spd=20.0),
            _track_pt("2025-05-27T02:50:03.000Z", 25.0004, 121.5, spd=20.0),
            _track_pt("2025-05-27T02:50:04.000Z", 25.0004, 121.5, spd=0.2),
        ]
        frames = [
            _frame_pt(1, "2025-05-27T02:50:00.000Z"),  # 開頭低速 -> 沿用後值
            _frame_pt(2, "2025-05-27T02:50:02.500Z"),  # 行駛中 -> computed (~0°)
            _frame_pt(3, "2025-05-27T02:50:04.000Z"),  # 結尾低速 -> 沿用前值
        ]
        rows = align_frames_to_track(track, frames, heading_window_sec=1.0, heading_offset_deg=0.0, min_speed_kmh=2.0)
        self.assertEqual(rows[0].heading_source, "held")
        self.assertEqual(rows[1].heading_source, "computed")
        self.assertEqual(rows[2].heading_source, "held")
        self.assertAlmostEqual(rows[1].heading_deg, 0.0, places=2)
        self.assertEqual(rows[0].heading_deg, rows[1].heading_deg)
        self.assertEqual(rows[2].heading_deg, rows[1].heading_deg)

        # 全段皆低速 -> 全部輸出空值並在統計標示 all_low_speed=True
        slow_track = [
            _track_pt("2025-05-27T02:50:00.000Z", 25.0, 121.5, spd=0.1),
            _track_pt("2025-05-27T02:50:05.000Z", 25.0, 121.5, spd=0.2),
        ]
        slow_rows = align_frames_to_track(
            slow_track,
            [_frame_pt(1, "2025-05-27T02:50:01.000Z"), _frame_pt(2, "2025-05-27T02:50:04.000Z")],
            heading_window_sec=3.0,
            heading_offset_deg=0.0,
            min_speed_kmh=2.0,
        )
        self.assertIsNone(slow_rows[0].heading_deg)
        self.assertEqual(slow_rows[0].heading_source, "")
        stats = analyze_geo_alignment(slow_rows)
        self.assertTrue(stats["all_low_speed"])

    def test_end_to_end_pipeline_outputs_csv_report_and_direction_check(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            frames_dir = root / "frames"
            frames_dir.mkdir()
            out_dir = root / "geo"

            # 合成 12 秒軌跡（往正北加速移動）
            track_csv = root / "track.csv"
            with track_csv.open("w", encoding="utf-8", newline="") as f:
                w = csv.writer(f)
                w.writerow(["utc_time", "latitude", "longitude", "altitude_m", "speed_kmh", "heading_deg", "source_file"])
                for sec in range(13):
                    w.writerow([f"2025-05-27T02:50:{sec:02d}.000Z", f"{25.0 + sec * 0.0001:.8f}", "121.50000000", "15.0", f"{15.0 + sec:.1f}", "0.0", "005.insv"])

            manifest_csv = frames_dir / "manifest.csv"
            with manifest_csv.open("w", encoding="utf-8", newline="") as f:
                w = csv.writer(f)
                w.writerow(["filename", "seq", "frame_index", "utc_time", "offset_sec", "start_time_source", "start_time_utc", "validation_overrides"])
                for idx in range(1, 13):
                    fn = f"pano_{idx:06d}.jpg"
                    (frames_dir / fn).write_bytes(b"\xff\xd8\xff\xe0SRC")
                    w.writerow([fn, idx, (idx - 1) * 30, f"2025-05-27T02:50:{idx - 1:02d}.500Z", f"{idx - 1}.000000", "src", "2025-05-27T02:50:00.000Z", ""])

            vf_calls = []

            def _fake_ffmpeg(cmd, **kwargs):
                vf_calls.append(cmd[cmd.index("-vf") + 1])
                Path(cmd[-1]).write_bytes(b"\xff\xd8\xff\xe0OUT")
                return MagicMock(returncode=0, stdout="", stderr="")

            with patch("src.video.geo_align.subprocess.run", side_effect=_fake_ffmpeg):
                res = run_geo_align_pipeline(track_path=track_csv, manifest_path=manifest_csv, out_dir=out_dir)

            self.assertTrue((out_dir / "geo.csv").is_file())
            self.assertTrue((out_dir / "geo_report.md").is_file())
            self.assertEqual(len(res["pairs"]), 3)
            # 3 組 × 2 影格 × 2 (front + full) = 12 次 ffmpeg 呼叫
            self.assertEqual(len(vf_calls), 12)
            self.assertEqual(vf_calls.count("crop=iw/4:ih:iw*3/8:0"), 6)
            self.assertEqual(vf_calls.count("scale=1920:960"), 6)

            with (out_dir / "geo.csv").open("r", encoding="utf-8") as f:
                rows = list(csv.DictReader(f))
            self.assertEqual(len(rows), 12)
            self.assertEqual(
                list(rows[0].keys()),
                ["filename", "seq", "utc_time", "lat", "lon", "altitude_m", "speed_kmh", "heading_deg", "heading_source"],
            )

    def test_cli_blocks_d_drive_output(self):
        rc = main(["--track", "a.csv", "--manifest", "b.csv", "--out", r"D:\bad_geo"])
        self.assertEqual(rc, 1)


if __name__ == "__main__":
    unittest.main()
