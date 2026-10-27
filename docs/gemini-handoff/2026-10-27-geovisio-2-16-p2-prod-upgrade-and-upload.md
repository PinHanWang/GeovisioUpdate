# GeoVisio 2.16.0 P2：正式機升級＋從開發電腦上傳新資料（高風險，交付 Gemini 執行）

**專案：** GeovisioUpdate（`D:\MyProject\GeovisioUpdate`，上傳引擎與文件）＋ MaasPanoramax（`D:\MyProject\MaasPanoramax`，部署設定）

**前置條件：** P1b 第二階段已完成（`docs/TEST_ENV_REHEARSAL_2_16_PHASE2.md`、`docs/UPGRADE_2_16_COMPARISON.md`）；Peter 已決定**升級到 2.16.0**，並**直接用這台開發電腦上傳新資料到 61.1 的正式環境**（2026-10-27）。

> [!CAUTION]
> **這是正式環境，而且包含「升級」與「寫入新資料」兩件事。** 正式機有 4,811 個序列、452,080 張照片，資料不可遺失；同一台機器上還有同事在使用其他容器服務。**每個 Gate 都要停下來等 Peter 明確回覆。備份驗證成功前，絕不能執行 `migrations`。升級驗證通過並經 Peter 確認前，絕不能開始上傳。**

## 這份文件與既有 P2 文件的關係

- **升級程序（備份、遷移、驗證、回滾）沿用** `docs/gemini-handoff/2026-10-22-geovisio-2-15-p2-server-upgrade.md` 的 **Task 1～7**，指令與注意事項以那份為準。**先完整讀它。**
- 本文件做三件事：（1）列出 P1b 演練後要**修正或補充**那份文件的地方；（2）新增 **Part B：從這台電腦上傳到正式環境**；（3）把兩段之間的 Gate 與中止條件定清楚。
- 檔名與變數中的「2_15_1」在那份文件是舊命名，**一律讀作 2.16.0**（例如備份檔可命名為 `geovisio_pre_2_16_0.dump`）。

## 角色分工

| 誰 | 做什麼 |
|---|---|
| **Gemini** | 寫檔、整理精確指令、解讀 Peter 貼回的輸出、對正式 port 做**唯讀** HTTP 檢查、撰寫報告 |
| **Peter** | 在 61.1 執行 docker、備份、升級指令；在**這台開發電腦**執行上傳指令；用瀏覽器目視；設定 token 與資料庫連線 |
| **Claude** | 上傳完成後，若 Peter 同意，對正式庫做**唯讀**對帳（筆數、狀態、屬性、重複），不寫入 |

**Gemini 不在 61.1 上**（P0 實測在 `192.168.61.4`）。**Gemini 不得自行對正式環境做任何寫入。**

## 全域限制

沿用 P2 文件的「全域限制」「同一台機器上的其他服務」「worker 現況」全部條款，並補充：

- **只能操作 `geovisio_dev` 這個 compose 專案**；所有 compose 指令一律帶 `-f docker-compose-new.yml`、明確服務名稱與 `--no-build --no-deps`。**絕不執行不帶服務名稱的 `up -d`**（會把 5 個 worker 一起拉起來）。
- 禁止 `docker system prune`、`image prune`、`volume prune`、`docker compose down`。不要 `stop`／`rm` 不屬於 `geovisio_dev` 的容器。
- **不得升級前端、Keycloak、資料庫映像；不得動外層 Nginx；不得更換 `FLASK_SECRET_KEY`**（會讓所有 token 失效）。
- **不得用 API 刪除正式環境的任何序列或照片。** 2.9.0 的刪除只改狀態、不一定真的清掉，而且一旦打錯 port 就會刪到正式資料。
- **不得貼出或寫進任何檔案或報告：** token、密碼、`FLASK_SECRET_KEY`、資料庫連線字串。需要時由 Peter 自己在 PowerShell 設定環境變數。
- 分支 `upgrade/geovisio-2.15`；絕不 push、絕不 merge 到 `main`／`master`。回應、注釋、commit 一律繁體中文，commit 前讀 `~/.gitmessage`，首行 ≤ 50 字元。
- 任何與文件描述不符的狀況，**停下來回報，不要自己決定。**
- **同機有同事在使用其他容器服務（Peter，2026-10-27）：** 上傳要用低並發、避開尖峰；絕不對主機做持續性輪詢（例如迴圈執行 `docker stats`）。

## P1b 演練後，要修正 P2 文件的地方

