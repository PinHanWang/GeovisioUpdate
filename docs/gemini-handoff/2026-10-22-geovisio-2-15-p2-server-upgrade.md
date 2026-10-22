# GeoVisio 2.9.0 → 2.15.1 升級 P2：正式機伺服器升級（高風險，交付 Gemini 執行）

**專案：** GeovisioUpdate（上傳引擎）＋ MaasPanoramax（`D:\MyProject\MaasPanoramax`，部署設定與前端 fork）

**前置條件：** P0、P1 已完成，且 Peter 已回覆「繼續」。**P0 報告必須已確認：** Gemini 是否在 `192.168.61.1` 上、API 實際版本為 2.9.0、前端實際 tag。

**背景：** 內網 GeoVisio 後端部署在 `192.168.61.1`（`D:\geovisio_dev`，compose 檔 `docker-compose-new.yml`），P0 實測為 4,811 個序列、452,080 張照片（資料庫 1,940 MB），`pic_data` 內有大量照片，**資料不可遺失**。本階段把 `api`、`api-gunicorn`、`background-worker`（5 replicas）、`migrations` 從 2.9.0 升到 2.15.1。資料庫映像 `postgis/postgis:16-3.4`、前端（image tag `3.7.1`，但原始碼版本是 3.1.7，見下方「前端版本」）、Keycloak `auth` **都不升級**。

> [!CAUTION]
> 這是正式環境。每個 Gate 都要停下來等 Peter 明確回覆。**備份驗證成功前，絕不能執行 `migrations`。**

## 全域限制

- `GeovisioUpdate`、`MaasPanoramax` 兩個 repo 都在分支 `upgrade/geovisio-2.15` 上工作（`MaasPanoramax` 要自己從 `master` 開同名分支）。**絕不 push、絕不 merge 到 `main`（GeovisioUpdate），也絕不 push、絕不 merge 到 `master`（MaasPanoramax 的預設分支叫 `master`）。**
- **若 P0 判定你不在 61.1 上：所有 docker／資料庫指令都由 Peter 在 61.1 執行，你只負責準備檔案、整理指令、驗證 HTTP 與解讀 Peter 貼回的輸出。**
- **不要升級前端映像檔，不要動 Keycloak，不要動外層 Nginx（不在 repo 內）。**
- 不要手動修改資料庫資料或 schema，不要刪除 `pic_data` 內任何檔案。
- 不要自行刪除備份檔。
- 不要把 token、密碼寫進 commit 或文件。
- 未取得 Peter 同意，不得停止或重啟正式機容器。
- 遇到文件沒預料到的狀況：**停下來回報，不要自己決定。**
- 回應、注釋、commit 說明一律繁體中文。Commit 前讀 `~/.gitmessage`，首行 ≤ 50 字元。

## 前端版本（P0 發現的矛盾）

`package.json` 與 `CHANGELOG.md` 都是 3.1.7，但 `docker-compose.yml` 的 image tag 是 `tms-panoramax-website:geovisio-3.7.1`，README 也寫 3.7.1。P0 報告推測是 tag 誤植，**這只是推測，沒有證據**。升級前由 Peter 在 61.1 確認實際運行的 image 內容（見 Task 3 的 3.0）。

## 環境事實

