# GeoVisio 2.16.0 升級 P1b 第二階段：用同一份真實資料對照 2.9.0 與 2.16.0（交付 Gemini 執行）

**專案：** MaasPanoramax（`D:\MyProject\MaasPanoramax`，測試環境設定）＋ GeovisioUpdate（`D:\MyProject\GeovisioUpdate`，上傳引擎與文件）

**前置條件：** P1b 第一階段已完成（遷移 89 秒、回滾 24 秒）；Peter 已確認**目標版本 2.16.0**（2026-10-27，2.15.1 為備案）；Peter 已選定「A 方案」：主機上的操作由 Peter／Gemini 執行，Claude 負責上傳與驗證。

**背景：** 第一階段沒有新資料，所以沒有驗證「上傳引擎在 2.16.0 上的實際行為」。現在有一份真實資料：`115年路線編碼_新增路段_輸出.csv`（交工格式，3,115 張照片、163 個項次，機車切分後 168 個序列）。Claude 已在 **2.9.0 測試環境**用它完整上傳過一次，得到一份**基準結果**（見下表）。這份文件的目標是：把測試環境還原成上傳前的狀態、升級到 2.16.0，再用**同一份 CSV**重做一遍，逐項對照。

**這份文件的目標：**
1. 在升級前，先釐清 **2.9.0 上「前端看不到新上傳的照片」**這件事是環境問題還是前端問題，否則升級後分不清責任。
2. 把測試庫還原成上傳前（正式庫副本）的狀態，升級到 2.16.0，並確認 schema、API 連結格式、token、可見度都相容。
3. 把驗證交給 Claude 做「同一份 CSV 的對照上傳」，Gemini 負責主機側的升級與基本檢查。

## 角色分工

| 誰 | 做什麼 |
|---|---|
| **Gemini** | 寫檔、整理精確指令、解讀 Peter 貼回的輸出、從自己的機器對測試 port 做 HTTP 檢查、撰寫報告 |
| **Peter** | 在 61.1 執行 docker、備份、還原、升級指令；用瀏覽器目視前端並開 F12 |
| **Claude** | 從開發電腦（可連內網）對測試環境執行：同一份 CSV 的上傳、重跑冪等、回填、屬性與資料庫對帳、四項行為探測。結果寫在 `docs/UPGRADE_2_16_COMPARISON.md` |

**Gemini 在本階段不得執行任何照片上傳、回填或寫入測試 API 的動作**（那是 Claude 的部分，避免兩邊同時寫入測試庫造成對照失真）。

## 全域限制

沿用第一階段文件（`2026-10-22-geovisio-2-15-p1b-test-env-rehearsal.md`）的「全域限制」與「隔離的關鍵風險」全部條款，並補充：

