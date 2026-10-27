# 正式庫辨識框回填前的資料庫備份（交付 Gemini 整理、Peter 執行）

**專案：** GeovisioUpdate　**日期：** 2026-10-27　**風險：** 低（只讀資料庫、寫備份檔），但備份失敗就不能開始回填。

## 背景

今天 17:30 之後要對正式庫回填辨識框、`case_no`、`keyname` 與少量方位角（約 71,000 次寫入）。升級前的備份 `D:\geovisio_backup\geovisio_pre_2_16_0.dump` 是**升級前**的，**用它回滾會抹掉今天上傳的 10,910 張照片**，所以回填前要有一份**新的**備份。

> [!CAUTION]
> **不得執行任何寫入或刪除正式庫的指令**（`DROP`、`DELETE`、`UPDATE`、`pg_restore`、`docker compose down` 都不行）。本任務只做備份與驗證。不得貼出密碼、token、`FLASK_SECRET_KEY`。

## 角色分工

| 誰 | 做什麼 |
|---|---|
| **Gemini** | 整理精確指令、解讀 Peter 貼回的輸出、撰寫記錄；**不在 61.1 上，不得自行執行** |
| **Peter** | 在 61.1 執行指令、貼回輸出 |

## Task 1：備份前基準

沿用 `2026-10-22-geovisio-2-15-p2-server-upgrade.md` 的 Task 3 指令與容器名稱（DB 容器 `geovisio_dev-db-pg-geovisio-1`，備份放容器外 `D:\geovisio_backup\`）。先請 Peter 執行並貼回：

1. `Get-PSDrive D` 確認剩餘空間大於 2 GB。
2. 基準數字（唯讀）：
   ```
   docker exec geovisio_dev-db-pg-geovisio-1 psql -U gvs -d geovisio -c "SELECT (SELECT count(*) FROM pictures) p, (SELECT count(*) FROM sequences) s, (SELECT count(*) FROM annotations) a, (SELECT count(*) FROM pictures_semantics) ps, (SELECT count(*) FROM job_queue) q;"
   ```
   預期 `a` 約 4（回填前的既有辨識框）、`q`＝0。同事可能同時有操作，`p`、`s` 可能比 462,081／5,223 略多，**不算異常**。

## Task 2：備份

```powershell
docker exec geovisio_dev-db-pg-geovisio-1 pg_dump -U gvs -d geovisio -F c -f /tmp/geovisio_pre_backfill_20261027.dump
docker cp geovisio_dev-db-pg-geovisio-1:/tmp/geovisio_pre_backfill_20261027.dump D:\geovisio_backup\geovisio_pre_backfill_20261027.dump
```

## Task 3：驗證（三項都要通過）

1. 檔案大小：`Get-Item D:\geovisio_backup\geovisio_pre_backfill_20261027.dump`。不是 0，且量級不小於升級前那份（約 124 MB，今天多了 10,910 張照片的資料列，預期略大）。
2. 內容可讀：`docker exec geovisio_dev-db-pg-geovisio-1 pg_restore -l /tmp/geovisio_pre_backfill_20261027.dump | Measure-Object -Line`，TOC 筆數與升級前（277）相近。
3. 容器內外大小一致：`docker exec ... ls -l /tmp/geovisio_pre_backfill_20261027.dump` 與 `D:\` 的檔案大小相同。
4. 驗證通過後，刪除容器內暫存檔：`docker exec geovisio_dev-db-pg-geovisio-1 rm /tmp/geovisio_pre_backfill_20261027.dump`（只刪 `/tmp` 這一個檔案）。

## Task 4：回報

不新增文件，直接在回覆中給 Peter：

| 項目 | 結果 |
|---|---|
| 備份檔路徑與大小 | |
| TOC 筆數 | |
| 備份前基準（p／s／a／ps／q） | |
| 驗證三項是否通過 | |
| 磁碟剩餘空間 | |

**回報後停止。** 通過才算可以開始回填；不通過就說明原因，不要自己改用其他做法。

## 回滾提醒（只提醒，不執行）

這份備份只用於回填出大問題時。回滾會**抹掉備份時間點之後的所有寫入**（含同事的操作），使用前必須由 Peter 決定。程序見 2026-10-22 文件的回滾章節（強制刪除並重建資料庫再還原，不用 `--clean`、不用 `DROP SCHEMA public CASCADE`、**不含** `restart nginx`）。
