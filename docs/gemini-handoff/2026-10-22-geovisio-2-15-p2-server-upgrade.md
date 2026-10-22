# GeoVisio 2.9.0 → 2.16.0 升級 P2：正式機伺服器升級（高風險，交付 Gemini 執行）

**專案：** GeovisioUpdate（上傳引擎）＋ MaasPanoramax（`D:\MyProject\MaasPanoramax`，部署設定與前端 fork）

**前置條件：** P0、P1、**P1b（隔離測試環境演練）** 已完成，`docs/TEST_ENV_REHEARSAL_2_15.md` 已提交，其 Go／No-Go 建議為 Go，且 Peter 已回覆「繼續」。

**目標版本：2.16.0**（官方最新，2026-10-01 發布）；**備案 2.15.1**。若 2.16.0 演練失敗或驗證不通過，改以 2.15.1 在**測試環境**重新演練，通過後才可用於正式機。compose 的映像標籤一律鎖定明確版本，**不得使用 `latest`**（它現在指向 2.16.0）。

**第一階段演練的實測數據**（測試環境與正式機是同一台機器，資料為正式庫副本）：快照 16 秒（124 MB）、**正向遷移 89 秒**（22 個遷移，版本 81 → 103，Exit 0）、**回滾 24 秒**。最終數字與維護視窗建議以 `docs/TEST_ENV_REHEARSAL_2_15.md` 為準。

**演練結果如何影響這份文件：**
- 維護視窗長度、備份／遷移／回滾的預估耗時，一律以演練的實測數據為準。
- 演練中若發現「現行 legacy 引擎上傳到 2.16.0 失敗」，**不得進 P2**，先完成 P3。
- Task 2 的 breaking change 盤點已在 P1b Task 7 完成，直接沿用，只需確認沒有新的發現。
- 演練用的是正式資料的副本，**不等於正式環境**：正式 Nginx、Keycloak 登入、真實使用者流量都沒被涵蓋。這些項目在 Task 5 驗證時仍要實測。**P0 報告必須已確認：** Gemini 是否在 `192.168.61.1` 上、API 實際版本為 2.9.0、前端實際 tag。

**背景：** 內網 GeoVisio 後端部署在 `192.168.61.1`（`D:\geovisio_dev`，compose 檔 `docker-compose-new.yml`），P0 實測為 4,811 個序列、452,080 張照片（資料庫 1,940 MB），`pic_data` 內有大量照片，**資料不可遺失**。本階段把 `api`、`api-gunicorn`、`migrations` 從 2.9.0 升到 2.16.0。`background-worker` 目前**沒有在跑**（見下方「worker 現況」），升級後維持不啟動。資料庫映像 `postgis/postgis:16-3.4`、前端（image tag `3.7.1`，但原始碼版本是 3.1.7，見下方「前端版本」）、Keycloak `auth` **都不升級**。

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

`package.json` 與 `CHANGELOG.md` 都是 3.1.7，但 `docker-compose.yml` 的 image tag 是 `tms-panoramax-website:geovisio-3.7.1`，README 也寫 3.7.1。已核對：該 image 建於 2026-10-12 04:16 UTC（台灣 12:16），與 `MaasPanoramax` 的 fork 提交時間（當天 10:30～14:15）吻合，所以它是用目前 repo 原始碼建置的。版本號 3.1.7 是上游自帶、fork 時沒有被改過；「3.7.1」很可能只是 image 標籤命名，但**仍無直接證據**。不論版本號是多少，前端比 2.16.0 早約一年，相容性都要在 Task 5 實測。

## worker 現況（P0 後續盤點發現）

- compose 內有 `background-worker`（`command: picture-worker`、`replicas: 5`、`restart: always`、無 `profiles`），但**正式機上沒有任何 worker 容器**（`docker ps -a` 連已停止的都沒有）。Peter 不記得原因。
- 目前圖片處理由 `api-gunicorn` 自己做：`PICTURE_PROCESS_THREADS_LIMIT: 1`、`PICTURE_PROCESS_DERIVATES_STRATEGY: PREPROCESS`（`api` 的 `ssl-api` 則是 `0`）。`job_queue` 為 0，系統目前正常運作。
- **升級後要維持同樣狀態：不要啟動 worker。** 啟動 5 個 worker（各 2G 記憶體上限）會改變正式機資源使用，不是這次升級的範圍。要不要啟用，之後由 Peter 另外決定。
- **絕不能執行不帶服務名稱的 `docker compose up -d`**，那會把 worker 一起拉起來。所有 `up`／`stop` 一律寫明服務名稱，並加 `--no-build --no-deps`。
- `role-initializer`（建立管理員帳號的一次性服務）也不在運行清單內，**不要執行它**。

