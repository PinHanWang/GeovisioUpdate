# Gemini 交接文件：GeoVisio 2.9.0 → 2.15.1 升級

> 你是執行者。請先完整讀完本文件，再開始。每個 Gate 都要停下來等使用者（Peter）回覆「繼續」。
> 語言：回應、程式碼注釋、commit 說明一律使用繁體中文。

## 0. 目標

1. 把內網 GeoVisio 後端從 **2.9.0 升級到 2.15.1**（部署在 `192.168.61.1`）。
2. 把 `GeovisioUpdate`（上傳引擎）適配 2.15.1，新增 UploadSet 一階段上傳，保留 legacy fallback。
3. 順便修掉 `docs/architecture_overview.md` 第 6 節列出的舊 bug。
4. 前端 `MaasPanoramax/website-geovisio`（tag 3.7.1）**這次不升級**，只驗證相容。

## 1. 必讀文件（都在 `D:\MyProject\GeovisioUpdate\`）

| 檔案 | 用途 |
|---|---|
| `docs/geovisio_2_15_upgrade_plan.md` | 主計畫：伺服器 SOP（Part A）、引擎改造（Part B） |
| `docs/architecture_overview.md` | 現況架構與舊 bug 清單（第 6 節） |
| `docs/panoramax_capabilities.md` | API 能力。**第 1~6 節是 2.15.1 公開規格，第 7 節才是內網 2.9.0 實測。不要混用。** |
| `docs/upload_pipeline_upgrade_plan.md` | 已實作的標準化契約與回填引擎設計 |
| `CLAUDE.md` | 專案開發規範（見第 2 節） |
| `D:\MyProject\MaasPanoramax\README.md` | 前端與 compose 的交接文件 |

這四份規劃 md 已移到 `docs/` 並提交。文件內提到的檔名，路徑都以 `docs/` 為準。

## 2. 硬性規範

- **絕不 push `main`，絕不 merge 進 `main`。** 兩個 repo 都在 `upgrade/geovisio-2.15` 分支上工作。
- `GeovisioUpdate` 的分支已建立：`upgrade/geovisio-2.15`（由 `feat/standard-upload-and-backfill` 改名，包含 3 個既有 commit）。
- `MaasPanoramax` 要自己開同名分支 `upgrade/geovisio-2.15`。
- 設定集中在 `Settings` class，其他模組用 `Settings.ATTR`，不得呼叫 `os.getenv()`。
- 非同步用 `async/await + aiohttp`。`ClientSession` 由 `GeoVisioUploadPipeline` 建立並注入。
- 重試用 `tenacity`，不手寫 sleep-retry。
- 新增設定：環境特定值放 `Settings` + `.env.example`；可調參數放 `config.toml` + `Settings`。
- 改任何 symbol 前，若你有 GitNexus 工具，先跑 impact 分析。沒有就用 grep 找所有呼叫端，並在 commit 說明列出。
- Commit 規範：首行 ≤ 50 字元，後面補 what 與 why 段落。Commit 前讀 `~/.gitmessage`。
- 一個 commit 一件事。跑完測試才 commit。

## 3. 環境事實

| 項目 | 值 |
|---|---|
| 正式機 | `192.168.61.1`，目錄 `D:\geovisio_dev`，compose 檔 `docker-compose-new.yml` |
| GeoVisio API | `:5000`（版本 2.9.0，認證預設關閉）；`:3000` 是 gunicorn（子路徑 `/GeovisioBackend`） |
| 前端 SPA | `:5001`（image `tms-panoramax-website:geovisio-3.7.1`） |
| PostgreSQL | 容器 `geovisio_dev-db-pg-geovisio-1`，host port `5446`，db `geovisio`，user `gvs`，image `postgis/postgis:16-3.4` |
| Worker | `background-worker`，5 replicas |
| 照片檔 | `D:\geovisio_dev\pic_data`（掛載 `/data/geovisio`） |
| 上傳腳本機器 | `192.168.61.2`（跑 `GeovisioUpdate`） |
| 資料量 | 約 3,128 個序列，不可遺失 |
| 對外 | `https://www.maas.tw/Geovisio/`（外層 Nginx 不在 repo，**不要動**） |

## 4. 執行順序

```
P0 預檢 → P1 修舊 bug（在 2.9.0 上可測）→ P2 伺服器升級 → P3 UploadSet 適配 → P4 文件同步
```

先修舊 bug 的理由：它們在 2.9.0 就能測，也能降低 P3 的變因。

