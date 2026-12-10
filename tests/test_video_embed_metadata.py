"""
360 中繼資料寫入與標準 JSONL 輸出單元測試（第二批 Task 2 / P4 前半，全 mock）

涵蓋完成條件：
1. keyname 格式（UTC 毫秒 + 9 位補零序號）
2. JSONL 欄位嚴格一致與順序、heading 空值時省略該鍵（不寫 null）、無額外欄位
3. exiftool argfile 批次寫入命令組裝（含 heading 有值與無值、不含 PoseHeadingDegrees 與其他 GPano 欄位）
4. 寫入後讀回比對失敗（經緯度超差、毫秒不符、heading 超差、出現 PoseHeadingDegrees、大小異常）皆中止
5. 端對端 mock 並直接呼叫 `StandardSchemaAdapter().load_batches(Path)` 驗證（清掉 Settings.IMAGE_BASE_PATH）
6. 安全限制：禁止寫入 D 槽、repo 內，或覆蓋唯讀 --frames 資料夾
"""

import csv
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from src.adapters.standard_adapter import StandardSchemaAdapter
from src.config.settings import Settings
from src.video.embed_metadata import (
    EmbedTarget,
    GeoInputRow,
    MetadataVerificationError,
    build_exiftool_write_argfile_lines,
    build_jsonl_record,
    build_keyname,
    main,
    run_embed_metadata_pipeline,
    verify_readback_metadata,
)


def _sample_geo_row(**overrides) -> GeoInputRow:
    base = dict(
        filename="pano_000001.jpg",
        seq=1,
        utc_iso="2025-05-27T02:50:15.000Z",
        lat=25.03345978,
        lon=121.50517596,
        altitude_m=14.4827,
        speed_kmh=15.0896,
        heading_deg=135.9389,
        heading_source="computed",
    )
    base.update(overrides)
    return GeoInputRow(**base)


def _sample_target(tmp_path: Path, row: GeoInputRow, before_size: int = 1000) -> EmbedTarget:
    kn = build_keyname(row.utc_iso, row.seq)
    dst = tmp_path / f"{kn}.jpg"
    return EmbedTarget(
        row=row,
        keyname=kn,
        src_path=tmp_path / row.filename,
        dst_path=dst,
        before_size_bytes=before_size,
        expected_dt_exif="2025:05:27 02:50:15",
        expected_subsec="000",
    )


def _valid_readback_dict(row: GeoInputRow, fname: str) -> dict:
    d = {
        "SourceFile": fname,
        "DateTimeOriginal": "2025:05:27 02:50:15",
        "SubSecTimeOriginal": "000",
        "OffsetTimeOriginal": "+00:00",
        "GPSLatitude": row.lat,
        "GPSLatitudeRef": "N" if row.lat >= 0 else "S",
        "GPSLongitude": row.lon,
        "GPSLongitudeRef": "E" if row.lon >= 0 else "W",
        "GPSAltitude": row.altitude_m,
        "GPSAltitudeRef": 0 if (row.altitude_m or 0) >= 0 else 1,
        "ProjectionType": "equirectangular",
        "FullPanoWidthPixels": 7680,
        "FullPanoHeightPixels": 3840,
        "ImageWidth": 7680,
        "ImageHeight": 3840,
    }
    if row.heading_deg is not None:
        d["GPSImgDirection"] = row.heading_deg
        d["GPSImgDirectionRef"] = "T"
    return d


