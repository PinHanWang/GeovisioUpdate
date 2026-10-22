"""
破損標線轉換工具測試

使用小型合成資料（不含任何真實設施資料），驗證：
- 檔名、時間、座標、外框的解析
- 重複外框去除、無效列處理、GeoVisio 找不到的照片略過
- 模型名稱有指定才寫入、沒指定有明確標記
- 輸出能通過 StandardSchemaAdapter 的驗證並讀回，bbox_norm 保留到寫入時才換算
"""

import json
import tempfile
import unittest
from pathlib import Path

from src.adapters.standard_adapter import StandardSchemaAdapter
from src.tools.broken_marking_to_standard import (
    CASE_KEY,
    DEFAULT_MODEL_NAME,
    FACILITY_KEY,
    LABEL_KEY,
    convert_rows,
    extract_keyname,
    keyname_to_iso,
    main,
    parse_bbox,
    parse_point,
)

KEY_A = "20260422103132809_S966JPEB0"
KEY_B = "20250627140344239_S9700PGCU"
KEY_C = "20250627140345240_S9700PGCV"


def make_row(keyname=KEY_A, facility="TPE-1", label="左轉箭頭", box=("0.4922", "0.7883", "0.0966", "0.1153"),
             geometry="POINT(121.507977 25.022399)", case="2026005", **override):
    row = {
        "FacilityID": facility,
        "MarkingName": label,
        "SignPhotoPath": f"./broken_marking_picture/b0/27/{keyname}.jpg",
        "LastUpdateTime": "2026-04-22 10:31:32",
        "xc": box[0], "yc": box[1], "w": box[2], "h": box[3],
        "geometry": geometry,
        "Case": case,
    }
    row.update(override)
    return row


class TestParsing(unittest.TestCase):
    def test_extract_keyname(self):
        self.assertEqual(extract_keyname(f"./a/b/{KEY_A}.jpg"), KEY_A)
        self.assertEqual(extract_keyname(f"./a/b/{KEY_A}.JPG"), KEY_A)
        self.assertIsNone(extract_keyname("./a/b/not_a_key.jpg"))
        self.assertIsNone(extract_keyname(None))

    def test_keyname_to_iso_adds_taipei_offset(self):
        self.assertEqual(keyname_to_iso(KEY_A), "2026-04-22T10:31:32.809+08:00")

    def test_keyname_to_iso_rejects_impossible_time(self):
        with self.assertRaises(ValueError):
            keyname_to_iso("20261332103132809_XXXX")  # 13 月不存在

    def test_parse_point(self):
        self.assertEqual(parse_point("POINT(121.507977 25.022399)"), (121.507977, 25.022399))
        self.assertIsNone(parse_point("POINT(500 25)"))
        self.assertIsNone(parse_point("LINESTRING(1 2, 3 4)"))
        self.assertIsNone(parse_point(None))

    def test_parse_bbox(self):
        self.assertEqual(parse_bbox(make_row()), (0.4922, 0.7883, 0.0966, 0.1153))
        self.assertIsNone(parse_bbox(make_row(xc="abc")))
        self.assertIsNone(parse_bbox(make_row(w="0")))
        self.assertIsNone(parse_bbox(make_row(xc="1.2")))
        self.assertIsNotNone(parse_bbox(make_row(w="1.000000")))  # 寬度剛好等於影像寬度是合法的


