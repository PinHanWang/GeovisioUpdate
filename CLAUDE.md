# CLAUDE.md

此檔案提供 Claude Code (claude.ai/code) 在此專案中工作時的指引。

## 專案概要

GeoVisio 批次影像上傳系統 — 將大量街景照片（含 GPS 資料）自動化上傳至 GeoVisio (Panoramax) 平台。支援斷點續傳、去重、資源監控。另含 360 全景影像前處理（`src/video`）與獨立上傳（`src/pano`）。

## 常用指令

### 執行主程式
```bash
python -m src.main
```

### 工具程式
```bash
# 重複影像檢查（產生報告至 output/duplicate_reports/）
python -m src.tools.check_duplicates
python -m src.tools.check_duplicates -f "20250829113426796_S9GLCPJ76.jpg"

# 刪除重複影像（--dry-run 為預覽模式）
python -m src.tools.delete_all_duplicates -i keyname_duplicates.csv --dry-run
python -m src.tools.delete_all_duplicates -i keyname_duplicates.csv
```

### 360 全景影像（獨立於平面上傳）
```bash
# 前處理（src/video，指令與參數見 src/video/README.md）
python -m src.video.telemetry | select_frames | extract | geo_align | embed_metadata | convert_detections

# 一鍵前處理（依序呼叫上面各模組；geo_align 之後預設停下，確認方向後加 --direction-confirmed 續跑）
python -m src.video.prepare --insv <A.insv> --mp4 <X.mp4> --out <F 槽資料夾> --sequence-id <ID> --sequence-title "<標題>" --dry-run

# 上傳（只能先 --dry-run 預覽；正式上傳需 --confirm-target 與 --title-prefix）
python -m src.pano --input <JSONL> --images <資料夾> --dry-run --limit 100 --title-prefix "<前綴>"

# 上傳後逐張驗證（只發 GET，不寫任何資料）
python -m src.tools.verify_pano_sequence --collection-id <序列 ID> --jsonl <records.jsonl>
```
完整步驟見 `docs/guides/360影像上傳操作手冊.md`。

### 安裝相依套件
```bash
pip install -r requirements.txt
```

### 除錯與驗證
```bash
python -m src.config.settings   # 印出所有目前設定值並驗證
```

## 系統架構

### 模組結構

```
src/
├── main.py                  # 程式入口：啟動 Docker 監控 + UploadPipeline
├── upload_pipeline.py       # 主流程控制：Session 生命週期、CSV→日期→序列迴圈
├── api/
│   ├── geovisio_api_client.py  # GeoVisio REST API 封裝（認證、collection、keyname 查詢）
│   ├── image_uploader.py       # 串流上傳器，含指數退避重試（tenacity）
│   └── exceptions.py           # 自定義例外：ImageAlreadyExistsError、RetryableUploadError
├── config/
│   ├── settings.py             # 所有環境變數統一由 Settings class 管理
│   └── logging_config.py       # 日誌設定
├── preprocessing/
│   ├── csv_encoding_converter.py   # 自動偵測並轉換 CSV 編碼（chardet）
│   └── gps_preprocessor.py         # 解析 KeyName→GPS 時間、計算時間/距離差、分割序列
├── optimization/
│   ├── duplicate_checker.py        # LRU 快取 KeyName + MD5 去重（查 PostgreSQL）
│   ├── resource_monitor.py         # 輪詢 Job Queue，積壓過多時自動節流
│   └── sequence_batch_handler.py   # 依序列大小選擇批次策略並分批處理
├── reporting/
│   └── failure_tracker.py      # 失敗追蹤與報告
├── monitoring/
│   └── docker_monitor.py       # 背景任務：透過 Hawser 監控 GeoVisio 容器，Discord 告警
├── video/                      # 360 全景影片前處理（telemetry、select_frames、extract、geo_align、embed_metadata、convert_detections；prepare 為一鍵串接）
├── pano/                       # 360 全景獨立上傳（guards、uploader、backfill、registry），見 src/pano/README.md
├── adapters/                   # 輸入轉接器：tms_csv（交工 CSV）、standard（標準 JSONL），見 src/adapters/README.md
├── models/
│   └── schema.py               # 標準資料結構（StandardImageRecord、SequenceBatch 等）
└── tools/
    ├── check_duplicates.py     # 獨立執行的重複影像報告產生器
    ├── delete_all_duplicates.py # 獨立執行的重複影像刪除工具
    ├── broken_marking_to_standard.py # 破損標線辨識結果 → 標準 JSONL（回填辨識框用）
    ├── fill_missing_heading.py # 補算資料庫中空白的方位角（唯讀，輸出標準 JSONL 與備份）
    └── verify_pano_sequence.py # 360 序列逐張驗證（只發 GET；比對伺服器上的照片與標準 JSONL）
```

