"""
360 全景靜止影格篩選模組單元測試（第四批 Task 2，全合成資料，不讀 38 GB mp4）

涵蓋完成條件要求：
1. Settings.VIDEO_PREP_MIN_MOVE_M 預設 2.0
2. 全程靜止只保留第一張
3. 等速移動全保留
4. 閾值邊界（剛好等於 min_move_m 保留；略小於 min_move_m 跳過；與上一張保留影格累積距離達標保留）
5. 軌跡範圍外中止（起點早於軌跡、max_seconds 超出軌跡尾端），絕不外插
6. 輸出影格編號檔可直接餵給 Task 1 的 load_frame_numbers_file；禁止輸出到 D 槽
"""

import csv
import datetime
import json
import math
import tempfile
import unittest
from pathlib import Path
from typing import List, Tuple

from src.config.settings import Settings
from src.video.extract import compute_frame_utc, load_frame_numbers_file
from src.video.geo_align import OutOfTrackRangeError, TrackSample
from src.video.select_frames import main, run_select_frames_pipeline, select_moving_frames
from src.video.telemetry import format_utc_ms, haversine_m, parse_utc_timestamp


def _meters_to_dlat(meters: float) -> float:
    """依地球半徑 6,371,000 m 將向北位移公尺轉為緯度差（度）。"""
    return math.degrees(meters / 6371000.0)


def _make_track(
    start_iso: str,
    points: List[Tuple[float, float, float]],
) -> List[TrackSample]:
    """由 `(dt_sec, lat, lon)` 清單建構合成 TrackSample 列表。"""
    base = parse_utc_timestamp(start_iso)
    out: List[TrackSample] = []
    for dt_sec, lat, lon in points:
        dt = base + datetime.timedelta(seconds=dt_sec)
        out.append(
            TrackSample(
                utc_dt=dt,
                ts=dt.timestamp(),
                lat=lat,
                lon=lon,
                altitude_m=15.0,
                speed_kmh=0.0,
                heading_deg=0.0,
            )
        )
    return out


def _write_track_csv(path: Path, samples: List[TrackSample]) -> None:
    with path.open("w", encoding="utf-8", newline="") as f:
        w = csv.writer(f)
        w.writerow(["utc_time", "latitude", "longitude", "altitude_m", "speed_kmh", "heading_deg", "source_file"])
        for s in samples:
            w.writerow(
                [
                    format_utc_ms(s.utc_dt),
                    f"{s.lat:.8f}",
                    f"{s.lon:.8f}",
                    "15.0",
                    "0.0",
                    "0.0",
                    "synthetic.insv",
                ]
            )