## 同一台機器上的其他服務

61.1 還跑著 road-inspection、label-studio、incident、geoserver、hawser 等其他專案。**只能操作 `geovisio_dev` 這個 compose 專案**，一律用 `-f docker-compose-new.yml` 加明確服務名稱。**禁止** `docker system prune`、`docker image prune`、`docker compose down`，也不要 `stop`／`rm` 不屬於 geovisio_dev 的容器。

## compose 檔案現況（已核對）

- `D:\MyProject\MaasPanoramax\docker-compose.yml` 與正式機 `docker-compose-new.yml` 的 `image:`／`command:`／`replicas` 等關鍵行列號完全相同（15、16、27、41、55、88、127、190、212、228、243），只有 `website` 區塊差 1 行。可視為同一份檔案的兩個版本，但**尚未逐行 diff**。
- 共用區塊 `x-base-geovisio` 同時有 `image: panoramax/api:${GEOVISIO_IMAGE_TAG:-latest}` 與 `build:`（`context: .`、`dockerfile: Dockerfile`）。**repo 目錄沒有 Dockerfile**，正式機有沒有未知。
- `.env` 或 shell 環境變數若設了 `GEOVISIO_IMAGE_TAG`，會蓋掉 compose 內的預設值。升級前要檢查。
- 檔案內有明文機密（資料庫密碼、Keycloak client secret、`FLASK_SECRET_KEY`）。**不要貼出、不要寫進報告。**

> [!NOTE]
> **資安觀察（不在這次升級範圍）：** `api-gunicorn` 的 `FLASK_SECRET_KEY` 是預設佔位字串且明文在 compose 裡；`api`（ssl-api）則完全沒設。GeoVisio 的 JWT 用此金鑰簽章，所以**升級期間絕不能更換它**（會讓現有 token 失效）。是否更換由 Peter 另行決定，不要順手改。

## 環境事實

