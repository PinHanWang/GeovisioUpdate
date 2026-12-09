"""
360 全景辨識結果轉換模組單元測試（第四批 Task 3，全合成資料，不讀 38 GB mp4）

涵蓋完成條件與審查要求：
1. 影格對應（frame_idx + frame_offset -> manifest -> embed_metadata.build_keyname -> records.jsonl）
2. 類別名稱查詢（utf-8-sig 讀取 BOM CSV）與查不到 class_id 時整批中止
3. 多邊形保留非矩形 4 角點順序、四捨五入為整數像素、首尾閉合（5 點）、不新增多餘欄位
4. 跨邊緣框（寬度 > 影像寬度一半）不寫入、不拆分且回報於 convert_report.md
5. 無偵測影格省略 annotations 欄位；輸出記錄順序與既有欄位順序完全不變
6. segments_px 非空只回報不處理
7. corners_px 缺失中止、找不到影格比例 > 10% 中止、<= 10% 跳過並回報、超出邊界統計
8. 輸出 JSONL 通過 StandardSchemaAdapter().load_batches 驗證（monkeypatch 清掉 Settings.IMAGE_BASE_PATH）
9. 禁止輸出至 D 槽
"""

import csv
import json
import tempfile
import unittest
from pathlib import Path
from typing import Any, Dict, List
from unittest.mock import patch

from src.adapters.standard_adapter import StandardSchemaAdapter
from src.config.settings import Settings
from src.video.convert_detections import (
    MissingCornersError,
    UnknownClassIdError,
    UnmatchedFramesError,
    main,
    run_convert_detections_pipeline,
)
from src.video.embed_metadata import build_keyname


def _write_class_map(path: Path, rows: List[Dict[str, Any]]) -> None:
    # 故意寫入 UTF-8 BOM 驗證 utf-8-sig 讀取正常
    with path.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(
            f,
            fieldnames=["class_id", "zh_name", "en_key", "yolo_id", "stage2", "note", "cls_order"],
        )
        w.writeheader()
        for r in rows:
            w.writerow(r)