### 執行模式

`python -m src.main --mode upload|backfill --adapter tms_csv|standard [--dry-run]`

- `upload`（預設）：上傳照片並寫入屬性。
- `backfill`：只替**已上傳**的照片補屬性（semantics、辨識框、方位角），不上傳照片；智慧覆寫，重跑不會重複寫入。`--dry-run` 只預覽變更，僅回填模式可用。

### 資料流

1. `main.py` 執行 `Settings.validate()` 驗證設定，以非同步背景任務啟動 `HawserDockerMonitor`，再呼叫 `GeoVisioUploadPipeline.run()`。
2. Pipeline 建立唯一的共用 `aiohttp.ClientSession`，注入 `GeoVisioAPIClient` 和 `ImageUploader`。
3. 透過 `Settings.get_csv_files()` 取得 CSV 檔案清單（資料夾掃描或單一檔案）。
4. `GPSDataPreprocessor` 自動處理 CSV 編碼，解析 KeyName 時間戳（格式：`YYYYMMDDHHMMSSMMM_XXXXXXXXX`），計算相鄰影像的時間差與距離差，依 `VEHICLE_TYPE` 閾值分割序列（CAR: 500秒/200公尺；MOTORCYCLE: 300秒/20公尺）。
5. 序列依日期分組後依序處理，`SPECIFIED_DATES` / `CUTOFF_DATE` 篩選要處理的日期。
6. 每個序列：去重檢查（KeyName → MD5 via `DuplicateChecker`）→ 搜尋既有 Collection（續傳判斷）→ 建立或重用 Collection → 分批並發上傳剩餘影像。
7. `ResourceMonitor` 持續輪詢 GeoVisio Job Queue，積壓超過 `JOB_QUEUE_WARNING_THRESHOLD` 時自動降速。

### Settings 使用規範

[src/config/settings.py](src/config/settings.py) 的 `Settings` 為 class 層級屬性（非實例）。所有環境變數在 module 載入時一次性由 `os.getenv()` 讀取。其他模組一律引用 `Settings.屬性名稱`，**不得自行呼叫 `os.getenv()`**。

平面上傳路徑（`upload_pipeline`、`api/`、`optimization/`、`adapters/`、`monitoring/`、`models/schema`）已改為可注入 [`AppConfig`](src/config/app_config.py)（不可變的設定快照，`AppConfig.default()` 每次即時讀 `Settings`，不快取）：

- 這些類別繼承 `ConfigHolder`，建構子有選用的 `config` 參數，內部一律用 `self.config.群組.欄位`；沒注入時行為與直接讀 `Settings` 相同。
- 新程式碼優先收 `config: AppConfig`，不要新增 `Settings.X` 引用。`Settings.X` 對應的 `config.群組.欄位` 查 `SETTINGS_MAP`。
- `src/main.py`、`src/pano`、`src/video`、`src/tools` 尚未遷移，仍用 `Settings`。
- 新增設定屬性時，同步加進 `AppConfig`（`SETTINGS_MAP` 與對應 dataclass 欄位），否則 `tests/test_app_config.py` 的完整性測試會失敗。

### 認證機制

