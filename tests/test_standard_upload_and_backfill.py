"""
單元測試：標準化上傳資料契約、交工案 CSV 轉接器、車頭方位角計算、
Semantics / Annotations 寫入與已上傳照片屬性回填 / 智慧覆蓋更新 (Smart Upsert Backfill) 模式。
"""

import datetime
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock
import pandas as pd

from src.models.schema import (
    SemanticTag,
    StandardAnnotation,
    StandardImageRecord,
    SequenceBatch,
    PictureDBRecord,
    AnnotationDBRecord,
    SequenceDBState,
    compute_semantics_upsert_diff,
)
from src.adapters.tms_csv_adapter import TmsLegacyCsvAdapter
from src.api.image_uploader import ImageUploader
from src.upload_pipeline import GeoVisioUploadPipeline


class TestStandardSchemaAndPreprocessor(unittest.TestCase):
    """測試標準資料契約與預處理器 (多物件聚合、編碼相容、方位角計算、Upsert Diff)"""

    def test_compute_semantics_upsert_diff(self):
        """驗證語意標籤 Upsert 差異計算：自動 delete 舊值、add 新值、略過未變更項目"""
        existing = [
            ("keyname", "IMG_001"),
            ("speed", "25"),
            ("ai_percentage", "55.22"),
        ]
        desired = [
            {"key": "keyname", "value": "IMG_001", "action": "add"},
            {"key": "speed", "value": "25", "action": "add"},
            {"key": "ai_percentage", "value": "68.5", "action": "add"},
        ]

        diff = compute_semantics_upsert_diff(existing, desired)
        self.assertEqual(
            diff,
            [
                {"key": "ai_percentage", "value": "55.22", "action": "delete"},
                {"key": "ai_percentage", "value": "68.5", "action": "add"},
            ],
        )

        # 當現有值與目標值完全相同時，應回傳空陣列（不需呼叫 API）
        same_desired = [
            {"key": "keyname", "value": "IMG_001", "action": "add"},
            {"key": "speed", "value": "25", "action": "add"},
            {"key": "ai_percentage", "value": "55.22", "action": "add"},
        ]
        self.assertEqual(compute_semantics_upsert_diff(existing, same_desired), [])

    def test_yolo_bbox_to_pixel_conversion_and_polygon(self):
        """驗證 YOLO 正規化 (xc, yc, w, h) 轉像素 [minx, miny, maxx, maxy] 與多模型標籤"""
        ann = StandardAnnotation(
            label_key="detection_label",
            label_value="標線人行道",
            bbox_norm=(0.5, 0.5, 0.2, 0.4),
            confidence=0.92,
            model_name="YOLOv11/1.0",
        )
        payload = ann.to_api_payload(img_width=1920, img_height=1080)
        self.assertIsNotNone(payload)
        self.assertEqual(payload["shape"], [768, 324, 1152, 756])
        sem_dict = {item["key"]: item["value"] for item in payload["semantics"]}
        self.assertEqual(sem_dict["detection_label"], "標線人行道")
        self.assertEqual(sem_dict["detection_confidence[detection_label=標線人行道]"], "0.92")
        self.assertEqual(sem_dict["detection_model[detection_label=標線人行道]"], "YOLOv11/1.0")

        # 驗證語意分割 Polygon 透傳
        poly_shape = {
            "type": "Polygon",
            "coordinates": [[[10, 10], [100, 10], [100, 100], [10, 100], [10, 10]]],
        }
        poly_ann = StandardAnnotation(
            label_key="segmentation",
            label_value="sidewalk",
            shape_px=poly_shape,
            extra_semantics=(SemanticTag(key="area_ratio", value="0.18"),),
        )
        poly_payload = poly_ann.to_api_payload()
        self.assertEqual(poly_payload["shape"], poly_shape)
        self.assertIn({"key": "area_ratio", "value": "0.18", "action": "add"}, poly_payload["semantics"])

    def test_preprocessor_utf8_and_multi_detection_aggregation(self):
        """驗證 UTF-8 中文標籤無亂碼讀取、同 KeyName 多筆辨識框聚合、以及車頭方位角計算"""
        with tempfile.TemporaryDirectory() as tmpdir:
            csv_path = Path(tmpdir) / "Subproject_1_sidewalk_markline.csv"
            rows = [
                {
                    "KeyName": "20250519083559000_A",
                    "GPSTime": "2025-05-19T08:35:59.000",
                    "GPS_X": 121.500000,
                    "GPS_Y": 25.040000,
                    "AIpercentage": 55.22,
                    "xc": 0.58,
                    "yc": 0.71,
                    "w": 0.31,
                    "h": 0.32,
                    "label": "標線人行道",
                    "speed": 31,
                    "url": "http://example.com/1.jpg",
                },
                {
                    "KeyName": "20250519083559000_A",
                    "GPSTime": "2025-05-19T08:35:59.000",
                    "GPS_X": 121.500000,
                    "GPS_Y": 25.040000,
                    "AIpercentage": 55.22,
                    "xc": 0.25,
                    "yc": 0.40,
                    "w": 0.10,
                    "h": 0.15,
                    "label": "實體人行道",
                    "speed": 31,
                    "url": "http://example.com/1.jpg",
                },
                {
                    "KeyName": "20250519083600000_B",
                    "GPSTime": "2025-05-19T08:36:00.000",
                    "GPS_X": 121.500000,
                    "GPS_Y": 25.040100,
                    "AIpercentage": 12.5,
                    "xc": None,
                    "yc": None,
                    "w": None,
                    "h": None,
                    "label": None,
                    "speed": 35,
                    "url": "http://example.com/2.jpg",
                },
            ]
            pd.DataFrame(rows).to_csv(csv_path, index=False, encoding="utf-8")

            adapter = TmsLegacyCsvAdapter(project_name="TestProj", vehicle_type="CAR")
            df = adapter.preprocess_to_dataframe(csv_path)

            self.assertEqual(len(df), 2)
            first_dets = df.iloc[0]["detections"]
            self.assertEqual(len(first_dets), 2)
            self.assertEqual(first_dets[0]["label"], "標線人行道")
            self.assertEqual(first_dets[1]["label"], "實體人行道")

            self.assertAlmostEqual(float(df.iloc[0]["heading"]) % 360, 0.0, delta=1.0)
            self.assertAlmostEqual(float(df.iloc[1]["heading"]) % 360, 0.0, delta=1.0)

            date_batches = adapter.build_date_sequence_batches(df, csv_path)
            self.assertEqual(len(date_batches), 1)
            col_date, seq_batches = date_batches[0]
            self.assertEqual(col_date, datetime.date(2025, 5, 19))
            self.assertEqual(len(seq_batches), 1)

            batch = seq_batches[0]
            self.assertEqual(batch.subproject_name, "Subproject_1_sidewalk_markline")
            self.assertEqual(len(batch.records), 2)
            self.assertEqual(batch.records[0].seq, 1)
            self.assertEqual(batch.records[1].seq, 2)
            self.assertEqual(len(batch.records[0].annotations), 2)


