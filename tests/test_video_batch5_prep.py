"""
第五批 Task 5：select_frames 必留影格、extract --seq-start、embed_metadata --sequence-title 單元測試
（全 mock 與小型合成資料，絕不讀取 38 GB mp4，絕不發出網路請求）
"""

from __future__ import annotations

import csv
import datetime
import json
from pathlib import Path
import struct
import tempfile
import unittest
from unittest.mock import patch

from src.adapters.standard_adapter import StandardSchemaAdapter
from src.config.settings import Settings
from src.video.embed_metadata import (
    GeoInputRow,
    build_jsonl_record,
    run_embed_metadata_pipeline,
)
from src.video.extract import (
    VideoProbeInfo,
    build_frame_plan,
    build_frame_plan_from_numbers,
    compute_frame_index,
    parse_args as extract_parse_args,
    run_extract_pipeline,
)
from src.video.geo_align import TrackSample
from src.video.select_frames import (
    run_select_frames_pipeline,
    select_moving_frames,
)


def _minimal_jpeg(width: int = 7680, height: int = 3840) -> bytes:
    sof_body = struct.pack(">BHHB", 8, height, width, 3) + b"\x01\x11\x00\x02\x11\x00\x03\x11\x00"
    sof_seg = b"\xFF\xC0" + struct.pack(">H", len(sof_body) + 2) + sof_body
    return b"\xFF\xD8" + sof_seg + b"\xFF\xDA\x00\x02\xFF\xD9"


def _make_synthetic_track(start_dt: datetime.datetime) -> list[TrackSample]:
    """
    建立 11 秒合成軌跡（t=0..10 秒，每 0.25 秒一點）：
    - t=0.0..4.0s：每秒往北移動 5m（約 +0.000045 deg/sec）
    - t=4.0..8.0s：完全靜止在 t=4.0s 位置（移動 0m）
    - t=8.0..10.0s：繼續往北移動 5m/sec
    """
    samples: list[TrackSample] = []
    base_lat = 25.030000
    base_lon = 121.510000
    deg_per_sec = 0.000045  # 約 5.0 公尺/秒

    for step in range(42):  # 0.00 .. 10.25s（涵蓋 29.97fps k=10 偏移 10.01s）
        t = step * 0.25
        if t <= 4.0:
            moved_sec = t
        elif t <= 8.0:
            moved_sec = 4.0
        else:
            moved_sec = 4.0 + (t - 8.0)
        lat = base_lat + moved_sec * deg_per_sec
        utc_dt = start_dt + datetime.timedelta(seconds=t)
        samples.append(
            TrackSample(
                utc_dt=utc_dt,
                ts=utc_dt.timestamp(),
                lat=lat,
                lon=base_lon,
                altitude_m=15.0,
                speed_kmh=0.0 if (4.0 < t <= 8.0) else 18.0,
                heading_deg=0.0,
            )
        )
    return samples


def _write_track_csv(path: Path, samples: list[TrackSample]) -> None:
    with path.open("w", encoding="utf-8", newline="") as f:
        w = csv.writer(f)
        w.writerow(["utc_time", "latitude", "longitude", "altitude_m", "speed_kmh", "heading_deg"])
        for s in samples:
            iso = s.utc_dt.strftime("%Y-%m-%dT%H:%M:%S.") + f"{s.utc_dt.microsecond // 1000:03d}Z"
            w.writerow([iso, f"{s.lat:.8f}", f"{s.lon:.8f}", "15.0", f"{s.speed_kmh:.2f}", "0.0"])


def _write_start_json(path: Path, start_dt: datetime.datetime) -> None:
    iso = start_dt.strftime("%Y-%m-%dT%H:%M:%S.000Z")
    path.write_text(
        json.dumps({"creation_time": iso, "source_insv": "VID_20250527_105015_00_005.insv"}, ensure_ascii=False),
        encoding="utf-8",
    )


