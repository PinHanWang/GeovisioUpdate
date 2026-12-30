"""
360 全景序列驗證工具測試

使用合成的伺服器回應，不連線。驗證：
- 方位角圓周差（跨 0 度）
- JSONL 讀取：辨識框數、重複 keyname 視為錯誤
- 分頁取回：跟著 next 連結走、連結重複或超過上限時明確失敗而非截斷
- 逐張比對：缺漏、多出、狀態、360 標記、尺寸、方位角、辨識框數、無法對應的照片
- 報告：任何檢查失敗或圖磚非 200 都使 passed 為 False
"""

import json
import tempfile
import unittest
from pathlib import Path

from src.tools import verify_pano_sequence as v


def item(key, *, status="ready", fov=360, size=(7680, 3840), azimuth=100, annotations=0, pid=None):
    return {
        "id": pid or f"id-{key}",
        "properties": {
            "original_file:name": f"{key}.jpg",
            "geovisio:status": status,
            "pers:interior_orientation": {"field_of_view": fov, "sensor_array_dimensions": list(size)},
            "view:azimuth": azimuth,
            "annotations": [{"id": str(i)} for i in range(annotations)],
        },
    }


def expected_for(*keys, heading=100.0, annotations=0):
    return {k: {"heading": heading, "annotations": annotations} for k in keys}


class HeadingDiffTests(unittest.TestCase):
    def test_wraps_around_zero(self):
        self.assertAlmostEqual(v.heading_diff(359, 1), 2)
        self.assertAlmostEqual(v.heading_diff(1, 359), 2)

    def test_simple_and_opposite(self):
        self.assertAlmostEqual(v.heading_diff(100, 99.5), 0.5)
        self.assertAlmostEqual(v.heading_diff(0, 180), 180)


class LoadExpectedTests(unittest.TestCase):
    def write(self, lines):
        tmp = tempfile.NamedTemporaryFile("w", suffix=".jsonl", delete=False, encoding="utf-8")
        tmp.write("\n".join(json.dumps(l, ensure_ascii=False) for l in lines) + "\n")
        tmp.close()
        self.addCleanup(lambda: Path(tmp.name).unlink(missing_ok=True))
        return Path(tmp.name)

    def test_counts_annotations_and_heading(self):
        path = self.write([
            {"keyname": "a", "heading": 135.9, "annotations": [{}, {}, {}]},
            {"keyname": "b", "heading": None},
        ])
        exp = v.load_expected(path)
        self.assertEqual(exp["a"], {"heading": 135.9, "annotations": 3})
        self.assertEqual(exp["b"], {"heading": None, "annotations": 0})

    def test_duplicate_keyname_is_an_error(self):
        path = self.write([{"keyname": "a"}, {"keyname": "a"}])
        with self.assertRaises(ValueError):
            v.load_expected(path)


class FetchAllItemsTests(unittest.IsolatedAsyncioTestCase):
    def pages(self, mapping):
        calls = []

        async def get_json(url):
            calls.append(url)
            return mapping[url]

        return get_json, calls

    async def test_follows_next_links(self):
        get_json, calls = self.pages({
            "p1": {"features": [{"id": 1}, {"id": 2}], "links": [{"rel": "next", "href": "p2"}]},
            "p2": {"features": [{"id": 3}], "links": [{"rel": "self", "href": "p2"}]},
        })
        items = await v.fetch_all_items(get_json, "p1")
        self.assertEqual([i["id"] for i in items], [1, 2, 3])
        self.assertEqual(calls, ["p1", "p2"])

    async def test_repeated_next_link_fails_instead_of_looping(self):
        get_json, _ = self.pages({"p1": {"features": [], "links": [{"rel": "next", "href": "p1"}]}})
        with self.assertRaises(RuntimeError):
            await v.fetch_all_items(get_json, "p1")

    async def test_too_many_pages_fails_instead_of_truncating(self):
        async def endless(url):
            n = int(url[1:])
            return {"features": [], "links": [{"rel": "next", "href": f"p{n + 1}"}]}

        with self.assertRaises(RuntimeError):
            await v.fetch_all_items(endless, "p0")