- **Gemini 不在 61.1 上**；docker、`D:\` 路徑操作由 Peter 執行。
- 對正式 `geovisio_dev` 專案**只能唯讀**，絕不 `stop`／`restart`／`rm`；同機其他專案不碰；禁止任何 `prune`。
- compose 指令一律 `-f docker-compose.test.yml -p geovisio_test` 並寫明服務名稱，絕不執行不帶服務名稱的 `up -d`。
- **不要要求 Peter 貼出**：`TEST_FLASK_SECRET_KEY`、`GEOVISIO_API_TOKEN`、任何密碼。也不要寫進任何檔案或報告。
- **`TEST_FLASK_SECRET_KEY` 必須在重建 `api-gunicorn` 時存在**（放在 `D:\geovisio_test\.env`）。若為空，容器會用空密鑰啟動，**所有 token 失效（401）**。重建前先用 `docker compose ... config` 確認沒有 `variable is not set` 警告。
- 分支 `upgrade/geovisio-2.15`；絕不 push、絕不 merge 到 `main`／`master`。
- 回應、注釋、commit 說明一律繁體中文；commit 前讀 `~/.gitmessage`，首行 ≤ 50 字元。
- 任何和文件描述不符的狀況，**停下來回報，不要自己決定。**
- **Nginx 相關問題暫時忽略（Peter，2026-10-27）：** 正式 Nginx 由網管統一調整，測試環境用的是推測設定的仿製版，目前都在測試網域，前端「看不到」可能只是測試 Nginx 的限制。因此：測試 Nginx 造成的前端問題**不算阻擋性發現，也不要花時間修**，只在報告中記為「已知缺口：真實 Nginx 只能在 P2 後用正式網址驗證」。**不屬於 Nginx 的檢查照常做**：後端 API、資料庫、token、可見度、API 回傳的連結格式（`xyz`、`item-preview`）、前端以 `:15001` 直連時能否載入。

## 2.9.0 基準結果（Claude 已完成，2026-10-27，測試環境副本）

這是升級後要對照的數字。**不要重新上傳來「驗證」它們。**

| 項目 | 2.9.0 結果 |
|---|---|
| 輸入 | `115年路線編碼_新增路段_輸出.csv`：3,115 張不重複照片；機車（300 秒／20 公尺）切分 168 個序列 |
| 測試庫原本就有 | 其中 435 張（來自正式庫副本），分屬 10 個序列 |
| 本次新上傳 | **2,680 張、158 個全新序列**，全部成功，上傳失敗 0 |
| 處理狀態 | 3,115 張全部 `ready`，沒有重複上傳（同一 KeyName 只有 1 筆） |
| 照片屬性（新上傳的 2,680 張） | `keyname` 2,680、`speed` 2,680；**沒有** `ai_percentage`、**沒有**辨識框 |
| 序列屬性 | `project`、`subproject`、`transport=motorcycle`、`capture_date`、`sequence_id` |
| 重跑一次（續傳） | 168 個序列全部「已完成，跳過」，新增 0、錯誤 0（冪等） |
| 耗時 | 第一輪約 14 分鐘，並發 5；日期間延遲 10 秒 |
| 設定 | `ENABLE_ANNOTATIONS_UPLOAD=false`、`ENABLE_AI_PERCENTAGE_SEMANTIC=false`、`MAX_CONCURRENT_UPLOADS=5` |

**2.9.0 實測到、需要在 2.16.0 逐項確認有沒有改變的四個行為：**

| # | 2.9.0 行為 | 為什麼重要 |
|---|---|---|
| 1 | 照片 `waiting-for-process` 時，任何 `PATCH /api/collections/{c}/items/{i}` 回 **400**（訊息提到 visibility） | 上傳引擎因此要先等 `ready` 才寫屬性 |
| 2 | 照片處理中時 `GET .../items/{i}` 回 `HTTP/1.1 102 PROCESSING`（aiohttp 無法解析） | 輪詢要靜音；新版若改回 200 + 狀態欄位則更單純 |
| 3 | 重複新增已存在的標籤回 **400**（`already exists`） | 連線中斷後不能直接重送 PATCH |
| 4 | 回填比對方位角要求完全相等，但伺服器端會有 ±1° 的取整差 | 回填交工 CSV 需關閉方位角 |

## 已知事實

| 項目 | 值 |
|---|---|
| 測試環境主機目錄 | `D:\geovisio_test\`；備份目錄 `D:\geovisio_backup\test\` |
| 測試映像標籤 | 由 `D:\geovisio_test\.env` 的 `GEOVISIO_TEST_IMAGE_TAG` 控制，目前 `2.9.0-backup` |
| 主機已有映像 | `panoramax/api:2.16.0`、`panoramax/api:2.15.1`、`panoramax/api:2.9.0-backup` |
| 前端映像 | `tms-panoramax-website:geovisio-3.7.1`（實際版本 3.1.7，TMS patch） |
| 測試端口 | API `:15000`（ssl-api，無認證）、`:13000`（api-gunicorn，強制上傳認證）、前端直連 `:15001`、Nginx 入口 `:15080`、資料庫 `:15446`、Keycloak `:18183` |
| 前端入口 | `http://192.168.61.1:15080/Geovisio/`；後端 `http://192.168.61.1:15080/GeovisioBackend/` |
| 原始庫副本快照 | 第一階段 Task 7 的 `D:\geovisio_backup\test\test_pre_2_15_1.dump`（預期：`pictures` 452,080、`sequences` 4,811、`annotations` 4、`pictures_semantics` 6、`sequences_semantics` 0） |
| 測試庫現在的內容 | 原始副本 ＋ 上述 2.9.0 上傳結果 ＋ 上週回填的 41,826 個辨識框與 30,629 筆照片案號 |
| 照片檔 | 測試環境的 `pic_data` 是獨立目錄，目前含本次新上傳的 2,680 張；舊資料的照片檔不存在（縮圖與大圖 404 屬預期） |
| 開發電腦的程式碼 | 分支 `upgrade/geovisio-2.15`；上傳等待 `ready` 的修正在 `dec926c`、`3cb6e94` |