---

### P0 預檢（唯讀，不改任何東西）

1. 判斷你現在在哪台機器：執行 `hostname` 與 `ipconfig`，回報是不是 `192.168.61.1`。
   - 若**不在** 61.1：後續所有 docker 指令都**不要**自己遠端執行。把指令整理好交給 Peter 在 61.1 執行，你只改檔案與驗證 HTTP。
   - 若**在** 61.1：可直接執行 docker 指令，但仍受 Gate 約束。
2. 確認實際版本：`curl http://192.168.61.1:5000/api/configuration`，記錄 `version`。預期 2.9.0。若不是，**停止並回報**。
3. 在 61.1 上記錄：`docker ps`、`docker images | findstr panoramax`、`docker compose -f docker-compose-new.yml config`、磁碟剩餘空間（備份至少需要資料庫大小 ×2）。
4. 比對 `D:\geovisio_dev\docker-compose-new.yml` 與 `D:\MyProject\MaasPanoramax\docker-compose.yml` 的差異，回報。
5. 確認前端實際版本：看 `website-geovisio` 的 git tag，以及 `docker images` 的 tag。`package.json` 寫 `3.1.7`，與文件寫的 3.7.1 不一致，要查清楚。
6. 在 `GeovisioUpdate` 跑 `python -m pytest`，記錄基準測試結果。
7. 提交一份預檢報告給 Peter。

**Gate 0**：等 Peter 回覆「繼續」。

---

### P1 修舊 bug（`GeovisioUpdate`，分支 `upgrade/geovisio-2.15`）

來源：`docs/architecture_overview.md` 第 6 節。每項先寫會失敗的測試，再修，再 commit。

| # | 問題 | 修法方向 |
|---|---|---|
| 1 | 轉成 UTF-8 後又用 cp950 讀取，中文欄位亂碼 | 讀取時用偵測到的編碼或統一 UTF-8。注意 `docs/upload_pipeline_upgrade_plan.md` 說 `TmsLegacyCsvAdapter` 已有自動偵測，先確認是否已修，再決定 |
| 2 | `speed`、`url` 是選填卻被當必填，缺欄位時整個序列失敗 | `ImageRecord.from_row` 改用 `.get`，缺值給 `None`。確認標準化契約是否已解決 |
| 3 | `find_collection_by_sequence` 只比對 `keywords`、不分頁 | 續傳改用 PostgreSQL 反查（計畫書已規劃 `get_sequence_db_state`）。確認是否已實作，未實作就補 |
| 4 | `position` 用 DataFrame 全域 index | 改序列內 1..N。確認標準化契約是否已解決 |
| 5 | `PERFORMANCE_REFACTOR_PLAN.md` 過時 | 刪除或加上「已完成」標註 |
| 6 | `job_queue` 全表 `COUNT(*)`；兩個 asyncpg pool | 共用 pool 計畫書稱已完成，確認；`COUNT(*)` 留給 P3 的 `/api/jobs/stats` |

每一項先驗證「現行程式是否還有這個問題」，已修的就在報告標註，不重複改。
結束後 `python -m pytest` 全綠。

**Gate 1**：回報修了哪些、哪些本來就已修。等 Peter 回覆。

---

### P2 伺服器升級（正式機 `192.168.61.1`，高風險）

> [!CAUTION]
> 這是正式環境。每個破壞性步驟前都要有 Peter 的明確同意。備份未驗證成功前，**不得**執行 `db-upgrade`。

#### P2.1 準備（不影響服務）

1. 在 `MaasPanoramax` 開分支 `upgrade/geovisio-2.15`。
2. 修改 `docker-compose.yml`：
   - `image` 改為 `panoramax/api:${GEOVISIO_IMAGE_TAG:-2.15.1}`，不得使用 `latest`。
   - 前端 image 維持 `3.7.1` 不動。
   - 同步更新 `.env.example` 與 README 的版本說明。
3. 先 `docker pull panoramax/api:2.15.1`。拉取不影響運行中的容器。
4. 讀 2.10~2.15 的 release notes / 遷移說明，列出與本專案有關的 breaking change：
   - 環境變數是否有新增必填項？
   - `FLASK_SECRET_KEY` 與 token 機制是否變動？（本專案用內部 HS256 JWT，簽章金鑰不能變）
   - `/api/collections` 的 `keywords` 欄位行為。
   - 資料庫 schema 變更是否都是 additive。
   若發現計畫書沒預料到的 breaking change，**停止並回報**。