GeoVisio 使用**內部 HS256 JWT token**（非 Keycloak OAuth）。Token 需在 GeoVisio API Docker 容器內執行 `_generate_jwt_token()` 產生，存入 `.env` 的 `GEOVISIO_API_TOKEN`。設定 `ENABLE_AUTH=true` 即可啟用。詳細的三步驟產生流程請參考 README.md。

### 續傳與去重邏輯

序列開始處理時，先檢查第一張影像的 KeyName 是否已存在於 PostgreSQL。若存在，透過 API 查詢對應的 Collection，比對已上傳數量與預期數量，僅上傳尚未完成的部分。

## 設定

將 `.env.example` 複製為 `.env`，必填環境變數：
- `TMS_GEOVISIO_URL` — GeoVisio API 位址（正式環境為 `http://192.168.61.1:3000`，強制認證的 api-gunicorn；不是 5000 的 ssl-api）
- `CSV_FOLDER_PATH` 或 `CSV_FILE_PATH` — 輸入資料來源（二擇一）
- `IMAGE_BASE_PATH` — 影像檔案根目錄
- `DATABASE_URL` — PostgreSQL 連線字串（去重用）

速度預設組合（保守 / 標準 / 高速）請參考 `.env.example`。

## 輸出報告

- `logs/{timestamp}_processing_results.csv` — 各序列處理結果
- `logs/{timestamp}_upload_failures.csv` — 上傳失敗的影像清單
- `output/duplicate_reports/` — check_duplicates 工具產生的報告

## Python 版本

需要 Python 3.10 以上（使用 `.venv`）。

---

## 目前開發狀態

- **已完成**：批次上傳、斷點續傳、去重（KeyName + MD5）、資源監控（Job Queue 節流）、多 CSV 匯入、Docker 容器監控、設定分層（`.env` 僅保留環境特定值，可調校參數移至 `config.toml`）、Adapter 拆分（`tms_csv`／`standard`）、回填模式與 `--dry-run`、續傳前內容檢查（不重用混有別批資料的 Collection）
- **正式環境**：61.1 已升級到 GeoVisio 2.16.0（tag `V2.16.1`）；第 6 期已上傳；破損標線辨識框、`keyname`／`speed`／`heading` 已回填（見 `docs/reports/正式環境*報告.md`、`docs/reports/破損標線辨識框回填評估.md`）
- **360 全景影像（V2.17.0，已併入 `main`）**：前處理與獨立上傳已完成，整段 `005_006(1).mp4` 共 1276 張已上傳並通過逐張驗證；待辦（辨識結果的正式模型名稱與其餘辨識框、Insta360 SDK）見 `docs/guides/360影像上傳操作手冊.md` 第八節；`V2.18.0` 已新增逐張驗證腳本 `src.tools.verify_pano_sequence` 與一鍵前處理 `src.video.prepare`
- **UploadSet 已併入 main**（`9c07981`，旗標 `USE_UPLOAD_SET_API` 預設 `false`）：正式機實測請求數降約 74%、時間縮短一成多到近四成。新舊對照見 `docs/guides/平面上傳說明.md`、實驗見 `docs/reports/UploadSet正式機實驗報告.md`、程式審查見 `docs/reports/UploadSet程式審查報告.md`（目前在未合併的 `feature/broken-eval-sampling` 分支；無高風險；輪詢逾時後重跑會重傳一次，伺服器依檔案內容判重（回 409），不會產生重複照片，只可能殘留空的 UploadSet，見 `docs/guides/平面上傳說明.md` 第 7.3 節表中第 11 項）
- **360 前處理 API 與上傳 API 服務（已實作，全部在 `integration/upload-api-service`，尚未合併 main 與打標籤；各階段分支已於 2026-12-24 清理，提交都在此分支內）**：階段 1（volume、設定、映像檔）、階段 2（任務、4 支端點、Swagger 說明）、階段 3（文件與容器內驗證）與兩輪程式審查（效能、正確性與安全）都已完成；**2026-12-28 已在 61.2 實測**（報告見 `docs/reports/2026-12-28-61.2測試容器實測報告.md`）：容器內抽幀約每張 1 秒、約 1 小時的影片 2309 張前處理約 45 分鐘、正式上傳每張約 4.5 秒（2309 張約 3 小時），已真實上傳並逐張驗證（8/9 項通過，方位角 2 張因整數化差 1 到 2 度）；單個 `ffmpeg` 與 `telemetry` 的容器內記憶體尖峰尚未量測。實測修正的缺陷：`/files` 可瀏覽 `video/`、路徑含 NUL 回 403、前處理的預期影片長度改由軌跡推算（舊的預設值是第一批樣本的常數，換影片必失敗）。文件已整合：`docs/guides/` 只剩 5 份現行文件，`技術架構分析`、`Panoramax平台能力調查` 移到 `docs/reference/`。計畫見 `docs/plans/2026-12-24-360前處理API實作計畫.md`。`extract` 已支援中途續跑（`feature/extract-resume` 已帶入）。
- **待合併分支（2026-12-23）**：`feature/broken-eval-sampling`（破損標線實驗工具，手冊 `docs/guides/破損標線辨識實驗流程.md`），等新模型評估後合併。合併後把工具補進上方「工具程式」與模組結構
- **未做**：UploadSet 預設啟用（半成品退回舊流程、超過 73 張、JSONL 上傳模式皆未在正式機實測）；`/api/pictures/{id}` 直達路由與 `/api/jobs/stats`（收益未驗證，決定不做）；依決定未回填的欄位（原始辨識框、AI 信心度、項次、舊序列的序列屬性）
- **已知問題**：2.16.0 逐筆寫入約 0.2% 會 `Server disconnected`（重跑補上）；標題 `{專案} Date: {日期}; Sequence ID: {n}` 不保證唯一，同日多檔會重複，續傳靠內容檢查；713 張 CSV 照片不在正式庫