class TestVideoBatch5Prep(unittest.TestCase):
    """第五批 Task 5：前處理三個模組新參數與向下相容測試"""

    def setUp(self):
        self._img_patch = patch.object(Settings, "IMAGE_BASE_PATH", None)
        self._img_patch.start()

    def tearDown(self):
        self._img_patch.stop()

    def test_settings_default_mandatory_exclusion_sec(self):
        self.assertAlmostEqual(Settings.VIDEO_PREP_MANDATORY_EXCLUSION_SEC, 0.5, places=6)

    def test_select_frames_mandatory_stationary_exclusion_sorted_unique_and_report(self):
        start_dt = datetime.datetime(2025, 5, 27, 2, 50, 15, tzinfo=datetime.timezone.utc)
        track = _make_synthetic_track(start_dt)

        # t=1.2s（距 t=1.0s 一般候選僅 0.2s < 0.5s → 一般候選 t=1.0s 必須被丟棄）
        # t=6.0s（位於靜止區間 t=4..8s，移動 0m → 必留仍必須保留）
        # t=6.1s（也位於靜止區間，故意放未排序與重複）
        f_near_1s = int(round(1.2 * 30000 / 1001))  # 36（offset ~1.201s，距 k=1 frame=30 1.001s 差 0.2s < 0.5s）
        f_stat_6s = compute_frame_index(6, interval_sec=1.0)  # 180（剛好與 k=6 相同影格編號，驗證去重）
        f_stat_6_1s = f_stat_6s + 3  # 183（靜止區間另一必留影格）

        res = select_moving_frames(
            track=track,
            start_dt=start_dt,
            interval_sec=1.0,
            min_move_m=2.0,
            mandatory_frames=[f_stat_6_1s, f_near_1s, f_stat_6s, f_near_1s],  # 故意亂序＋重複
            mandatory_exclusion_sec=0.5,
        )

        kept_indices = [item.frame_index for item in res.kept]
        # 嚴格遞增且無重複
        self.assertEqual(kept_indices, sorted(set(kept_indices)))
        # 三個不重複必留影格一律保留（含靜止期間的 180、183）
        self.assertEqual(res.mandatory_count, 3)
        for mf in (f_near_1s, f_stat_6s, f_stat_6_1s):
            self.assertIn(mf, kept_indices)
        # 一般候選 k=1（frame 30，t≈1.0s）距離必留 f_near_1s（t≈1.2s）僅 0.2s < 0.5s，必被丟棄
        k1_frame = compute_frame_index(1, interval_sec=1.0)
        self.assertNotIn(k1_frame, kept_indices)
        self.assertGreaterEqual(res.dropped_near_mandatory_count, 1)

        # 透過完整 pipeline 驗證寫出報告包含必留張數與因靠近必留而丟棄張數
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            track_csv = root / "track.csv"
            start_json = root / "start_time.json"
            mand_txt = root / "mandatory.txt"
            out_txt = root / "frames_out.txt"
            _write_track_csv(track_csv, track)
            _write_start_json(start_json, start_dt)
            mand_txt.write_text(f"# mandatory\n{f_stat_6_1s}\n{f_near_1s}\n{f_stat_6s}\n", encoding="utf-8")

            pipe = run_select_frames_pipeline(
                track_path=track_csv,
                start_json_path=start_json,
                out_path=out_txt,
                interval_sec=1.0,
                min_move_m=2.0,
                mandatory_frames_file=mand_txt,
            )
            report_text = pipe["report_file"].read_text(encoding="utf-8")
            self.assertIn("| 必留張數 | 3 |", report_text)
            self.assertIn("| 因靠近必留影格而丟棄的張數 |", report_text)

            out_nums = [int(ln) for ln in out_txt.read_text(encoding="utf-8").splitlines() if ln.strip() and not ln.startswith("#")]
            self.assertEqual(out_nums, kept_indices)

        # 驗證一般影格距離以前一張實際保留影格（含必留）計算：
        # 在 t=2.7s 放必留影格（距 t=2.0s 有 3.5m 保留），t=3.0s 一般影格距必留 t=2.7s 僅 0.3s < 0.5s 被靠近丟棄；
        # 若將 exclusion 設為 0.1s、min_move_m=2.0，則 t=3.0s 一般影格距必留 t=2.7s 僅 0.3s * 5m/s = 1.5m < 2.0m 會被跳過
        f_mand_2_7s = int(round(2.7 * 30000 / 1001))
        k3_frame = compute_frame_index(3, interval_sec=1.0)
        res_dist = select_moving_frames(
            track=track,
            start_dt=start_dt,
            interval_sec=1.0,
            min_move_m=2.0,
            mandatory_frames=[f_mand_2_7s],
            mandatory_exclusion_sec=0.1,
        )
        kept_dist = [item.frame_index for item in res_dist.kept]
        self.assertIn(f_mand_2_7s, kept_dist)
        self.assertNotIn(k3_frame, kept_dist)  # 若以前一張一般影格 t=2.0s 算有 5m 會保留，但以必留 t=2.7s 算僅 1.5m < 2.0m 必跳過

    def test_select_frames_without_mandatory_matches_legacy_identical(self):
        start_dt = datetime.datetime(2025, 5, 27, 2, 50, 15, tzinfo=datetime.timezone.utc)
        track = _make_synthetic_track(start_dt)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            track_csv = root / "track.csv"
            start_json = root / "start_time.json"
            out_txt = root / "frames_legacy.txt"
            _write_track_csv(track_csv, track)
            _write_start_json(start_json, start_dt)

            pipe = run_select_frames_pipeline(
                track_path=track_csv,
                start_json_path=start_json,
                out_path=out_txt,
                interval_sec=1.0,
                min_move_m=2.0,
            )
            r = pipe["result"]
            self.assertFalse(r.has_mandatory_frames)
            self.assertEqual(r.mandatory_count, 0)
            self.assertEqual(r.dropped_near_mandatory_count, 0)
            # 靜止區間 k=5,6,7,8 與 k=4 距離 0m 全跳過，應保留 k=0,1,2,3,4,9,10（共 7 張）
            expected_frames = [compute_frame_index(k, interval_sec=1.0) for k in (0, 1, 2, 3, 4, 9, 10)]
            actual_frames = [
                int(ln)
                for ln in out_txt.read_text(encoding="utf-8").splitlines()
                if ln.strip() and not ln.startswith("#")
            ]
            self.assertEqual(actual_frames, expected_frames)
            report_text = pipe["report_file"].read_text(encoding="utf-8")
            self.assertNotIn("必留張數", report_text)
            self.assertNotIn("mandatory_exclusion_sec", report_text)

    def test_extract_seq_start_continuous_segments_and_default_unchanged(self):
        start_dt = datetime.datetime(2025, 5, 27, 2, 50, 15, tzinfo=datetime.timezone.utc)
        start_iso = "2025-05-27T02:50:15.000Z"

        # 預設不帶 seq_start：與舊版完全一致（seq 1..3，pano_000001..000003.jpg）
        specs_default = build_frame_plan_from_numbers([0, 30, 60], start_dt, start_iso, "src")
        self.assertEqual([(s.seq, s.filename, s.frame_index) for s in specs_default], [
            (1, "pano_000001.jpg", 0),
            (2, "pano_000002.jpg", 30),
            (3, "pano_000003.jpg", 60),
        ])

        # 帶 seq_start=201：檔名與 seq 連續接續不覆蓋
        specs_seg2 = build_frame_plan_from_numbers([90, 120, 150], start_dt, start_iso, "src", seq_start=201)
        self.assertEqual([(s.seq, s.filename, s.frame_index) for s in specs_seg2], [
            (201, "pano_000201.jpg", 90),
            (202, "pano_000202.jpg", 120),
            (203, "pano_000203.jpg", 150),
        ])

        # count 模式預設不變，帶 seq_start 亦正確
        plan_def = build_frame_plan(2, start_dt, start_iso, "src")
        self.assertEqual([(s.seq, s.filename) for s in plan_def], [(1, "pano_000001.jpg"), (2, "pano_000002.jpg")])
        plan_off = build_frame_plan(2, start_dt, start_iso, "src", seq_start=10)
        self.assertEqual([(s.seq, s.filename) for s in plan_off], [(10, "pano_000010.jpg"), (11, "pano_000011.jpg")])

        # 非法 seq_start <= 0 拒絕
        with self.assertRaises(ValueError):
            build_frame_plan_from_numbers([0], start_dt, start_iso, "src", seq_start=0)

        # parse_args 預設 seq_start=1，指定時正確解析
        args_def = extract_parse_args(["--mp4", "a.mp4", "--start-json", "s.json"])
        self.assertEqual(args_def.seq_start, 1)
        args_set = extract_parse_args(["--mp4", "a.mp4", "--start-json", "s.json", "--frame-numbers-file", "f.txt", "--seq-start", "201"])
        self.assertEqual(args_set.seq_start, 201)

        # 完整 run_extract_pipeline 分兩段寫入同一個 out_dir（mock ffmpeg/ffprobe，不讀 mp4）
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_mp4 = root / "fake.mp4"
            fake_mp4.write_bytes(b"fake")
            start_json = root / "start_time.json"
            _write_start_json(start_json, start_dt)
            seg1_txt = root / "seg1.txt"
            seg2_txt = root / "seg2.txt"
            seg1_txt.write_text("0\n30\n", encoding="utf-8")
            seg2_txt.write_text("60\n90\n", encoding="utf-8")
            out_dir = root / "frames"

            fake_probe = VideoProbeInfo(
                width=7680,
                height=3840,
                r_frame_rate="30000/1001",
                avg_frame_rate="30000/1001",
                duration_sec=2347.76,
                nb_frames=70362,
                timecode="09:05:56:21",
            )

            def _fake_extract_single(mp4_path, offset_sec, out_jpg, **kwargs):
                out_jpg.write_bytes(_minimal_jpeg())
                return 0.01

            with patch("src.video.extract.probe_mp4_metadata", return_value=fake_probe), \
                 patch("src.video.extract.extract_single_frame", side_effect=_fake_extract_single):
                r1 = run_extract_pipeline(fake_mp4, start_json, out_dir, frame_numbers_file=seg1_txt, seq_start=1)
                r2 = run_extract_pipeline(fake_mp4, start_json, out_dir, frame_numbers_file=seg2_txt, seq_start=3)

            self.assertEqual([s.filename for s in r1["specs"]], ["pano_000001.jpg", "pano_000002.jpg"])
            self.assertEqual([s.filename for s in r2["specs"]], ["pano_000003.jpg", "pano_000004.jpg"])
            # 兩段寫入同資料夾後 4 張皆存在無覆蓋
            for n in (1, 2, 3, 4):
                self.assertTrue((out_dir / f"pano_{n:06d}.jpg").is_file())
            # 第二段 manifest.csv seq 為 3、4
            with (out_dir / "manifest.csv").open("r", encoding="utf-8", newline="") as f:
                rows = list(csv.DictReader(f))
            self.assertEqual([int(r["seq"]) for r in rows], [3, 4])

    def test_embed_metadata_sequence_title_and_adapter_and_default_identical(self):
        row = GeoInputRow(
            filename="pano_000001.jpg",
            seq=1,
            utc_iso="2025-05-27T02:50:15.000Z",
            lat=25.03345978,
            lon=121.50517596,
            altitude_m=15.0,
            speed_kmh=22.4,
            heading_deg=141.32,
            heading_source="computed",
        )
        kn = "20250527025015000_000000001"

        # (A) 不給 sequence_title：輸出與舊版 7 欄位逐筆逐字元相同
        rec_legacy = build_jsonl_record(row, kn, "pano_005_006_20250527")
        self.assertEqual(
            list(rec_legacy.keys()),
            ["keyname", "capture_time", "lon", "lat", "heading", "sequence_id", "semantics"],
        )
        self.assertNotIn("sequence_title", rec_legacy)

        # (B) 給 --sequence-title：只新增 sequence_title 欄位，不得新增其他欄位
        rec_titled = build_jsonl_record(row, kn, "pano_005_006_20250527", sequence_title="全景影像巡檢測試")
        self.assertEqual(
            list(rec_titled.keys()),
            ["keyname", "capture_time", "lon", "lat", "heading", "sequence_id", "sequence_title", "semantics"],
        )
        self.assertEqual(rec_titled["sequence_title"], "全景影像巡檢測試")
        # 去除 sequence_title 後其餘鍵值與舊版完全一致
        rec_stripped = {k: v for k, v in rec_titled.items() if k != "sequence_title"}
        self.assertEqual(rec_stripped, rec_legacy)

        # (C) 透過完整 pipeline 與 StandardSchemaAdapter().load_batches 驗證 batch.title == sequence_title
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            frames_dir = root / "frames"
            out_dir = root / "pano_out"
            frames_dir.mkdir()
            (frames_dir / "pano_000001.jpg").write_bytes(_minimal_jpeg())
            geo_csv = root / "geo.csv"
            with geo_csv.open("w", encoding="utf-8", newline="") as f:
                w = csv.writer(f)
                w.writerow(["filename", "seq", "utc_time", "lat", "lon", "altitude_m", "speed_kmh", "heading_deg", "heading_source"])
                w.writerow(["pano_000001.jpg", "1", "2025-05-27T02:50:15.000Z", "25.03345978", "121.50517596", "15.0", "22.4", "141.32", "computed"])

            fake_readback = {
                f"{kn}.jpg": {
                    "SourceFile": str(out_dir / f"{kn}.jpg"),
                    "DateTimeOriginal": "2025:05:27 02:50:15",
                    "SubSecTimeOriginal": "000",
                    "OffsetTimeOriginal": "+00:00",
                    "GPSLatitude": 25.03345978,
                    "GPSLatitudeRef": "N",
                    "GPSLongitude": 121.50517596,
                    "GPSLongitudeRef": "E",
                    "GPSAltitude": 15.0,
                    "GPSAltitudeRef": 0,
                    "GPSImgDirection": 141.32,
                    "GPSImgDirectionRef": "T",
                    "ProjectionType": "equirectangular",
                    "FullPanoWidthPixels": 7680,
                    "FullPanoHeightPixels": 3840,
                    "ImageWidth": 7680,
                    "ImageHeight": 3840,
                }
            }

            def _fake_batch_write(targets, **kwargs):
                for t in targets:
                    t.dst_path.write_bytes(t.dst_path.read_bytes() + b"\x00" * 128)

            with patch("src.video.embed_metadata.run_exiftool_batch_write", side_effect=_fake_batch_write), \
                 patch("src.video.embed_metadata.run_exiftool_batch_readback", return_value=fake_readback):
                res = run_embed_metadata_pipeline(
                    geo_csv_path=geo_csv,
                    frames_dir=frames_dir,
                    out_dir=out_dir,
                    sequence_id="pano_005_006_20250527",
                    sequence_title="全景影像巡檢測試",
                )

            jsonl_path = res["jsonl_path"]
            date_batches = StandardSchemaAdapter().load_batches(jsonl_path)
            all_batches = [b for _, bs in date_batches for b in bs]
            self.assertEqual(len(all_batches), 1)
            self.assertEqual(all_batches[0].sequence_id, "pano_005_006_20250527")
            self.assertEqual(all_batches[0].title, "全景影像巡檢測試")
            self.assertEqual(sum(len(b.records) for b in all_batches), 1)


if __name__ == "__main__":
    unittest.main()
