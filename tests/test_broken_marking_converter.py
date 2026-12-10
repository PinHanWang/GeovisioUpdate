"""
破損標線轉換工具測試

使用小型合成資料（不含任何真實設施資料），驗證：
- 檔名、時間、座標、外框的解析
- 重複外框去除、無效列處理、GeoVisio 找不到的照片略過
- 案號轉成「YYYY年第N分案」並寫在照片層級；指定案號排除
- 交通桿：類別去掉括號後綴、模型改為 TMS_RoadAssets、破損狀態來自括號後綴
- 破損狀態欄位 condition：標線預設為破損，交通桿依括號後綴
- 輸出能通過 StandardSchemaAdapter 的驗證並讀回，bbox_norm 保留到寫入時才換算
"""

import json
import tempfile
import unittest
from pathlib import Path

from src.adapters.standard_adapter import StandardSchemaAdapter
from src.tools.broken_marking_to_standard import (
    CASE_KEY,
    CONDITION_BROKEN,
    CONDITION_INTACT,
    CONDITION_KEY,
    DEFAULT_MODEL_NAME,
    FACILITY_KEY,
    LABEL_KEY,
    ROAD_ASSETS_MODEL_NAME,
    case_to_label,
    compute_sequence_headings,
    convert_rows,
    extract_keyname,
    keyname_to_iso,
    main,
    parse_bbox,
    parse_point,
    split_marking_name,
    to_chinese_numeral,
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


def extras_of(annotation):
    return {e["key"]: e["value"] for e in annotation.get("extra_semantics", [])}


def photo_cases(record):
    return [s["value"] for s in record.get("semantics", []) if s["key"] == CASE_KEY]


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


class TestCaseLabel(unittest.TestCase):
    """案號 → 「YYYY年第N分案」"""

    def test_seven_digit_codes_carry_their_own_year(self):
        self.assertEqual(case_to_label("2026001"), "2026年第一分案")
        self.assertEqual(case_to_label("2026005"), "2026年第五分案")
        self.assertEqual(case_to_label("2026006"), "2026年第六分案")

    def test_short_codes_use_short_case_year(self):
        self.assertEqual(case_to_label("1"), "2025年第一分案")
        self.assertEqual(case_to_label("6"), "2025年第六分案")
        self.assertEqual(case_to_label("3", short_case_year=2024), "2024年第三分案")

    def test_chinese_numerals_for_two_digit_numbers(self):
        self.assertEqual([to_chinese_numeral(n) for n in (1, 9, 10, 11, 19, 20, 21, 99)],
                         ["一", "九", "十", "十一", "十九", "二十", "二十一", "九十九"])
        self.assertEqual(case_to_label("2026010"), "2026年第十分案")
        self.assertEqual(case_to_label("2026021"), "2026年第二十一分案")

    def test_unrecognized_or_zero_returns_none(self):
        for bad in ("2026000", "0", "abc", "", None, "20260001", "123"):
            self.assertIsNone(case_to_label(bad), bad)

    def test_whitespace_is_ignored(self):
        self.assertEqual(case_to_label(" 2026001 "), "2026年第一分案")


class TestSplitMarkingName(unittest.TestCase):
    def test_pole_suffix_becomes_condition(self):
        self.assertEqual(split_marking_name("交通桿(破損)"), ("交通桿", CONDITION_BROKEN))
        self.assertEqual(split_marking_name("交通桿(未破損)"), ("交通桿", CONDITION_INTACT))

    def test_fullwidth_parentheses(self):
        self.assertEqual(split_marking_name("交通桿（破損）"), ("交通桿", CONDITION_BROKEN))

    def test_plain_names_are_unchanged(self):
        self.assertEqual(split_marking_name("車道線"), ("車道線", None))
        self.assertEqual(split_marking_name("枕木紋行人穿越道線"), ("枕木紋行人穿越道線", None))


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

    def test_annotation_fields_for_a_marking(self):
        records, _ = convert_rows([make_row(KEY_A, "F1", "左轉箭頭", case="2026005")], model_name=DEFAULT_MODEL_NAME)
        ann = records[0]["annotations"][0]
        self.assertEqual(ann["bbox_norm"], [0.4922, 0.7883, 0.0966, 0.1153])
        self.assertEqual(ann["label_key"], LABEL_KEY)
        self.assertEqual(ann["label_value"], "左轉箭頭")
        self.assertEqual(ann["model_name"], DEFAULT_MODEL_NAME)
        # 案號在照片層級，辨識框上只有設施編號與破損狀態
        self.assertEqual(extras_of(ann), {FACILITY_KEY: "F1", CONDITION_KEY: CONDITION_BROKEN})
        self.assertEqual(photo_cases(records[0]), ["2026年第五分案"])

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
        self.assertEqual(extras_of(records[0]["annotations"][0])[FACILITY_KEY], "F1")  # 保留第一筆

    def test_boxes_with_same_pixels_are_duplicates_even_if_floats_differ(self):
        """正規化座標不同，但換算成 1920x1080 像素後相同：GeoVisio 會合併，必須先去重"""
        rows = [make_row(KEY_A, "F1", box=("0.50004", "0.5", "0.2", "0.2")),
                make_row(KEY_A, "F2", box=("0.50006", "0.5", "0.2", "0.2"))]
        records, report = convert_rows(rows)
        self.assertEqual(report["output_annotations"], 1)
        self.assertEqual(report["duplicate_boxes_dropped"],
                         [{"keyname": KEY_A, "facility_id": "F2", "kept_facility_id": "F1"}])

    def test_boxes_one_pixel_apart_are_kept(self):
        rows = [make_row(KEY_A, "F1", box=("0.5", "0.5", "0.2", "0.2")),
                make_row(KEY_A, "F2", box=("0.5005", "0.5", "0.2", "0.2"))]  # 左右邊各差約 1 像素
        _, report = convert_rows(rows)
        self.assertEqual(report["output_annotations"], 2)

    def test_boxes_clipped_to_same_edge_pixels_are_duplicates(self):
        """兩個都超出右下邊界的框，裁切後座標相同"""
        rows = [make_row(KEY_A, "F1", box=("0.99", "0.99", "0.1", "0.1")),
                make_row(KEY_A, "F2", box=("0.995", "0.995", "0.1", "0.1"))]
        _, report = convert_rows(rows)
        self.assertEqual(report["output_annotations"], 2)  # 左上角不同，仍是不同的框

        rows = [make_row(KEY_A, "F1", box=("1.0", "1.0", "0.2", "0.2")),
                make_row(KEY_A, "F2", box=("1.0", "1.0", "0.2", "0.2002"))]
        _, report = convert_rows(rows)
        self.assertEqual(report["output_annotations"], 1)

    def test_image_size_none_falls_back_to_normalized_rounding(self):
        rows = [make_row(KEY_A, "F1", box=("0.50004", "0.5", "0.2", "0.2")),
                make_row(KEY_A, "F2", box=("0.50006", "0.5", "0.2", "0.2"))]
        _, report = convert_rows(rows, image_size=None)
        self.assertEqual(report["output_annotations"], 2)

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


class TestCaseHandling(unittest.TestCase):
    def test_case_is_written_on_the_photo_with_all_distinct_values(self):
        """同一張照片的辨識框來自不同案號時，兩個案號都寫在照片上（同一個 key 多個值）"""
        rows = [
            make_row(KEY_A, "F1", "停止線", case="1"),
            make_row(KEY_A, "F2", "車道線", box=("0.3", "0.4", "0.1", "0.2"), case="2026001"),
            make_row(KEY_A, "F3", "車道線", box=("0.6", "0.4", "0.1", "0.2"), case="2026001"),  # 重複的案號只寫一次
        ]
        records, _ = convert_rows(rows)
        self.assertEqual(photo_cases(records[0]), ["2025年第一分案", "2026年第一分案"])
        for ann in records[0]["annotations"]:
            self.assertNotIn(CASE_KEY, extras_of(ann))

    def test_case_level_annotation_and_both(self):
        row = make_row(case="2026001")
        ann_only, _ = convert_rows([row], case_level="annotation")
        both, _ = convert_rows([row], case_level="both")
        self.assertEqual(photo_cases(ann_only[0]), [])
        self.assertEqual(extras_of(ann_only[0]["annotations"][0])[CASE_KEY], "2026年第一分案")
        self.assertEqual(photo_cases(both[0]), ["2026年第一分案"])
        self.assertEqual(extras_of(both[0]["annotations"][0])[CASE_KEY], "2026年第一分案")

    def test_case_2026000_is_excluded_by_default_and_reported(self):
        rows = [make_row(KEY_A, "F-keep", case="2026001"), make_row(KEY_B, "F-drop", case="2026000")]
        records, report = convert_rows(rows)
        self.assertEqual([r["keyname"] for r in records], [KEY_A])
        self.assertEqual(report["excluded_by_case"], [{"index": 1, "facility_id": "F-drop", "case": "2026000"}])

    def test_excluded_cases_can_be_cleared(self):
        records, report = convert_rows([make_row(case="2026000")], excluded_cases=())
        self.assertEqual(len(records), 1)
        self.assertEqual(report["excluded_by_case"], [])
        # 2026000 無法轉成分案名稱，保留原值並列入報告
        self.assertEqual(photo_cases(records[0]), ["2026000"])
        self.assertEqual(report["unrecognized_case_values"], {"2026000": 1})

    def test_photo_only_loses_the_excluded_rows(self):
        rows = [make_row(KEY_A, "F1", "停止線", case="2026001"),
                make_row(KEY_A, "F2", "車道線", box=("0.3", "0.4", "0.1", "0.2"), case="2026000")]
        records, _ = convert_rows(rows)
        self.assertEqual(len(records[0]["annotations"]), 1)
        self.assertEqual(photo_cases(records[0]), ["2026年第一分案"])

    def test_unrecognized_case_is_kept_raw_and_reported(self):
        records, report = convert_rows([make_row(case="ABC-9")])
        self.assertEqual(photo_cases(records[0]), ["ABC-9"])
        self.assertEqual(report["unrecognized_case_values"], {"ABC-9": 1})

    def test_empty_case_writes_no_case_semantics(self):
        records, _ = convert_rows([make_row(case="")])
        self.assertEqual(photo_cases(records[0]), [])

    def test_report_lists_case_mapping(self):
        rows = [make_row(KEY_A, "F1", case="1"), make_row(KEY_B, "F2", box=("0.3", "0.4", "0.1", "0.2"), case="2026001")]
        _, report = convert_rows(rows)
        self.assertEqual(report["case_mapping"], {
            "1": {"label": "2025年第一分案", "rows": 1},
            "2026001": {"label": "2026年第一分案", "rows": 1},
        })


class TestTrafficPoleAndCondition(unittest.TestCase):
    def test_pole_gets_category_model_and_condition(self):
        rows = [
            make_row(KEY_A, "P1", "交通桿(破損)"),
            make_row(KEY_B, "P2", "交通桿(未破損)", box=("0.5", "0.5", "0.2", "0.2")),
        ]
        records, _ = convert_rows(rows, model_name=DEFAULT_MODEL_NAME)
        by_key = {r["keyname"]: r["annotations"][0] for r in records}
        for key, cond in ((KEY_A, CONDITION_BROKEN), (KEY_B, CONDITION_INTACT)):
            ann = by_key[key]
            self.assertEqual(ann["label_value"], "交通桿")  # 括號後綴不留在類別名稱
            self.assertEqual(ann["model_name"], ROAD_ASSETS_MODEL_NAME)
            self.assertEqual(extras_of(ann)[CONDITION_KEY], cond)
        self.assertEqual(ROAD_ASSETS_MODEL_NAME, "TMS_RoadAssets")

    def test_source_unbroken_suffix_is_written_as_good(self):
        """來源的「(未破損)」統一寫成「良好」；值本身必須是這兩個字，不能是來源的用詞"""
        self.assertEqual(CONDITION_BROKEN, "破損")
        self.assertEqual(CONDITION_INTACT, "良好")
        records, _ = convert_rows([make_row(label="交通桿(未破損)")])
        self.assertEqual(extras_of(records[0]["annotations"][0])[CONDITION_KEY], "良好")

    def test_marking_gets_default_model_and_default_condition(self):
        records, _ = convert_rows([make_row(label="車道線")], model_name=DEFAULT_MODEL_NAME)
        ann = records[0]["annotations"][0]
        self.assertEqual(ann["model_name"], "TMS_TrafficLine_Broken")
        self.assertEqual(extras_of(ann)[CONDITION_KEY], CONDITION_BROKEN)

    def test_default_condition_can_be_disabled_but_poles_keep_theirs(self):
        rows = [make_row(KEY_A, "M1", "車道線"), make_row(KEY_B, "P1", "交通桿(未破損)")]
        records, _ = convert_rows(rows, default_condition=None)
        by_key = {r["keyname"]: r["annotations"][0] for r in records}
        self.assertNotIn(CONDITION_KEY, extras_of(by_key[KEY_A]))
        self.assertEqual(extras_of(by_key[KEY_B])[CONDITION_KEY], CONDITION_INTACT)

    def test_model_by_category_can_be_overridden(self):
        records, _ = convert_rows([make_row(label="車道線")], model_name="X/1", model_by_category={"車道線": "Y/2"})
        self.assertEqual(records[0]["annotations"][0]["model_name"], "Y/2")

    def test_same_box_with_conflicting_conditions_is_not_merged(self):
        """同照片同座標卻一個破損一個未破損，是矛盾資料，不能被當成重複而悄悄丟掉其中一個"""
        rows = [make_row(KEY_A, "P1", "交通桿(破損)"), make_row(KEY_A, "P2", "交通桿(未破損)")]
        _, report = convert_rows(rows)
        self.assertEqual(report["output_annotations"], 2)
        self.assertEqual(report["duplicate_boxes_dropped"], [])

    def test_report_counts_category_and_condition(self):
        rows = [make_row(KEY_A, "P1", "交通桿(破損)"), make_row(KEY_B, "P2", "交通桿(未破損)"),
                make_row(KEY_C, "M1", "車道線")]
        _, report = convert_rows(rows)
        self.assertEqual(report["condition_counts"], {
            "交通桿|破損": 1, "交通桿|良好": 1, "車道線|破損": 1,
        })
        self.assertEqual(report["label_counts"], {"交通桿": 2, "車道線": 1})


class TestEndToEndWithStandardAdapter(unittest.TestCase):
    """轉出的 JSONL 必須能通過標準 Adapter 的驗證，且 bbox_norm 保留到寫入時才換算"""

    def test_output_loads_through_standard_adapter(self):
        rows = [
            make_row(KEY_A, "F1", "左轉箭頭", case="2026001"),
            make_row(KEY_A, "F2", "交通桿(破損)", box=("0.3", "0.4", "0.1", "0.2"), case="1"),
            make_row(KEY_B, "F3", "車道線", box=("0.5", "0.5", "0.2", "0.2"), case="6"),
        ]
        lookup = lambda names: {KEY_A: "seq-1", KEY_B: "seq-2"}  # noqa: E731
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "out.jsonl"
            records, _ = convert_rows(rows, model_name=DEFAULT_MODEL_NAME, sequence_lookup=lookup)
            out.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in records), encoding="utf-8")
            batches = StandardSchemaAdapter(fallback_image_size=None).load_batches(out)

        loaded = {rec.keyname: rec for _, seqs in batches for b in seqs for rec in b.records}
        self.assertEqual(len(loaded), 2)
        self.assertEqual(sum(len(r.annotations) for r in loaded.values()), 3)  # 沒有任何辨識框被丟掉
        a = loaded[KEY_A]
        # 照片層級：兩個案號都在
        self.assertEqual(sorted(s.value for s in a.semantics if s.key == CASE_KEY),
                         ["2025年第一分案", "2026年第一分案"])
        # bbox 延後換算
        marking = next(x for x in a.annotations if x.label_value == "左轉箭頭")
        self.assertIsNone(marking.shape_px)
        self.assertEqual(marking.bbox_norm, (0.4922, 0.7883, 0.0966, 0.1153))
        # 寫入端 payload：類別、模型、破損狀態、設施編號
        sem_by_label = {}
        for p in a.build_annotation_payloads(img_width=1920, img_height=1080):
            sem = {s["key"]: s["value"] for s in p["semantics"]}
            sem_by_label[sem[LABEL_KEY]] = sem
        self.assertEqual(sem_by_label["左轉箭頭"]["detection_model[marking_type=左轉箭頭]"], "TMS_TrafficLine_Broken")
        self.assertEqual(sem_by_label["左轉箭頭"][CONDITION_KEY], CONDITION_BROKEN)
        self.assertEqual(sem_by_label["交通桿"]["detection_model[marking_type=交通桿]"], "TMS_RoadAssets")
        self.assertEqual(sem_by_label["交通桿"][CONDITION_KEY], CONDITION_BROKEN)
        self.assertEqual(sem_by_label["交通桿"][FACILITY_KEY], "F2")
        self.assertNotIn(CASE_KEY, sem_by_label["交通桿"])  # 案號不在辨識框上