## 上傳 API 服務（`src/service`，Docker 部署）

把上傳做成 FastAPI 後端（Swagger 在 `/docs`），容器不常駐、需要時才啟動。完整設計見 `docs/plans/2026-12-23-上傳API服務設計.md`，部署見 `docs/guides/Docker部署手冊.md`。

```bash
cd docker && ./deploy.sh           # 一鍵：載入或建置映像檔、產生 docker/.env（含隨機金鑰）、啟動並自我檢查；設定範本 docker/.env.example
python -m src.service              # 容器內的啟動指令；本機沒有 /volume 掛載點會拒絕啟動
```

- **結構：** `src/service/{service_config,errors,volume,batches}.py`（volume 路徑解析、批次預檢）、`jobs/`（任務模型、原子持久化、排程、進度、九種執行函式）、`api/`（FastAPI 31 個端點，`/api/v1`）。與 `src/api/`（GeoVisio 客戶端）不同。
- **任務設定走 `AppConfig`**（見上方「Settings 使用規範」）：執行函式用 `with_overrides` 組任務專用設定，**不改寫 `Settings`**；`LOCKED_FIELDS`（埠白名單等護欄）不可覆寫。
- **平面任務在進程內 asyncio 執行；360 與驗證任務用子行程執行既有 CLI**（護欄邏輯只有 `src/pano/guards.py` 一份），服務以環境變數 `PANO_STATE_DIR` 固定狀態資料夾為 `/volume/state/pano`，請求無法指定。
- **預設保守：** 寫入請求一律回 `202` 與 `job_id`；`dry_run` 預設 `true`；平面預演（`plan_only`）只產出計畫、不送任何寫入請求；請求模型 `extra="forbid"`，沒有任何參數能放寬護欄。
- **效能設計（`JobStore`／`JobManager`／路由）：** 任務列表、冪等金鑰、同專案進行中查詢都走記憶體索引（`_index.json` 存檔，重新啟動只讀一個檔；最久每 5 秒對照一次資料夾名稱）；事件用位元組位移 `seek`（`GET .../events` 有 `limit` 與 `has_more`）；日誌尾端從檔尾往回讀；提交（`submit_async`）與所有檔案 I/O 都在執行緒內做，不阻塞事件迴圈；結束的任務移出記憶體（`get` 會從磁碟載入）；掃描一律 `scandir`，不逐項 `stat`（掛載資料夾每次約 6 ms）；`run_cli` 分塊讀取並在任何例外時終止子行程。**新增會被列表或輪詢呼叫的端點時，不要在 `async def` 裡直接做檔案 I/O，也不要呼叫會讀全部 `job.json` 的函式。** 審查與量測見 `docs/reports/2026-12-24-程式審查與效能優化報告.md`。
- **360 前處理 API（`pano_prepare`，第十種任務）：** `POST /pano/prepare` 與 `.../continue`、兩支看方向檢查圖的 `GET`。以子行程執行 `src.video.prepare`；原始影片在唯讀的 `video/<專案>/`（`HOST_VIDEO_DIR`），輸出固定在 `output/prepare/<專案>/`。**凍結（有 `SHA256SUMS.txt`）後才可當 `pano` 批次來源**，凍結後不能重做；輸入檔或參數與先前不同就拒絕（`prepare_request.json` 指紋，因為 `prepare` 的完成標記不記參數）。方向確認只能走 `continue`，沒有任何欄位能略過。實作層設計見 `docs/plans/2026-12-24-360前處理API實作計畫.md`。
- 新增 `Settings` 屬性時要同步更新 `AppConfig`（`SETTINGS_MAP`），或明列為 `UNMAPPED_SETTINGS`（服務設定 `SERVICE_*` 與 `src/video` 設定屬於後者）。
- **一鍵部署：** `docker/`（`Dockerfile`／`docker-compose.yml`／`deploy.sh`／`deploy.ps1`／`make-bundle.sh`／`.env.example`）。**所有容器相關檔案與部署後的 `.env`、`data/` 都在 `docker/`，專案根目錄沒有**（根目錄的 `.env` 與 `.env.example` 是 CLI 用的，不是容器的）；服務預設只綁 `127.0.0.1`，要開放區網必須在 `docker/.env` 明確設 `SERVICE_BIND_ADDRESS`（腳本會警告）；建置：`docker build -f docker/Dockerfile .`（建置內容是整個專案，忽略規則在 `docker/Dockerfile.dockerignore`）。部署包自成一體（映像檔壓縮檔＋compose＋腳本），一個指令完成載入映像檔、建 `./data`、產生含隨機金鑰的 `.env`（第一次不含資料庫與 token，沒有寫入正式環境的能力）、啟動與自我檢查；在 Linux 以主機使用者的 uid 執行容器（`RUN_USER`），`./data` 不需要 chown；沒有壓縮檔但有 `Dockerfile` 時自動建置。映像檔版本只看 `VERSION` 檔。**`deploy.ps1` 必須是 UTF-8 含 BOM**（Windows PowerShell 5.1 會把沒有 BOM 的檔案當 ANSI 讀）；PowerShell 5.1 對原生指令的雙引號與 stderr 有怪行為，會失敗的原生指令一律走 `Test-Native`。
- 測試 API 需要 `httpx`。Windows 上有 3 個測試跳過（符號連結、區分大小寫），在 Linux 容器內會執行：`docker run --rm -w /tmp -v "<專案>/tests:/app/tests:ro" --entrypoint sh geovisio-uploader:V2.20.0-dev -c 'pip install -q --user pytest httpx && python -m pytest /app/tests/test_service_*.py --rootdir=/app'`。

