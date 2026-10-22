"""
雙來源管線測試 (Two Adapters Pipeline Equivalence Test)

證明拆分有效：
同一管線與上傳引擎分別吃：
1. 交工 CSV (TmsLegacyCsvAdapter)
2. 語意等價之標準 JSONL (StandardSchemaAdapter)

斷言：兩者產生的送往 API 載荷（序列 semantics、照片 semantics、標註 shape 與 semantics）在 upload 與 backfill 模式下逐項完全相同。
"""

from __future__ import annotations

import datetime
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

from src.adapters.tms_csv_adapter import TmsLegacyCsvAdapter
from src.adapters.standard_adapter import StandardSchemaAdapter
from src.models.schema import (
    PictureDBRecord,
    SequenceBatch,
    SequenceDBState,
)
from src.upload_pipeline import GeoVisioUploadPipeline


class TestPipelineTwoAdapters(unittest.IsolatedAsyncioTestCase):
    """驗證兩種資料來源轉接器在相同語意輸入下，產生完全相同的 API 載荷"""

    def setUp(self):
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmp_dir.name)

        # 1. 建立交工案 CSV
        # 檔名統一定為 dual_sample 以確保 subproject 標籤一致
        self.csv_path = self.tmp_path / "dual_sample.csv"
        csv_text = (
            "KeyName,GPS_X,GPS_Y,speed,AIpercentage,xc,yc,w,h,label\n"
            "20261022023000000_A,121.5000,25.0400,35,85.5,0.5,0.5,0.2,0.2,標線人行道\n"
        )
        self.csv_path.write_text(csv_text, encoding="utf-8")

        # 2. 建立語意等價之標準 JSONL
        self.jsonl_path = self.tmp_path / "dual_sample.jsonl"
        jsonl_record = {
            "keyname": "20261022023000000_A",
            "capture_time": "2026-10-22T02:30:00.000Z",
            "lon": 121.5000,
            "lat": 25.0400,
            "heading": 0.0,
            "sequence_id": "0",
            "sequence_title": "DualTest Date: 2026-10-22; Sequence ID: 0",
            "transport": "car",
            "semantics": [
                {"key": "speed", "value": "35"},
                {"key": "ai_percentage", "value": "85.5"},
            ],
            "annotations": [
                {
                    "bbox_norm": [0.5, 0.5, 0.2, 0.2],
                    "label_key": "detection_label",
                    "label_value": "標線人行道",
                }
            ],
        }
        self.jsonl_path.write_text(json.dumps(jsonl_record), encoding="utf-8")

    def tearDown(self):
        self.tmp_dir.cleanup()

    async def test_adapters_produce_identical_model_payloads(self):
        """驗證兩者產生的 SequenceBatch 與 API 載荷逐項相等"""
        adapter_tms = TmsLegacyCsvAdapter(project_name="DualTest", vehicle_type="CAR")
        adapter_std = StandardSchemaAdapter(
            project_name="DualTest",
            transport="car",
            timezone_str="UTC",
            fallback_image_size=(1920, 1080),
        )

        batches_tms = adapter_tms.load_batches(self.csv_path)
        batches_std = adapter_std.load_batches(self.jsonl_path)

        self.assertEqual(len(batches_tms), len(batches_std))
        date_tms, list_tms = batches_tms[0]
        date_std, list_std = batches_std[0]

        self.assertEqual(date_tms, date_std)
        self.assertEqual(len(list_tms), len(list_std))

        b_tms = list_tms[0]
        b_std = list_std[0]

        # 1. 序列標題與 Sequence ID
        self.assertEqual(b_tms.title, b_std.title)
        self.assertEqual(b_tms.sequence_id, b_std.sequence_id)

        # 2. 序列層級 Semantics (送往 API PATCH /api/collections/{id} 的 payload)
        sem_tms = b_tms.build_collection_semantics()
        sem_std = b_std.build_collection_semantics()
        self.assertEqual(sem_tms, sem_std)

        # 3. 照片層級屬性與 Semantics (送往 API PATCH /api/collections/{id}/items/{id} 的 payload)
        rec_tms = b_tms.records[0]
        rec_std = b_std.records[0]
        self.assertEqual(rec_tms.keyname, rec_std.keyname)
        self.assertEqual(rec_tms.gps_x, rec_std.gps_x)
        self.assertEqual(rec_tms.gps_y, rec_std.gps_y)

        pic_sem_tms = rec_tms.build_picture_semantics()
        pic_sem_std = rec_std.build_picture_semantics()
        self.assertEqual(pic_sem_tms, pic_sem_std)

        # 4. 標註 Annotations 載荷 (送往 API POST /api/collections/{id}/items/{id}/annotations 的 payload)
        ann_tms = rec_tms.build_annotation_payloads(img_width=1920, img_height=1080)
        ann_std = rec_std.build_annotation_payloads(img_width=1920, img_height=1080)
        self.assertEqual(ann_tms, ann_std)

    async def test_pipeline_backfill_mode_produces_identical_api_calls(self):
        """驗證管線在回填 (backfill) 模式下，兩者呼叫 API 的引數與更新語意完全一致"""
        captured_calls = {"tms_csv": {}, "standard": {}}

        for adapter_name, input_file in [("tms_csv", self.csv_path), ("standard", self.jsonl_path)]:
            pipeline = GeoVisioUploadPipeline(mode="backfill", adapter_name=adapter_name)
            if adapter_name == "standard":
                pipeline.adapter.fallback_image_size = (1920, 1080)
                pipeline.adapter.project_name = "DualTest"
                pipeline.adapter.timezone_str = "UTC"
            else:
                pipeline.adapter.project_name = "DualTest"
                pipeline.adapter.vehicle_type = "CAR"

            pipeline.api_client = MagicMock()
            pipeline.api_client.update_collection_semantics = AsyncMock(return_value=True)

            pipeline.dedup_checker = MagicMock()
            pipeline.dedup_checker.db_pool = MagicMock()
            pipeline.dedup_checker.get_sequence_db_state = AsyncMock(
                return_value=SequenceDBState(
                    collection_id="col-dual-999",
                    uploaded_pictures={
                        "20261022023000000_A": PictureDBRecord(
                            keyname="20261022023000000_A",
                            picture_id="pic-dual-001",
                            collection_id="col-dual-999",
                            width=1920,
                            height=1080,
                        )
                    },
                )
            )

            pipeline.uploader = MagicMock()
            pipeline.uploader.backfill_sequence = AsyncMock(
                return_value={"successful": 1, "failed": 0, "skipped": 0, "total": 1}
            )

            # 透過 adapter 載入批次並傳入管線單序列處理
            date_batches = pipeline.adapter.load_batches(input_file)
            batch = date_batches[0][1][0]

            cid = await pipeline.upload_single_sequence(
                seq_data=batch,
                seq_id=batch.sequence_id,
                collection_date=batch.collection_date,
                subproject_name="DualTestSubproject",
            )
            self.assertEqual(cid, "col-dual-999")

            # 記錄 API 呼叫引數
            col_sem_arg = pipeline.api_client.update_collection_semantics.await_args[1]["semantics"]
            kwargs = pipeline.uploader.backfill_sequence.await_args.kwargs
            backfill_rec_arg = kwargs.get("records") or pipeline.uploader.backfill_sequence.await_args[0][0]

            captured_calls[adapter_name] = {
                "collection_semantics": col_sem_arg,
                "record_picture_semantics": backfill_rec_arg[0].build_picture_semantics(),
                "record_annotations": backfill_rec_arg[0].build_annotation_payloads(1920, 1080),
            }

        # 斷言：兩種轉接器送往 API 的所有載荷逐項完全相同！
        self.assertEqual(
            captured_calls["tms_csv"]["collection_semantics"],
            captured_calls["standard"]["collection_semantics"],
        )
        self.assertEqual(
            captured_calls["tms_csv"]["record_picture_semantics"],
            captured_calls["standard"]["record_picture_semantics"],
        )
        self.assertEqual(
            captured_calls["tms_csv"]["record_annotations"],
            captured_calls["standard"]["record_annotations"],
        )

    async def test_pipeline_upload_mode_produces_identical_api_calls(self):
        """驗證管線在上傳 (upload) 模式下，兩者建構之 collection 與 sequence records 逐項相同"""
        captured_uploads = {}

        for adapter_name, input_file in [("tms_csv", self.csv_path), ("standard", self.jsonl_path)]:
            pipeline = GeoVisioUploadPipeline(mode="upload", adapter_name=adapter_name)
            if adapter_name == "standard":
                pipeline.adapter.fallback_image_size = (1920, 1080)
                pipeline.adapter.project_name = "DualTest"
                pipeline.adapter.timezone_str = "UTC"
            else:
                pipeline.adapter.project_name = "DualTest"
                pipeline.adapter.vehicle_type = "CAR"

            pipeline.api_client = MagicMock()
            pipeline.api_client.create_collection = AsyncMock(return_value="col-dual-new-001")
            pipeline.api_client.update_collection_semantics = AsyncMock(return_value=True)

            pipeline.dedup_checker = MagicMock()
            pipeline.dedup_checker.db_pool = MagicMock()
            # 模擬全新未上傳序列
            pipeline.dedup_checker.get_sequence_db_state = AsyncMock(
                return_value=SequenceDBState(
                    collection_id=None,
                    uploaded_pictures={},
                )
            )

            pipeline.uploader = MagicMock()
            pipeline.uploader.upload_sequence = AsyncMock(
                return_value={"successful": 1, "failed": 0, "total": 1}
            )

            date_batches = pipeline.adapter.load_batches(input_file)
            batch = date_batches[0][1][0]

            cid = await pipeline.upload_single_sequence(
                seq_data=batch,
                seq_id=batch.sequence_id,
                collection_date=batch.collection_date,
                subproject_name="DualTestSubproject",
            )
            self.assertEqual(cid, "col-dual-new-001")

            # 攔截建立 collection 時帶入的 title 與 semantics
            call_kwargs = pipeline.api_client.create_collection.await_args[1]
            upload_seq_call = pipeline.uploader.upload_sequence.await_args

            raw_upload_arg = upload_seq_call.kwargs.get("df") or upload_seq_call.args[0]
            records_list = raw_upload_arg if isinstance(raw_upload_arg, list) else raw_upload_arg.records

            captured_uploads[adapter_name] = {
                "title": call_kwargs.get("title"),
                "collection_semantics": call_kwargs.get("semantics"),
                "first_record": records_list[0],
            }

        # 斷言：上傳模式下送往 API 建立 Collection 的 title 與 semantics 逐項相同！
        self.assertEqual(
            captured_uploads["tms_csv"]["title"],
            captured_uploads["standard"]["title"],
        )
        self.assertEqual(
            captured_uploads["tms_csv"]["collection_semantics"],
            captured_uploads["standard"]["collection_semantics"],
        )

        # 斷言：傳入 upload_sequence 的 batch records 其 picture semantics 與 annotations 逐項相同！
        rec_tms = captured_uploads["tms_csv"]["first_record"]
        rec_std = captured_uploads["standard"]["first_record"]

        self.assertEqual(
            rec_tms.build_picture_semantics(),
            rec_std.build_picture_semantics(),
        )
        self.assertEqual(
            rec_tms.build_annotation_payloads(1920, 1080),
            rec_std.build_annotation_payloads(1920, 1080),
        )


if __name__ == "__main__":
    unittest.main()