---

## Task 1：快照目前的 2.9.0 結果（Peter 執行，Gemini 整理指令）

目的：還原成上傳前狀態之後，目前測試庫的內容會消失。先存一份，萬一需要重新對照或救回回填資料。

```powershell
cd D:\geovisio_test
# 1. 記錄目前筆數（貼回給 Gemini）
docker exec geovisio_test-db-pg-geovisio-1 psql -U gvs -d geovisio -c "SELECT (SELECT count(*) FROM pictures) pictures, (SELECT count(*) FROM sequences) sequences, (SELECT count(*) FROM annotations) annotations, (SELECT count(*) FROM pictures_semantics) pic_sem, (SELECT count(*) FROM sequences_semantics) seq_sem;"

# 2. 快照並複製到主機備份目錄（計時）
Measure-Command { docker exec geovisio_test-db-pg-geovisio-1 pg_dump -U gvs -d geovisio -F c -f /tmp/test_after_2_9_csv.dump }
docker cp geovisio_test-db-pg-geovisio-1:/tmp/test_after_2_9_csv.dump D:\geovisio_backup\test\test_after_2_9_csv.dump
Get-Item D:\geovisio_backup\test\test_after_2_9_csv.dump | Select-Object Length, LastWriteTime

# 3. 確認原始庫副本快照還在，且內容符合預期（只列目錄，不還原）
Get-Item D:\geovisio_backup\test\test_pre_2_15_1.dump | Select-Object Length, LastWriteTime
docker cp D:\geovisio_backup\test\test_pre_2_15_1.dump geovisio_test-db-pg-geovisio-1:/tmp/test_pre_2_15_1.dump
docker exec geovisio_test-db-pg-geovisio-1 pg_restore -l /tmp/test_pre_2_15_1.dump | Select-Object -First 5
```

**預期：** 目前筆數 `pictures` 約 454,760（452,080 + 2,680）、`sequences` **4,972**（4,811 + 158 個正式序列 + 3 個 Claude 連線實驗留下、狀態為 `deleted` 的暫時序列 `probe-*`；2.9.0 的刪除只是改狀態，行仍在）、`annotations` 41,830；兩個 dump 檔存在且大小合理。

**若 `test_pre_2_15_1.dump` 不存在或讀不出內容：停下來回報。** 備案是重新對正式庫 `pg_dump`（唯讀，需 Peter 確認離峰，等同第一階段 Gate B），不要用目前的測試庫當作「原始狀態」。

## Task 2：2.9.0 基準的前端確認（Peter 目視，必須在還原之前做）

**（本任務不阻擋流程，見上方「Nginx 相關問題暫時忽略」。）** 2026-10-27 Claude 把新照片上傳到 2.9.0 測試環境後，Peter 用瀏覽器開前端連結，**曾看不到照片**；其後 Peter 重測**可以看到**，先前原因未查明（Gate A 的「Nginx 缺規則」說法不成立：該規則上週已補，分類請寫「無法判斷」）。**為什麼要做：** 2026-10-27 Claude 把新照片上傳到 2.9.0 測試環境後，Peter 用瀏覽器開前端連結，**看不到照片**，原因沒有查清楚（Claude 的無頭瀏覽器對正式站也顯示「Panoramax 當機了」，所以不能當證據）。如果不在 2.9.0 先釐清，升級後出現同樣現象就無法判斷是不是升級造成的。**還原之後這些照片就消失了，所以必須現在做。**

**後端已確認正常（Claude 以 HTTP 驗證）：** 新照片的 `hd`／`sd`／`thumb` 經 Nginx `:15080/api/pictures/...` 與 `:15080/GeovisioBackend/api/pictures/...` 都回 200。

Peter 用瀏覽器（Edge 或 Chrome，**請說明哪一個**）開：

```
http://192.168.61.1:15080/Geovisio/#focus=pic&pic=7c91f1f1-456b-4018-8c39-55d26f812aed&map=18/25.127539/121.533181
```

