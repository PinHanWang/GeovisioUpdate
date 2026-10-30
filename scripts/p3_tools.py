"""P3 實驗輔助工具：對帳、備份、刪除、還原用 CSV、還原後比對。

用法（在 D:\\MyProject\\GeovisioUpdate 執行）：
    python -m scripts.p3_tools counts
    python -m scripts.p3_tools find-seq
    python -m scripts.p3_tools backup <序列ID>
    python -m scripts.p3_tools delete-seq <序列ID>
    python -m scripts.p3_tools make-restore-csv
    python -m scripts.p3_tools verify <備份檔路徑>
    python -m scripts.p3_tools set-photoset <序列ID>   # 改用某序列的照片當實驗照片組

安全設計：
- 資料庫連線一律設為唯讀（default_transaction_read_only），本工具不寫資料庫。
- delete-seq 透過 API 刪除，且只允許刪除「照片全部屬於實驗用的 N 張」的序列。
- 實驗用照片固定為 data/images_115_todo.csv 的前 N 張（預設 9）。
"""
import argparse
import asyncio
import csv
import json
import sys
from pathlib import Path

import aiohttp
import asyncpg

from src.config.settings import Settings

TODO_CSV = Path("data/images_115_todo.csv")
SRC_CSV = Path("data/upload_in_115/115年路線編碼_新增路段_輸出.csv")
RESTORE_DIR = Path("data/p3_restore_csv")
N_PHOTOS = 9
PHOTOSET = Path("data/p3_photoset.txt")  # set-photoset 產生；存在時取代「前 9 張」


def _keynames(n: int = N_PHOTOS) -> list[str]:
    """實驗用照片：有 p3_photoset.txt 就用它，否則取 todo 清單前 n 張。"""
    if PHOTOSET.exists():
        return [l.strip() for l in PHOTOSET.read_text(encoding="utf-8").splitlines() if l.strip()]
    return [l.strip() for l in TODO_CSV.read_text(encoding="utf-8-sig").splitlines()[1 : n + 1]]


async def _connect() -> asyncpg.Connection:
    c = await asyncpg.connect(Settings.DATABASE_URL, timeout=15, command_timeout=240)
    await c.execute("SET default_transaction_read_only = on")  # 保證唯讀
    return c


async def counts() -> None:
    c = await _connect()
    for t in ("pictures", "sequences", "upload_sets", "annotations"):
        print(t, await c.fetchval(f"SELECT count(*) FROM {t}"))
    await c.close()


async def find_seq() -> None:
    """依實驗用檔名反查所屬序列（不含已軟刪除者）。"""
    names = [f"{k}.jpg" for k in _keynames()]
    c = await _connect()
    rows = await c.fetch(
        """SELECT sp.seq_id, count(*) n, s.status, s.nb_pictures, s.upload_set_id
           FROM pictures p JOIN sequences_pictures sp ON sp.pic_id = p.id
           JOIN sequences s ON s.id = sp.seq_id
           WHERE p.metadata->>'originalFileName' = ANY($1) GROUP BY sp.seq_id, s.status, s.nb_pictures, s.upload_set_id""",
        names,
    )
    if not rows:
        print("找不到任何實驗用照片（可能已全部刪除）")
    for r in rows:
        print(f"序列 {r['seq_id']} | 實驗照片 {r['n']} 張 | 序列共 {r['nb_pictures']} 張 | {r['status']} | upload_set={r['upload_set_id']}")
    await c.close()