class TestCli(unittest.TestCase):
    def _run_cli(self, rows=None, *extra):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "in.json"
            out = Path(tmp) / "out.jsonl"
            src.write_text(json.dumps(rows or [make_row()], ensure_ascii=False), encoding="utf-8")
            self.assertEqual(main(["--input", str(src), "--output", str(out), *extra]), 0)
            report = json.loads(Path(str(out) + ".report.json").read_text(encoding="utf-8"))
            return [json.loads(x) for x in out.read_text(encoding="utf-8").strip().splitlines()], report

    def test_main_writes_jsonl_and_report_without_database(self):
        records, report = self._run_cli()
        self.assertEqual(len(records), 1)
        self.assertEqual(report["output_annotations"], 1)
        self.assertFalse(report["model_name_missing"])

    def test_default_model_name_is_tms_trafficline_broken(self):
        records, _ = self._run_cli()
        self.assertEqual(records[0]["annotations"][0]["model_name"], "TMS_TrafficLine_Broken")
        self.assertEqual(DEFAULT_MODEL_NAME, "TMS_TrafficLine_Broken")

    def test_model_name_can_be_overridden_or_cleared(self):
        self.assertEqual(self._run_cli(None, "--model-name", "Other/2.0")[0][0]["annotations"][0]["model_name"], "Other/2.0")
        self.assertNotIn("model_name", self._run_cli(None, "--model-name", "")[0][0]["annotations"][0])

    def test_poles_use_road_assets_model_by_default(self):
        records, _ = self._run_cli([make_row(label="交通桿(破損)")])
        self.assertEqual(records[0]["annotations"][0]["model_name"], "TMS_RoadAssets")

    def test_model_override_option(self):
        records, _ = self._run_cli([make_row(label="車道線")], "--model-override", "車道線=Z/1")
        self.assertEqual(records[0]["annotations"][0]["model_name"], "Z/1")

    def test_case_options(self):
        rows = [make_row(case="2026001"), make_row(KEY_B, "F2", case="2026000")]
        records, report = self._run_cli(rows)
        self.assertEqual(len(records), 1)  # 2026000 預設排除
        records, _ = self._run_cli(rows, "--no-exclude-case")
        self.assertEqual(len(records), 2)
        records, _ = self._run_cli([make_row(case="3")], "--short-case-year", "2024")
        self.assertEqual(photo_cases(records[0]), ["2024年第三分案"])
        records, _ = self._run_cli([make_row(case="2026001")], "--case-level", "annotation")
        self.assertEqual(photo_cases(records[0]), [])

    def test_default_condition_option(self):
        records, _ = self._run_cli(None, "--default-condition", "")
        self.assertNotIn(CONDITION_KEY, extras_of(records[0]["annotations"][0]))

    def test_main_rejects_non_array_input(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "in.json"
            src.write_text('{"a": 1}', encoding="utf-8")
            self.assertEqual(main(["--input", str(src), "--output", str(Path(tmp) / "o.jsonl")]), 2)


if __name__ == "__main__":
    unittest.main()


class TestFacilityIdSwitch(unittest.TestCase):
    def test_facility_id_written_by_default(self):
        records, _ = convert_rows([make_row(KEY_A, "F1")])
        self.assertEqual(extras_of(records[0]["annotations"][0]).get(FACILITY_KEY), "F1")

    def test_facility_id_can_be_omitted_and_dedup_still_works(self):
        rows = [make_row(KEY_A, "F1"), make_row(KEY_A, "F2")]  # 同照片、同類別、同座標
        records, report = convert_rows(rows, include_facility_id=False)
        self.assertEqual(len(records[0]["annotations"]), 1)
        self.assertEqual(len(report["duplicate_boxes_dropped"]), 1)
        self.assertNotIn(FACILITY_KEY, extras_of(records[0]["annotations"][0]))
        self.assertIn(CONDITION_KEY, extras_of(records[0]["annotations"][0]))


class TestSequenceHeadings(unittest.TestCase):
    """用相鄰照片的相機位置計算方位角，規則同 GPS 預處理器"""

    def test_heading_points_to_next_photo(self):
        # 往東（經度增加）= 90°，往北（緯度增加）= 0°
        east = compute_sequence_headings([("a", 121.5000, 25.0), ("b", 121.5001, 25.0)])
        self.assertEqual(east["a"], 90)
        north = compute_sequence_headings([("a", 121.5, 25.0000), ("b", 121.5, 25.0001)])
        self.assertEqual(north["a"], 0)

    def test_last_photo_reuses_previous_heading(self):
        r = compute_sequence_headings([("a", 121.5000, 25.0), ("b", 121.5001, 25.0), ("c", 121.5002, 25.0)])
        self.assertEqual((r["a"], r["b"], r["c"]), (90, 90, 90))

    def test_stationary_photo_reuses_previous_heading(self):
        # b 與 c 幾乎同一點（停等）：b 沿用 a 的方向
        r = compute_sequence_headings(
            [("a", 121.5000, 25.0), ("b", 121.5001, 25.0), ("c", 121.5001, 25.0), ("d", 121.5002, 25.0)]
        )
        self.assertEqual(r["b"], 90)

    def test_single_photo_cannot_be_computed(self):
        self.assertIsNone(compute_sequence_headings([("a", 121.5, 25.0)])["a"])

    def test_heading_is_integer_in_range(self):
        r = compute_sequence_headings([("a", 121.5, 25.0), ("b", 121.4999, 25.0001)])
        self.assertIsInstance(r["a"], int)
        self.assertTrue(0 <= r["a"] < 360)