| 項目 | 值 |
|---|---|
| 正式機目錄 | `D:\geovisio_dev`，compose 檔 `docker-compose-new.yml` |
| DB 容器 | `geovisio_dev-db-pg-geovisio-1`（db `geovisio`、user `gvs`、host port `5446`） |
| API | `:5000`；gunicorn `:3000`（子路徑 `/GeovisioBackend`）；前端 `:5001` |
| 照片目錄 | `D:\geovisio_dev\pic_data` |
| 運行中的 api 映像 | `sha256:bbe12de153cd786ba6ed36f6b161d99bcee71db23c8921d26a05cd5ee2ace826`（已確認與 `panoramax/api:latest` 相同，建立於約 16 個月前） |
| D 槽剩餘 | 約 2.05 TB（備份空間充足） |
| 上傳腳本機器 | `192.168.61.2`（跑 `GeovisioUpdate`，升級期間必須暫停） |
| 備份目的地 | `D:\geovisio_backup\`（容器外，不在 volume 內） |
| 認證 | 內部 HS256 JWT，簽章金鑰是 `FLASK_SECRET_KEY`，**不得變更** |

---

## Task 1：準備 compose 變更（不影響服務）

**檔案：** `D:\MyProject\MaasPanoramax\docker-compose.yml`、`.env.example`、`README.md`

1. 在 `D:\MyProject\MaasPanoramax` 開分支 `upgrade/geovisio-2.15`。先 `git status` 確認乾淨，不乾淨就停下來回報。
2. 修改 `docker-compose.yml`：
   - `api`、`api-gunicorn`、`migrations`（以及 `background-worker`，雖然目前不跑，但共用同一個 anchor）共用的 image 改為 `panoramax/api:${GEOVISIO_IMAGE_TAG:-2.16.0}`，**不得使用 `latest`**。
   - **把 `x-base-geovisio` 底下的 `build:` 區塊整段註解掉**（`context`、`dockerfile`、`cache_from`），避免映像缺失時 compose 自行建置舊原始碼。`website` 服務自己的 `build:` **不要動**。
   - 前端 `website` 的 image tag **不動**。
3. 在 `.env.example` 補上 `GEOVISIO_IMAGE_TAG=2.16.0` 與說明。
4. 在 README 的版本說明處，標註後端升級為 2.16.0。
5. 執行 `docker compose config` 驗證語法（不啟動任何容器）。
6. **不要直接覆蓋正式機的 `docker-compose-new.yml`**。兩份檔案關鍵行列號相同但未逐行 diff。正式機那份在 Task 4 只改 image 標籤與 `x-base-geovisio` 的 `build:` 區塊，並由 Gemini 提供精確的 PowerShell `-replace` 指令交給 Peter 執行。

**驗證：** `docker compose -f docker-compose.yml config` 無錯誤；`git diff` 只有上述 3 個檔案。

**Commit（在 MaasPanoramax）：** `build(docker): 鎖定 GeoVisio API 映像為 2.16.0`

## Task 2：拉取映像並盤點 breaking change（不影響服務）

```powershell
docker pull panoramax/api:2.16.0
docker image inspect panoramax/api:2.16.0 --format "{{.Id}} {{.Created}}"
```

拉取不會影響運行中的容器。

> [!WARNING]
> compose 共用區塊同時有 `image:` 和 `build:`。若本機沒有 `panoramax/api:2.16.0`，compose 會**改用本機 Dockerfile 自行建置**，可能用舊原始碼建出一個叫 2.16.0 的映像。所以：
> 1. 一定要先 `docker pull` 成功，並確認 `docker image inspect` 的 `RepoDigests` 有值、`Created` 是近期日期。
> 2. `build:` 區塊要註解掉（Task 1）。
> 3. 之後所有 `up` 都加 `--no-build`。
> 4. 升級後用 `/api/configuration` 的 `version` 確認，不要只看標籤。

接著查閱 GeoVisio 2.10 ~ 2.15 的 release notes／CHANGELOG（官方 GitLab `panoramax/server/api`），**逐版**列出與本專案有關的變更：

1. 是否新增必填環境變數？
2. `FLASK_SECRET_KEY`、token 機制是否變動？（會讓現有 `GEOVISIO_API_TOKEN` 失效）
3. `POST /api/collections` 對 `keywords`、`description` 的處理（上傳引擎目前只送 `title`）。
4. 資料庫 migration 是否全為新增型（additive）？有沒有刪欄位、改型別、需長時間鎖表的？
5. 本專案 `duplicate_checker.py` 直連查詢的表（`pictures`、`sequences`、`sequences_pictures`、`pictures_semantics`、`annotations`、`annotations_semantics`、`sequences_semantics`、`job_queue`）有沒有被改名或改欄位？
6. 前端與後端 2.16.0 的相容性有沒有官方說明。**P0 實測前端原始碼版本是 3.1.7（2025-07-01），比文件原先假設的 3.7.1 舊**，所以「前端可直接讀寫 2.16.0 API」這個假設未經驗證，要特別查 website 3.1.x 對應的 API 版本範圍。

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

**3.3 鎖定舊映像（先驗證再 tag）：** 已確認運行中的 `geovisio_dev-api-1` 使用 `sha256:bbe12de153cd...`，與 `panoramax/api:latest` 相同。仍要重跑下面的指令再確認一次，因為備份當下的狀態才算數。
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
3. 記錄升級前基準：`pictures`（452,080）、`sequences`（4,811）、`job_queue`（0）筆數；以及 `docker ps -a --filter "name=geovisio_dev"` 的完整清單（升級後容器集合要和它一致）。`pic_data` 檔案數統計為**選配**：45 萬張照片加衍生圖，遞迴掃描可能要很久，遷移也不碰照片檔，可略過。
4. 備份 `docker-compose-new.yml` 與 `.env` 到 `D:\geovisio_backup\`（複製，不要移動）。
5. 確認 `D:\geovisio_backup\` 所在磁碟剩餘空間仍足夠。

### 🚦 Gate：備份驗證完成後停止

把 3.3 的 image ID 對照、3.5 的全部驗證結果交給 Peter。**等 Peter 明確回覆「可以升級」才能進 Task 4。** 沒有這個回覆，不得執行 `migrations`。

## Task 4：執行升級（Gate 後）

1. **只停這兩個：** `api`、`api-gunicorn`。不要停資料庫、前端、`auth`，也不要碰 `background-worker`。
   ```powershell
   cd D:\geovisio_dev
   docker compose -f docker-compose-new.yml stop api api-gunicorn
   ```
2. 修改正式機 `docker-compose-new.yml`：**只改 image 預設標籤（第 15 行）與 `x-base-geovisio` 的 `build:` 區塊（第 16～20 行）**，與 Task 1 一致。
   - 先複製備份：`Copy-Item docker-compose-new.yml D:\geovisio_backup\docker-compose-new.yml.pre-2_15_1`。
   - 由 Gemini 提供精確的 `-replace` 指令（先用 `Select-String -Path docker-compose-new.yml -Pattern "image:|build:" -Context 0,5` 確認第 15～20 行的實際內容再寫，不要憑 repo 那份假設），Peter 執行。
   - 檢查 `GEOVISIO_IMAGE_TAG` 有沒有被覆蓋：`Select-String -Path .env -Pattern GEOVISIO_IMAGE_TAG`、`echo $env:GEOVISIO_IMAGE_TAG`。
   - 驗證：`docker compose -f docker-compose-new.yml config | Select-String "image: panoramax"`，每一筆都必須是 `panoramax/api:2.16.0`。**不是就不要往下。**
3. 執行遷移並確認成功退出：
   ```powershell
   docker compose -f docker-compose-new.yml up --no-build --no-deps migrations
   docker compose -f docker-compose-new.yml ps -a migrations     # Exit 0
   docker compose -f docker-compose-new.yml logs migrations
   ```
   **若遷移失敗：不要重試、不要手動改資料庫。** 保留完整日誌，直接進入 Task 6 回滾並回報。
4. 重啟服務：
   ```powershell
   docker compose -f docker-compose-new.yml up -d --no-build --no-deps api api-gunicorn
   ```
5. 等待容器健康（`docker ps`、`docker logs`），再進 Task 5。

## Task 5：升級後驗證（全部通過才算完成）

| 項目 | 方法 | 預期 |
|---|---|---|
| 版本 | `Invoke-RestMethod http://192.168.61.1:5000/api/configuration` | `version` = 2.16.0 |
| 筆數 | 查 `pictures`、`sequences` | 與 Task 3.5 基準一致 |
| 既有照片 | 開 `http://192.168.61.1:5001`，隨機點 3 個序列看縮圖與大圖 | 正常顯示 |
| 前端相容 | 瀏覽器開發者工具 Console／Network；**因前端原始碼只有 3.1.7，要多測：地圖載入、點序列播放、搜尋、登入（若啟用）、上傳頁（若有使用）** | 無 4xx/5xx、無 JS 錯誤；任何異常都要在回滾判斷前先回報 |
| 對外網址 | `https://www.maas.tw/Geovisio/` | 正常 |
| 搜尋 API | `GET /api/search?limit=1` | 回傳正常 STAC |
| **API 連結格式與圖磚** | `GET https://www.maas.tw/GeovisioBackend/api` 的 `xyz`、`item-preview` 連結，並實際抓 `https://www.maas.tw/api/map/10/856/445.mvt` | 連結格式與升級前相同（`https://www.maas.tw/api/...`），圖磚回 200。**升級前先記錄現況格式作為對照** |
| Token | 若有啟用認證，用現有 `GEOVISIO_API_TOKEN` 打需認證的端點 | 仍有效 |
| Job Queue 統計 | `GET /api/jobs/stats` | 可回傳 |
| 直連查詢相容 | 對 `duplicate_checker.py` 用到的每張表執行唯讀 `SELECT ... LIMIT 1`（含該模組 SQL 用到的欄位） | 全部成功、欄位無缺 |
| 容器集合 | `docker ps -a --filter "name=geovisio_dev"` | 和升級前清單一致（沒有多出 worker） |
| 圖片處理 | 看 `api-gunicorn` 日誌；若有測試上傳，觀察 `job_queue` 會消化 | 無持續性錯誤 |
| 照片檔 | 若 Task 3.5 有記錄 `pic_data` 統計才比對 | 與升級前一致 |

