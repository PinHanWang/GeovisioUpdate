"""
屬性寫入範圍開關測試

背景：回填破損標線資料時，只想寫「照片層級的案號」與「辨識框」。
但原本 ENABLE_SEMANTICS_UPLOAD 是一個總開關，打開照片屬性就會連帶：
  1. 把 project、capture_date、sequence_id 等序列屬性寫進每一個既有的正式序列
  2. 在每張照片加上 keyname 標籤
所以拆出兩個預設行為不變的開關：
  ENABLE_COLLECTION_SEMANTICS_UPLOAD（預設 True）：是否寫入序列屬性
  ENABLE_KEYNAME_SEMANTIC（預設 True）：照片屬性是否帶 keyname 標籤
"""

import datetime
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from src.adapters.standard_adapter import StandardSchemaAdapter
from src.api.image_uploader import ImageUploader
from src.config.settings import Settings
from src.models.schema import PictureDBRecord, SequenceBatch, SequenceDBState, StandardImageRecord
from src.upload_pipeline import GeoVisioUploadPipeline


def _record(**kw) -> StandardImageRecord:
    base = dict(keyname="K1", gps_time="2026-04-22T10:31:32.809+08:00", gps_x=121.5, gps_y=25.0, seq=1)
    base.update(kw)
    return StandardImageRecord(**base)


class TestCollectionSemanticsFlag(unittest.IsolatedAsyncioTestCase):
    def _pipeline(self):
        pipeline = GeoVisioUploadPipeline(adapter_name="standard")
        pipeline.api_client = MagicMock()
        pipeline.api_client.update_collection_semantics = AsyncMock(return_value=True)
        return pipeline

    def _batch(self) -> SequenceBatch:
        return SequenceBatch(
            sequence_id="seq-1",
            collection_date=datetime.date(2026, 4, 22),
            title="t",
            project_name="StandardUpload",
            records=[_record()],
        )

    async def test_default_still_writes_collection_semantics(self):
        pipeline = self._pipeline()
        with patch.object(Settings, "ENABLE_SEMANTICS_UPLOAD", True):
            await pipeline._sync_collection_semantics("col-1", self._batch(), SequenceDBState())
        pipeline.api_client.update_collection_semantics.assert_awaited_once()

    async def test_flag_off_writes_no_collection_semantics_even_if_photo_semantics_on(self):
        pipeline = self._pipeline()
        with patch.object(Settings, "ENABLE_SEMANTICS_UPLOAD", True), \
                patch.object(Settings, "ENABLE_COLLECTION_SEMANTICS_UPLOAD", False):
            await pipeline._sync_collection_semantics("col-1", self._batch(), SequenceDBState())
        pipeline.api_client.update_collection_semantics.assert_not_awaited()


class TestKeynameSemanticFlag(unittest.IsolatedAsyncioTestCase):
    def test_default_includes_keyname_tag(self):
        keys = [s["key"] for s in _record().build_picture_semantics()]
        self.assertIn("keyname", keys)

    def test_can_exclude_keyname_tag_and_keep_other_semantics(self):
        from src.models.schema import SemanticTag

        rec = _record(semantics=(SemanticTag(key="case_no", value="2026年第一分案"),))
        sem = rec.build_picture_semantics(include_keyname=False)
        self.assertEqual(sem, [{"key": "case_no", "value": "2026年第一分案", "action": "add"}])

    def test_default_includes_ai_percentage_tag(self):
        rec = _record(speed=24.0, ai_percentage=54.81)
        sem = {s["key"]: s["value"] for s in rec.build_picture_semantics()}
        self.assertEqual(sem["ai_percentage"], "54.81")

    def test_can_exclude_ai_percentage_and_keep_speed(self):
        rec = _record(speed=24.0, ai_percentage=54.81)
        sem = {s["key"]: s["value"] for s in rec.build_picture_semantics(include_ai_percentage=False)}
        self.assertNotIn("ai_percentage", sem)
        self.assertEqual(sem["speed"], "24")
        self.assertIn("keyname", sem)

    async def test_uploader_honours_ai_percentage_flag(self):
        mock_api = MagicMock()
        mock_api.session = MagicMock()
        mock_api.update_item_metadata = AsyncMock(return_value=True)
        uploader = ImageUploader(api_client=mock_api)
        uploader.enable_semantics_upload = True
        uploader.enable_annotations_upload = False
        uploader.enable_ai_percentage_semantic = False

        await uploader._apply_post_upload_attributes(
            collection_id="col-1", picture_id="pic-1", record=_record(speed=24.0, ai_percentage=54.81),
            img_width=1920, img_height=1080,
        )
        keys = [s["key"] for s in mock_api.update_item_metadata.await_args.kwargs["semantics"]]
        self.assertNotIn("ai_percentage", keys)
        self.assertIn("speed", keys)

    def test_settings_default_keeps_ai_percentage(self):
        self.assertTrue(Settings.ENABLE_AI_PERCENTAGE_SEMANTIC)

    async def test_uploader_honours_flag_when_patching_photo(self):
        from src.models.schema import SemanticTag

        mock_api = MagicMock()
        mock_api.session = MagicMock()
        mock_api.update_item_metadata = AsyncMock(return_value=True)
        mock_api.create_item_annotation = AsyncMock(return_value={"id": "a"})
        uploader = ImageUploader(api_client=mock_api)
        uploader.enable_semantics_upload = True
        uploader.enable_annotations_upload = False
        uploader.enable_keyname_semantic = False

        rec = _record(semantics=(SemanticTag(key="case_no", value="2026年第一分案"),))
        await uploader._apply_post_upload_attributes(
            collection_id="col-1", picture_id="pic-1", record=rec, img_width=1920, img_height=1080,
        )
        sem = mock_api.update_item_metadata.await_args.kwargs["semantics"]
        self.assertEqual([s["key"] for s in sem], ["case_no"])