| # | 內容 | 依據 |
|---|---|---|
| 1 | 實測數據改用第二階段：快照 28 秒（134 MB，含新資料）、**正向遷移 49.82 秒**、**還原 214.84 秒**（原始副本，124 MB）、**回滾 111.26 秒** | `TEST_ENV_REHEARSAL_2_16_PHASE2.md` |
| 2 | 升級前基準除了 `pictures`／`sequences`／`job_queue`，要**加記狀態分布**：`sequences` `ready` 3,651／`waiting-for-process` 1,160（皆為沒有照片的空序列），`pictures` `broken` 2 張。**這兩項在 2.9.0 就存在，不是升級造成的**，升級後應完全相同 | 演練回滾後的 2.9.0 副本狀態與 2.16.0 相同 |
| 3 | **重建 `api-gunicorn` 前，`docker compose ... config` 不得出現 `variable is not set`。** 密鑰變數若為空，所有 token 失效（401） | 第二階段 Task 4 注意事項 |
| 4 | **回滾後 CPU 上限等 `docker update` 設定會消失**（容器重建）。正式機不要設 CPU 上限 | 測試環境經驗 |
| 5 | Task 5 的「前端驗證」在正式機是**真實的**（外層 Nginx 與 `www.maas.tw` 都在），**必須做**，不適用測試環境「Nginx 問題暫時忽略」的規則。但 Nginx 由網管管理，發現問題只回報、不要嘗試修 | 測試環境的忽略規則僅限測試網域 |
| 6 | 正式機 Task 5 驗證表要**新增**：`GET /api/collections?limit=1` 匿名可見；`pictures`／`sequences` 的 `visibility` 分布（預期 100% `anyone`）；`/api/configuration` 的 `auth.enabled` | 第二階段驗證矩陣 |
| 7 | 回滾指令最後**沒有** `restart nginx`（那是測試環境自建的仿製 Nginx，正式機沒有），**請勿在正式機執行** | P2 文件已註明，這裡重申 |

## 已知事實與風險（這次演練的結論）

| 項目 | 內容 |
|---|---|
| 升級本身 | 測試環境（正式庫副本）演練：遷移 Exit 0、8 張表相容、token 有效、可見度正常、API 連結格式不變，**無阻擋性問題** |
| **處理速度變慢** | 2.16.0 每張照片處理約為 2.9.0 的 **5 倍時間**（相同條件的輕量對照）；全量上傳（並發 5）約 **2 倍**（約 185 → 92 張/分）。正式機照片由 `api-gunicorn` 單執行緒處理（`PICTURE_PROCESS_THREADS_LIMIT=1`），**升級後上傳會明顯變慢**，請依此估算時間 |
| 照片處理中 `PATCH` | 2.9.0 回 400；**2.16.0 回 200**。上傳引擎的「等 ready 再寫屬性」在 2.16.0 非必要但無害 |
| 重複新增已存在的標籤 | 兩個版本都回 400；連線中斷後**不能直接重送** PATCH |
| 連線偶發中斷 | 兩個版本都有（約每 2,700 張出現 3 次 `Server disconnected`），原因不明 |
| 上傳引擎 | 已修正四個既有缺陷（等 ready、靜默失敗統計、`ai_percentage` 開關、重試後判定已存在的屬性遺失）。**必須使用 `upgrade/geovisio-2.15` 分支（且必須包含 commit `5581258`，即重試後判定已存在的修正）**，不是 `main` |
| 未測過 | 61.2 現行的 `main` 程式在 2.16.0 上的行為。**本次不使用 61.2**，上傳改在這台開發電腦用分支程式 |
| 未涵蓋 | 登入網頁流程、上傳頁、`background-worker`、真實 Nginx 的細節 |

---

# Part A：正式機伺服器升級到 2.16.0

## Gate 0：開工前確認（Gemini 先列清單，Peter 逐項回覆）

**Gemini 開工前要請 Peter 回答並記錄（不要自己假設）：**

