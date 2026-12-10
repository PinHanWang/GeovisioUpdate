"""補算方位角工具：只測純計算部分（不連資料庫）"""

import datetime as dt

from src.tools.fill_missing_heading import build_fill_records

UTC = dt.timezone.utc


def _photo(sid, name, lon, lat, heading=None, sec=0):
    return {
        "sid": sid,
        "pid": f"pid-{name}",
        "keyname": name,
        "heading": heading,
        "ts": dt.datetime(2026, 1, 1, 2, 0, sec, 123000, tzinfo=UTC),
        "lon": lon,
        "lat": lat,
    }


# 緯度每增加 0.0001 度約 11 公尺，朝正北移動
NORTH = [(121.5, 25.0000), (121.5, 25.0001), (121.5, 25.0002), (121.5, 25.0003)]


def test_fills_only_missing_and_heads_north():
    rows = [_photo("s1", f"k{i}", lon, lat, sec=i) for i, (lon, lat) in enumerate(NORTH)]
    records, backup, stats = build_fill_records(rows)
    assert stats == {"sequences": 1, "missing": 4, "filled": 4, "not_computable": 0}
    assert [r["heading"] for r in records] == [0, 0, 0, 0]
    assert len(backup) == 4 and all(b["heading_before"] is None for b in backup)


def test_existing_heading_is_not_touched_or_written():
    rows = [_photo("s1", f"k{i}", lon, lat, heading=90 if i == 1 else None, sec=i) for i, (lon, lat) in enumerate(NORTH)]
    records, backup, stats = build_fill_records(rows)
    assert {r["keyname"] for r in records} == {"k0", "k2", "k3"}
    assert {b["keyname"] for b in backup} == {"k0", "k2", "k3"}
    assert stats["missing"] == 3


def test_sequence_with_all_headings_is_skipped():
    rows = [_photo("s1", f"k{i}", lon, lat, heading=10, sec=i) for i, (lon, lat) in enumerate(NORTH)]
    records, backup, stats = build_fill_records(rows)
    assert records == [] and backup == [] and stats["sequences"] == 0


def test_single_photo_sequence_is_not_computable_but_backed_up():
    records, backup, stats = build_fill_records([_photo("s1", "solo", 121.5, 25.0)])
    assert records == []
    assert len(backup) == 1
    assert stats == {"sequences": 1, "missing": 1, "filled": 0, "not_computable": 1}


def test_stationary_start_is_not_computable():
    # 前兩張同一點（停等），第三張才移動：第一張沒有可沿用的前值，算不出；第二張朝向第三張
    rows = [
        _photo("s1", "a", 121.5, 25.0, sec=0),
        _photo("s1", "b", 121.5, 25.0, sec=1),
        _photo("s1", "c", 121.5, 25.0001, sec=2),
        _photo("s1", "d", 121.5, 25.0002, sec=3),
    ]
    records, _, stats = build_fill_records(rows)
    assert {r["keyname"] for r in records} == {"b", "c", "d"}
    assert stats == {"sequences": 1, "missing": 4, "filled": 3, "not_computable": 1}


def test_record_format_matches_standard_input():
    rows = [_photo("s1", f"k{i}", lon, lat, sec=i) for i, (lon, lat) in enumerate(NORTH)]
    rec = build_fill_records(rows)[0][0]
    assert set(rec) == {"keyname", "capture_time", "lon", "lat", "sequence_id", "heading"}
    assert rec["capture_time"].endswith("+08:00") and rec["capture_time"].startswith("2026-01-01T10:00:00.123")
    assert rec["sequence_id"] == "s1"
    assert isinstance(rec["heading"], int)
