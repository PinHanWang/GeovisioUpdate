"""
測試 StandardImageRecord.to_upload_set_file_payload 與 SequenceBatch.upload_set_id
"""
import datetime
import json
import unittest

from src.models.schema import SequenceBatch, StandardAnnotation, StandardImageRecord


class TestUploadSetFilePayload(unittest.TestCase):
    def test_payload_basic_semantics(self):
        rec = StandardImageRecord(
            keyname="20260721093956638_TEST",
            seq=1,
            gps_time="2026-07-21T09:39:56.638Z",
            gps_x=121.5,
            gps_y=25.0,
            speed=45.5,
            ai_percentage=88.2,
        )
        payload = rec.to_upload_set_file_payload(
            include_keyname=True,
            include_ai_percentage=True,
            enable_annotations=False,
        )
        self.assertIn("semantics", payload)
        self.assertNotIn("annotations", payload)

        sem_list = json.loads(payload["semantics"])
        sem_map = {item["key"]: item["value"] for item in sem_list}
        self.assertEqual(sem_map.get("keyname"), "20260721093956638_TEST")
        self.assertEqual(sem_map.get("speed"), "45.5")
        self.assertEqual(sem_map.get("ai_percentage"), "88.2")

    def test_payload_flag_combinations(self):
        rec = StandardImageRecord(
            keyname="20260721093956638_TEST",
            seq=1,
            gps_time="2026-07-21T09:39:56.638Z",
            gps_x=121.5,
            gps_y=25.0,
            speed=30,
            ai_percentage=90.0,
        )
        # 關閉 keyname 與 ai_percentage
        payload = rec.to_upload_set_file_payload(
            include_keyname=False,
            include_ai_percentage=False,
            enable_annotations=False,
        )
        sem_list = json.loads(payload["semantics"])
        sem_keys = {item["key"] for item in sem_list}
        self.assertNotIn("keyname", sem_keys)
        self.assertNotIn("ai_percentage", sem_keys)
        self.assertIn("speed", sem_keys)

    def test_payload_with_annotations_enabled(self):
        ann = StandardAnnotation(
            label_key="osm|traffic_sign",
            label_value="stop",
            shape_px=[10, 20, 30, 40],
            confidence=0.95,
        )
        rec = StandardImageRecord(
            keyname="20260721093956638_TEST",
            seq=1,
            gps_time="2026-07-21T09:39:56.638Z",
            gps_x=121.5,
            gps_y=25.0,
            annotations=(ann,),
        )
        # 啟用 annotations
        payload = rec.to_upload_set_file_payload(
            enable_annotations=True,
        )
        self.assertIn("annotations", payload)
        ann_list = json.loads(payload["annotations"])
        self.assertEqual(len(ann_list), 1)
        self.assertEqual(ann_list[0]["shape"], [10, 20, 30, 40])
        self.assertEqual(ann_list[0]["semantics"][0]["key"], "osm|traffic_sign")
        self.assertEqual(ann_list[0]["semantics"][0]["value"], "stop")

    def test_sequence_batch_upload_set_id_optional(self):
        # 舊式呼叫不傳 upload_set_id 仍可正常建立且預設為 None
        batch = SequenceBatch(
            sequence_id="seq-1",
            collection_date=datetime.date(2026, 7, 21),
            title="Test Batch",
        )
        self.assertIsNone(batch.upload_set_id)

        # 帶 upload_set_id
        batch_with_id = SequenceBatch(
            sequence_id="seq-1",
            collection_date=datetime.date(2026, 7, 21),
            title="Test Batch",
            upload_set_id="us-uuid-789",
        )
        self.assertEqual(batch_with_id.upload_set_id, "us-uuid-789")
