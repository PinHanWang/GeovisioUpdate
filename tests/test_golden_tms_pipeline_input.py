"""
交工案輸入之黃金輸出測試 (Golden Pipeline Input Tests)

在任何重構前，將現行交工 CSV 轉為 SequenceBatch 的輸出結果完全固定下來。
重構後必須與本黃金資料逐筆比對完全相同，確保：
1. 序列標題格式與 Sequence ID（續傳與回填反查依據）
2. 跨日與運具 (CAR / MOTORCYCLE) 閾值分段
3. 多物件 AI 辨識框聚合與座標轉換
4. CP950 / UTF-8 編碼相容與選填欄位缺值相容
"""

from __future__ import annotations

import json
from pathlib import Path
import unittest
import pandas as pd

from src.adapters.tms_csv_adapter import TmsLegacyCsvAdapter
from src.models.schema import SequenceBatch


FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"
GOLDEN_JSON_PATH = FIXTURES_DIR / "golden_tms_batches.json"


def serialize_date_batches(date_batches) -> list[dict]:
    """將 `[(date, [SequenceBatch, ...])]` 序列化為可精確比對的 JSON 結構"""
    res = []
    for d, batches in date_batches:
        entry = {
            "date": str(d),
            "batches": []
        }
        for b in batches:
            b_data = {
                "sequence_id": str(b.sequence_id),
                "title": b.title,
                "collection_date": str(b.collection_date),
                "project_name": b.project_name,
                "subproject_name": b.subproject_name,
                "vehicle_type": b.vehicle_type,
                "collection_semantics": b.build_collection_semantics(),
                "records": [
                    {
                        "keyname": r.keyname,
                        "seq": r.seq,
                        "gps_x": r.gps_x,
                        "gps_y": r.gps_y,
                        "gps_time": r.formatted_gps_time,
                        "heading": r.heading,
                        "normalized_heading": r.normalized_heading,
                        "speed": r.speed,
                        "img_url": r.img_url,
                        "ai_percentage": r.ai_percentage,
                        "is_blurred": r.is_blurred,
                        "picture_semantics": r.build_picture_semantics(),
                        "annotation_payloads": r.build_annotation_payloads(img_width=1920, img_height=1080),
                    }
                    for r in b.records
                ]
            }
            entry["batches"].append(b_data)
        res.append(entry)
    return res


def run_legacy_tms_pipeline_flow(csv_path: Path, project_name: str, vehicle_type: str):
    """
    執行目前現行流程：
    preprocess_to_dataframe -> 依日期分組 -> 依 group_id 分組 -> SequenceBatch.from_dataframe
    """
    adapter = TmsLegacyCsvAdapter(project_name=project_name, vehicle_type=vehicle_type)
    df = adapter.preprocess_to_dataframe(csv_path)

    work_df = df.copy()
    work_df["GPSTime_dt"] = pd.to_datetime(work_df["GPSTime"], errors="coerce")
    work_df["Date"] = work_df["GPSTime_dt"].dt.date

    date_batches = []
    subproject_name = csv_path.stem
    for collection_date, date_group in work_df.groupby("Date"):
        if pd.isna(collection_date):
            continue
        seq_batches = []
        for seq_id, seq_df in date_group.groupby("group_id"):
            batch = SequenceBatch.from_dataframe(
                seq_df=seq_df,
                seq_id=seq_id,
                collection_date=collection_date,
                project_name=project_name,
                subproject_name=subproject_name,
                vehicle_type=vehicle_type,
            )
            if batch.records:
                seq_batches.append(batch)
        date_batches.append((collection_date, seq_batches))
    return date_batches


class TestGoldenTmsPipelineInput(unittest.TestCase):
    """黃金測試：確保現行交工 CSV 轉 SequenceBatch 之輸出在重構前後逐筆相同"""

    @classmethod
    def setUpClass(cls):
        with open(GOLDEN_JSON_PATH, "r", encoding="utf-8") as f:
            cls.golden_data = json.load(f)

    def test_car_utf8_matches_golden_batches(self):
        """驗證汽車 (CAR) 跨日、缺選填欄位、多物件聚合、UTF-8 輸入產生之 batches 與黃金檔逐筆相同"""
        csv_path = FIXTURES_DIR / "golden_car_utf8.csv"
        actual_batches = run_legacy_tms_pipeline_flow(csv_path, "GoldenCarProj", "CAR")
        actual_serialized = serialize_date_batches(actual_batches)

        # 斷言序列標題格式必須包含 Sequence ID 與 Date
        for date_group in actual_serialized:
            for b in date_group["batches"]:
                self.assertIn("Sequence ID: ", b["title"])
                self.assertIn(f"Sequence ID: {b['sequence_id']}", b["title"])
                self.assertIn(f"Date: {b['collection_date']}", b["title"])

        expected = self.golden_data["car_utf8"]
        self.assertEqual(actual_serialized, expected)

    def test_motorcycle_cp950_matches_golden_batches(self):
        """驗證機車 (MOTORCYCLE) CP950 編碼、>20m 距離切分、speed/url/AIpercentage 完整欄位輸出逐筆相同"""
        csv_path = FIXTURES_DIR / "golden_moto_cp950.csv"
        actual_batches = run_legacy_tms_pipeline_flow(csv_path, "GoldenMotoProj", "MOTORCYCLE")
        actual_serialized = serialize_date_batches(actual_batches)

        for date_group in actual_serialized:
            for b in date_group["batches"]:
                self.assertIn("Sequence ID: ", b["title"])
                self.assertIn(f"Sequence ID: {b['sequence_id']}", b["title"])
                self.assertIn(f"Date: {b['collection_date']}", b["title"])

        expected = self.golden_data["moto_cp950"]
        self.assertEqual(actual_serialized, expected)


if __name__ == "__main__":
    unittest.main()
