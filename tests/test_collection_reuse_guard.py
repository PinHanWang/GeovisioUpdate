"""
Collection 重用防護測試

背景：Collection 標題是「專案名稱 + 日期 + 序列編號」，序列編號每份 CSV 各自從 1 起算。
第二份 CSV 若與第一份同專案、同日期、同編號，舊邏輯照片不在庫時改用標題找到第一份的
Collection 並併入：位置衝突回 409 被當成「已存在」略過，150 張照片因此漏傳。

修正：重用既有 Collection 前，檢查裡面是否有別批資料（不在本序列 CSV 內、且拍攝時間
落在本序列時間範圍之外的照片），有就不重用。
"""

import unittest
from datetime import datetime
from unittest.mock import AsyncMock, MagicMock

from src.models.schema import PictureDBRecord, StandardImageRecord, SequenceBatch, SequenceDBState
from src.optimization.duplicate_checker import (
    DuplicateChecker,
    has_foreign_pictures,
    parse_keyname_time,
)

OWN = ["20261018141526448_A.jpg", "20261018141530448_A.jpg"]  # 本序列 14:15
FOREIGN_FAR = "20261018100314313_B.jpg"  # 別批 10:03
IN_RANGE_OTHER = "20261018141528000_C.jpg"  # 範圍內但不在 CSV（視為同序列）


class FakeConn:
    """依 SQL 內容回傳預設資料的假連線"""

    def __init__(self, pictures, collections_by_title, members):
        self.pictures = pictures  # picture 查詢列
        self.by_title = collections_by_title  # title -> [collection id]
        self.members = members  # collection id -> [filename]

    async def fetch(self, sql, *args):
        if "FROM pictures p" in sql and "LEFT JOIN sequences_pictures" in sql:
            return self.pictures
        if "FROM sequences_pictures sp" in sql and "JOIN pictures p" in sql:
            return [{"filename": f} for f in self.members.get(args[0], [])]
        if "FROM sequences\n" in sql or "FROM sequences " in sql:
            return [{"id": c} for c in self.by_title.get(args[0], [])]
        return []  # semantics / annotations 等


class FakePool:
    def __init__(self, conn):
        self.conn = conn

    def acquire(self):
        conn = self.conn

        class _Ctx:
            async def __aenter__(self_inner):
                return conn

            async def __aexit__(self_inner, *a):
                return False

        return _Ctx()


def _checker(conn) -> DuplicateChecker:
    c = DuplicateChecker.__new__(DuplicateChecker)
    c.db_pool = FakePool(conn)
    c.keyname_cache = MagicMock()
    return c


def _pic_row(fname, cid):
    return {"picture_id": f"pic-{fname}", "collection_id": cid, "filename": fname, "width": 1920, "height": 1080, "heading": None}


class ParseAndForeignTest(unittest.TestCase):
    def test_parse_keyname_time(self):
        self.assertEqual(parse_keyname_time("20261018141526448_S9"), datetime(2026, 10, 18, 14, 15, 26, 448000))
        self.assertIsNone(parse_keyname_time("not-a-keyname"))
        self.assertIsNone(parse_keyname_time("20261399141526448_S9"))

    def setUp(self):
        self.rng = (datetime(2026, 10, 18, 14, 15, 26), datetime(2026, 10, 18, 14, 15, 30))

    def test_far_photo_is_foreign(self):
        self.assertTrue(has_foreign_pictures([FOREIGN_FAR], set(OWN), self.rng, 600))

    def test_own_and_in_range_not_foreign(self):
        self.assertFalse(has_foreign_pictures(OWN + [IN_RANGE_OTHER], set(OWN), self.rng, 600))

    def test_margin_boundary(self):
        near = "20261018140600000_X.jpg"  # 比起點早約 86 秒
        self.assertFalse(has_foreign_pictures([near], set(OWN), self.rng, 600))
        self.assertTrue(has_foreign_pictures([near], set(OWN), self.rng, 30))

    def test_no_range_means_no_limit(self):
        self.assertFalse(has_foreign_pictures([FOREIGN_FAR], set(OWN), None, 600))

    def test_unparseable_names_ignored(self):
        self.assertFalse(has_foreign_pictures(["weird.jpg"], set(OWN), self.rng, 600))