按 **F12 → 網路（Network）**，重新整理，回報：
1. 畫面是全白、只有地圖沒有照片、顯示「Panoramax 當機了」，還是正常？（截圖最好）
2. **所有紅色失敗的請求**：完整網址與狀態碼。
3. Console 有無紅色錯誤，貼前 5 行。
4. 再開首頁 `http://192.168.61.1:15080/Geovisio/`，地圖底圖是否載入？

**Gemini 的任務：** 依 Peter 貼回的結果判斷根因並分類：
- (a) **環境問題**（例如瀏覽器連不到外部 CDN／WebGL、Nginx 路由缺漏）→ 修正或記錄為「不影響升級判斷」，升級後用相同方式複查。
- (b) **前端與 2.9.0 後端的既有問題** → 記錄，升級後是否改變是 Task 5 的檢查項目。
- (c) **無法判斷** → 回報，請 Peter 提供更多資訊，不要猜。

### 🚦 Gate A：Task 1、2 都完成後停止

回報：快照大小與耗時、目前筆數、前端確認結果與根因分類。**等 Peter 明確回覆「可以覆蓋測試庫」才進入 Task 3。**

## Task 3：還原成上傳前狀態（Peter 執行；會覆蓋測試庫）

測試環境仍在 2.9.0。沿用第一階段實測可行的方式（**不可用 `pg_restore --clean`、不可用 `DROP SCHEMA public CASCADE`**）：

```powershell
cd D:\geovisio_test
docker compose -f docker-compose.test.yml -p geovisio_test stop api api-gunicorn

docker exec geovisio_test-db-pg-geovisio-1 psql -U gvs -d postgres -c "DROP DATABASE IF EXISTS geovisio WITH (FORCE);"
docker exec geovisio_test-db-pg-geovisio-1 psql -U gvs -d postgres -c "CREATE DATABASE geovisio OWNER gvs;"
@'
CREATE EXTENSION IF NOT EXISTS postgis;
CREATE EXTENSION IF NOT EXISTS "uuid-ossp";
'@ | docker exec -i geovisio_test-db-pg-geovisio-1 psql -U gvs -d geovisio
Measure-Command { docker exec geovisio_test-db-pg-geovisio-1 pg_restore -U gvs -d geovisio --no-owner /tmp/test_pre_2_15_1.dump }

# 還原後先記錄筆數
docker exec geovisio_test-db-pg-geovisio-1 psql -U gvs -d geovisio -c "SELECT (SELECT count(*) FROM pictures) pictures, (SELECT count(*) FROM sequences) sequences, (SELECT count(*) FROM annotations) annotations, (SELECT count(*) FROM pictures_semantics) pic_sem, (SELECT count(*) FROM sequences_semantics) seq_sem;"
```

**預期：** `pictures` 452,080、`sequences` 4,811、`annotations` 4、`pictures_semantics` 6、`sequences_semantics` 0。**不符就停下來回報。**

接著仍用 **2.9.0** 啟動：

```powershell
docker compose -f docker-compose.test.yml -p geovisio_test config | Select-String "variable is not set"    # 必須沒有輸出
docker compose -f docker-compose.test.yml -p geovisio_test up -d --no-build --no-deps api api-gunicorn
docker compose -f docker-compose.test.yml -p geovisio_test restart nginx
```

驗證：`GET :13000/api/configuration` 版本 `2.9.0`；現有 token 仍有效（Claude 會在 Task 6 帶 token 實測，這裡只要容器 healthy）。

## Task 4：升級到 2.16.0 並計時（Peter 執行）

```powershell
cd D:\geovisio_test
# 1. 改 .env：GEOVISIO_TEST_IMAGE_TAG=2.16.0（不要改 compose）
docker compose -f docker-compose.test.yml -p geovisio_test config | Select-String "image:"          # api 相關全是 2.16.0
docker compose -f docker-compose.test.yml -p geovisio_test config | Select-String "variable is not set"   # 必須沒有輸出（否則停下）

# 2. 只停 api 與 gunicorn，執行遷移並計時
docker compose -f docker-compose.test.yml -p geovisio_test stop api api-gunicorn
Measure-Command { docker compose -f docker-compose.test.yml -p geovisio_test up --no-build --no-deps migrations }
docker compose -f docker-compose.test.yml -p geovisio_test ps -a migrations         # Exit 0
docker compose -f docker-compose.test.yml -p geovisio_test logs migrations

# 3. 啟動並重啟 Nginx（上游 IP 可能改變）
docker compose -f docker-compose.test.yml -p geovisio_test up -d --no-build --no-deps api api-gunicorn
docker compose -f docker-compose.test.yml -p geovisio_test restart nginx
```