async def set_photoset(seq: str) -> None:
    """把指定序列的照片設為實驗用照片組。防呆：必須全屬於 CSV 且本機原檔齊全。"""
    with open(SRC_CSV, encoding="utf-8-sig", newline="") as f:
        csv_keys = {r["KeyName"] for r in csv.DictReader(f)}
    local = {p.stem for p in Path(Settings.IMAGE_BASE_PATH).glob("*.jpg")}
    c = await _connect()
    st = await c.fetchrow("SELECT status, nb_pictures FROM sequences WHERE id=$1", seq)
    names = sorted(r["fn"][:-4] for r in await c.fetch(
        """SELECT p.metadata->>'originalFileName' fn FROM sequences_pictures sp
           JOIN pictures p ON p.id = sp.pic_id WHERE sp.seq_id=$1""", seq) if r["fn"])
    await c.close()
    if not st or st["status"] == "deleted" or len(names) != st["nb_pictures"]:
        sys.exit("序列不存在、已刪除或照片數對不上，拒絕設定")
    bad = [n for n in names if n not in csv_keys or n not in local]
    if bad:
        sys.exit(f"有 {len(bad)} 張不屬於 CSV 或本機沒有原檔，拒絕設定：{bad[:3]}")
    PHOTOSET.write_text("\n".join(names) + "\n", encoding="utf-8")
    print(f"已設定實驗照片組：{len(names)} 張（序列 {seq}）→ {PHOTOSET}")


async def backup(seq: str) -> None:
    c = await _connect()
    out: dict = {"seq_id": seq}
    out["sequence"] = json.loads(await c.fetchval("SELECT row_to_json(s)::text FROM sequences s WHERE id=$1", seq))
    out["sequences_pictures"] = json.loads(await c.fetchval(
        "SELECT coalesce(json_agg(row_to_json(t)),'[]')::text FROM sequences_pictures t WHERE seq_id=$1", seq))
    pids = [r["pic_id"] for r in await c.fetch("SELECT pic_id FROM sequences_pictures WHERE seq_id=$1", seq)]
    out["pictures"] = json.loads(await c.fetchval(
        "SELECT coalesce(json_agg(row_to_json(p)),'[]')::text FROM pictures p WHERE id = ANY($1::uuid[])", pids))
    tabs = await c.fetch(
        """SELECT table_name, column_name FROM information_schema.columns
           WHERE table_schema='public' AND column_name IN ('picture_id','pic_id','sequence_id','seq_id')
           AND table_name NOT IN ('pictures','sequences','sequences_pictures')""")
    out["related"] = {}
    for t in tabs:
        tn, cn = t["table_name"], t["column_name"]
        by_pic = cn in ("picture_id", "pic_id")
        cond = f'"{cn}" = ANY($1::uuid[])' if by_pic else f'"{cn}" = $1::uuid'
        out["related"][f"{tn}.{cn}"] = json.loads(await c.fetchval(
            f'SELECT coalesce(json_agg(row_to_json(x)),\'[]\')::text FROM "{tn}" x WHERE {cond}',
            pids if by_pic else seq))
    path = Path(f"data/p3_backup_seq_{seq[:8]}.json")
    path.write_text(json.dumps(out, ensure_ascii=False, default=str, indent=1), encoding="utf-8")
    print(f"備份完成：{path}｜照片 {len(out['pictures'])} 張｜附屬表 {len(out['related'])} 個")
    await c.close()


async def delete_seq(seq: str) -> None:
    """用 API 刪除序列。防呆：序列內所有照片都必須是實驗用的 N 張。"""
    base = Settings.TMS_GEOVISIO_URL.rstrip("/")
    if not base.endswith(":3000"):
        sys.exit(f"目標不是預期的正式 api-gunicorn(:3000)：{base}")
    allowed = {f"{k}.jpg" for k in _keynames()}
    c = await _connect()
    names = [r["fn"] for r in await c.fetch(
        """SELECT p.metadata->>'originalFileName' fn FROM sequences_pictures sp
           JOIN pictures p ON p.id = sp.pic_id WHERE sp.seq_id=$1""", seq)]
    await c.close()
    if not names:
        sys.exit("序列內沒有照片或序列不存在，拒絕刪除")
    extra = [n for n in names if n not in allowed]
    if extra:
        sys.exit(f"序列內有非實驗用照片 {len(extra)} 張，拒絕刪除：{extra[:3]}")
    async with aiohttp.ClientSession(headers={"Authorization": f"Bearer {Settings.GEOVISIO_API_TOKEN}"}) as s:
        async with s.delete(f"{base}/api/collections/{seq}") as r:
            print("DELETE collection:", r.status)