| 項目 | 值 |
|---|---|
| 正式機目錄 | `D:\geovisio_dev`，compose 檔 `docker-compose-new.yml` |
| DB 容器 | `geovisio_dev-db-pg-geovisio-1`（db `geovisio`、user `gvs`、host port `5446`） |
| API | `:5000`；gunicorn `:3000`（子路徑 `/GeovisioBackend`）；前端 `:5001` |
| 照片目錄 | `D:\geovisio_dev\pic_data` |
| 上傳腳本機器 | `192.168.61.2`（跑 `GeovisioUpdate`，升級期間必須暫停） |
| 備份目的地 | `D:\geovisio_backup\`（容器外，不在 volume 內） |
| 認證 | 內部 HS256 JWT，簽章金鑰是 `FLASK_SECRET_KEY`，**不得變更** |

---

## Task 1：準備 compose 變更（不影響服務）

**檔案：** `D:\MyProject\MaasPanoramax\docker-compose.yml`、`.env.example`、`README.md`

1. 在 `D:\MyProject\MaasPanoramax` 開分支 `upgrade/geovisio-2.15`。先 `git status` 確認乾淨，不乾淨就停下來回報。
2. 修改 `docker-compose.yml`：
   - `api`、`api-gunicorn`、`background-worker`、`migrations` 共用的 image 改為 `panoramax/api:${GEOVISIO_IMAGE_TAG:-2.15.1}`，**不得使用 `latest`**。
   - 若 `x-base-geovisio` 底下有 `build:` 區塊，且 P0 確認不需本地重編 Dockerfile，才可註解掉；不確定就保留並回報。
   - 前端 `website` 的 image tag **不動**。
3. 在 `.env.example` 補上 `GEOVISIO_IMAGE_TAG=2.15.1` 與說明。
4. 在 README 的版本說明處，標註後端升級為 2.15.1。
5. 執行 `docker compose config` 驗證語法（不啟動任何容器）。
6. **不要直接覆蓋正式機的 `docker-compose-new.yml`**。P0 已確認兩份檔案有差異。正式機那份在 Task 4 只修改 image 標籤那幾行。

**驗證：** `docker compose -f docker-compose.yml config` 無錯誤；`git diff` 只有上述 3 個檔案。

**Commit（在 MaasPanoramax）：** `build(docker): 鎖定 GeoVisio API 映像為 2.15.1`

## Task 2：拉取映像並盤點 breaking change（不影響服務）

```powershell
docker pull panoramax/api:2.15.1
docker image inspect panoramax/api:2.15.1 --format "{{.Id}} {{.Created}}"
```

拉取不會影響運行中的容器。接著查閱 GeoVisio 2.10 ~ 2.15 的 release notes／CHANGELOG（官方 GitLab `panoramax/server/api`），**逐版**列出與本專案有關的變更：

1. 是否新增必填環境變數？
2. `FLASK_SECRET_KEY`、token 機制是否變動？（會讓現有 `GEOVISIO_API_TOKEN` 失效）
3. `POST /api/collections` 對 `keywords`、`description` 的處理（上傳引擎目前只送 `title`）。
4. 資料庫 migration 是否全為新增型（additive）？有沒有刪欄位、改型別、需長時間鎖表的？
5. 本專案 `duplicate_checker.py` 直連查詢的表（`pictures`、`sequences`、`sequences_pictures`、`pictures_semantics`、`annotations`、`annotations_semantics`、`sequences_semantics`、`job_queue`）有沒有被改名或改欄位？
6. 前端與後端 2.15.1 的相容性有沒有官方說明。**P0 實測前端原始碼版本是 3.1.7（2025-07-01），比文件原先假設的 3.7.1 舊**，所以「前端可直接讀寫 2.15.1 API」這個假設未經驗證，要特別查 website 3.1.x 對應的 API 版本範圍。

**若發現計畫書沒預料到的 breaking change：停止並回報，不要繼續。** 把結果整理成表格交給 Peter，等回覆。

## Task 3：維護視窗前置與備份（Gate 前）

**3.0 確認前端實際版本（Peter 在 61.1 執行，Gemini 解讀）：**
```powershell
docker ps --format "table {{.Names}}	{{.Image}}" | findstr website
docker image inspect tms-panoramax-website:geovisio-3.7.1 --format "{{.Id}} {{.Created}}"
```
再進該容器找 `package.json` 的 `version` 欄位。結果寫進報告，並釐清 3.1.7 與 3.7.1 哪個才是實際版本。

**3.1 先請 Peter 完成（你要明確提醒，並等待確認）：**
1. 停掉 `192.168.61.2` 上正在跑的 `GeovisioUpdate`。
2. 通知使用者維護視窗。
3. 知悉 `HawserDockerMonitor` 會在容器停止時發 Discord 告警，這是預期行為。

**3.2 確認沒有進行中的工作：**
```powershell
docker exec geovisio_dev-db-pg-geovisio-1 psql -U gvs -d geovisio -c "SELECT count(*) FROM job_queue;"
```
預期為 0。不是 0 就等它消化完，**不要手動清空**。

**3.3 鎖定舊映像（先驗證再 tag）：**
```powershell
docker ps --format "table {{.Names}}\t{{.Image}}"
docker inspect <api 容器名> --format "{{.Image}}"      # 取得實際使用的 image ID
docker tag <上一步的 image ID> panoramax/api:2.9.0-backup
docker image inspect panoramax/api:2.9.0-backup --format "{{.Id}}"
```
**必須用運行中容器的 image ID 來 tag**，不要假設 `latest` 就是 2.9.0。tag 後再確認兩者 ID 相同。

**3.4 備份資料庫到容器外：**
```powershell
New-Item -ItemType Directory -Force D:\geovisio_backup | Out-Null
docker exec geovisio_dev-db-pg-geovisio-1 pg_dump -U gvs -d geovisio -F c -f /tmp/geovisio_pre_2_15_1.dump
docker cp geovisio_dev-db-pg-geovisio-1:/tmp/geovisio_pre_2_15_1.dump D:\geovisio_backup\geovisio_pre_2_15_1.dump
```

**3.5 驗證備份（全部通過才算數）：**
1. `Get-Item D:\geovisio_backup\geovisio_pre_2_15_1.dump` 檔案大小合理（不是 0、與資料庫大小量級相符）。
2. `docker exec ... pg_restore -l /tmp/geovisio_pre_2_15_1.dump | Select-Object -First 30` 能列出內容。
3. 記錄升級前基準：`pictures`、`sequences`、`job_queue` 筆數；`pic_data` 檔案數與總大小。
4. 備份 `docker-compose-new.yml` 與 `.env` 到 `D:\geovisio_backup\`（複製，不要移動）。
5. 確認 `D:\geovisio_backup\` 所在磁碟剩餘空間仍足夠。

### 🚦 Gate：備份驗證完成後停止

把 3.3 的 image ID 對照、3.5 的全部驗證結果交給 Peter。**等 Peter 明確回覆「可以升級」才能進 Task 4。** 沒有這個回覆，不得執行 `migrations`。

## Task 4：執行升級（Gate 後）

1. **只停這三個：** `api`、`api-gunicorn`、`background-worker`。不要停資料庫、前端、`auth`。
   ```powershell
   cd D:\geovisio_dev
   docker compose -f docker-compose-new.yml stop api api-gunicorn background-worker
   ```
2. 修改正式機 `docker-compose-new.yml`：**只改 image 標籤相關的行**（與 Task 1 的邏輯一致），先複製一份備份。改完用 `docker compose -f docker-compose-new.yml config` 驗證。
3. 執行遷移並確認成功退出：
   ```powershell
   docker compose -f docker-compose-new.yml up migrations
   docker compose -f docker-compose-new.yml ps -a migrations     # Exit 0
   docker compose -f docker-compose-new.yml logs migrations
   ```
   **若遷移失敗：不要重試、不要手動改資料庫。** 保留完整日誌，直接進入 Task 6 回滾並回報。
4. 重啟服務：
   ```powershell
   docker compose -f docker-compose-new.yml up -d api api-gunicorn background-worker
   ```
5. 等待容器健康（`docker ps`、`docker logs`），再進 Task 5。

## Task 5：升級後驗證（全部通過才算完成）

| 項目 | 方法 | 預期 |
|---|---|---|
| 版本 | `Invoke-RestMethod http://192.168.61.1:5000/api/configuration` | `version` = 2.15.1 |
| 筆數 | 查 `pictures`、`sequences` | 與 Task 3.5 基準一致 |
| 既有照片 | 開 `http://192.168.61.1:5001`，隨機點 3 個序列看縮圖與大圖 | 正常顯示 |
| 前端相容 | 瀏覽器開發者工具 Console／Network；**因前端原始碼只有 3.1.7，要多測：地圖載入、點序列播放、搜尋、登入（若啟用）、上傳頁（若有使用）** | 無 4xx/5xx、無 JS 錯誤；任何異常都要在回滾判斷前先回報 |
| 對外網址 | `https://www.maas.tw/Geovisio/` | 正常 |
| 搜尋 API | `GET /api/search?limit=1` | 回傳正常 STAC |
| Token | 若有啟用認證，用現有 `GEOVISIO_API_TOKEN` 打需認證的端點 | 仍有效 |
| Job Queue 統計 | `GET /api/jobs/stats` | 可回傳 |
| 直連查詢相容 | 對 `duplicate_checker.py` 用到的每張表執行唯讀 `SELECT ... LIMIT 1`（含該模組 SQL 用到的欄位） | 全部成功、欄位無缺 |
| Worker | `docker logs` 看 `background-worker` | 無持續性錯誤 |
| 照片檔 | `pic_data` 檔案數與總大小 | 與升級前一致 |