class TestVideoSelectFrames(unittest.TestCase):
    """第四批 Task 2：select_frames.py 單元測試"""

    def test_settings_default_min_move_m(self):
        self.assertIsInstance(Settings.VIDEO_PREP_MIN_MOVE_M, float)
        self.assertAlmostEqual(Settings.VIDEO_PREP_MIN_MOVE_M, 2.0, places=9)

    def test_all_stationary_keeps_only_first_frame(self):
        start_iso = "2025-05-27T02:50:15.000Z"
        start_dt = parse_utc_timestamp(start_iso)
        # 軌跡涵蓋 -1s ~ +10s，位置全程不動
        track = _make_track(start_iso, [(t, 25.0335, 121.5051) for t in range(-1, 11)])

        res = select_moving_frames(
            track=track,
            start_dt=start_dt,
            interval_sec=1.0,
            min_move_m=2.0,
        )
        # k=0..9 共 10 個候選（k=10 偏移 10.01s > 10.0s）
        self.assertEqual(len(res.candidates), 10)
        self.assertEqual(len(res.kept), 1)
        self.assertEqual(res.kept[0].frame_index, 0)
        self.assertEqual(res.skipped_count, 9)
        self.assertAlmostEqual(res.skip_ratio, 0.9, places=6)
        self.assertIsNone(res.distance_min_m)
        self.assertIsNone(res.distance_median_m)
        self.assertIsNone(res.distance_max_m)
        self.assertIsNotNone(res.longest_skip_run)
        self.assertEqual(res.longest_skip_run.count, 9)
        self.assertAlmostEqual(res.longest_skip_run.duration_sec, 9.009, places=3)

    def test_constant_velocity_keeps_all_frames(self):
        start_iso = "2025-05-27T02:50:15.000Z"
        start_dt = parse_utc_timestamp(start_iso)
        # 每秒向北移動 5 公尺（> 2.0 公尺）
        dlat_per_sec = _meters_to_dlat(5.0)
        track = _make_track(start_iso, [(t, 25.0335 + t * dlat_per_sec, 121.5051) for t in range(-1, 11)])

        res = select_moving_frames(
            track=track,
            start_dt=start_dt,
            interval_sec=1.0,
            min_move_m=2.0,
        )
        self.assertEqual(len(res.candidates), 10)
        self.assertEqual(len(res.kept), 10)
        self.assertEqual(res.skipped_count, 0)
        self.assertAlmostEqual(res.skip_ratio, 0.0, places=9)
        self.assertIsNone(res.longest_skip_run)
        self.assertIsNotNone(res.distance_min_m)
        self.assertGreater(res.distance_min_m, 4.9)
        self.assertLess(res.distance_max_m, 5.1)

    def test_threshold_boundary_exact_equal_kept_and_cumulative_distance(self):
        start_iso = "2025-05-27T02:50:15.000Z"
        start_dt = parse_utc_timestamp(start_iso)

        # 精準算出 k=1 的 offset（30 * 1001 / 30000 = 1.001 秒），設計該時刻點與起點的實際 haversine 距離
        _dt1, off1 = compute_frame_utc(start_dt, 30, 30000, 1001)
        lat0, lon0 = 25.0335, 121.5051
        lat1 = lat0 + _meters_to_dlat(2.0)
        exact_dist_m = haversine_m(lat0, lon0, lat1, lon0)

        # 軌跡在 t=0 為 (lat0, lon0)，t=off1 為 (lat1, lon0)，之後維持在 (lat1, lon0)
        track = _make_track(
            start_iso,
            [
                (-1.0, lat0, lon0),
                (0.0, lat0, lon0),
                (off1, lat1, lon0),
                (3.0, lat1, lon0),
            ],
        )

        # 剛好等於 min_move_m（dist == threshold）→ 第 2 張必須保留
        res_eq = select_moving_frames(
            track=track,
            start_dt=start_dt,
            interval_sec=1.0,
            min_move_m=exact_dist_m,
            max_seconds=1.0,
        )
        self.assertEqual([c.frame_index for c in res_eq.kept], [0, 30])

        # 略大於實測距離（dist < threshold）→ 第 2 張必須跳過
        res_gt = select_moving_frames(
            track=track,
            start_dt=start_dt,
            interval_sec=1.0,
            min_move_m=exact_dist_m + 1e-6,
            max_seconds=1.0,
        )
        self.assertEqual([c.frame_index for c in res_gt.kept], [0])

        # 驗證與上一張「保留」影格的累積位移：每秒移動 1.2m，min_move_m=2.0m
        # k=0 保留 (0m), k=1 跳過 (1.2m < 2.0m), k=2 保留 (2.4m >= 2.0m), k=3 跳過 (1.2m), k=4 保留 (2.4m)
        dlat_12 = _meters_to_dlat(1.2)
        track_cum = _make_track(start_iso, [(t, lat0 + t * dlat_12, lon0) for t in range(-1, 6)])
        res_cum = select_moving_frames(
            track=track_cum,
            start_dt=start_dt,
            interval_sec=1.0,
            min_move_m=2.0,
            max_seconds=4.0,
        )
        self.assertEqual([c.k for c in res_cum.kept], [0, 2, 4])

    def test_out_of_track_range_aborts_without_extrapolation(self):
        start_iso = "2025-05-27T02:50:15.000Z"
        start_dt = parse_utc_timestamp(start_iso)

        # 案例 A：起點早於軌跡起點（軌跡從 +5s 才開始）
        track_late = _make_track(start_iso, [(t, 25.0335, 121.5051) for t in range(5, 15)])
        with self.assertRaises(OutOfTrackRangeError):
            select_moving_frames(track=track_late, start_dt=start_dt, interval_sec=1.0, min_move_m=2.0)

        # 案例 B：max_seconds 超出軌跡尾端（軌跡僅到 +5s，要求 +10s）
        track_short = _make_track(start_iso, [(t, 25.0335, 121.5051) for t in range(-1, 6)])
        with self.assertRaises(OutOfTrackRangeError):
            select_moving_frames(
                track=track_short,
                start_dt=start_dt,
                interval_sec=1.0,
                min_move_m=2.0,
                max_seconds=10.0,
            )

    def test_cli_outputs_compatible_with_extract_and_blocks_d_drive(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            start_iso = "2025-05-27T02:50:15.000Z"
            dlat = _meters_to_dlat(3.0)
            # t=0..3 移動，t=3..6 靜止，t=6..10 移動
            pts = []
            pos = 25.0335
            for t in range(-1, 11):
                if t in (1, 2, 3, 7, 8, 9, 10):
                    pos += dlat
                pts.append((float(t), pos, 121.5051))
            track_path = root / "track.csv"
            _write_track_csv(track_path, _make_track(start_iso, pts))

            start_json = root / "start_time.json"
            start_json.write_text(json.dumps({"creation_time": start_iso}), encoding="utf-8")

            out_file = root / "ann_test" / "frame_numbers_moving.txt"
            rc = main(
                [
                    "--track",
                    str(track_path),
                    "--start-json",
                    str(start_json),
                    "--interval-sec",
                    "1.0",
                    "--out",
                    str(out_file),
                ]
            )
            self.assertEqual(rc, 0)
            self.assertTrue(out_file.is_file())
            report_file = out_file.parent / "select_report.md"
            self.assertTrue(report_file.is_file())

            # 驗證產出檔可直接交給 Task 1 的 load_frame_numbers_file 讀取
            loaded = load_frame_numbers_file(out_file)
            self.assertGreater(len(loaded), 1)
            self.assertEqual(loaded[0], 0)

            report_text = report_file.read_text(encoding="utf-8")
            self.assertIn("候選張數", report_text)
            self.assertIn("保留張數", report_text)
            self.assertIn("跳過張數", report_text)
            self.assertIn("跳過比例", report_text)
            self.assertIn("連續跳過最長秒數", report_text)

            # 超出軌跡尾端（max_seconds=20）回傳 exit code 2 且不寫檔
            out_bad = root / "ann_bad" / "frame_numbers_moving.txt"
            rc_oob = main(
                [
                    "--track",
                    str(track_path),
                    "--start-json",
                    str(start_json),
                    "--interval-sec",
                    "1.0",
                    "--max-seconds",
                    "20",
                    "--out",
                    str(out_bad),
                ]
            )
            self.assertEqual(rc_oob, 2)
            self.assertFalse(out_bad.exists())

            # 輸出到 D 槽必須被拒（exit code 1）
            rc_d = main(
                [
                    "--track",
                    str(track_path),
                    "--start-json",
                    str(start_json),
                    "--out",
                    r"D:\bad_select\frame_numbers_moving.txt",
                ]
            )
            self.assertEqual(rc_d, 1)


if __name__ == "__main__":
    unittest.main()