#### P2.2 維護視窗與備份

1. **通知並暫停上傳**：叫 Peter 先停掉 `192.168.61.2` 上的 `GeovisioUpdate`。確認 `job_queue` 已清空（`SELECT COUNT(*) FROM job_queue;` 為 0）。
2. **Discord 告警會觸發**：`HawserDockerMonitor` 監看容器，停容器會發告警。先告知 Peter，這是預期行為。
3. 鎖定舊映像：`docker tag panoramax/api:latest panoramax/api:2.9.0-backup`。
   - 再用 `docker inspect` 確認 `latest` 指向的確實是 2.9.0（看 `/api/configuration` 與容器內版本）。若不是，找出真正 2.9.0 的 image ID 再 tag。
4. 備份資料庫：
   ```powershell
   docker exec -t geovisio_dev-db-pg-geovisio-1 pg_dump -U gvs -d geovisio -F c -f /tmp/geovisio_pre_2_15_1.dump
   docker cp geovisio_dev-db-pg-geovisio-1:/tmp/geovisio_pre_2_15_1.dump D:\geovisio_backup\geovisio_pre_2_15_1.dump
   ```
   - 備份檔**必須複製到容器外**（計畫書原本寫在 volume 內，volume 損壞時會一起消失）。
   - 驗證：`docker exec ... pg_restore -l /tmp/geovisio_pre_2_15_1.dump` 能列出內容；檔案大小合理；記錄 `pictures`、`sequences` 兩表的筆數作為升級後比對基準。
5. 備份 `docker-compose-new.yml` 與 `.env` 到同一個備份資料夾。
6. 照片目錄不需備份搬移，但記錄 `pic_data` 的檔案數與總大小作比對基準。

**Gate 2**：把備份驗證結果（檔案大小、筆數、`pg_restore -l` 輸出摘要）給 Peter。等明確回覆「可以升級」。

#### P2.3 升級

1. 停 `api`、`api-gunicorn`、`background-worker`（**不要停資料庫、不要停前端、不要停 auth**）。
2. 執行 `docker compose -f docker-compose-new.yml up migrations`，確認 Exit 0。看日誌確認 migration 全部成功。
   - **若失敗：不要重試，不要手動改資料庫。** 保留日誌，直接進入回滾流程並回報。
3. `docker compose -f docker-compose-new.yml up -d api api-gunicorn background-worker`。
4. 等待容器健康。

#### P2.4 驗證（全部通過才算完成）

| 項目 | 指令／方法 | 預期 |
|---|---|---|
| 版本 | `curl http://192.168.61.1:5000/api/configuration` | `version` = 2.15.1 |
| 筆數 | 查 `pictures`、`sequences` 筆數 | 與備份前一致 |
| 既有照片 | 開 `http://192.168.61.1:5001`，隨機點 3 個序列看大圖與縮圖 | 正常顯示 |
| 前端相容 | 瀏覽器開發者工具 Console 與 Network | 無 4xx/5xx、無 JS 錯誤 |
| 對外網址 | `https://www.maas.tw/Geovisio/` | 正常 |
| 搜尋 API | `GET /api/search?limit=1` | 正常回傳 STAC |
| Token | 若有啟用認證，用現有 `GEOVISIO_API_TOKEN` 呼叫需認證的端點 | 仍有效 |
| Job Queue | `GET /api/jobs/stats` | 存在且可回傳 |
| `duplicate_checker` 用的表 | 在測試連線執行該模組的所有 SQL（唯讀） | 全部成功、欄位無缺 |
| Worker | `docker logs` 看 `background-worker` | 無持續性錯誤 |

#### P2.5 回滾（任何驗證失敗就執行，並先通知 Peter）

1. 停 `api`、`api-gunicorn`、`background-worker`。
2. `pg_restore -U gvs -d geovisio --clean --if-exists` 還原備份。
3. 設 `GEOVISIO_IMAGE_TAG=2.9.0-backup`，重啟三個服務。
4. 重跑 P2.4 驗證表，確認回到 2.9.0 且資料完整。
5. 寫失敗報告，保留所有日誌。

**Gate 3**：給 Peter 完整驗證結果。通過後在 `MaasPanoramax` commit 並請 Peter 檢視，**不 push main**。

---

### P3 引擎適配 2.15.1（`GeovisioUpdate`）

依 `docs/geovisio_2_15_upgrade_plan.md` 的 Part B。修改清單：