class TestConvertRows(unittest.TestCase):
    def test_groups_rows_into_one_record_per_photo(self):
        rows = [
            make_row(KEY_A, "F1", "左轉箭頭"),
            make_row(KEY_A, "F2", "停止線", box=("0.3", "0.4", "0.1", "0.2")),
            make_row(KEY_B, "F3", "車道線", box=("0.5", "0.5", "0.2", "0.2"), case="1"),
        ]
        records, report = convert_rows(rows)
        self.assertEqual(report["output_photos"], 2)
        self.assertEqual(report["output_annotations"], 3)
        by_key = {r["keyname"]: r for r in records}
        self.assertEqual(len(by_key[KEY_A]["annotations"]), 2)
        self.assertEqual(by_key[KEY_A]["capture_time"], "2026-04-22T10:31:32.809+08:00")
        self.assertEqual((by_key[KEY_A]["lon"], by_key[KEY_A]["lat"]), (121.507977, 25.022399))

    def test_annotation_fields(self):
        records, _ = convert_rows([make_row(KEY_A, "F1", "左轉箭頭", case="2026005")], model_name="YOLOv11/1.0")
        ann = records[0]["annotations"][0]
        self.assertEqual(ann["bbox_norm"], [0.4922, 0.7883, 0.0966, 0.1153])
        self.assertEqual(ann["label_key"], LABEL_KEY)
        self.assertEqual(ann["label_value"], "左轉箭頭")
        self.assertEqual(ann["model_name"], "YOLOv11/1.0")
        extras = {e["key"]: e["value"] for e in ann["extra_semantics"]}
        self.assertEqual(extras, {FACILITY_KEY: "F1", CASE_KEY: "2026005"})

    def test_model_name_only_written_when_given(self):
        rows = [make_row()]
        with_model, rep1 = convert_rows(rows, model_name="YOLOv11/1.0")
        without_model, rep2 = convert_rows(rows)
        self.assertIn("model_name", with_model[0]["annotations"][0])
        self.assertNotIn("model_name", without_model[0]["annotations"][0])
        self.assertFalse(rep1["model_name_missing"])
        self.assertTrue(rep2["model_name_missing"])

    def test_exact_duplicate_box_is_dropped_and_reported(self):
        rows = [make_row(KEY_A, "F1"), make_row(KEY_A, "F2")]  # 同照片、同類別、同座標
        records, report = convert_rows(rows)
        self.assertEqual(report["output_annotations"], 1)
        self.assertEqual(report["duplicate_boxes_dropped"], [
            {"keyname": KEY_A, "facility_id": "F2", "kept_facility_id": "F1"},
        ])
        extras = {e["key"]: e["value"] for e in records[0]["annotations"][0]["extra_semantics"]}
        self.assertEqual(extras[FACILITY_KEY], "F1")  # 保留第一筆

    def test_same_box_with_different_label_is_not_a_duplicate(self):
        rows = [make_row(KEY_A, "F1", "左轉箭頭"), make_row(KEY_A, "F2", "停止線")]
        _, report = convert_rows(rows)
        self.assertEqual(report["output_annotations"], 2)
        self.assertEqual(report["duplicate_boxes_dropped"], [])

    def test_invalid_rows_are_reported_not_silently_dropped(self):
        rows = [
            make_row(SignPhotoPath="./x/bad_name.jpg", facility="F-bad-path"),
            make_row(KEY_B, "F-bad-box", xc="oops"),
            make_row(KEY_C, "F-no-label", label=""),
            make_row(KEY_A, "F-ok"),
        ]
        records, report = convert_rows(rows)
        self.assertEqual(len(records), 1)
        reasons = {r["facility_id"]: r["reason"] for r in report["invalid_rows"]}
        self.assertEqual(set(reasons), {"F-bad-path", "F-bad-box", "F-no-label"})
        self.assertIn("KeyName", reasons["F-bad-path"])

    def test_photo_without_any_valid_geometry_is_reported(self):
        records, report = convert_rows([make_row(KEY_A, "F1", geometry="not a point")])
        self.assertEqual(records, [])
        self.assertTrue(any("geometry" in r["reason"] for r in report["invalid_rows"]))

    def test_sequence_lookup_filters_missing_photos_and_sets_sequence_id(self):
        rows = [make_row(KEY_A, "F1"), make_row(KEY_B, "F2"), make_row(KEY_C, "F3")]
        lookup = lambda names: {KEY_A: "seq-1", KEY_B: "seq-2"}  # noqa: E731  KEY_C 不在 GeoVisio
        records, report = convert_rows(rows, sequence_lookup=lookup)
        self.assertEqual({r["keyname"]: r["sequence_id"] for r in records}, {KEY_A: "seq-1", KEY_B: "seq-2"})
        self.assertEqual(report["photos_not_in_geovisio"], [KEY_C])
        self.assertEqual(report["annotations_dropped_for_missing_photos"], 1)
        self.assertEqual(report["output_sequences"], 2)

    def test_photo_without_sequence_is_reported(self):
        records, report = convert_rows([make_row(KEY_A, "F1")], sequence_lookup=lambda names: {KEY_A: None})
        self.assertEqual(records, [])
        self.assertEqual(report["photos_without_sequence"], [KEY_A])

    def test_no_lookup_means_no_sequence_id(self):
        records, report = convert_rows([make_row()])
        self.assertNotIn("sequence_id", records[0])
        self.assertFalse(report["sequence_lookup_used"])

    def test_output_order_is_deterministic(self):
        rows = [make_row(KEY_A, "F1"), make_row(KEY_B, "F2"), make_row(KEY_C, "F3")]
        first, _ = convert_rows(rows)
        second, _ = convert_rows(list(reversed(rows)))
        self.assertEqual([r["keyname"] for r in first], [r["keyname"] for r in second])
        self.assertEqual([r["keyname"] for r in first], [KEY_B, KEY_C, KEY_A])  # 依拍攝時間由舊到新