**瀏覽器驗證需要人工**：如果你沒有瀏覽器工具，在報告中明確列出哪幾項需要 Peter 目視複查，不要自己假設正常。

## Task 6：回滾（條件觸發：任何驗證失敗或遷移失敗）

**先通知 Peter，再執行。**

```powershell
cd D:\geovisio_dev
docker compose -f docker-compose-new.yml stop api api-gunicorn background-worker
docker exec geovisio_dev-db-pg-geovisio-1 pg_restore -U gvs -d geovisio --clean --if-exists /tmp/geovisio_pre_2_15_1.dump
# 若容器內 /tmp 的 dump 已不存在，先 docker cp 把 D:\geovisio_backup\ 內的備份複製回容器
$env:GEOVISIO_IMAGE_TAG = "2.9.0-backup"
docker compose -f docker-compose-new.yml up -d api api-gunicorn background-worker
```

1. 還原正式機 `docker-compose-new.yml` 為 Task 4 備份的版本。
2. 重跑 Task 5 的驗證表，確認回到 2.9.0 且資料筆數與基準一致。
3. 寫失敗報告，保留所有日誌。**不要重試升級。**

## Task 7：留下升級紀錄

**檔案：** `docs/UPGRADE_LOG_2_15.md`（GeovisioUpdate repo，新增）

內容：實際執行的指令、日期時間、備份檔位置與大小、升級前後的筆數基準、驗證表結果、遇到的問題與處理、回滾方式。**不得寫入 token、密碼。**

**Commit（在 GeovisioUpdate）：** `docs(upgrade): 記錄 2.15.1 伺服器升級過程`

---

## 完成後請回報

請給 Peter 一份總結，包含：

1. Task 2 的 breaking change 表（若有意外項目，要在這一步就已經停下來，不會走到這裡）。
2. 備份驗證結果與 `2.9.0-backup` 對應的 image ID。
3. 升級前後筆數對照表。
4. Task 5 驗證表每一項的結果；哪些需要人工目視複查。
5. 兩個 repo 的 commit hash 與首行。
6. 若有回滾，完整說明原因與回滾後的驗證結果。
7. 任何和文件描述不符、你停下來沒處理的地方。

**回報後停止，等 Peter 回覆「繼續」才能進入 P3。** P3 的整合測試需要 2.15.1 已穩定運行。