| 檔案 | 變更 |
|---|---|
| `src/config/settings.py`、`config.toml` | 新增 `USE_UPLOAD_SET_API`（預設 `false`）、`DEFAULT_VISIBILITY`、`RELATIVE_HEADING` |
| `src/models/schema.py` | `StandardImageRecord` 加 `pitch/roll/yaw/visibility` 與 `to_upload_set_file_payload()`；`SequenceBatch` 加 `relative_heading/visibility/upload_set_id` |
| `src/api/geovisio_api_client.py` | 新增 `create_upload_set`、`add_file_to_upload_set`、`complete_upload_set`、`get_upload_set`、`patch_picture`、`create_picture_annotation`、`patch_annotation`、`get_jobs_stats` |
| `src/api/image_uploader.py` | `upload_sequence` 支援 UploadSet 模式；`backfill_sequence` 優先走直達路由；保留 legacy 路徑 |
| `src/optimization/resource_monitor.py` | 新增 `/api/jobs/stats` 後備來源 |
| `src/optimization/duplicate_checker.py` | `get_sequence_db_state` 納入 `upload_sets`、`visibility` |
| `tests/` | 新增對應測試 |

重點與陷阱：

- `USE_UPLOAD_SET_API` 預設 **`false`**。要等整合測試過了，才由 Peter 決定是否改成 `true`。
- 所有新端點都要先對照**實際 2.15.1 的 `/api/docs/specs.json`**（`curl http://192.168.61.1:5000/api/docs/specs.json`），不要只信計畫書。欄位名稱以實際規格為準，計畫書若有出入就修正計畫書。
- UploadSet 會由**伺服器端切 sequence 與去重**，這和本專案 `GPSDataPreprocessor` 分組、`DuplicateChecker` 去重重疊。決定策略：本專案分好組後用 `no_split: true`；`no_deduplication` 預設維持伺服器端關閉，由本專案去重。把決定與理由寫進 commit。
- 續傳：UploadSet 模式下中斷後，要能用 `GET /api/upload_sets/{id}` 與 DB 反查續傳。不能只靠記憶體。
- `heading`：UploadSet 沒有單張 `override_heading`。預設用 `relative_heading: 0` 由伺服器算；有明確 heading 才在上傳後 `PATCH /api/pictures/{id}`。
- 所有 HTTP 呼叫沿用共用 `ClientSession` 與 `tenacity`。
- 單元測試用 mock，**不要打正式機**。

**整合測試（需 Peter 同意後才能打正式機）：**
1. 選 1 個很小的序列（≤ 20 張）、使用測試用標題（例如加前綴 `__test_2_15_`）。
2. `USE_UPLOAD_SET_API=true` 上傳。
3. 驗證：照片數、semantics、annotations、heading 都正確；前端可正常瀏覽。
4. 驗證完，**詢問 Peter** 後才刪除測試序列。不要自己刪。
5. 再測一次中斷續傳。
6. 再測 `USE_UPLOAD_SET_API=false` 的 legacy 路徑，確認仍可用（迴歸）。

**Gate 4**：給 Peter 測試報告。

---

### P4 文件同步

1. 更新 `CLAUDE.md`：版本、新模組（`models/`、`adapters/`）、新設定、「目前開發狀態」與「已知問題」欄位。
2. 更新 `docs/architecture_overview.md`、`.env.example`、`README.md`。
3. 修正 `docs/panoramax_capabilities.md` 第 7 節（版本已升級）。
4. 更新 `MaasPanoramax/README.md` 的版本與升級紀錄。
5. 寫一份 `docs/UPGRADE_LOG_2_15.md`：實際執行的指令、日期、備份位置、遇到的問題、回滾方式。

## 5. 不要做的事

- 不要 push、不要 merge 到 `main`。
- 不要升級前端映像檔。
- 不要修改外層 Nginx。
- 不要手動改資料庫資料或 schema。
- 不要刪除 `pic_data` 內任何檔案。
- 不要在未取得同意時停止或重啟正式機容器。
- 不要把 token、密碼寫進 commit 或文件。
- 不要自行刪除測試序列或備份檔。
- 遇到計畫書沒預料到的狀況：停下來回報，不要自行決定。

## 6. 已確認的決策（Peter，2026-10-22）

1. 伺服器升級由 Gemini 執行，部署在內網 `192.168.61.1`。
2. 分支改名為 `upgrade/geovisio-2.15`，避免影響 `main`。
3. 舊 bug 併入本次升級（P1）。
4. 前端維持 3.7.1（沿用計畫書建議，Peter 未反對）。
