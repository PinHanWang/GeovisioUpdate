"""
標準資料格式轉接器 (StandardSchemaAdapter) 單元測試
"""

from __future__ import annotations

import datetime
import json
import tempfile
import unittest
from pathlib import Path

from src.adapters import get_upload_adapter
from src.adapters.standard_adapter import (
    StandardSchemaAdapter,
    StandardSchemaValidationError,
    haversine_distance,
    calculate_heading,
)
from src.models.schema import SequenceBatch


class TestStandardSchemaAdapter(unittest.TestCase):
    """測試 StandardSchemaAdapter 的解析、分組、座標轉換與前置嚴格校驗"""

    def setUp(self):
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmp_dir.name)

    def tearDown(self):
        self.tmp_dir.cleanup()

    def test_factory_registration(self):
        """驗證 get_upload_adapter 能正確識別 standard 及別名"""
        for name in ("standard", "STANDARD", "standard_json", "jsonl", "json"):
            adapter = get_upload_adapter(name)
            self.assertIsInstance(adapter, StandardSchemaAdapter)

    def test_haversine_and_heading_calculation(self):
        """驗證哈弗賽距離計算與車頭方位角幾何計算"""
        # 台北車站 (121.5170, 25.0478) 到 台大醫院 (121.5170, 25.0400)
        # 經度相同，正南方：距離約 867 公尺，bearing 約 180°
        dist = haversine_distance(121.5170, 25.0478, 121.5170, 25.0400)
        self.assertAlmostEqual(dist, 867.3, delta=20.0)

        bearing = calculate_heading(121.5170, 25.0478, 121.5170, 25.0400)
        self.assertAlmostEqual(bearing, 180.0, delta=1.0)

        # 正東方 bearing 約 90°
        bearing_east = calculate_heading(121.5170, 25.0478, 121.5270, 25.0478)
        self.assertAlmostEqual(bearing_east, 90.0, delta=1.0)

    def test_load_example_file(self):
        """驗證範例檔案 docs/examples/standard_records.jsonl 正常載入"""
        example_path = Path("docs/examples/standard_records.jsonl")
        adapter = StandardSchemaAdapter(project_name="ExampleProj", fallback_image_size=(1920, 1080))
        date_batches = adapter.load_batches(example_path)

        self.assertEqual(len(date_batches), 1)
        coll_date, batches = date_batches[0]
        self.assertEqual(coll_date, datetime.date(2026, 10, 22))
        self.assertEqual(len(batches), 1)

        batch = batches[0]
        self.assertEqual(batch.sequence_id, "seq_001")
        self.assertEqual(batch.title, "ExampleProj [2026-10-22] Sequence: seq_001")
        self.assertEqual(len(batch.records), 4)

        # 檢查照片 1: 單框
        r1 = batch.records[0]
        self.assertEqual(r1.keyname, "IMG_2026_01")
        self.assertEqual(len(r1.annotations), 1)
        self.assertEqual(r1.annotations[0].label_value, "標線人行道")

        # 檢查照片 2: 多框
        r2 = batch.records[1]
        self.assertEqual(len(r2.annotations), 2)
        labels = [a.label_value for a in r2.annotations]
        self.assertEqual(labels, ["行人穿越道", "停止線"])

        # 檢查照片 3: 多邊形 (Polygon)
        r3 = batch.records[2]
        self.assertEqual(len(r3.annotations), 1)
        self.assertEqual(r3.annotations[0].shape_px["type"], "Polygon")

        # 檢查照片 4: 多模型混合
        r4 = batch.records[3]
        self.assertEqual(len(r4.annotations), 2)
        models = [a.model_name for a in r4.annotations]
        self.assertIn("YOLOv11/1.2", models)
        self.assertIn("SegFormer-B2/2.0", models)

    def test_auto_sequence_grouping_and_heading(self):
        """驗證未提供 sequence_id 時，依時間與哈弗賽距離自動分群，標題包含首張照片 keyname"""
        records = [
            # 序列 1: 相鄰 2 秒，距離約 11 米
            {"keyname": "AUTO_01", "capture_time": "2026-10-22T08:00:00.000Z", "lon": 121.5000, "lat": 25.0000},
            {"keyname": "AUTO_02", "capture_time": "2026-10-22T08:00:02.000Z", "lon": 121.5001, "lat": 25.0000},
            # 序列 2: 時間間隔 400 秒 (> 300s 閾值)，切分出新序列
            {"keyname": "AUTO_03", "capture_time": "2026-10-22T08:06:42.000Z", "lon": 121.5002, "lat": 25.0000},
            {"keyname": "AUTO_04", "capture_time": "2026-10-22T08:06:45.000Z", "lon": 121.5003, "lat": 25.0000},
        ]
        file_path = self.tmp_path / "auto_test.jsonl"
        file_path.write_text("\n".join(json.dumps(r) for r in records), encoding="utf-8")

        adapter = StandardSchemaAdapter(project_name="AutoProj", time_threshold=300.0, distance_threshold=100.0)
        date_batches = adapter.load_batches(file_path)

        self.assertEqual(len(date_batches), 1)
        _, batches = date_batches[0]
        self.assertEqual(len(batches), 2)

        # 依 Peter 指示第 1 點：自動分組標題格式為 {project} [{date}] Auto: {first_keyname}
        self.assertEqual(batches[0].title, "AutoProj [2026-10-22] Auto: AUTO_01")
        self.assertEqual(batches[1].title, "AutoProj [2026-10-22] Auto: AUTO_03")

        # 驗證自動車頭方位角 (向正東 heading 約 90°)
        self.assertAlmostEqual(batches[0].records[0].heading, 90.0, delta=1.0)
        self.assertAlmostEqual(batches[0].records[1].heading, 90.0, delta=1.0)

    def test_missing_image_dimensions_defers_bbox_norm(self):
        """驗證缺影像寬高且無 fallback_image_size 時，bbox_norm 不丟棄，延後到寫入時以實際寬高換算

        舊行為是讀檔時直接略過，導致回填模式（沒有照片檔，寬高在資料庫）的 bbox_norm 全部遺失。"""
        item = {
            "keyname": "NO_DIM_01",
            "capture_time": "2026-10-22T08:00:00.000Z",
            "lon": 121.50,
            "lat": 25.00,
            "sequence_id": "s1",
            "annotations": [
                {"bbox_norm": [0.5, 0.5, 0.2, 0.2], "label_value": "路燈"},
                {"shape_px": [10, 20, 30, 40], "label_value": "長條椅"},
            ]
        }
        file_path = self.tmp_path / "dim_test.jsonl"
        file_path.write_text(json.dumps(item), encoding="utf-8")

        # 未設定 fallback_image_size
        adapter = StandardSchemaAdapter(fallback_image_size=None)
        date_batches = adapter.load_batches(file_path)
        records = date_batches[0][1][0].records

        # bbox_norm 被保留（尚未換算成像素），shape_px 照常保留
        self.assertEqual(len(records[0].annotations), 2)
        deferred, direct = records[0].annotations
        self.assertEqual(deferred.label_value, "路燈")
        self.assertIsNone(deferred.shape_px)
        self.assertEqual(deferred.bbox_norm, (0.5, 0.5, 0.2, 0.2))
        self.assertEqual(direct.label_value, "長條椅")
        self.assertEqual(direct.shape_px, [10, 20, 30, 40])

    def test_validation_errors_fail_fast(self):
        """驗證各項前置校驗規則：缺失必填、重複 keyname、缺少時區、多邊形未閉合、信心度越界等"""
        bad_cases = [
            # 1. 缺必填欄位
            {"capture_time": "2026-10-22T08:00:00Z", "lon": 121.5, "lat": 25.0},
            # 2. capture_time 缺少時區 (無 Z 亦無 ±hh:mm)
            {"keyname": "K1", "capture_time": "2026-10-22T08:00:00.000", "lon": 121.5, "lat": 25.0},
            # 3. 座標越界
            {"keyname": "K2", "capture_time": "2026-10-22T08:00:00Z", "lon": 200.0, "lat": 25.0},
            # 4. confidence 越界
            {
                "keyname": "K3", "capture_time": "2026-10-22T08:00:00Z", "lon": 121.5, "lat": 25.0,
                "annotations": [{"bbox_norm": [0.5, 0.5, 0.1, 0.1], "confidence": 1.5, "label_value": "A"}]
            },
            # 5. Polygon 環座標未閉合
            {
                "keyname": "K4", "capture_time": "2026-10-22T08:00:00Z", "lon": 121.5, "lat": 25.0,
                "annotations": [{
                    "shape_px": {"type": "Polygon", "coordinates": [[[0, 0], [1, 0], [1, 1], [0, 1]]]},
                    "label_value": "Poly"
                }]
            },
            # 6. semantics key 超長 (>256 字元)
            {
                "keyname": "K5", "capture_time": "2026-10-22T08:00:00Z", "lon": 121.5, "lat": 25.0,
                "semantics": [{"key": "X" * 300, "value": "val"}]
            },
        ]

        for idx, bad_item in enumerate(bad_cases):
            fpath = self.tmp_path / f"bad_{idx}.jsonl"
            fpath.write_text(json.dumps(bad_item), encoding="utf-8")
            adapter = StandardSchemaAdapter()
            with self.assertRaises(StandardSchemaValidationError, msg=f"案例 {idx} 應拋出驗證錯誤"):
                adapter.load_batches(fpath)

    def test_duplicate_keyname_in_same_file(self):
        """驗證同檔案內出現重複 keyname 拋出錯誤"""
        items = [
            {"keyname": "DUP_KEY", "capture_time": "2026-10-22T08:00:00Z", "lon": 121.5, "lat": 25.0},
            {"keyname": "DUP_KEY", "capture_time": "2026-10-22T08:00:02Z", "lon": 121.5, "lat": 25.0},
        ]
        fpath = self.tmp_path / "dup_key.jsonl"
        fpath.write_text("\n".join(json.dumps(i) for i in items), encoding="utf-8")
        adapter = StandardSchemaAdapter()
        with self.assertRaises(StandardSchemaValidationError) as cm:
            adapter.load_batches(fpath)
        self.assertTrue(any("重複的 keyname" in err for err in cm.exception.errors))

    def test_inconsistent_sequence_semantics_fails(self):
        """驗證同一序列內若 sequence_semantics 不一致則拋出錯誤"""
        items = [
            {
                "keyname": "S1_1", "capture_time": "2026-10-22T08:00:00Z", "lon": 121.5, "lat": 25.0,
                "sequence_id": "SEQ_A",
                "sequence_semantics": [{"key": "route", "value": "North"}]
            },
            {
                "keyname": "S1_2", "capture_time": "2026-10-22T08:00:02Z", "lon": 121.5, "lat": 25.0,
                "sequence_id": "SEQ_A",
                "sequence_semantics": [{"key": "route", "value": "South"}]  # 不一致
            },
        ]
        fpath = self.tmp_path / "inconsistent_seq_sem.jsonl"
        fpath.write_text("\n".join(json.dumps(i) for i in items), encoding="utf-8")
        adapter = StandardSchemaAdapter()
        with self.assertRaises(StandardSchemaValidationError) as cm:
            adapter.load_batches(fpath)
        self.assertTrue(any("不一致的 sequence_semantics" in err for err in cm.exception.errors))

    def test_invalid_timezone_raises_value_error(self):
        """驗證傳入無效時區名稱時，建構 Adapter 會拋出明確繁體中文 ValueError，而不是退回 UTC"""
        bad_tz = "Invalid/Nonexistent_Timezone"
        with self.assertRaises(ValueError) as cm:
            StandardSchemaAdapter(timezone_str=bad_tz)
        err_msg = str(cm.exception)
        self.assertIn("無效的時區名稱", err_msg)
        self.assertIn(bad_tz, err_msg)


if __name__ == "__main__":
    unittest.main()