class CheckItemsTests(unittest.TestCase):
    def check(self, expected, items, tol=1.0):
        return v.check_items(expected, items, tol)

    def test_all_good(self):
        r = self.check(expected_for("a", "b"), [item("a"), item("b")])
        self.assertEqual((r["missing"], r["extra"], r["duplicates"]), ([], [], []))
        self.assertTrue(all(not x for x in r["problems"].values()))

    def test_missing_and_extra(self):
        r = self.check(expected_for("a", "b"), [item("a"), item("zzz")])
        self.assertEqual(r["missing"], ["b"])
        self.assertEqual(r["extra"], ["zzz"])

    def test_status_360_and_size(self):
        r = self.check(
            expected_for("a", "b", "c"),
            [item("a", status="preparing"), item("b", fov=180), item("c", size=(4096, 2048))],
        )
        self.assertEqual(r["problems"]["not_ready"], ["a"])
        self.assertEqual(r["problems"]["not_360"], ["b"])
        self.assertEqual(r["problems"]["wrong_size"], ["c"])

    def test_heading_tolerance_and_wraparound(self):
        exp = {"a": {"heading": 359.6, "annotations": 0}, "b": {"heading": 100.0, "annotations": 0},
               "c": {"heading": None, "annotations": 0}}
        items = [item("a", azimuth=0), item("b", azimuth=102), item("c", azimuth=5)]
        r = self.check(exp, items, tol=1.0)
        self.assertEqual(r["problems"]["heading_mismatch"], ["b"])  # a 跨 0 度只差 0.4；c 沒有期望值不檢查

    def test_missing_azimuth_is_a_mismatch(self):
        bad = item("a")
        del bad["properties"]["view:azimuth"]
        r = self.check(expected_for("a"), [bad])
        self.assertEqual(r["problems"]["heading_mismatch"], ["a"])

    def test_annotation_counts(self):
        r = self.check(
            {"a": {"heading": 100, "annotations": 2}, "b": {"heading": 100, "annotations": 0}},
            [item("a", annotations=1), item("b", annotations=0)],
        )
        self.assertEqual(r["problems"]["annotation_mismatch"], ["a"])

    def test_item_without_original_file_name_is_unmapped(self):
        nameless = {"id": "x1", "properties": {}}
        r = self.check(expected_for("a"), [item("a"), nameless])
        self.assertEqual(r["problems"]["unmapped_items"], ["x1"])

    def test_duplicate_server_items_are_reported(self):
        r = self.check(expected_for("a"), [item("a", pid="1"), item("a", pid="2")])
        self.assertEqual(r["duplicates"], ["a"])


class SummarizeTests(unittest.TestCase):
    def good(self):
        return v.check_items(expected_for("a"), [item("a")], 1.0)

    def test_passes_when_everything_ok(self):
        rep = v.summarize(self.good(), {"id-a": 200}, 1)
        self.assertTrue(rep["passed"])
        self.assertEqual(rep["tiles_checked"], 1)

    def test_bad_tile_fails_report(self):
        rep = v.summarize(self.good(), {"id-a": 404}, 1)
        self.assertFalse(rep["passed"])
        self.assertFalse(rep["checks"]["tiles_ok"])
        self.assertEqual(rep["samples"]["bad_tiles"], {"id-a": 404})

    def test_count_mismatch_fails_report(self):
        result = v.check_items(expected_for("a", "b"), [item("a")], 1.0)
        rep = v.summarize(result, {}, 1)
        self.assertFalse(rep["passed"])
        self.assertFalse(rep["checks"]["count_matches"])
        self.assertEqual(rep["samples"]["missing"], ["b"])

    def test_no_tiles_sampled_is_not_a_failure(self):
        self.assertTrue(v.summarize(self.good(), {}, 1)["passed"])


if __name__ == "__main__":
    unittest.main()
