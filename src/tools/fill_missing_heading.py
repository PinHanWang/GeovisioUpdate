"""
補算方位角工具：找出資料庫中 heading 為空的照片，用同序列相鄰照片的相機位置推算，輸出標準 JSONL

為什麼需要：來源 CSV 沒有方位角欄位，方位角是上傳時由相鄰 GPS 算出再寫入；部分序列當時沒算出值，
正式庫仍有大量 heading 為空的照片。這個工具只負責「算出要補的值」，寫入走既有的回填模式。

規則（與 compute_sequence_headings 相同）：
    - 朝向序列內下一張；與下一張距離不足 0.5 公尺（停等）沿用前一張；最後一張沿用前一張
    - 單張序列、或序列開頭沒有可用位移的照片算不出來，維持空值（不補 0，0 代表正北）
    - 已有方位角的照片不動，也不會出現在輸出裡

輸出：
    --output  標準 JSONL，每行一張「可算出」的照片：keyname、capture_time、lon、lat、sequence_id、heading
    --backup  JSON，記錄「所有」原本 heading 為空的照片（pid、keyname、seq），供對帳與還原參考
              （原值為空，還原只能用 SQL 把這批設回 NULL）

安全：資料庫連線強制唯讀；資料庫位址必須用 --database-url 明確指定，不會預設讀取 .env。

寫入（回填模式，只改 heading，其餘全關）：
    ENABLE_HEADING_CALCULATION=true STANDARD_AUTO_HEADING=false
    ENABLE_SEMANTICS_UPLOAD=true ENABLE_KEYNAME_SEMANTIC=false
    ENABLE_ANNOTATIONS_UPLOAD=false ENABLE_AI_PERCENTAGE_SEMANTIC=false
    ENABLE_COLLECTION_SEMANTICS_UPLOAD=false OVERWRITE_EXISTING_ANNOTATIONS=false
    CSV_FOLDER_PATH=<含輸出 JSONL 的資料夾>
    python -m src.main --mode backfill --adapter standard [--dry-run]
    先 --dry-run：預計變更應只有 PATCH Heading，Semantics、Annotations 皆為 0。

用法：
    python -m src.tools.fill_missing_heading \\
        --database-url postgresql://gvs:密碼@主機:5446/geovisio \\
        --output data/heading_fill_in/heading_fill.jsonl --backup data/heading_fill/backup_null_before.json
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any, Dict, Iterable, List, Tuple
from zoneinfo import ZoneInfo

try:
    from src.tools.broken_marking_to_standard import compute_sequence_headings
except ImportError:  # 直接以腳本執行時
    from broken_marking_to_standard import compute_sequence_headings

TAIPEI = ZoneInfo("Asia/Taipei")
CHUNK_SEQUENCES = 200


def build_fill_records(rows: Iterable[Dict[str, Any]]) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], Dict[str, int]]:
    """
    由「整個序列的全部照片」算出要補的方位角

    rows: 每列一張照片，需含 sid、pid、keyname、heading、ts（有時區）、lon、lat，
          且同一序列的照片依 rank 排序、相鄰排列。
    回傳 (要寫入的記錄, 備份清單, 統計)。
    """
    by_seq: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for r in rows:
        by_seq[r["sid"]].append(r)

    records: List[Dict[str, Any]] = []
    backup: List[Dict[str, Any]] = []
    stats = {"sequences": 0, "missing": 0, "filled": 0, "not_computable": 0}
    for sid, photos in by_seq.items():
        if all(p["heading"] is not None for p in photos):
            continue
        stats["sequences"] += 1
        headings = compute_sequence_headings([(p["pid"], p["lon"], p["lat"]) for p in photos])
        for p in photos:
            if p["heading"] is not None:
                continue
            stats["missing"] += 1
            backup.append({"pid": p["pid"], "keyname": p["keyname"], "seq": sid, "heading_before": None})
            value = headings.get(p["pid"])
            if value is None:
                stats["not_computable"] += 1
                continue
            stats["filled"] += 1
            records.append(
                {
                    "keyname": p["keyname"],
                    "capture_time": p["ts"].astimezone(TAIPEI).isoformat(timespec="milliseconds"),
                    "lon": p["lon"],
                    "lat": p["lat"],
                    "sequence_id": sid,
                    "heading": value,
                }
            )
    return records, backup, stats


async def collect_rows(database_url: str) -> List[Dict[str, Any]]:
    """以「唯讀」連線取出所有含空值序列的全部照片（相機位置 pictures.geom，依 rank 排序）"""
    import asyncpg

    conn = await asyncpg.connect(
        database_url,
        timeout=15,
        server_settings={"default_transaction_read_only": "on"},
    )
    rows: List[Dict[str, Any]] = []
    try:
        seq_ids = [
            r["seq_id"]
            for r in await conn.fetch(
                """SELECT DISTINCT sp.seq_id FROM sequences_pictures sp
                   JOIN pictures p ON p.id = sp.pic_id WHERE p.heading IS NULL"""
            )
        ]
        for i in range(0, len(seq_ids), CHUNK_SEQUENCES):
            for r in await conn.fetch(
                """SELECT sp.seq_id::text AS sid, p.id::text AS pid,
                          p.metadata->>'originalFileName' AS fn, p.heading AS heading, p.ts AS ts,
                          ST_X(p.geom::geometry) AS lon, ST_Y(p.geom::geometry) AS lat
                   FROM sequences_pictures sp JOIN pictures p ON p.id = sp.pic_id
                   WHERE sp.seq_id = ANY($1::uuid[]) AND p.geom IS NOT NULL AND p.metadata->>'originalFileName' IS NOT NULL
                   ORDER BY sp.seq_id, sp.rank""",
                seq_ids[i : i + CHUNK_SEQUENCES],
            ):
                rows.append(
                    {
                        "sid": r["sid"],
                        "pid": r["pid"],
                        "keyname": r["fn"][:-4],
                        "heading": r["heading"],
                        "ts": r["ts"],
                        "lon": r["lon"],
                        "lat": r["lat"],
                    }
                )
    finally:
        await conn.close()
    return rows


def main(argv: List[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="補算資料庫中 heading 為空的照片（唯讀，輸出標準 JSONL）")
    parser.add_argument("--database-url", required=True, help="PostgreSQL 連線字串（強制唯讀）")
    parser.add_argument("--output", required=True, help="輸出標準 JSONL（只含可算出的照片）")
    parser.add_argument("--backup", required=True, help="輸出備份 JSON（所有原本 heading 為空的照片）")
    args = parser.parse_args(argv)

    rows = asyncio.run(collect_rows(args.database_url))
    records, backup, stats = build_fill_records(rows)

    out = Path(args.output)
    out.parent.mkdir(parents=True, exist_ok=True)
    with out.open("w", encoding="utf-8") as f:
        for rec in records:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    bak = Path(args.backup)
    bak.parent.mkdir(parents=True, exist_ok=True)
    bak.write_text(json.dumps(backup, ensure_ascii=False), encoding="utf-8")

    print(
        f"含空值序列 {stats['sequences']} | 空值照片 {stats['missing']} | "
        f"可算出 {stats['filled']} | 算不出 {stats['not_computable']}"
    )
    print(f"輸出：{out}（{len(records)} 筆）｜備份：{bak}（{len(backup)} 筆）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