## 360 全景影像規範

1. **平面與 360 互相獨立。** 修改 360 時不得動 `src/main.py`、`src/upload_pipeline.py`、`src/api/*`、`src/adapters/*`、`src/models/schema.py`、`src/preprocessing/*`、`src/optimization/*`；`src/pano` 不得匯入或呼叫 `ImageUploader`。
2. **護欄只能由使用者決定放寬。** 埠白名單 `allowed_ports = [3000]`（fail-closed、無覆蓋旗標）、`--confirm-target`、非空標題前綴、單次 100 張、並發上限 2、受保護序列清單、序列註冊表。變更護欄或預設值前先問使用者。
3. **新序列預設直接公開**（`hide_new_sequences = false`）；照片未模糊。
4. **凍結資料：** 上傳開始後不得重產 JSONL 或 JPG（`position` 取自 JSONL 順序，重產會造成序列內 409）；需要重產就用新序列。
5. **方位角** 以分數格式覆寫（例如 `1424/10`）並搭配 `GPSImgDirectionRef=T`，否則伺服器會把方位角存成 0。
6. **連線被中斷（`WinError 64`）** 約 1～2% 照片會發生，且失敗的照片隨傳送方式而異；程式在重試時輪流換 bytes 與 stream，重跑同一指令即可續傳。
7. **不新增刪除工具、不寫 SQL。** 刪除序列只用 `DELETE /api/collections/{id}`，並先核對序列 ID、標題與照片數。
8. 路徑字串用原始字串或 `pathlib`；檔案一律 LF 行尾。輸出與狀態檔放 F 槽。