class TestBackfillWritesOnlyCaseAndAnnotations(unittest.IsolatedAsyncioTestCase):
    """真實回填情境的安全測試：標準 JSONL，只寫照片案號與辨識框"""

    def _load(self, tmp: str):
        lines = [
            {"keyname": "P1", "capture_time": "2026-04-22T10:31:32.809+08:00", "lon": 121.5, "lat": 25.0,
             "sequence_id": "s1",
             "semantics": [{"key": "case_no", "value": "2025年第一分案"}, {"key": "case_no", "value": "2026年第一分案"}],
             "annotations": [{"bbox_norm": [0.5, 0.5, 0.2, 0.4], "label_key": "marking_type", "label_value": "停止線",
                              "model_name": "TMS_TrafficLine_Broken"}]},
        ]
        path = Path(tmp) / "x.jsonl"
        path.write_text("\n".join(json.dumps(x, ensure_ascii=False) for x in lines), encoding="utf-8")
        batches = StandardSchemaAdapter(fallback_image_size=None).load_batches(path)
        return [r for _, bl in batches for b in bl for r in b.records]

    def _uploader(self):
        mock_api = MagicMock()
        mock_api.session = MagicMock()
        mock_api.update_collection_semantics = AsyncMock(return_value=True)
        mock_api.update_item_metadata = AsyncMock(return_value=True)
        mock_api.create_item_annotation = AsyncMock(return_value={"id": "ann-1"})
        mock_api.patch_item_annotation = AsyncMock(return_value=True)
        uploader = ImageUploader(api_client=mock_api)
        uploader.enable_semantics_upload = True       # 照片層級案號要寫
        uploader.enable_annotations_upload = True     # 辨識框要寫
        uploader.enable_heading_calculation = False   # 不動既有方位角
        uploader.enable_keyname_semantic = False      # 不額外加 keyname 標籤
        return uploader, mock_api

    async def test_only_case_semantics_and_annotations_are_written(self):
        with tempfile.TemporaryDirectory() as tmp:
            records = self._load(tmp)
        uploader, mock_api = self._uploader()
        picture = PictureDBRecord(keyname="P1", picture_id="pic-1", collection_id="col-1", width=1920, height=1080)
        res = await uploader.backfill_sequence(records=records, uploaded_pictures={"P1": picture}, default_collection_id="col-1")

        self.assertEqual(res["successful"], 1)
        # 照片屬性：只有兩個案號，沒有 keyname、沒有方位角
        kwargs = mock_api.update_item_metadata.await_args.kwargs
        self.assertEqual(sorted((s["key"], s["value"]) for s in kwargs["semantics"]),
                         [("case_no", "2025年第一分案"), ("case_no", "2026年第一分案")])
        self.assertIsNone(kwargs.get("heading"))
        # 辨識框：一個，帶模型欄位
        mock_api.create_item_annotation.assert_awaited_once()
        ann = mock_api.create_item_annotation.await_args.kwargs
        self.assertEqual(ann["shape"], [768, 324, 1152, 756])
        self.assertIn({"key": "detection_model[marking_type=停止線]", "value": "TMS_TrafficLine_Broken", "action": "add"},
                      ann["semantics"])
        # 完全沒有碰序列
        mock_api.update_collection_semantics.assert_not_awaited()

    async def test_rerun_with_same_data_writes_nothing_for_photo_semantics(self):
        with tempfile.TemporaryDirectory() as tmp:
            records = self._load(tmp)
        uploader, mock_api = self._uploader()
        picture = PictureDBRecord(
            keyname="P1", picture_id="pic-1", collection_id="col-1", width=1920, height=1080,
            existing_semantics=(("case_no", "2025年第一分案"), ("case_no", "2026年第一分案")),
        )
        await uploader.backfill_sequence(records=records, uploaded_pictures={"P1": picture}, default_collection_id="col-1")
        mock_api.update_item_metadata.assert_not_awaited()  # 照片屬性已一致，不重送


if __name__ == "__main__":
    unittest.main()