**瀏覽器驗證需要人工**：如果你沒有瀏覽器工具，在報告中明確列出哪幾項需要 Peter 目視複查，不要自己假設正常。

## Task 6：回滾（條件觸發：任何驗證失敗或遷移失敗）

**先通知 Peter，再執行。**

> [!CAUTION]
> **禁止用 `pg_restore --clean` 回滾，也禁止 `DROP SCHEMA public CASCADE`。** P1b 演練已證實兩者都會出事：
> - 新版本新增了帶外鍵約束的關聯表（例如 `upload_sets_semantics` 參照 `upload_sets`、`pictures_aggregate_grid`）。`pg_restore --clean` 刪舊表時被外鍵擋下，舊表沒被清空，資料被二次追加寫入（`pictures` 筆數翻倍）。
> - PostGIS 在 `public` schema 內有大量互相依賴的函式與運算子，`CASCADE` 會觸發 `cache lookup failed for function`，整個交易回滾。
>
> **唯一驗證過的回滾方式：強制刪除並重建資料庫，再還原。** 演練實測還原約 24 秒。

```powershell
cd D:\geovisio_dev
# 1. 停止會連資料庫的 API（只停這兩個，不要碰資料庫、前端、auth）
docker compose -f docker-compose-new.yml stop api api-gunicorn

# 2. 若容器內 /tmp 的 dump 已不存在，先從 host 的備份複製回去
docker cp D:\geovisio_backup\geovisio_pre_2_15_1.dump geovisio_dev-db-pg-geovisio-1:/tmp/geovisio_pre_2_15_1.dump

# 3. 連到 postgres 管理資料庫，以「獨立語句」強制刪除並重建 geovisio（不可合併成同一個 -c）
docker exec geovisio_dev-db-pg-geovisio-1 psql -U gvs -d postgres -c "DROP DATABASE IF EXISTS geovisio WITH (FORCE);"
docker exec geovisio_dev-db-pg-geovisio-1 psql -U gvs -d postgres -c "CREATE DATABASE geovisio OWNER gvs;"

# 4. 啟用擴充（演練實測的逐字做法；用 Here-String 經 stdin 傳入，避免 PowerShell 引號跳脫失真）
@'
CREATE EXTENSION IF NOT EXISTS postgis;
CREATE EXTENSION IF NOT EXISTS "uuid-ossp";
'@ | docker exec -i geovisio_dev-db-pg-geovisio-1 psql -U gvs -d geovisio

# 5. 還原（不可加 --clean）
docker exec geovisio_dev-db-pg-geovisio-1 pg_restore -U gvs -d geovisio --no-owner /tmp/geovisio_pre_2_15_1.dump

# 6. 筆數必須等於升級前基準（pictures 452,080、sequences 4,811）；翻倍就是用錯了方式
docker exec geovisio_dev-db-pg-geovisio-1 psql -U gvs -d geovisio -c "SELECT (SELECT count(*) FROM pictures) p, (SELECT count(*) FROM sequences) s, (SELECT count(*) FROM job_queue) q;"

# 7. 映像改回舊版並重啟
$env:GEOVISIO_IMAGE_TAG = "2.9.0-backup"
docker compose -f docker-compose-new.yml up -d --no-build --no-deps api api-gunicorn
```

> [!NOTE]
> 演練環境的回滾指令最後有 `restart nginx`，那是測試環境自建的仿正式 Nginx 容器。**正式機的 compose 沒有這個服務**（外層 Nginx 由網管管理，轉發固定的 host port，容器重建後不需要重啟），**請勿在正式機執行**。

1. 還原正式機 `docker-compose-new.yml` 為 Task 4 備份的版本。
2. 重跑 Task 5 的驗證表，確認回到 2.9.0 且資料筆數與基準一致。
3. 寫失敗報告，保留所有日誌。**不要重試升級。**

## Task 7：留下升級紀錄

**檔案：** `docs/UPGRADE_LOG_2_15.md`（GeovisioUpdate repo，新增）

內容：實際執行的指令、日期時間、備份檔位置與大小、升級前後的筆數基準、驗證表結果、遇到的問題與處理、回滾方式。**不得寫入 token、密碼。**

**Commit（在 GeovisioUpdate）：** `docs(upgrade): 記錄 2.16.0 伺服器升級過程`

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

**回報後停止，等 Peter 回覆「繼續」才能進入 P3。** P3 的整合測試需要 2.16.0 已穩定運行。