def make_restore_csv() -> None:
    """產生只含實驗用照片的 CSV。檔名必須與原檔相同，子專案語意才會一致。"""
    keys = set(_keynames())
    RESTORE_DIR.mkdir(parents=True, exist_ok=True)
    with open(SRC_CSV, encoding="utf-8-sig", newline="") as f:
        lines = f.read().splitlines()
    out = [lines[0]] + [l for l in lines[1:] if l.split(",")[0] in keys]
    target = RESTORE_DIR / SRC_CSV.name
    target.write_text("\n".join(out) + "\n", encoding="utf-8-sig")
    print(f"已產生 {target}（含標題 {len(out)} 行）")
    print(f'還原指令前先設定：CSV_FOLDER_PATH={RESTORE_DIR.resolve()}')


async def verify(backup_path: str) -> None:
    """還原後比對：heading、序列與照片 semantics 是否和備份相同。"""
    old = json.loads(Path(backup_path).read_text(encoding="utf-8"))
    names = sorted(p["metadata"]["originalFileName"] for p in old["pictures"])
    old_heading = {p["metadata"]["originalFileName"]: p["heading"] for p in old["pictures"]}
    c = await _connect()
    rows = await c.fetch(
        """SELECT p.id, p.heading, p.metadata->>'originalFileName' fn, sp.seq_id FROM pictures p
           JOIN sequences_pictures sp ON sp.pic_id = p.id
           WHERE p.metadata->>'originalFileName' = ANY($1)""", names)
    seqs = {r["seq_id"] for r in rows}
    print(f"找到 {len(rows)}/{len(names)} 張｜序列數 {len(seqs)}")
    print("heading 與原值相同:", sum(1 for r in rows if old_heading[r["fn"]] == r["heading"]), "/", len(rows))
    ids = [r["id"] for r in rows]
    new_p = sorted({(r["key"], r["value"]) for r in await c.fetch(
        "SELECT key,value FROM pictures_semantics WHERE picture_id = ANY($1::uuid[])", ids)})
    old_p = sorted({(x["key"], x["value"]) for x in old["related"]["pictures_semantics.picture_id"]})
    print("照片 semantics 與原本相同:", new_p == old_p, f"(新 {len(new_p)} / 原 {len(old_p)})")
    n_ann = await c.fetchval("SELECT count(*) FROM annotations WHERE picture_id = ANY($1::uuid[])", ids)
    old_ann = len(old["related"]["annotations.picture_id"])
    print(f"辨識框數量與原本相同: {n_ann == old_ann} (新 {n_ann} / 原 {old_ann})")
    vis = sorted({r["visibility"] for r in await c.fetch(
        "SELECT visibility FROM pictures WHERE id = ANY($1::uuid[])", ids)})
    print("照片 visibility:", vis, "| 原本:", sorted({p["visibility"] for p in old["pictures"]}))
    old_s = sorted((x["key"], x["value"]) for x in old["related"]["sequences_semantics.sequence_id"])
    for s in seqs:
        new_s = sorted((r["key"], r["value"]) for r in await c.fetch(
            "SELECT key,value FROM sequences_semantics WHERE sequence_id=$1", s))
        print(f"序列 {s} semantics 與原本相同:", new_s == old_s)
    await c.close()


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("counts")
    sub.add_parser("find-seq")
    sub.add_parser("make-restore-csv")
    for name in ("backup", "delete-seq"):
        sub.add_parser(name).add_argument("seq")
    sub.add_parser("verify").add_argument("backup_path")
    sub.add_parser("set-photoset").add_argument("seq")
    a = ap.parse_args()
    if a.cmd == "make-restore-csv":
        make_restore_csv()
    else:
        fn = {"counts": counts, "find-seq": find_seq, "backup": lambda: backup(a.seq if hasattr(a, "seq") else ""),
              "delete-seq": lambda: delete_seq(a.seq if hasattr(a, "seq") else ""),
              "verify": lambda: verify(a.backup_path if hasattr(a, "backup_path") else ""),
              "set-photoset": lambda: set_photoset(a.seq if hasattr(a, "seq") else "")}[a.cmd]
        asyncio.run(fn())