class TestUploadAndBackfillModes(unittest.IsolatedAsyncioTestCase):
    """測試核心上傳模式與已上傳照片屬性回填 / 覆蓋更新 (Smart Upsert) 模式"""

    async def test_backfill_sequence_patches_semantics_heading_and_annotations(self):
        """驗證 Backfill 模式針對空白屬性照片直接補寫屬性與外框"""
        mock_api = MagicMock()
        mock_api.session = MagicMock()
        mock_api.update_collection_semantics = AsyncMock(return_value=True)
        mock_api.update_item_metadata = AsyncMock(return_value=True)
        mock_api.create_item_annotation = AsyncMock(return_value={"id": "ann-1"})
        mock_api.patch_item_annotation = AsyncMock(return_value=True)

        uploader = ImageUploader(api_client=mock_api)
        uploader.enable_semantics_upload = True
        uploader.enable_annotations_upload = True
        uploader.enable_heading_calculation = True

        rec = StandardImageRecord(
            keyname="20250519083559000_A",
            gps_time="2025-05-19T08:35:59.000",
            gps_x=121.5,
            gps_y=25.04,
            seq=1,
            speed=31.0,
            heading=88.6,
            ai_percentage=55.22,
            annotations=(
                StandardAnnotation(
                    label_key="detection_label",
                    label_value="標線人行道",
                    bbox_norm=(0.5, 0.5, 0.2, 0.4),
                ),
            ),
        )

        uploaded_map = {
            "20250519083559000_A": PictureDBRecord(
                keyname="20250519083559000_A",
                picture_id="pic-uuid-123",
                collection_id="col-uuid-456",
                width=1920,
                height=1080,
            )
        }

        res = await uploader.backfill_sequence(
            records=[rec],
            uploaded_pictures=uploaded_map,
            default_collection_id="col-uuid-456",
        )

        self.assertEqual(res["successful"], 1)
        self.assertEqual(res["failed"], 0)

        mock_api.update_item_metadata.assert_awaited_once()
        call_kwargs = mock_api.update_item_metadata.await_args.kwargs
        self.assertEqual(call_kwargs["collection_id"], "col-uuid-456")
        self.assertEqual(call_kwargs["item_id"], "pic-uuid-123")
        self.assertEqual(call_kwargs["heading"], 89)
        sem_keys = {s["key"]: s["value"] for s in call_kwargs["semantics"]}
        self.assertEqual(sem_keys["speed"], "31")
        self.assertEqual(sem_keys["ai_percentage"], "55.22")
        self.assertEqual(sem_keys["keyname"], "20250519083559000_A")

        mock_api.create_item_annotation.assert_awaited_once()
        ann_kwargs = mock_api.create_item_annotation.await_args.kwargs
        self.assertEqual(ann_kwargs["shape"], [768, 324, 1152, 756])

    async def test_backfill_smart_upsert_overwrites_existing_semantics_and_annotations(self):
        """驗證 當照片在 DB 中已有舊的 Semantics 與 Annotations 時，自動以 delete 舊值 + add 新值覆蓋更新"""
        mock_api = MagicMock()
        mock_api.session = MagicMock()
        mock_api.update_item_metadata = AsyncMock(return_value=True)
        mock_api.create_item_annotation = AsyncMock(return_value={"id": "ann-new"})
        mock_api.patch_item_annotation = AsyncMock(return_value=True)

        uploader = ImageUploader(api_client=mock_api)
        uploader.overwrite_existing_semantics = True
        uploader.overwrite_existing_annotations = True

        rec = StandardImageRecord(
            keyname="20250519083559000_A",
            gps_time="2025-05-19T08:35:59.000",
            gps_x=121.5,
            gps_y=25.04,
            seq=1,
            speed=31.0,           # 舊值為 "20" -> 應觸發 delete 20 + add 31
            heading=88.6,         # 舊值已為 89 -> 方位角無變更，heading 應傳 None
            ai_percentage=55.22,  # 舊值已為 "55.22" -> 無變更，不重複送
            annotations=(
                StandardAnnotation(
                    label_key="detection_label",
                    label_value="標線人行道",
                    bbox_norm=(0.5, 0.5, 0.2, 0.4),  # 對應像素 [768, 324, 1152, 756]
                ),
            ),
        )

        # DB 中既有狀態：
        # 1. 同位置外框 (ann-same-shape) 帶有舊標籤 "舊標線" -> 應更新為 "標線人行道"
        # 2. 已廢棄位置外框 (ann-stale-shape) 帶有 "誤判框" -> 應自動送出 delete 清除該外框
        uploaded_map = {
            "20250519083559000_A": PictureDBRecord(
                keyname="20250519083559000_A",
                picture_id="pic-uuid-123",
                collection_id="col-uuid-456",
                width=1920,
                height=1080,
                existing_heading=89,
                existing_semantics=(
                    ("keyname", "20250519083559000_A"),
                    ("speed", "20"),
                    ("ai_percentage", "55.22"),
                ),
                existing_annotations=(
                    AnnotationDBRecord(
                        annotation_id="ann-same-shape",
                        shape={
                            "type": "Polygon",
                            "coordinates": [
                                [[768, 324], [768, 756], [1152, 756], [1152, 324], [768, 324]]
                            ],
                        },
                        semantics=(("detection_label", "舊標線"),),
                    ),
                    AnnotationDBRecord(
                        annotation_id="ann-stale-shape",
                        shape={
                            "type": "Polygon",
                            "coordinates": [
                                [[10, 10], [10, 50], [50, 50], [50, 10], [10, 10]]
                            ],
                        },
                        semantics=(("detection_label", "誤判框"),),
                    ),
                ),
            )
        }

        res = await uploader.backfill_sequence(
            records=[rec],
            uploaded_pictures=uploaded_map,
            default_collection_id="col-uuid-456",
        )
        self.assertEqual(res["successful"], 1)

        # 1. 驗證 Picture Semantics 只針對變更的 speed 送出 delete + add，且 heading 因相同為 None
        mock_api.update_item_metadata.assert_awaited_once()
        meta_kwargs = mock_api.update_item_metadata.await_args.kwargs
        self.assertIsNone(meta_kwargs["heading"])
        self.assertEqual(
            meta_kwargs["semantics"],
            [
                {"key": "speed", "value": "20", "action": "delete"},
                {"key": "speed", "value": "31", "action": "add"},
            ],
        )

        # 2. 驗證 Annotations：不需 POST 新框，而是對 ann-same-shape 更新標籤、對 ann-stale-shape 刪除標籤
        mock_api.create_item_annotation.assert_not_awaited()
        self.assertEqual(mock_api.patch_item_annotation.await_count, 2)

        patch_calls = {
            c.kwargs["annotation_id"]: c.kwargs["semantics"]
            for c in mock_api.patch_item_annotation.await_args_list
        }
        self.assertEqual(
            patch_calls["ann-same-shape"],
            [
                {"key": "detection_label", "value": "舊標線", "action": "delete"},
                {"key": "detection_label", "value": "標線人行道", "action": "add"},
            ],
        )
        self.assertEqual(
            patch_calls["ann-stale-shape"],
            [
                {"key": "detection_label", "value": "誤判框", "action": "delete"},
            ],
        )

    async def test_pipeline_upload_single_sequence_in_backfill_mode(self):
        """驗證 Pipeline 在 backfill 模式下透過 DB 反查並補寫 Collection 與 Item 屬性"""
        pipeline = GeoVisioUploadPipeline(mode="backfill")
        pipeline.api_client = MagicMock()
        pipeline.api_client.update_collection_semantics = AsyncMock(return_value=True)

        pipeline.dedup_checker = MagicMock()
        pipeline.dedup_checker.db_pool = MagicMock()
        pipeline.dedup_checker.get_sequence_db_state = AsyncMock(
            return_value=SequenceDBState(
                collection_id="col-uuid-999",
                uploaded_pictures={
                    "20250519083559000_A": PictureDBRecord(
                        keyname="20250519083559000_A",
                        picture_id="pic-uuid-001",
                        collection_id="col-uuid-999",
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

        df = pd.DataFrame(
            [
                {
                    "KeyName": "20250519083559000_A",
                    "GPSTime": "2025-05-19T08:35:59.000Z",
                    "GPS_X": 121.5,
                    "GPS_Y": 25.04,
                    "speed": 25,
                    "AIpercentage": 40.0,
                    "heading": 180.0,
                    "detections": [{"xc": 0.5, "yc": 0.5, "w": 0.1, "h": 0.1, "label": "標線人行道"}],
                }
            ]
        )

        cid = await pipeline.upload_single_sequence(
            seq_data=df,
            seq_id="0",
            collection_date=datetime.date(2025, 5, 19),
            subproject_name="Subproject_1_sidewalk_markline",
        )

        self.assertEqual(cid, "col-uuid-999")
        pipeline.api_client.update_collection_semantics.assert_awaited_once()
        pipeline.uploader.backfill_sequence.assert_awaited_once()



    async def test_backfill_sequence_dry_run_no_writes_and_stats_match_actual(self):
        """
        驗證回填模式 dry-run 預覽：
        1. dry-run 時 mock API 沒有任何寫入方法被呼叫 (update_item_metadata, create_item_annotation, patch_item_annotation)
        2. dry-run 的預計變更統計與實際執行的統計數字完全一致 (matched, skipped, semantics_added/deleted, annotations_added/deleted, heading_patched, unchanged)
        """
        rec1 = StandardImageRecord(
            keyname="20250519083559000_A",
            seq=1,
            gps_time="2025-05-19T08:35:59.000Z",
            gps_x=121.5,
            gps_y=25.04,
            speed=31,
            ai_percentage=40.0,
            heading=90.0,
            annotations=(
                StandardAnnotation(
                    label_key="detection_label",
                    label_value="新標線",
                    bbox_norm=(0.5, 0.5, 0.1, 0.1),
                    confidence=0.88,
                ),
            ),
        )

        rec2 = StandardImageRecord(
            keyname="20250519083600000_A",
            seq=2,
            gps_time="2025-05-19T08:36:00.000Z",
            gps_x=121.5001,
            gps_y=25.0401,
            speed=20,
            ai_percentage=50.0,
            heading=180.0,
            annotations=(
                StandardAnnotation(
                    label_key="detection_label",
                    label_value="既有標線",
                    shape_px=[10, 10, 50, 50],
                    confidence=0.95,
                ),
            ),
        )

        rec3 = StandardImageRecord(
            keyname="20250519083601000_A",
            seq=3,
            gps_time="2025-05-19T08:36:01.000Z",
            gps_x=121.5002,
            gps_y=25.0402,
        )

        records = [rec1, rec2, rec3]

        uploaded_map = {
            "20250519083559000_A": PictureDBRecord(
                keyname="20250519083559000_A",
                picture_id="pic-uuid-001",
                collection_id="col-uuid-123",
                width=1920,
                height=1080,
                existing_heading=180,
                existing_semantics=(
                    ("keyname", "20250519083559000_A"),
                    ("speed", "20"),
                    ("ai_percentage", "40"),
                ),
                existing_annotations=(
                    AnnotationDBRecord(
                        annotation_id="ann-old-stale",
                        shape=[100, 100, 200, 200],
                        semantics=(("detection_label", "誤判舊框"),),
                    ),
                ),
            ),
            "20250519083600000_A": PictureDBRecord(
                keyname="20250519083600000_A",
                picture_id="pic-uuid-002",
                collection_id="col-uuid-123",
                width=1920,
                height=1080,
                existing_heading=180,
                existing_semantics=(
                    ("keyname", "20250519083600000_A"),
                    ("speed", "20"),
                    ("ai_percentage", "50"),
                ),
                existing_annotations=(
                    AnnotationDBRecord(
                        annotation_id="ann-identical",
                        shape=[10, 10, 50, 50],
                        semantics=(
                            ("detection_label", "既有標線"),
                            ("detection_confidence[detection_label=既有標線]", "0.95"),
                        ),
                    ),
                ),
            ),
        }

        # ---------------------------------------------------------
        # 1. 執行 dry-run
        # ---------------------------------------------------------
        dry_mock_api = MagicMock()
        dry_mock_api.update_item_metadata = AsyncMock(return_value=True)
        dry_mock_api.create_item_annotation = AsyncMock(return_value={"id": "new-ann-id"})
        dry_mock_api.patch_item_annotation = AsyncMock(return_value=True)

        dry_uploader = ImageUploader(api_client=dry_mock_api, dry_run=True)
        dry_res = await dry_uploader.backfill_sequence(
            records=records,
            uploaded_pictures=uploaded_map,
            default_collection_id="col-uuid-123",
        )

        # 驗證 dry-run 下 mock API 沒有任何寫入方法被呼叫
        dry_mock_api.update_item_metadata.assert_not_called()
        dry_mock_api.create_item_annotation.assert_not_called()
        dry_mock_api.patch_item_annotation.assert_not_called()

        # 驗證 dry-run 統計數字
        self.assertEqual(dry_res["total"], 3)
        self.assertEqual(dry_res["matched"], 2)
        self.assertEqual(dry_res["skipped"], 1)
        self.assertEqual(dry_res["semantics_added"], 1)     # speed 20 -> 31
        self.assertEqual(dry_res["semantics_deleted"], 1)   # speed 20 -> 31
        self.assertEqual(dry_res["annotations_added"], 1)   # 1 個新框
        self.assertEqual(dry_res["annotations_deleted"], 1) # 1 個過期框
        self.assertEqual(dry_res["heading_patched"], 1)     # rec1 heading 180 -> 90
        self.assertEqual(dry_res["unchanged"], 1)           # rec2 完全無需變更

        # ---------------------------------------------------------
        # 2. 執行實際回填 (dry_run=False)
        # ---------------------------------------------------------
        actual_mock_api = MagicMock()
        actual_mock_api.update_item_metadata = AsyncMock(return_value=True)
        actual_mock_api.create_item_annotation = AsyncMock(return_value={"id": "new-ann-id"})
        actual_mock_api.patch_item_annotation = AsyncMock(return_value=True)

        actual_uploader = ImageUploader(api_client=actual_mock_api, dry_run=False)
        actual_res = await actual_uploader.backfill_sequence(
            records=records,
            uploaded_pictures=uploaded_map,
            default_collection_id="col-uuid-123",
        )

        # 驗證實際執行時 mock API 有被正確呼叫
        actual_mock_api.update_item_metadata.assert_awaited_once()
        actual_mock_api.create_item_annotation.assert_awaited_once()
        actual_mock_api.patch_item_annotation.assert_awaited_once()

        # 驗證 dry-run 與實際執行的統計數字完全一致
        self.assertEqual(dry_res["total"], actual_res["total"])
        self.assertEqual(dry_res["matched"], actual_res["matched"])
        self.assertEqual(dry_res["skipped"], actual_res["skipped"])
        self.assertEqual(dry_res["semantics_added"], actual_res["semantics_added"])
        self.assertEqual(dry_res["semantics_deleted"], actual_res["semantics_deleted"])
        self.assertEqual(dry_res["annotations_added"], actual_res["annotations_added"])
        self.assertEqual(dry_res["annotations_deleted"], actual_res["annotations_deleted"])
        self.assertEqual(dry_res["heading_patched"], actual_res["heading_patched"])
        self.assertEqual(dry_res["unchanged"], actual_res["unchanged"])

    async def test_backfill_sequence_dry_run_idempotency_preview(self):
        """驗證冪等性預覽：當既有資料已與 CSV 完全一致時，dry-run 預估變更均為 0，且 unchanged == matched"""
        rec = StandardImageRecord(
            keyname="20250519083559000_A",
            seq=1,
            gps_time="2025-05-19T08:35:59.000Z",
            gps_x=121.5,
            gps_y=25.04,
            speed=20,
            ai_percentage=40.0,
            heading=180.0,
            annotations=(
                StandardAnnotation(
                    label_key="detection_label",
                    label_value="標線",
                    shape_px=[10, 10, 50, 50],
                    confidence=0.9,
                ),
            ),
        )

        uploaded_map = {
            "20250519083559000_A": PictureDBRecord(
                keyname="20250519083559000_A",
                picture_id="pic-uuid-001",
                collection_id="col-uuid-123",
                width=1920,
                height=1080,
                existing_heading=180,
                existing_semantics=(
                    ("keyname", "20250519083559000_A"),
                    ("speed", "20"),
                    ("ai_percentage", "40"),
                ),
                existing_annotations=(
                    AnnotationDBRecord(
                        annotation_id="ann-1",
                        shape=[10, 10, 50, 50],
                        semantics=(
                            ("detection_label", "標線"),
                            ("detection_confidence[detection_label=標線]", "0.9"),
                        ),
                    ),
                ),
            )
        }

        mock_api = MagicMock()
        mock_api.update_item_metadata = AsyncMock(return_value=True)
        mock_api.create_item_annotation = AsyncMock(return_value={"id": "ann-1"})
        mock_api.patch_item_annotation = AsyncMock(return_value=True)

        uploader = ImageUploader(api_client=mock_api, dry_run=True)
        res = await uploader.backfill_sequence(
            records=[rec],
            uploaded_pictures=uploaded_map,
            default_collection_id="col-uuid-123",
        )

        mock_api.update_item_metadata.assert_not_called()
        mock_api.create_item_annotation.assert_not_called()
        mock_api.patch_item_annotation.assert_not_called()

        self.assertEqual(res["matched"], 1)
        self.assertEqual(res["skipped"], 0)
        self.assertEqual(res["semantics_added"], 0)
        self.assertEqual(res["semantics_deleted"], 0)
        self.assertEqual(res["annotations_added"], 0)
        self.assertEqual(res["annotations_deleted"], 0)
        self.assertEqual(res["heading_patched"], 0)
        self.assertEqual(res["unchanged"], 1)

    async def test_pipeline_dry_run_skips_collection_semantics_update(self):
        """驗證 Pipeline 在 backfill dry-run 模式下不呼叫 update_collection_semantics"""
        pipeline = GeoVisioUploadPipeline(mode="backfill", dry_run=True)
        pipeline.api_client = MagicMock()
        pipeline.api_client.update_collection_semantics = AsyncMock(return_value=True)

        pipeline.dedup_checker = MagicMock()
        pipeline.dedup_checker.db_pool = MagicMock()
        pipeline.dedup_checker.get_sequence_db_state = AsyncMock(
            return_value=SequenceDBState(
                collection_id="col-uuid-999",
                uploaded_pictures={
                    "20250519083559000_A": PictureDBRecord(
                        keyname="20250519083559000_A",
                        picture_id="pic-uuid-001",
                        collection_id="col-uuid-999",
                        width=1920,
                        height=1080,
                    )
                },
            )
        )

        pipeline.uploader = MagicMock()
        pipeline.uploader.backfill_sequence = AsyncMock(
            return_value={"successful": 1, "failed": 0, "skipped": 0, "total": 1, "matched": 1, "unchanged": 1}
        )

        df = pd.DataFrame(
            [
                {
                    "KeyName": "20250519083559000_A",
                    "GPSTime": "2025-05-19T08:35:59.000Z",
                    "GPS_X": 121.5,
                    "GPS_Y": 25.04,
                    "speed": 25,
                    "AIpercentage": 40.0,
                    "heading": 180.0,
                    "detections": [],
                }
            ]
        )

        cid = await pipeline.upload_single_sequence(
            seq_data=df,
            seq_id="0",
            collection_date=datetime.date(2025, 5, 19),
            subproject_name="Subproject_1_sidewalk_markline",
        )

        self.assertEqual(cid, "col-uuid-999")
        # dry-run 下不可發送 Collection 語意更新
        pipeline.api_client.update_collection_semantics.assert_not_called()
        pipeline.uploader.backfill_sequence.assert_awaited_once()

    async def test_geovisio_api_client_lowest_level_dry_run_interception(self):
        """驗證 GeoVisioAPIClient 最底層 _request 在 dry_run=True 時攔截所有 POST/PATCH/DELETE 寫入"""
        from src.api.geovisio_api_client import GeoVisioAPIClient

        mock_session = MagicMock()
        client = GeoVisioAPIClient(
            base_url="http://192.168.61.1:13000",
            session=mock_session,
            dry_run=True,
        )

        # 呼叫寫入方法
        await client.update_collection_semantics("col-1", [{"key": "k", "value": "v"}])
        await client.update_item_metadata("col-1", "item-1", heading=180)
        await client.create_item_annotation("col-1", "item-1", [0, 0, 10, 10], [{"key": "k", "value": "v"}])
        await client.patch_item_annotation("col-1", "item-1", "ann-1", [{"key": "k", "value": "v"}])

        # 最底層 session.request 絕不可被呼叫
        mock_session.request.assert_not_called()

    def test_cli_and_settings_dry_run_flag(self):
        """驗證 CLI --dry-run 與 Settings.BACKFILL_DRY_RUN"""
        from src.config.settings import Settings
        from src.main import parse_args

        args_default = parse_args([])
        self.assertFalse(args_default.dry_run)

        args_dry = parse_args(["--dry-run"])
        self.assertTrue(args_dry.dry_run)

        # 預設 BACKFILL_DRY_RUN 應為 False
        self.assertFalse(Settings.BACKFILL_DRY_RUN)


    async def test_upload_sequence_dry_run_with_existing_collection_no_post_called(self):
        """
        驗證續傳路徑 (已存在 Collection) 下若 dry_run=True，
        mock 的 session.post 完全不會被呼叫。
        """
        rec = StandardImageRecord(
            keyname="20250519083559000_A",
            seq=1,
            gps_time="2025-05-19T08:35:59.000Z",
            gps_x=121.5,
            gps_y=25.04,
            speed=20,
            ai_percentage=40.0,
            heading=180.0,
        )

        mock_api = MagicMock()
        mock_api.base_url = "http://192.168.61.1:13000"
        mock_api.auth_config = None

        uploader = ImageUploader(api_client=mock_api, dry_run=True)
        mock_session = MagicMock()
        mock_session.post = MagicMock()
        uploader.session = mock_session

        res = await uploader.upload_sequence([rec], collection_id="existing-col-123")

        # 驗證 session.post 完全未被呼叫
        mock_session.post.assert_not_called()
        self.assertEqual(res["successful"], 1)
        self.assertEqual(res["failed"], 0)

    async def test_main_dry_run_rejects_non_backfill_mode(self):
        """
        驗證 main.py 若偵測到 --dry-run 搭配非 backfill 模式 (如 upload)，
        必須直接以明確的錯誤訊息結束 (sys.exit(1))。
        """
        from src.config.settings import Settings
        from src.main import main

        # 1. 明確傳入 --mode upload
        with self.assertRaises(SystemExit) as cm:
            await main(["--dry-run", "--mode", "upload"])
        self.assertEqual(cm.exception.code, 1)

        # 2. 預設模式為 upload 時單獨傳入 --dry-run
        orig_mode = Settings.PIPELINE_MODE
        try:
            Settings.PIPELINE_MODE = "upload"
            with self.assertRaises(SystemExit) as cm2:
                await main(["--dry-run"])
            self.assertEqual(cm2.exception.code, 1)
        finally:
            Settings.PIPELINE_MODE = orig_mode
            Settings.BACKFILL_DRY_RUN = False

if __name__ == "__main__":
    unittest.main()
