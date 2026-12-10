"""
標準格式 bbox_norm 的延後換算測試

問題背景：標準 Adapter 原本在「讀檔階段」就用影像檔換算 bbox_norm，沒有圖檔又沒設
fallback_image_size 時直接丟掉該辨識框。回填模式沒有照片檔，寬高在資料庫，
所以用標準格式回填 AI 辨識結果時，所有 bbox_norm 辨識框都會遺失。

修正：讀檔時保留 bbox_norm，寫入時才用伺服器回應或資料庫的實際寬高換算。
"""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

from src.adapters.standard_adapter import StandardSchemaAdapter
from src.api.image_uploader import ImageUploader
from src.models.schema import PictureDBRecord


def _write_jsonl(folder: Path, annotations: list) -> Path:
    item = {
        "keyname": "BBOX_01",
        "capture_time": "2026-10-22T08:00:00.000Z",
        "lon": 121.50,
        "lat": 25.00,
        "sequence_id": "s1",
        "annotations": annotations,
    }
    path = folder / "ai_output.jsonl"
    path.write_text(json.dumps(item), encoding="utf-8")
    return path


class TestBboxNormDeferral(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)

    def _load_record(self, annotations: list):
        path = _write_jsonl(self.tmp_path, annotations)
        batches = StandardSchemaAdapter(fallback_image_size=None).load_batches(path)
        return batches[0][1][0].records[0]

    def test_deferred_bbox_resolves_with_write_time_dimensions(self):
        """同一個延後的 bbox_norm，依寫入時給的寬高換算出不同像素外框"""
        rec = self._load_record([
            {"bbox_norm": [0.5, 0.5, 0.2, 0.4], "label_value": "標線人行道"},
        ])
        self.assertIsNone(rec.annotations[0].shape_px)

        small = rec.build_annotation_payloads(img_width=1280, img_height=720)
        large = rec.build_annotation_payloads(img_width=3840, img_height=2160)
        self.assertEqual(small[0]["shape"], [512, 216, 768, 504])
        self.assertEqual(large[0]["shape"], [1536, 648, 2304, 1512])

    def test_known_dimensions_at_load_still_resolve_immediately(self):
        """讀檔時已有寬高（設定 fallback_image_size）的行為不變：直接換算並保留 bbox_norm"""
        path = _write_jsonl(self.tmp_path, [
            {"bbox_norm": [0.5, 0.5, 0.2, 0.4], "label_value": "標線人行道"},
        ])
        rec = StandardSchemaAdapter(fallback_image_size=(1920, 1080)).load_batches(path)[0][1][0].records[0]
        ann = rec.annotations[0]
        self.assertEqual(ann.shape_px, [768, 324, 1152, 756])
        self.assertEqual(ann.bbox_norm, (0.5, 0.5, 0.2, 0.4))

    def test_invalid_bbox_is_not_written_instead_of_guessed(self):
        """寬或高為 0 的無效外框，寫入時仍會被排除，不會因為延後換算而被硬寫"""
        rec = self._load_record([
            {"bbox_norm": [0.5, 0.5, 0.0, 0.4], "label_value": "無效框"},
        ])
        self.assertEqual(len(rec.annotations), 1)
        self.assertEqual(rec.build_annotation_payloads(img_width=1920, img_height=1080), [])


class TestStandardJsonlBackfillUsesDatabaseDimensions(unittest.IsolatedAsyncioTestCase):
    """回填的實際情境：只有 bbox_norm、沒有照片檔，寬高來自資料庫"""

    async def test_backfill_converts_bbox_norm_with_database_width_and_height(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = _write_jsonl(Path(tmp), [
                {"bbox_norm": [0.5, 0.5, 0.2, 0.4], "label_value": "標線人行道"},
            ])
            rec = StandardSchemaAdapter(fallback_image_size=None).load_batches(path)[0][1][0].records[0]

        mock_api = MagicMock()
        mock_api.session = MagicMock()
        mock_api.update_collection_semantics = AsyncMock(return_value=True)
        mock_api.update_item_metadata = AsyncMock(return_value=True)
        mock_api.create_item_annotation = AsyncMock(return_value={"id": "ann-1"})
        mock_api.patch_item_annotation = AsyncMock(return_value=True)

        uploader = ImageUploader(api_client=mock_api)
        uploader.enable_semantics_upload = True
        uploader.enable_annotations_upload = True

        uploaded = {
            "BBOX_01": PictureDBRecord(
                keyname="BBOX_01",
                picture_id="pic-1",
                collection_id="col-1",
                width=1280,
                height=720,
            )
        }
        res = await uploader.backfill_sequence(
            records=[rec],
            uploaded_pictures=uploaded,
            default_collection_id="col-1",
        )

        self.assertEqual(res["successful"], 1)
        mock_api.create_item_annotation.assert_awaited_once()
        shape = mock_api.create_item_annotation.await_args.kwargs["shape"]
        # 用資料庫的 1280x720 換算，而不是猜 1920x1080（那會得到 [768, 324, 1152, 756]）
        self.assertEqual(shape, [512, 216, 768, 504])


if __name__ == "__main__":
    unittest.main()