**遷移失敗時：** 不要重試，保留日誌，直接進 Task 6 回滾並回報。

## Task 5：2.16.0 驗證矩陣（Gemini 檢查＋Peter 目視）

沿用第一階段 Task 9 的「後端」表格，**全部在 2.16.0 上重做**，並補充：

| 項目 | 方法 | 預期 |
|---|---|---|
| 版本 | `GET :13000/api/configuration` | 2.16.0 |
| 筆數 | 測試庫 `pictures`、`sequences` | 與 Task 3 還原後一致（452,080／4,811） |
| **8 張表直連（阻擋性）** | 對 `duplicate_checker.py` 用到的每張表（`pictures`、`sequences`、`sequences_pictures`、`pictures_semantics`、`annotations`、`annotations_semantics`、`sequences_semantics`、`job_queue`）執行該模組的唯讀 SQL，並記錄各表欄位清單與新增欄位 | 全部成功、欄位無缺。**第一階段是在已回滾的 2.9.0 上跑的，不算數** |
| 現有 token（阻擋性） | 帶現有 token（Peter 自己在 PowerShell 設定，不要貼）對 `:13000` 發一個只讀請求（如 `GET /api/users/me`） | 200。401 是阻擋性發現。另記錄 2.16.0 是否有 `POST /api/users/me/tokens` |
| 可見度分布（阻擋性） | `SELECT visibility, count(*) FROM pictures GROUP BY 1`、`sequences` 同；**匿名** `GET /api/collections` 取總數 | 既有資料對匿名使用者仍可見，序列總數 4,811 |
| API 連結格式（阻擋性） | `GET :15080/GeovisioBackend/api` 的 `xyz`、`xyz-style`、`item-preview`，並照連結抓一張圖磚 | 格式與 2.9.0 相同且回 200。改變了正式機地圖會壞 |
| 搜尋與分頁 | `GET /api/search?limit=1`、`/api/collections?limit=5` 與 `rel=next` | 正常 STAC |
| 規格 | 下載 `/api/docs/specs.json` 存 `docs/api-specs/geovisio-2.16.0-specs.json`（若已存在就比對是否相同） | 供 P3 使用 |
| `jobs/stats` | `GET /api/jobs/stats` | 記錄欄位名稱 |
| 日誌 | `api`、`api-gunicorn` 日誌 | 無持續性錯誤 |
| 前端（Peter 瀏覽器＋F12） | 首頁地圖載入、縮放、底圖切換、搜尋、點位可點、以網址開序列。**用與 Task 2 完全相同的方式，並記錄所有失敗請求** | 與 Task 2 的 2.9.0 基準逐項比較 |

> [!WARNING]
> **靜態檔案回 200 不等於前端可用。** 前端驗證必須由人用瀏覽器看，並開 F12 記錄失敗請求。沒有瀏覽器時，列成清單請 Peter 複查，**不要自己假設正常**。

### 🚦 Gate B：Task 5 完成後停止，把測試環境交給 Claude

回報驗證結果，並明確寫出：
- 是否出現**阻擋性發現**（遷移失敗、8 張表不相容、token 失效、可見度錯誤、連結格式改變）。若有，**直接建議跳到 Task 6 回滾**。
- 若都沒有，寫「**測試環境停在 2.16.0，可以交給 Claude**」，並提供：`pictures`／`sequences` 筆數、`geovisio:status` 的可能值（從規格得知）、`:13000` 的 token 驗證結果。

**此時 Claude 會從開發電腦對測試環境執行「同一份 CSV」的對照測試**（上傳、冪等重跑、回填、四項行為探測、前端新照片連結）。**Gemini 與 Peter 在這段期間不要對測試環境做任何寫入、重啟或還原。** 完成後 Claude 會通知 Peter，Peter 再回覆「繼續」。