def _write_manifest(path: Path, rows: List[Dict[str, Any]]) -> None:
    with path.open("w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(
            f,
            fieldnames=[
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
        w.writeheader()
        for r in rows:
            w.writerow(r)


def _write_jsonl(path: Path, rows: List[Dict[str, Any]]) -> None:
    with path.open("w", encoding="utf-8", newline="\n") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")


def _make_base_fixture(root: Path) -> Dict[str, Path]:
    """建立 3 張合成影格（frame_index = 18934, 19234, 19534）與對應 manifest / records / class_map。"""
    class_map_path = root / "traffic_sign_map.csv"
    _write_class_map(
        class_map_path,
        [
            {"class_id": 122, "zh_name": "禁25-禁止停車", "en_key": "no_parking", "yolo_id": 122, "stage2": "Y", "note": "", "cls_order": 122},
            {"class_id": 173, "zh_name": "指25-路名", "en_key": "road_name", "yolo_id": 173, "stage2": "Y", "note": "", "cls_order": 173},
            {"class_id": 248, "zh_name": "輔2-輔助標誌", "en_key": "aux", "yolo_id": 248, "stage2": "Y", "note": "", "cls_order": 248},
        ],
    )

    frames = [
        {"seq": 1, "frame_index": 18934, "utc_time": "2025-05-27T03:00:46.764Z", "offset_sec": "631.764467"},
        {"seq": 2, "frame_index": 19234, "utc_time": "2025-05-27T03:00:56.774Z", "offset_sec": "641.774467"},
        {"seq": 3, "frame_index": 19534, "utc_time": "2025-05-27T03:01:06.784Z", "offset_sec": "651.784467"},
    ]
    manifest_rows = [
        {
            "filename": f"pano_{fr['seq']:06d}.jpg",
            "seq": fr["seq"],
            "frame_index": fr["frame_index"],
            "utc_time": fr["utc_time"],
            "offset_sec": fr["offset_sec"],
            "start_time_source": "start_time.json:creation_time",
            "start_time_utc": "2025-05-27T02:50:15.000Z",
            "validation_overrides": "",
        }
        for fr in frames
    ]
    manifest_path = root / "manifest.csv"
    _write_manifest(manifest_path, manifest_rows)

    records_rows = []
    for idx, fr in enumerate(frames):
        kn = build_keyname(fr["utc_time"], fr["seq"])
        rec: Dict[str, Any] = {
            "keyname": kn,
            "capture_time": fr["utc_time"],
            "lon": 121.5051 + idx * 0.0001,
            "lat": 25.0334 + idx * 0.0001,
            "heading": 135.5,
            "sequence_id": "pano_ann_test_20250527",
            "semantics": [{"key": "speed", "value": "20"}],
        }
        records_rows.append(rec)
    records_path = root / "records.jsonl"
    _write_jsonl(records_path, records_rows)

    return {
        "class_map": class_map_path,
        "manifest": manifest_path,
        "records": records_path,
    }


class TestConvertDetections(unittest.TestCase):
    """第四批 Task 3：convert_detections.py 單元測試"""

    def test_full_conversion_polygon_cross_edge_segments_order_and_adapter(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            paths = _make_base_fixture(root)

            # 構造合成偵測：
            # - frame_idx=0 (target=18934, seq=1)：
            #   1. 非矩形四邊形（帶小數座標），驗證保留原順序、四捨五入整數與首尾閉合
            #   2. 跨邊緣框（寬度 7650 - 15 = 7635 > 3840），不寫入只回報
            #   3. segments_px 非空且有微超出下邊界 (y=3842.2)，驗證統計與只回報不處理
            # - frame_idx=300 (target=19234, seq=2)：無任何偵測 -> 省略 annotations
            # - frame_idx=600 (target=19534, seq=3)：只有一個跨邊緣框 -> 剔除後也應省略 annotations
            detections_path = root / "detections.jsonl"
            _write_jsonl(
                detections_path,
                [
                    {
                        "frame_idx": 0,
                        "tier": "upper",
                        "cls": 173,
                        "conf": 0.7563,
                        "near_stitch": False,
                        "lon_deg": 9.5,
                        "lat_deg": 8.7,
                        "corners_px": [
                            [4010.4, 1707.1],
                            [4078.6, 1709.9],
                            [4075.2, 1758.5],
                            [4012.8, 1757.1],
                        ],
                        "segments_px": [],
                    },
                    {
                        "frame_idx": 0,
                        "tier": "upper",
                        "cls": 122,
                        "conf": 0.8123,
                        "corners_px": [
                            [15.0, 1800.0],
                            [7665.0, 1800.0],
                            [7665.0, 1900.0],
                            [15.0, 1900.0],
                        ],
                        "segments_px": [],
                    },
                    {
                        "frame_idx": 0,
                        "tier": "lower",
                        "cls": 248,
                        "conf": 0.625,
                        "corners_px": [
                            [3891.4, 3780.2],
                            [3922.6, 3781.8],
                            [3922.6, 3842.2],
                            [3891.4, 3841.9],
                        ],
                        "segments_px": [[[3891, 3780], [3923, 3782]]],
                    },
                    {
                        "frame_idx": 600,
                        "tier": "upper",
                        "cls": 122,
                        "conf": 0.55,
                        "corners_px": [
                            [10.0, 1700.0],
                            [7600.0, 1700.0],
                            [7600.0, 1750.0],
                            [10.0, 1750.0],
                        ],
                        "segments_px": [],
                    },
                ],
            )

            out_jsonl = root / "out" / "records_annotated.jsonl"
            res = run_convert_detections_pipeline(
                detections_path=detections_path,
                class_map_path=paths["class_map"],
                manifest_path=paths["manifest"],
                records_path=paths["records"],
                out_path=out_jsonl,
                frame_offset=18934,
                model_name="YoloTraffic-test",
            )

            summary = res["summary"]
            self.assertEqual(summary.total_detections, 4)
            self.assertEqual(summary.matched_detections, 4)
            self.assertEqual(summary.written_annotations, 2)
            self.assertEqual(len(summary.cross_edge_boxes), 2)
            self.assertEqual(len(summary.non_empty_segments), 1)
            self.assertEqual(summary.out_of_bounds_count, 1)
            self.assertEqual(summary.total_records, 3)
            self.assertEqual(summary.annotated_records, 1)

            # 驗證輸出 JSONL 記錄數、順序與欄位順序完全不變
            out_lines = [json.loads(line) for line in out_jsonl.read_text(encoding="utf-8").splitlines()]
            self.assertEqual(len(out_lines), 3)

            expected_base_keys = [
                "keyname",
                "capture_time",
                "lon",
                "lat",
                "heading",
                "sequence_id",
                "semantics",
            ]
            # 第 1 筆有 2 個 annotations，既有 7 欄順序不變，僅於末端新增 annotations
            self.assertEqual(list(out_lines[0].keys()), expected_base_keys + ["annotations"])
            self.assertEqual(out_lines[0]["keyname"], build_keyname("2025-05-27T03:00:46.764Z", 1))
            anns0 = out_lines[0]["annotations"]
            self.assertEqual(len(anns0), 2)

            # 驗證第 1 個標註：非矩形四邊形保留原順序、四捨五入整數、首尾閉合共 5 點、無多餘欄位
            ann_a = anns0[0]
            self.assertEqual(
                list(ann_a.keys()),
                ["shape_px", "label_key", "label_value", "confidence", "model_name"],
            )
            self.assertEqual(ann_a["label_key"], "detection_label")
            self.assertEqual(ann_a["label_value"], "指25-路名")
            self.assertAlmostEqual(ann_a["confidence"], 0.7563, places=6)
            self.assertEqual(ann_a["model_name"], "YoloTraffic-test")
            ring_a = ann_a["shape_px"]["coordinates"][0]
            self.assertEqual(ann_a["shape_px"]["type"], "Polygon")
            self.assertEqual(len(ring_a), 5)
            self.assertEqual(
                ring_a,
                [[4010, 1707], [4079, 1710], [4075, 1758], [4013, 1757], [4010, 1707]],
            )
            self.assertEqual(ring_a[0], ring_a[-1])
            for pt in ring_a:
                self.assertIsInstance(pt[0], int)
                self.assertIsInstance(pt[1], int)

            # 第 2 筆（無偵測）與第 3 筆（僅跨邊緣框被剔除）皆省略 annotations，欄位與原記錄完全相同
            self.assertEqual(list(out_lines[1].keys()), expected_base_keys)
            self.assertNotIn("annotations", out_lines[1])
            self.assertEqual(list(out_lines[2].keys()), expected_base_keys)
            self.assertNotIn("annotations", out_lines[2])

            # 驗證報告內容包含所有必要項目
            report_text = (out_jsonl.parent / "convert_report.md").read_text(encoding="utf-8")
            self.assertIn("指25-路名", report_text)
            self.assertIn("禁25-禁止停車", report_text)
            self.assertIn("寬度超過影像一半", report_text)
            self.assertIn("segments_px", report_text)
            self.assertIn("7650.0", report_text)

            # 驗證輸出可通過 StandardSchemaAdapter().load_batches（monkeypatch 清掉 IMAGE_BASE_PATH）
            with patch.object(Settings, "IMAGE_BASE_PATH", None):
                adapter = StandardSchemaAdapter()
                batches_by_date = adapter.load_batches(out_jsonl)
            all_batches = [b for _, blist in batches_by_date for b in blist]
            self.assertEqual(len(all_batches), 1)
            self.assertEqual(sum(len(b.records) for b in all_batches), 3)
            self.assertEqual(len(all_batches[0].records[0].annotations), 2)
            self.assertEqual(len(all_batches[0].records[1].annotations), 0)
            self.assertEqual(len(all_batches[0].records[2].annotations), 0)
            payload0 = all_batches[0].records[0].annotations[0].to_api_payload(7680, 3840)
            self.assertIsNotNone(payload0)
            self.assertEqual(payload0["shape"], ann_a["shape_px"])
            self.assertEqual(
                payload0["semantics"],
                [
                    {"key": "detection_label", "value": "指25-路名", "action": "add"},
                    {"key": "detection_confidence[detection_label=指25-路名]", "value": "0.7563", "action": "add"},
                    {"key": "detection_model[detection_label=指25-路名]", "value": "YoloTraffic-test", "action": "add"},
                ],
            )

    def test_unknown_class_id_aborts_entire_batch(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            paths = _make_base_fixture(root)
            det_path = root / "det_bad_cls.jsonl"
            _write_jsonl(
                det_path,
                [
                    {
                        "frame_idx": 0,
                        "cls": 9999,
                        "conf": 0.9,
                        "corners_px": [[10, 10], [20, 10], [20, 20], [10, 20]],
                        "segments_px": [],
                    }
                ],
            )
            out_jsonl = root / "out" / "records_annotated.jsonl"
            with self.assertRaises(UnknownClassIdError):
                run_convert_detections_pipeline(
                    detections_path=det_path,
                    class_map_path=paths["class_map"],
                    manifest_path=paths["manifest"],
                    records_path=paths["records"],
                    out_path=out_jsonl,
                    frame_offset=18934,
                    model_name="YoloTraffic-test",
                )
            self.assertFalse(out_jsonl.exists())

            # CLI 也應回傳 exit code 2
            rc = main(
                [
                    "--detections",
                    str(det_path),
                    "--class-map",
                    str(paths["class_map"]),
                    "--manifest",
                    str(paths["manifest"]),
                    "--frame-offset",
                    "18934",
                    "--records",
                    str(paths["records"]),
                    "--model-name",
                    "YoloTraffic-test",
                    "--out",
                    str(out_jsonl),
                ]
            )
            self.assertEqual(rc, 2)
            self.assertFalse(out_jsonl.exists())

    def test_missing_corners_px_aborts(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            paths = _make_base_fixture(root)
            det_path = root / "det_no_corners.jsonl"
            _write_jsonl(
                det_path,
                [
                    {
                        "frame_idx": 0,
                        "cls": 173,
                        "conf": 0.8,
                        "segments_px": [],
                    }
                ],
            )
            out_jsonl = root / "out" / "records_annotated.jsonl"
            with self.assertRaises(MissingCornersError):
                run_convert_detections_pipeline(
                    detections_path=det_path,
                    class_map_path=paths["class_map"],
                    manifest_path=paths["manifest"],
                    records_path=paths["records"],
                    out_path=out_jsonl,
                    frame_offset=18934,
                    model_name="YoloTraffic-test",
                )
            self.assertFalse(out_jsonl.exists())

    def test_unmatched_frames_ratio_limit_10_percent(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            class_map_path = root / "map.csv"
            _write_class_map(
                class_map_path,
                [{"class_id": 173, "zh_name": "指25-路名", "en_key": "r", "yolo_id": 173, "stage2": "Y", "note": "", "cls_order": 173}],
            )
            # 建立 10 張 manifest 與 records（frame_index = 18934 + 300*i, i=0..9）
            manifest_rows = []
            record_rows = []
            for i in range(10):
                seq = i + 1
                fi = 18934 + i * 300
                utc = f"2025-05-27T03:00:{i:02d}.000Z"
                manifest_rows.append(
                    {
                        "filename": f"pano_{seq:06d}.jpg",
                        "seq": seq,
                        "frame_index": fi,
                        "utc_time": utc,
                        "offset_sec": f"{i:.6f}",
                        "start_time_source": "start_time.json:creation_time",
                        "start_time_utc": "2025-05-27T02:50:15.000Z",
                        "validation_overrides": "",
                    }
                )
                record_rows.append(
                    {
                        "keyname": build_keyname(utc, seq),
                        "capture_time": utc,
                        "lon": 121.5,
                        "lat": 25.03,
                        "heading": 90.0,
                        "sequence_id": "seq_test",
                        "semantics": [],
                    }
                )
            manifest_path = root / "manifest.csv"
            records_path = root / "records.jsonl"
            _write_manifest(manifest_path, manifest_rows)
            _write_jsonl(records_path, record_rows)

            def _det(fi: int) -> Dict[str, Any]:
                return {
                    "frame_idx": fi,
                    "cls": 173,
                    "conf": 0.9,
                    "corners_px": [[100, 100], [150, 100], [150, 150], [100, 150]],
                    "segments_px": [],
                }

            # 10 個影格中 1 個對不到 = 10.0%（未超過 10%）→ 允許並回報缺失影格
            det_ok = root / "det_10pct.jsonl"
            _write_jsonl(det_ok, [_det(i * 300) for i in range(9)] + [_det(99999)])
            out_ok = root / "out_ok" / "records_annotated.jsonl"
            res = run_convert_detections_pipeline(
                detections_path=det_ok,
                class_map_path=class_map_path,
                manifest_path=manifest_path,
                records_path=records_path,
                out_path=out_ok,
                frame_offset=18934,
                model_name="YoloTraffic-test",
            )
            self.assertEqual(res["summary"].unmatched_frame_indices, [99999])
            self.assertEqual(res["summary"].skipped_unmatched_detections, 1)
            self.assertIn("99999", res["report_md"])

            # 10 個影格中 2 個對不到 = 20.0%（> 10%）→ 必須中止報錯
            det_bad = root / "det_20pct.jsonl"
            _write_jsonl(det_bad, [_det(i * 300) for i in range(8)] + [_det(88888), _det(99999)])
            out_bad = root / "out_bad" / "records_annotated.jsonl"
            with self.assertRaises(UnmatchedFramesError):
                run_convert_detections_pipeline(
                    detections_path=det_bad,
                    class_map_path=class_map_path,
                    manifest_path=manifest_path,
                    records_path=records_path,
                    out_path=out_bad,
                    frame_offset=18934,
                    model_name="YoloTraffic-test",
                )
            self.assertFalse(out_bad.exists())

    def test_cli_blocks_d_drive_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            paths = _make_base_fixture(root)
            det_path = root / "det.jsonl"
            _write_jsonl(
                det_path,
                [
                    {
                        "frame_idx": 0,
                        "cls": 173,
                        "conf": 0.9,
                        "corners_px": [[10, 10], [20, 10], [20, 20], [10, 20]],
                        "segments_px": [],
                    }
                ],
            )
            rc = main(
                [
                    "--detections",
                    str(det_path),
                    "--class-map",
                    str(paths["class_map"]),
                    "--manifest",
                    str(paths["manifest"]),
                    "--frame-offset",
                    "18934",
                    "--records",
                    str(paths["records"]),
                    "--model-name",
                    "YoloTraffic-test",
                    "--out",
                    r"D:\bad_convert\records_annotated.jsonl",
                ]
            )
            self.assertEqual(rc, 1)


if __name__ == "__main__":
    unittest.main()
