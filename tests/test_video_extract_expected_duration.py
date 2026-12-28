"""
extract 的預期影片長度：不再寫死某一支範例影片的數字

背景：預期長度與 timecode 的預設值是第一批樣本（005_006）的常數，`prepare` 與 API 又沒有接出覆蓋參數，
所以換任何影片都會在抽幀前被擋下（實測 61.2：長度 3621.68 秒，預期 2347.76 秒）。
現在 `prepare` 預設用軌跡（track.csv）的時間跨度當預期長度，timecode 沒指定就不檢查。
"""

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from src.video import extract
from test_video_extract import _valid_probe  # 既有的合法 probe 範本


def write_track(path: Path, stamps: list) -> Path:
    lines = ["utc_time,latitude,longitude,altitude_m,speed_kmh,heading_deg,source_file"]
    lines += [f"{stamp},25.0,121.0,10,30,90,a.insv" for stamp in stamps]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


class TestTrackDuration(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def test_span_is_latest_minus_earliest_even_if_rows_are_unordered(self):
        track = write_track(self.root / "t.csv", [
            "2025-05-27T01:46:50.018Z", "2025-05-27T02:47:11.702Z", "2025-05-27T01:50:00.000Z",
        ])
        self.assertAlmostEqual(extract.track_duration_sec(track), 3621.684, places=3)

    def test_fewer_than_two_valid_times_is_an_error(self):
        for stamps in ([], ["2025-05-27T01:46:50Z"]):
            with self.subTest(rows=len(stamps)):
                with self.assertRaises(ValueError):
                    extract.track_duration_sec(write_track(self.root / "t.csv", stamps))


class TestMainUsesTheTrack(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.track = write_track(self.root / "t.csv", ["2025-05-27T01:46:50.000Z", "2025-05-27T02:47:11.700Z"])  # 3621.7 秒
        self.argv = [
            "--mp4", str(self.root / "x.mp4"), "--start-json", str(self.root / "s.json"),
            "--frame-numbers-file", str(self.root / "f.txt"), "--out", str(self.root / "frames"),
            "--no-timecode-check",
        ]

    def run_main(self, *extra):
        # 管線一被呼叫就丟檢查失敗：只要看 main 傳進管線的參數，不必跑真正的抽幀（main 會把它轉成結束碼 2）
        with mock.patch.object(extract, "run_extract_pipeline", side_effect=extract.Mp4ValidationError(["stop"])) as run:
            code = extract.main([*self.argv, *extra])
        return code, run

    def test_expected_duration_comes_from_the_track_with_a_proportional_tolerance(self):
        _, run = self.run_main("--expected-duration-from-track", str(self.track))
        kwargs = run.call_args.kwargs
        self.assertAlmostEqual(kwargs["expected_duration_sec"], 3621.7, places=1)
        self.assertAlmostEqual(kwargs["duration_tolerance_sec"], 36.217, places=2)  # max(30, 1%)
        self.assertTrue(kwargs["duration_overridden"])  # 會記在 manifest 的 validation_overrides

    def test_tolerance_has_a_30_second_floor_for_short_videos(self):
        short = write_track(self.root / "short.csv", ["2025-05-27T01:46:50Z", "2025-05-27T01:47:50Z"])
        _, run = self.run_main("--expected-duration-from-track", str(short))
        self.assertEqual(run.call_args.kwargs["duration_tolerance_sec"], 30.0)

    def test_explicit_tolerance_wins(self):
        _, run = self.run_main("--expected-duration-from-track", str(self.track), "--duration-tolerance", "5")
        self.assertEqual(run.call_args.kwargs["duration_tolerance_sec"], 5.0)

    def test_without_the_flag_the_old_defaults_still_apply(self):
        _, run = self.run_main()
        kwargs = run.call_args.kwargs
        self.assertEqual(kwargs["expected_duration_sec"], extract.DEFAULT_EXPECTED_DURATION_SEC)
        self.assertEqual(kwargs["duration_tolerance_sec"], extract.DEFAULT_DURATION_TOLERANCE_SEC)
        self.assertFalse(kwargs["duration_overridden"])

    def test_cannot_combine_with_an_explicit_expected_duration(self):
        code, run = self.run_main("--expected-duration-from-track", str(self.track), "--expected-duration", "100")
        self.assertEqual(code, 2)
        run.assert_not_called()

    def test_missing_or_unreadable_track_stops_before_any_extraction(self):
        for track in (self.root / "nope.csv", write_track(self.root / "one.csv", ["2025-05-27T01:46:50Z"])):
            with self.subTest(track=track.name):
                code, run = self.run_main("--expected-duration-from-track", str(track))
                self.assertEqual(code, 2)
                run.assert_not_called()


class TestValidationWithTrackDerivedExpectation(unittest.TestCase):
    """用推算出的預期值走真正的檢查：同一支影片通過，拿錯影片仍被擋下。"""

    def test_matching_video_passes_and_a_wrong_video_is_rejected(self):
        expected, tolerance = 3621.7, 36.217
        extract.validate_mp4_before_extract(
            _valid_probe(duration_sec=3621.68), expected_duration_sec=expected, duration_tolerance_sec=tolerance,
            check_timecode=False,
        )
        for wrong in (60.03, 2347.76, 3700.0):  # 只有 60 秒的片段、舊範例長度、多出一分多鐘
            with self.subTest(duration=wrong):
                with self.assertRaises(extract.Mp4ValidationError):
                    extract.validate_mp4_before_extract(
                        _valid_probe(duration_sec=wrong), expected_duration_sec=expected,
                        duration_tolerance_sec=tolerance, check_timecode=False,
                    )


if __name__ == "__main__":
    unittest.main()