## 環境資訊

| 項目 | 說明 |
|------|------|
| GeoVisio API（正式） | `http://192.168.61.1:3000`（api-gunicorn，強制認證；版本 2.16.0） |
| PostgreSQL（正式） | `192.168.61.1:5446` / db: `geovisio` / user: `gvs` |
| Docker Host | `192.168.61.1`（容器以 `docker ps` 為準；正式機沒有 background-worker，圖片由 api-gunicorn 處理） |
| 上傳腳本機器 | 開發機（正式上傳與回填都從這裡對 `:3000` 執行）；`192.168.61.2` 的版本未重新確認 |
| venv 位置 | `D:\MyProject\GeovisioUpdate\.venv` |
| Python | 3.10 |

## 環境陷阱

- **Docker Desktop 無法掛載「抽取式」磁碟**（Windows 視為 Removable，例如 `H:`）：掛進容器是空資料夾。視為固定的（`F:`、`E:`，即使是 USB 外接碟）可以。
- **不要在唯讀掛載之下再巢狀掛載**：`/volume/input` 是唯讀，其下再掛 `video` 會啟動失敗（`mkdirat ... read-only file system`），所以影片掛在與 `input/` 平行的 `/volume/video`。
- `geovisio` MCP 工具連 `:5445`，正式庫是 `:5446`，查詢會逾時。改用 `asyncpg` + `Settings.DATABASE_URL`，並先 `SET default_transaction_read_only = on`（唯讀模式不允許建暫存表，在 Python 內計算）
- 本機 4 個既有測試失敗與程式變更無關：`.env` 的 `ENABLE_AI_PERCENTAGE_SEMANTIC=false` 與測試預期的預設值不符（`test_semantics_scope_flags` 1 個、`test_standard_upload_and_backfill` 3 個）
- Windows 下 Python 輸出中文要加 `PYTHONIOENCODING=utf-8`，否則主控台顯示亂碼
- 下載影像走 API：`GET /api/pictures/{id}/hd.jpg`（帶 Bearer token）。資料庫只有中繼資料，沒有影像檔

## 開發規範

- **不直接 push main branch**
- **所有設定集中在 `Settings` class**（[src/config/settings.py](src/config/settings.py)），其他模組一律用 `Settings.ATTR_NAME`，不直接呼叫 `os.getenv()`
- **非同步全程用 `async/await + aiohttp`**；`aiohttp.ClientSession` 由 `GeoVisioUploadPipeline` 統一建立並注入子模組，不在子模組內自行建立
- **重試機制用 `tenacity`**（指數退避），不手寫 sleep-retry 迴圈
- **新增設定參數**：判斷類型後依對應流程操作
  - 環境特定值（URL、路徑、Token、密碼）：加到 `Settings` class（`os.getenv()`）→ 加到 `.env.example`
  - 可調校預設值（速度、批次、重試等）：加到 `config.toml` → 加到 `Settings` class（`_env_int/bool/str()`，支援 env var 覆蓋）