class TestEndToEndWithStandardAdapter(unittest.TestCase):
    """轉出的 JSONL 必須能通過標準 Adapter 的驗證，且 bbox_norm 保留到寫入時才換算"""

    def test_output_loads_through_standard_adapter(self):
        rows = [
            make_row(KEY_A, "F1", "左轉箭頭"),
            make_row(KEY_A, "F2", "停止線", box=("0.3", "0.4", "0.1", "0.2")),
            make_row(KEY_B, "F3", "車道線", box=("0.5", "0.5", "0.2", "0.2"), case="1"),
        ]
        lookup = lambda names: {KEY_A: "seq-1", KEY_B: "seq-2"}  # noqa: E731
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "in.json"
            out = Path(tmp) / "out.jsonl"
            src.write_text(json.dumps(rows, ensure_ascii=False), encoding="utf-8")
            records, _ = convert_rows(rows, model_name="YOLOv11/1.0", sequence_lookup=lookup)
            out.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in records), encoding="utf-8")

            batches = StandardSchemaAdapter(fallback_image_size=None).load_batches(out)

        loaded = [rec for _, seqs in batches for b in seqs for rec in b.records]
        self.assertEqual(len(loaded), 2)
        self.assertEqual(sum(len(r.annotations) for r in loaded), 3)  # 沒有任何辨識框被丟掉
        ann = next(a for r in loaded if r.keyname == KEY_A for a in r.annotations if a.label_value == "左轉箭頭")
        self.assertIsNone(ann.shape_px)  # 延後換算
        self.assertEqual(ann.bbox_norm, (0.4922, 0.7883, 0.0966, 0.1153))
        self.assertEqual(ann.model_name, "YOLOv11/1.0")
        # 寫入時以資料庫寬高換算
        payload = next(r for r in loaded if r.keyname == KEY_A).build_annotation_payloads(img_width=1920, img_height=1080)
        keys = {s["key"] for p in payload for s in p["semantics"]}
        self.assertIn(LABEL_KEY, keys)
        self.assertIn(f"detection_model[{LABEL_KEY}=左轉箭頭]", keys)
        self.assertIn(FACILITY_KEY, keys)
        self.assertIn(CASE_KEY, keys)


class TestCli(unittest.TestCase):
    def test_main_writes_jsonl_and_report_without_database(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "in.json"
            out = Path(tmp) / "out.jsonl"
            src.write_text(json.dumps([make_row()], ensure_ascii=False), encoding="utf-8")
            code = main(["--input", str(src), "--output", str(out), "--model-name", "YOLOv11/1.0"])
            self.assertEqual(code, 0)
            lines = out.read_text(encoding="utf-8").strip().splitlines()
            self.assertEqual(len(lines), 1)
            report = json.loads(Path(str(out) + ".report.json").read_text(encoding="utf-8"))
            self.assertEqual(report["output_annotations"], 1)
            self.assertFalse(report["model_name_missing"])

    def _run_cli(self, *extra):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "in.json"
            out = Path(tmp) / "out.jsonl"
            src.write_text(json.dumps([make_row()], ensure_ascii=False), encoding="utf-8")
            self.assertEqual(main(["--input", str(src), "--output", str(out), *extra]), 0)
            return json.loads(out.read_text(encoding="utf-8").strip().splitlines()[0])

    def test_default_model_name_is_tms_trafficline_broken(self):
        """不指定 --model-name 時，辨識框預設帶 TMS_TrafficLine_Broken"""
        rec = self._run_cli()
        self.assertEqual(rec["annotations"][0]["model_name"], "TMS_TrafficLine_Broken")
        self.assertEqual(DEFAULT_MODEL_NAME, "TMS_TrafficLine_Broken")

    def test_model_name_can_be_overridden_or_cleared(self):
        self.assertEqual(self._run_cli("--model-name", "Other/2.0")["annotations"][0]["model_name"], "Other/2.0")
        self.assertNotIn("model_name", self._run_cli("--model-name", "")["annotations"][0])

    def test_model_name_becomes_detection_model_semantic(self):
        """模型名稱最終寫入 GeoVisio 的位置：detection_model[marking_type=<類別>]"""
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "out.jsonl"
            records, _ = convert_rows([make_row(label="停止線")], model_name=DEFAULT_MODEL_NAME)
            out.write_text(json.dumps(records[0], ensure_ascii=False), encoding="utf-8")
            rec = [r for _, s in StandardSchemaAdapter(fallback_image_size=None).load_batches(out) for b in s for r in b.records][0]
        sem = {s["key"]: s["value"] for s in rec.build_annotation_payloads(1920, 1080)[0]["semantics"]}
        self.assertEqual(sem["detection_model[marking_type=停止線]"], "TMS_TrafficLine_Broken")

    def test_main_rejects_non_array_input(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "in.json"
            src.write_text('{"a": 1}', encoding="utf-8")
            self.assertEqual(main(["--input", str(src), "--output", str(Path(tmp) / "o.jsonl")]), 2)


if __name__ == "__main__":
    unittest.main()