class TestVideoEmbedMetadata(unittest.TestCase):
    """第二批 Task 2（P4 前半）embed_metadata.py 單元測試"""

    def test_keyname_format_utc_ms_and_9_digit_seq(self):
        self.assertEqual(build_keyname("2025-05-27T02:50:15.000Z", 1), "20250527025015000_000000001")
        self.assertEqual(build_keyname("2025-05-27T02:50:16.001Z", 60), "20250527025016001_000000060")
        # 含 +08:00 偏移輸入時也一律轉為 UTC
        self.assertEqual(build_keyname("2025-05-27T10:50:15.123+08:00", 7), "20250527025015123_000000007")

    def test_jsonl_record_fields_order_and_omit_empty_heading(self):
        row = _sample_geo_row(heading_deg=135.96, speed_kmh=15.6)
        kn = build_keyname(row.utc_iso, row.seq)
        rec = build_jsonl_record(row, kn, "pano_20250527_105015")

        self.assertEqual(
            list(rec.keys()),
            ["keyname", "capture_time", "lon", "lat", "heading", "sequence_id", "semantics"],
        )
        self.assertEqual(rec["heading"], 136.0)
        self.assertEqual(rec["semantics"], [{"key": "speed", "value": "16"}])

        # heading 空值時必須省略欄位，不可寫 null
        row_no_hdg = _sample_geo_row(heading_deg=None, heading_source="", speed_kmh=0.4)
        rec_no_hdg = build_jsonl_record(row_no_hdg, kn, "pano_20250527_105015")
        self.assertNotIn("heading", rec_no_hdg)
        self.assertEqual(
            list(rec_no_hdg.keys()),
            ["keyname", "capture_time", "lon", "lat", "sequence_id", "semantics"],
        )
        self.assertEqual(rec_no_hdg["semantics"], [{"key": "speed", "value": "0"}])

    def test_exiftool_argfile_assembly_with_and_without_heading(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            t1 = _sample_target(root, _sample_geo_row(seq=1, heading_deg=135.9389))
            t2 = _sample_target(root, _sample_geo_row(seq=2, heading_deg=None, heading_source=""))

            lines = build_exiftool_write_argfile_lines([t1, t2], full_pano_width=7680, full_pano_height=3840)
            text = "\n".join(lines)

            self.assertIn("-DateTimeOriginal=2025:05:27 02:50:15", lines)
            self.assertIn("-SubSecTimeOriginal=000", lines)
            self.assertIn("-OffsetTimeOriginal=+00:00", lines)
            self.assertIn("-XMP-GPano:ProjectionType=equirectangular", lines)
            self.assertIn("-XMP-GPano:FullPanoWidthPixels=7680", lines)
            self.assertIn("-XMP-GPano:FullPanoHeightPixels=3840", lines)
            self.assertNotIn("PoseHeadingDegrees", text)

            # 第一段有 heading，第二段（-execute 之後）不應寫 GPSImgDirection
            blocks = text.split("-execute")
            self.assertIn("-GPSImgDirection=135.9389", blocks[0])
            self.assertIn("-GPSImgDirectionRef=T", blocks[0])
            self.assertNotIn("GPSImgDirection", blocks[1])

    def test_verify_readback_fails_on_mismatch_or_recompression(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            row = _sample_geo_row()
            t = _sample_target(root, row, before_size=100000)
            fname = t.dst_path.name

            # 正常應通過
            ok_meta = _valid_readback_dict(row, fname)
            verify_readback_metadata([t], {fname: ok_meta}, actual_sizes_by_name={fname: 103400})

            # 經度超差 (> 1e-6) 必中止
            bad_lon = dict(ok_meta, GPSLongitude=row.lon + 1e-4)
            with self.assertRaises(MetadataVerificationError):
                verify_readback_metadata([t], {fname: bad_lon}, actual_sizes_by_name={fname: 103400})

            # 毫秒不符必中止
            bad_ms = dict(ok_meta, SubSecTimeOriginal="005")
            with self.assertRaises(MetadataVerificationError):
                verify_readback_metadata([t], {fname: bad_ms}, actual_sizes_by_name={fname: 103400})

            # heading 超差 (> 0.01) 必中止
            bad_hdg = dict(ok_meta, GPSImgDirection=row.heading_deg + 0.5)
            with self.assertRaises(MetadataVerificationError):
                verify_readback_metadata([t], {fname: bad_hdg}, actual_sizes_by_name={fname: 103400})

            # 出現禁止的 PoseHeadingDegrees 必中止
            bad_pose = dict(ok_meta, PoseHeadingDegrees=135.0)
            with self.assertRaises(MetadataVerificationError):
                verify_readback_metadata([t], {fname: bad_pose}, actual_sizes_by_name={fname: 103400})

            # 檔案大小縮水（疑似重壓縮）必中止
            with self.assertRaises(MetadataVerificationError):
                verify_readback_metadata([t], {fname: ok_meta}, actual_sizes_by_name={fname: 50000})

    def test_end_to_end_mock_and_standard_adapter_validation(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            frames_dir = root / "frames"
            frames_dir.mkdir()
            out_dir = root / "pano_out"
            geo_csv = root / "geo.csv"
            start_json = root / "start_time.json"
            start_json.write_text(json.dumps({"source_insv": "VID_20250527_105015_00_005.insv"}), encoding="utf-8")

            # 建立 3 張假圖檔與 geo.csv（其中第 3 張 heading 空值）
            rows_in = [
                ("pano_000001.jpg", 1, "2025-05-27T02:50:15.000Z", 25.03345, 121.50517, 14.4, 15.2, "135.94", "computed"),
                ("pano_000002.jpg", 2, "2025-05-27T02:50:16.001Z", 25.03343, 121.50519, 14.3, 12.8, "137.70", "computed"),
                ("pano_000003.jpg", 3, "2025-05-27T02:50:17.002Z", 25.03342, 121.50522, 14.2, 0.3, "", ""),
            ]
            with geo_csv.open("w", encoding="utf-8", newline="") as f:
                w = csv.writer(f)
                w.writerow(["filename", "seq", "utc_time", "lat", "lon", "altitude_m", "speed_kmh", "heading_deg", "heading_source"])
                for r in rows_in:
                    (frames_dir / r[0]).write_bytes(b"\xff\xd8\xff\xe0" + b"A" * 2000)
                    w.writerow(r)

            # 預設在 out_dir 放一個舊殘留檔，驗證重跑不累積
            out_dir.mkdir()
            stale = out_dir / "old_stale.jpg"
            stale.write_bytes(b"stale")

            def _fake_exiftool(cmd, **kwargs):
                argfile = Path(cmd[cmd.index("-@") + 1])
                content = argfile.read_text(encoding="utf-8").splitlines()
                if "-j" in content:
                    # 模擬讀回 JSON
                    out_entries = []
                    for r in rows_in:
                        kn = build_keyname(r[2], r[1])
                        dst = out_dir / f"{kn}.jpg"
                        g_row = GeoInputRow(
                            filename=r[0],
                            seq=r[1],
                            utc_iso=r[2],
                            lat=r[3],
                            lon=r[4],
                            altitude_m=r[5],
                            speed_kmh=r[6],
                            heading_deg=float(r[7]) if r[7] else None,
                            heading_source=r[8],
                        )
                        entry = _valid_readback_dict(g_row, str(dst))
                        entry["DateTimeOriginal"] = f"2025:05:27 02:50:{14 + r[1]:02d}"
                        entry["SubSecTimeOriginal"] = r[2][20:23]
                        out_entries.append(entry)
                    return MagicMock(returncode=0, stdout=json.dumps(out_entries), stderr="")
                else:
                    # 模擬寫入（對每個目標檔追加 3000 bytes 模擬插入 EXIF/XMP，不動 frames/ 原檔）
                    for line in content:
                        if line.endswith(".jpg") and not line.startswith("-"):
                            p = Path(line)
                            p.write_bytes(p.read_bytes() + b"\x00" * 3000)
                    return MagicMock(returncode=0, stdout="", stderr="")

            with patch("src.video.embed_metadata.subprocess.run", side_effect=_fake_exiftool):
                res = run_embed_metadata_pipeline(
                    geo_csv_path=geo_csv,
                    frames_dir=frames_dir,
                    out_dir=out_dir,
                    start_json_path=start_json,
                )

            self.assertFalse(stale.exists())  # 舊檔已被清除不累積
            self.assertEqual(res["count"], 3)
            self.assertEqual(res["sequence_id"], "pano_20250527_105015")
            # 原檔大小未變（未被修改）
            self.assertEqual((frames_dir / "pano_000001.jpg").stat().st_size, 2004)

            # 直接用既有 StandardSchemaAdapter().load_batches(Path) 驗證，清掉 Settings.IMAGE_BASE_PATH
            with patch.object(Settings, "IMAGE_BASE_PATH", None):
                batches_by_date = StandardSchemaAdapter().load_batches(res["jsonl_path"])
            total_records = sum(len(b.records) for _, batches in batches_by_date for b in batches)
            total_seqs = sum(len(batches) for _, batches in batches_by_date)
            self.assertEqual(total_records, 3)
            self.assertEqual(total_seqs, 1)

    def test_cli_blocks_d_drive_and_same_as_frames(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            frames = root / "frames"
            frames.mkdir()
            rc_d = main(["--geo", "a.csv", "--frames", str(frames), "--out", r"D:\bad_pano"])
            self.assertEqual(rc_d, 1)
            rc_same = main(["--geo", "a.csv", "--frames", str(frames), "--out", str(frames)])
            self.assertEqual(rc_same, 1)


if __name__ == "__main__":
    unittest.main()