## Claude 的對照測試內容（供 Gemini 了解，不是 Gemini 的任務）

1. 同一份 CSV 在 2.16.0 上傳（機車、不寫辨識框、不寫 `ai_percentage`、並發 5）。
2. 與 2.9.0 基準逐項比對：序列數、照片數、狀態、屬性、錯誤數與類型、耗時。
3. 重跑一次確認冪等。
4. 用回填模式補寫並驗證。
5. 逐項確認「四個行為」在 2.16.0 有沒有改變，並判斷上傳引擎的「等待 ready」邏輯是否仍必要、無害。
6. 提供前端可開的新照片連結給 Peter 目視。
7. 結果寫入 `docs/UPGRADE_2_16_COMPARISON.md`。

## Task 6：回滾演練並計時（Peter 執行；等 Peter 回覆「繼續」才做）

還原成**升級前**狀態，驗證正式機回滾程序可行：

```powershell
cd D:\geovisio_test
docker compose -f docker-compose.test.yml -p geovisio_test stop api api-gunicorn
docker exec geovisio_test-db-pg-geovisio-1 psql -U gvs -d postgres -c "DROP DATABASE IF EXISTS geovisio WITH (FORCE);"
docker exec geovisio_test-db-pg-geovisio-1 psql -U gvs -d postgres -c "CREATE DATABASE geovisio OWNER gvs;"
@'
CREATE EXTENSION IF NOT EXISTS postgis;
CREATE EXTENSION IF NOT EXISTS "uuid-ossp";
'@ | docker exec -i geovisio_test-db-pg-geovisio-1 psql -U gvs -d geovisio
Measure-Command { docker exec geovisio_test-db-pg-geovisio-1 pg_restore -U gvs -d geovisio --no-owner /tmp/test_pre_2_15_1.dump }
# 把 .env 的 GEOVISIO_TEST_IMAGE_TAG 改回 2.9.0-backup，並先確認 config 沒有 "variable is not set"
docker compose -f docker-compose.test.yml -p geovisio_test up -d --no-build --no-deps api api-gunicorn
docker compose -f docker-compose.test.yml -p geovisio_test restart nginx
```

驗證：版本回到 2.9.0、筆數回到 452,080／4,811、token 仍有效、前端可用。記錄回滾總耗時。

**回滾後測試環境停在 2.9.0。** 若 Peter 想保留 2.16.0 供 P3 使用，另行告知，再重做 Task 4。

## Task 7：報告與收尾

**檔案：** `D:\MyProject\GeovisioUpdate\docs\TEST_ENV_REHEARSAL_2_16_PHASE2.md`（新增）

內容必須包含：
1. 實測數據表：兩個快照的大小與耗時、還原耗時、**遷移耗時**、回滾耗時、各階段筆數。
2. Task 2 的 2.9.0 前端基準結論與根因分類。
3. Task 5 的完整驗證結果（含 8 張表欄位清單、token、可見度、連結格式、前端與 2.9.0 基準的差異）。
4. 引用 Claude 的 `docs/UPGRADE_2_16_COMPARISON.md` 的結論（若已完成）。
5. **P2（正式機升級）的 Go／No-Go 建議與理由**，以及維護視窗估算與依據。
6. 未涵蓋範圍：登入網頁流程、上傳頁、`background-worker`、真實 Nginx 設定（網管管理）。

**Commit（GeovisioUpdate，分支 `upgrade/geovisio-2.15`）：** `docs(upgrade): 記錄 2.16.0 第二階段演練結果`

---

## 完成後請回報

1. Task 1 的快照大小、耗時與目前筆數。
2. Task 2 的前端確認結果與根因分類（**Gate A**）。
3. Task 3 還原後的筆數是否符合預期。
4. Task 4 的遷移耗時與結束碼。
5. Task 5 的驗證表，以及**阻擋性發現**（若有）（**Gate B**）。
6. Task 6 的回滾耗時與驗證。
7. Task 7 報告的 commit hash 與首行。
8. 需要 Peter 人工目視而尚未確認的項目。
9. 任何和文件描述不符、你停下來沒處理的地方。

**兩個 Gate 都要停下來等 Peter 回覆。Gate B 之後測試環境屬於 Claude，Gemini 不要動。回報後停止，等 Peter 回覆「繼續」才做 Task 6。**