## 常見問題與解法

| 問題 | 解法 |
|------|------|
| JWT Token 過期或 401 | 重新執行 README.md「產生 Token」的 3 步驟流程，更新 `.env` 的 `GEOVISIO_API_TOKEN` |
| Job Queue 積壓過多、上傳變慢 | `ResourceMonitor` 會自動節流，等待 Queue 降至 `JOB_QUEUE_SAFE_THRESHOLD` 以下即恢復 |
| CSV 編碼錯誤 | `csv_encoding_converter.py` 用 chardet 自動偵測並轉換，通常不需手動介入 |
| 上傳中斷後重複跑 | 程式會自動續傳，不需清除狀態；若要強制重傳可清除 PostgreSQL 中對應的 KeyName 記錄 |
| 360 上傳 `WinError 64` 或被護欄中止 | 見 `docs/guides/360影像上傳操作手冊.md` 第四節（重跑同一指令續傳；護欄訊息指出缺少的參數） |
| `Settings.validate()` 失敗 | 確認 `.env` 中 `TMS_GEOVISIO_URL`、`CSV_FOLDER_PATH`/`CSV_FILE_PATH`、`IMAGE_BASE_PATH` 均已設定 |

<!-- gitnexus:start -->
# GitNexus — Code Intelligence

This project is indexed by GitNexus as **GeovisioUpdate** (6315 symbols, 10475 relationships, 185 execution flows). Use the GitNexus MCP tools to understand code, assess impact, and navigate safely.

> If any GitNexus tool warns the index is stale, run `npx gitnexus analyze` in terminal first.

## Always Do

- **MUST run impact analysis before editing any symbol.** Before modifying a function, class, or method, run `gitnexus_impact({target: "symbolName", direction: "upstream"})` and report the blast radius (direct callers, affected processes, risk level) to the user.
- **MUST run `gitnexus_detect_changes()` before committing** to verify your changes only affect expected symbols and execution flows.
- **MUST warn the user** if impact analysis returns HIGH or CRITICAL risk before proceeding with edits.
- When exploring unfamiliar code, use `gitnexus_query({query: "concept"})` to find execution flows instead of grepping. It returns process-grouped results ranked by relevance.
- When you need full context on a specific symbol — callers, callees, which execution flows it participates in — use `gitnexus_context({name: "symbolName"})`.

## Never Do

- NEVER edit a function, class, or method without first running `gitnexus_impact` on it.
- NEVER ignore HIGH or CRITICAL risk warnings from impact analysis.
- NEVER rename symbols with find-and-replace — use `gitnexus_rename` which understands the call graph.
- NEVER commit changes without running `gitnexus_detect_changes()` to check affected scope.

## Resources

| Resource | Use for |
|----------|---------|
| `gitnexus://repo/GeovisioUpdate/context` | Codebase overview, check index freshness |
| `gitnexus://repo/GeovisioUpdate/clusters` | All functional areas |
| `gitnexus://repo/GeovisioUpdate/processes` | All execution flows |
| `gitnexus://repo/GeovisioUpdate/process/{name}` | Step-by-step execution trace |

## CLI

| Task | Read this skill file |
|------|---------------------|
| Understand architecture / "How does X work?" | `.claude/skills/gitnexus/gitnexus-exploring/SKILL.md` |
| Blast radius / "What breaks if I change X?" | `.claude/skills/gitnexus/gitnexus-impact-analysis/SKILL.md` |
| Trace bugs / "Why is X failing?" | `.claude/skills/gitnexus/gitnexus-debugging/SKILL.md` |
| Rename / extract / split / refactor | `.claude/skills/gitnexus/gitnexus-refactoring/SKILL.md` |
| Tools, resources, schema reference | `.claude/skills/gitnexus/gitnexus-guide/SKILL.md` |
| Index, status, clean, wiki CLI commands | `.claude/skills/gitnexus/gitnexus-cli/SKILL.md` |

<!-- gitnexus:end -->