class GetSequenceDbStateTest(unittest.IsolatedAsyncioTestCase):
    keynames = [f[:-4] for f in OWN]
    title = "專案 Date: 2026-10-18; Sequence ID: 136"

    async def test_title_fallback_skips_foreign_collection(self):
        # 照片不在庫；同標題的 Collection 內是別批照片 → 不重用
        conn = FakeConn([], {self.title: ["col-115"]}, {"col-115": [FOREIGN_FAR]})
        st = await _checker(conn).get_sequence_db_state(self.keynames, self.title)
        self.assertIsNone(st.collection_id)

    async def test_title_fallback_reuses_empty_collection(self):
        conn = FakeConn([], {self.title: ["col-empty"]}, {"col-empty": []})
        st = await _checker(conn).get_sequence_db_state(self.keynames, self.title)
        self.assertEqual(st.collection_id, "col-empty")

    async def test_title_fallback_picks_clean_one_after_foreign(self):
        conn = FakeConn([], {self.title: ["col-115", "col-empty"]}, {"col-115": [FOREIGN_FAR], "col-empty": []})
        st = await _checker(conn).get_sequence_db_state(self.keynames, self.title)
        self.assertEqual(st.collection_id, "col-empty")

    async def test_resume_into_own_collection(self):
        conn = FakeConn([_pic_row(OWN[0], "col-own")], {}, {"col-own": [OWN[0]]})
        st = await _checker(conn).get_sequence_db_state(self.keynames, self.title)
        self.assertEqual(st.collection_id, "col-own")

    async def test_photo_in_foreign_collection_not_resumed_there(self):
        # 先前被誤併入別批 Collection 的照片：不再往那個 Collection 續傳，也不走標題 Fallback
        conn = FakeConn(
            [_pic_row(OWN[0], "col-115")],
            {self.title: ["col-115"]},
            {"col-115": [FOREIGN_FAR, OWN[0]]},
        )
        st = await _checker(conn).get_sequence_db_state(self.keynames, self.title)
        self.assertIsNone(st.collection_id)
        self.assertIn(self.keynames[0], st.uploaded_pictures)  # 仍記錄為已在庫，避免重複上傳


class PipelineNewCollectionPendingTest(unittest.IsolatedAsyncioTestCase):
    async def test_new_collection_skips_photos_already_in_db(self):
        from src.upload_pipeline import GeoVisioUploadPipeline

        recs = [
            StandardImageRecord(keyname=OWN[0][:-4], gps_time="2026-10-18T14:15:26.448+08:00", gps_x=121.5, gps_y=25.0, seq=1),
            StandardImageRecord(keyname=OWN[1][:-4], gps_time="2026-10-18T14:15:30.448+08:00", gps_x=121.5, gps_y=25.0, seq=2),
        ]
        batch = SequenceBatch(sequence_id="136", collection_date=datetime(2026, 10, 18).date(), title="T", records=recs)
        p = GeoVisioUploadPipeline(mode="upload", adapter_name="tms_csv")
        p.dedup_checker = MagicMock()
        p.dedup_checker.db_pool = MagicMock()
        p.dedup_checker.get_sequence_db_state = AsyncMock(
            return_value=SequenceDBState(
                collection_id=None,
                uploaded_pictures={
                    OWN[0][:-4]: PictureDBRecord(keyname=OWN[0][:-4], picture_id="p1", collection_id="col-115", width=1, height=1)
                },
            )
        )
        p.api_client = MagicMock()
        p.api_client.create_collection = AsyncMock(return_value="col-new")
        p._sync_collection_semantics = AsyncMock()
        p.uploader = MagicMock()
        p.uploader.upload_sequence = AsyncMock(return_value={"successful": 1, "failed": 0, "total": 1})
        res = await p.upload_single_sequence(
            seq_data=batch, seq_id="136", collection_date=batch.collection_date, subproject_name="S"
        )
        sent = p.uploader.upload_sequence.call_args[0][0]
        self.assertEqual([r.keyname for r in sent], [OWN[1][:-4]])
        self.assertEqual(res, "col-new")

    async def test_all_photos_elsewhere_creates_no_empty_collection(self):
        from src.upload_pipeline import GeoVisioUploadPipeline

        recs = [StandardImageRecord(keyname=OWN[0][:-4], gps_time="2026-10-18T14:15:26.448+08:00", gps_x=121.5, gps_y=25.0, seq=1)]
        batch = SequenceBatch(sequence_id="136", collection_date=datetime(2026, 10, 18).date(), title="T", records=recs)
        p = GeoVisioUploadPipeline(mode="upload", adapter_name="tms_csv")
        p.dedup_checker = MagicMock()
        p.dedup_checker.db_pool = MagicMock()
        p.dedup_checker.get_sequence_db_state = AsyncMock(
            return_value=SequenceDBState(
                collection_id=None,
                uploaded_pictures={
                    OWN[0][:-4]: PictureDBRecord(keyname=OWN[0][:-4], picture_id="p1", collection_id="col-115", width=1, height=1)
                },
            )
        )
        p.api_client = MagicMock()
        p.api_client.create_collection = AsyncMock(return_value="col-new")
        p.uploader = MagicMock()
        p.uploader.upload_sequence = AsyncMock()
        res = await p.upload_single_sequence(
            seq_data=batch, seq_id="136", collection_date=batch.collection_date, subproject_name="S"
        )
        p.api_client.create_collection.assert_not_awaited()
        p.uploader.upload_sequence.assert_not_awaited()
        self.assertEqual(res, "col-115")


if __name__ == "__main__":
    unittest.main()