1. **維護視窗**：預計哪一天、幾點開始？建議避開同事的使用時段。升級（含備份與驗證）預估 **30 分鐘**，核心停機約 5～8 分鐘（依演練實測推估，正式機未實測）。
2. **61.2 上的 `GeovisioUpdate` 已停止**，升級期間與升級後**都不得啟動**（它跑的是舊程式，未在 2.16.0 上測過）。
3. 已通知使用者維護視窗；知悉容器停止時 `HawserDockerMonitor` 會發 Discord 告警（預期行為）。
4. 備份磁碟 `D:\geovisio_backup\` 剩餘空間足夠（P0 實測 D 槽剩約 2 TB）。
5. 「**升級完成並驗證通過之後，是否繼續做 Part B 上傳？**」（可以分兩天，也可以同一個視窗。分開做風險較低。）

**未取得上述 1～4 的明確回覆，不得進入 Task A1。**

## Task A1～A7：依 P2 文件執行

照 `2026-10-22-geovisio-2-15-p2-server-upgrade.md` 的 Task 1～7 順序執行，並套用上方「要修正 P2 文件的地方」。要點提醒：

- Task 1（compose 變更）：映像鎖定 `panoramax/api:${GEOVISIO_IMAGE_TAG:-2.16.0}`，**不得使用 `latest`**；註解掉 `x-base-geovisio` 的 `build:`；**不要直接覆蓋**正式機的 `docker-compose-new.yml`，先備份，再用精確的 `-replace` 指令只改 image 標籤與 `build:` 區塊。
- Task 2（拉映像、breaking change）：`docker pull panoramax/api:2.16.0` 並確認 `RepoDigests`；**P1b 已盤點過 breaking change，沿用，只需確認沒有新發現。**
- Task 3（備份）：先 `docker tag` 運行中容器的 image ID 成 `panoramax/api:2.9.0-backup`；`pg_dump -F c` 到容器外；驗證檔案大小、`pg_restore -l`；記錄基準（**含上方第 2 項的狀態分布**）；備份 compose 與 `.env`。

### 🚦 Gate A1：備份驗證完成後停止

交給 Peter：`2.9.0-backup` 的 image ID 對照、備份檔大小與耗時、升級前基準全表。**等 Peter 明確回覆「可以升級」才能進 Task A4。**

- Task 4（升級）：只停 `api`、`api-gunicorn`；`config` 檢查映像全是 2.16.0 且**沒有 `variable is not set`**；`up --no-build --no-deps migrations` 確認 Exit 0；再 `up -d --no-build --no-deps api api-gunicorn`。**遷移失敗：不要重試，直接回滾。**
- Task 5（驗證）：全表通過才算完成，並**實際抓一張 `www.maas.tw` 的圖磚**確認 Nginx 路徑；需人工目視的項目明確列給 Peter。
- Task 6（回滾）：**僅在驗證失敗時，先通知 Peter 再執行。** 用「強制刪除並重建資料庫再還原」，**禁止 `pg_restore --clean`、禁止 `DROP SCHEMA public CASCADE`。**

### 🚦 Gate A2：升級驗證完成後停止

回報驗證表（升級前後筆數、狀態分布是否與基準相同、版本、token、可見度、連結格式、圖磚）。**回報中必須明確寫出下列其中之一：**

- 「**驗證全部通過，可以進入 Part B**」，或
- 「**有異常，建議回滾**」＋原因。

**等 Peter 回覆「升級確認，可以上傳」，才能進入 Part B。若 Peter 要把上傳留到另一天，在此停止並寫完 Task A7 的升級紀錄。**

---

# Part B：從這台開發電腦上傳新資料到正式環境

> [!CAUTION]
> **上傳開始後，伺服器回滾就不再是「免費」的選項：** 回滾會還原備份，**備份之後寫入的新資料會全部消失**，必須重新上傳（照片與 CSV 都留在這台電腦，重傳可行，但要花數小時）。所以才要求「升級驗證通過、Peter 確認」之後才開始上傳。

## Gate B0：上傳前的決定（Peter 逐項回覆，Gemini 記錄，不要假設）

| # | 要 Peter 決定的事 | 預設／備註 |
|---|---|---|
| 1 | **資料範圍** | 預設只上傳 `D:\MyProject\GeovisioUpdate\115年路線編碼_新增路段_輸出.csv`（3,115 張不重複照片；照片已下載到 `D:\MyProject\GeovisioUpdate\data\images_115_new\`，2,680 張）。**`第6期路線編碼＿輸出.csv` 的照片尚未下載，不在本次範圍**，除非 Peter 另行指定 |
| 2 | **`PROJECT_NAME`（正式專案名稱）** | **Peter 已指定（2026-10-27）：`交工專案_115年_標線型人行道`。** 它會寫進每個序列的 `project` 屬性，上傳後要改很麻煩。**測試時用的 `UploadLogicTest115` 絕不能帶到正式環境** |
| 3 | **車種** | 預設 `MOTORCYCLE`（300 秒／20 公尺；離線預覽 168 個序列，與 CSV 的 163 個項次最接近）。若是汽車請明說，會影響序列切分 |
| 4 | 寫入範圍 | 預設：照片屬性 `keyname`、`speed` ＋序列屬性；**不寫辨識框、不寫 `ai_percentage`**（Peter 先前指示）。有變更要明說 |
| 5 | 上傳時段 | 避開同事使用尖峰；估計時間見下方 |
| 6 | 資料庫連線（供去重查詢） | Peter 自己在 PowerShell 設定 `DATABASE_URL`，**不要貼給 Gemini**。最好是唯讀帳號。去重只會對資料庫做 `SELECT` |

## 估計時間（未在正式機實測，僅供安排時段）

2,680 張新照片，正式機單執行緒處理、升級後每張約 2.16.0 的速度。**用並發 2**，估計約 **1～2 小時**，另加日期間延遲。實際以試點（Task B3）的速度推算，**不要用這個估計當作承諾**。

## Task B1：上傳前檢查（唯讀，Peter 在開發電腦執行）

1. 確認程式版本：
   ```powershell
   cd D:\MyProject\GeovisioUpdate
   git branch --show-current          # 必須是 upgrade/geovisio-2.15
   git log --oneline -12 | Select-String 5581258   # 必須有輸出（含「重試後判定已存在」的修正）
   git status --short                 # 不得有影響 src/ 的未提交修改
   ```
   **若分支不是 `upgrade/geovisio-2.15`，或在 `main` 上，停止並回報。**
2. 測試通過：`.\.venv\Scripts\python.exe -m pytest -q`（預期全部通過，目前 131 個）。
3. 準備**只含要上傳的 CSV** 的資料夾，避免掃到其他檔案：
   ```powershell
   New-Item -ItemType Directory -Force D:\MyProject\GeovisioUpdate\data\upload_in_115 | Out-Null
   Copy-Item "D:\MyProject\GeovisioUpdate\115年路線編碼_新增路段_輸出.csv" D:\MyProject\GeovisioUpdate\data\upload_in_115\
   ```
4. 離線預覽切分（只讀 CSV，不連伺服器）：
   ```powershell
   @'
   import sys, logging
   sys.path.insert(0, "."); logging.disable(logging.CRITICAL)
   from pathlib import Path
   from src.preprocessing.gps_preprocessor import GPSDataPreprocessor
   df = GPSDataPreprocessor(300, 20.0).preprocess(Path(r"data\upload_in_115\115年路線編碼_新增路段_輸出.csv"))
   print("照片", len(df), "序列", df["group_id"].nunique())
   '@ | .\.venv\Scripts\python.exe -
   ```
   預期機車：**3,115 張、168 個序列**。
5. 確認照片檔：資料夾 `data\images_115_new` 有 2,680 張 `.jpg`（其餘 435 張原本就在正式庫，不需要檔案）。若 Peter 說正式庫與當初副本不同，以續傳判斷為準。

## Task B2：設定與「正式目標」安全檢查（Peter 執行）

**不得修改 `.env`。** 用 PowerShell 臨時環境變數覆蓋，並**先印出實際生效的設定核對**。`TMS_GEOVISIO_URL` 與 `DATABASE_URL` 的值由 Peter 自己填，**不要回貼給 Gemini，只回報「是／否符合」**。

```powershell
cd D:\MyProject\GeovisioUpdate
$env:TMS_GEOVISIO_URL = "http://192.168.61.1:3000"      # 正式 api-gunicorn（強制上傳認證）
$env:DATABASE_URL     = "<Peter 自行填入，勿貼出>"        # 正式庫，去重只做 SELECT
$env:ENABLE_AUTH      = "true"
$env:GEOVISIO_API_TOKEN = "<Peter 自行設定，勿貼出>"
$env:CSV_FOLDER_PATH  = "D:\MyProject\GeovisioUpdate\data\upload_in_115"
$env:IMAGE_BASE_PATH  = "D:\MyProject\GeovisioUpdate\data\images_115_new"
$env:VEHICLE_TYPE     = "MOTORCYCLE"                    # 依 Gate B0 第 3 項
$env:PROJECT_NAME     = "交工專案_115年_標線型人行道"                  # Peter 指定
$env:PIPELINE_MODE    = "upload"
# 低負載：同機有同事在用其他容器
$env:MAX_CONCURRENT_UPLOADS = "2"
$env:CONCURRENT_SMALL = "2"; $env:CONCURRENT_MEDIUM = "2"; $env:CONCURRENT_LARGE = "2"
$env:BATCH_DELAY = "15"; $env:SEQUENCE_DELAY = "3"
# 寫入範圍（依 Gate B0 第 4 項）
$env:ENABLE_SEMANTICS_UPLOAD = "true"
$env:ENABLE_COLLECTION_SEMANTICS_UPLOAD = "true"
$env:ENABLE_KEYNAME_SEMANTIC = "true"
$env:ENABLE_ANNOTATIONS_UPLOAD = "false"
$env:ENABLE_AI_PERCENTAGE_SEMANTIC = "false"
$env:ENABLE_HEADING_CALCULATION = "true"
.\.venv\Scripts\python.exe -m src.config.settings
```

**安全檢查（Gemini 逐項對照 Peter 貼回的設定輸出，注意遮蔽密碼與 token）：**

1. API 位址必須**剛好是正式 `api-gunicorn`（`:3000`）**。**看到 `:13000`（測試 gunicorn）或 `:5000`／`:5001`（ssl-api／前端）都停止並回報。**（冒號後完整數字相同才算。）
2. `ENABLE_AUTH` 為 `true`，`GEOVISIO_API_TOKEN` 已設定（只確認「已設定」，**不要看內容**）。
3. `PROJECT_NAME` 必須**剛好等於** `交工專案_115年_標線型人行道`（Peter 指定），**不是 `UploadLogicTest115`**。
4. 車種、並發（2）、辨識框（關）、`ai_percentage`（關）與 Gate B0 一致。
5. 確認 Docker 監控與 Discord 設定：`DOCKER_CONTAINER_NAME` 要指向正式的 `api-gunicorn` 容器；Discord 告警是否要啟用由 Peter 決定。**不確定就問，不要猜。**
6. 記錄**上傳前基準**（Peter 在 61.1 執行唯讀查詢，貼回筆數）：`pictures`、`sequences`、`job_queue`，以及 `pictures` 與 `sequences` 的狀態分布。

### 🚦 Gate B1：設定核對完成後停止

Gemini 回報安全檢查 1～6 的結果。**等 Peter 回覆「設定正確，開始試點」才能啟動上傳。**

## Task B3：試點上傳（1 個小序列）

先只上傳**最小的一天**（2026-04-05，9 張，在測試環境已驗證過），確認真實環境行為與測試一致：

```powershell
$env:SPECIFIED_DATES = "2026-04-05"
.\.venv\Scripts\python.exe -m src.main
```

**日誌與驗證（Gemini 解讀）：**

1. 結束碼 0；最終統計：**成功序列 1、失敗序列 0、上傳失敗 0、Collection 失敗 0、序列屬性寫入失敗 0、屬性寫入失敗 0**。任何一項非 0 都**停止並回報**。
2. 日誌 ERROR 筆數：預期 0～少數 `Server disconnected`。**大量 ERROR 要停止。**
3. Peter 在 61.1 用**唯讀** SQL 對帳：這 9 張在庫、`ready`；有 `keyname`、`speed` 屬性；**沒有** `ai_percentage`、**沒有**辨識框；新序列有 `project`（正式名稱）、`subproject`、`transport`、`capture_date`、`sequence_id`。
4. `GET :3000/api/collections/<新序列>/items` 回傳 9 張，縮圖與大圖可取（HTTP 200）。
5. 用 `www.maas.tw` 在瀏覽器目視這個新序列（需要 Peter）。
6. **記錄速度**：這 9 張從開始到結束的耗時，用來推算全量時間。

### 🚦 Gate B2：試點結果回報後停止

交給 Peter：上述 1～6 的結果與推算的全量時間。**等 Peter 回覆「試點正確，可以全量」才能繼續。** 試點異常時：**不要自行修正或刪除**，停止並回報。

## Task B4：全量上傳

```powershell
Remove-Item Env:SPECIFIED_DATES          # 不限日期；已上傳的序列會被續傳邏輯跳過
.\.venv\Scripts\python.exe -m src.main
```

- 並發 2、日期間延遲 15 秒。**進行中不要中斷（Ctrl+C）**，除非觸發下方中止條件；中斷後重跑是安全的（續傳）。
- **中止條件（任一發生就停止並回報）：** 連續出現大量 ERROR；Peter 回報主機明顯變慢或同事反映服務變慢；Discord 記憶體告警；`api-gunicorn` 重啟；`job_queue` 持續增加不消化。
- 進行中 Gemini **不要要求 Peter 持續貼日誌**；結束後一次檢查。

## Task B5：上傳後對帳（Peter 在 61.1 執行唯讀 SQL，Gemini 解讀）

| 項目 | 預期 |
|---|---|
| 程式最終統計 | 序列失敗、上傳失敗、Collection 失敗皆 0；**「序列屬性寫入失敗」與「屬性寫入失敗」若非 0，不是失敗結束，而是要補寫**（見 B6） |
| 照片 | CSV 的 3,115 張**每張都在庫**，狀態全部 `ready`，同一 `originalFileName` 只有 1 筆（**無重複上傳**） |
| 筆數變化 | `pictures` 增加 = 實際新上傳張數（2,680 為估計值，正式庫可能與副本不同，以續傳結果為準）；`sequences` 增加 = 新建序列數（估計 158） |
| 屬性 | 新照片的 `keyname`、`speed` 筆數 = 新照片數；`ai_percentage` = 0；本批照片上的辨識框 = 0 |
| 序列屬性 | 每個新序列都有 `project`（正式名稱）、`subproject`、`transport`、`capture_date`、`sequence_id` |
| 狀態分布 | `waiting-for-process` 序列仍是 1,160（原有的空序列）、`broken` 照片仍是 2 張；**其餘不得新增** |
| 既有資料 | 原本就在庫的 435 張（及其他既有資料）屬性**不得被改動**；`job_queue` 回到 0 |

## Task B6：補寫（只有 B5 發現缺屬性時才做）

演練中曾有 3 張照片因網路中斷後重試被判定「已存在」而缺屬性（現已記入統計），以及 3 張 PATCH 因 `Server disconnected` 失敗。補寫方式**用回填模式、只針對缺屬性的照片**：

1. 由對帳結果列出缺 `keyname`／`speed` 的 KeyName。
2. 建立**只含這些照片的 CSV** 放在獨立資料夾。
3. 設定：`PIPELINE_MODE=backfill`、**`ENABLE_HEADING_CALCULATION=false`、`ENABLE_COLLECTION_SEMANTICS_UPLOAD=false`**（回填比對方位角要求完全相等，伺服器會有 ±1° 取整差，不關會想更新幾乎所有照片）。
4. 先 `--mode backfill --adapter tms_csv --dry-run`，確認**預計變更只有「這些照片 × 2 個標籤」、方位角 0、辨識框 0**，再正式執行。
5. 再對帳確認補齊。

**不得對正式環境的其他照片執行回填。**

## Task B7：冪等重跑確認

全量上傳完成並補寫後，**再跑一次全量上傳**（不限日期）：預期所有序列「已完成，跳過」、新建 Collection 0、ERROR 0。這證明資料完整，且之後重跑不會重複上傳。

## Task B8：升級與上傳紀錄

**檔案：** `docs/PROD_UPGRADE_AND_UPLOAD_LOG.md`（GeovisioUpdate，新增）

內容：實際執行的指令（**遮蔽 token、密碼、連線字串**）、日期時間、備份檔位置與大小、升級前後與上傳前後的筆數與狀態分布對照、各 Gate 的回覆、遇到的問題與處理、補寫過程、實測速度（試點與全量，與演練的估計對照）、是否有回滾。

**Commit（GeovisioUpdate）：** `docs(upgrade): 記錄正式機升級與上傳過程`

---

## 完成後請回報

請給 Peter 一份總結：

1. **Gate 0、A1、A2、B0、B1、B2 每個 Gate 的回覆紀錄**（時間與內容）。
2. Part A：備份驗證結果與 `2.9.0-backup` 的 image ID、遷移耗時與結束碼、升級前後筆數與狀態分布對照、Task 5 驗證表（哪些需人工目視複查）。
3. Part B：試點結果與速度、全量結果（最終統計全部數字）、B5 對帳表、是否做了補寫、冪等重跑結果。
4. **實測速度對照演練估計**：升級後上傳吞吐量（張/分）。
5. 兩個 repo 的 commit hash 與首行。
6. **阻擋性發現**（若有）與是否回滾，若回滾要說明備份之後的新資料如何處理。
7. 需要 Peter 人工目視而尚未確認的項目。
8. 任何與文件描述不符、你停下來沒處理的地方。

**每個 Gate 都要停下來等 Peter 回覆。全部完成後停止，等 Peter 回覆「繼續」才能進入 P3（上傳邏輯翻新）。**
