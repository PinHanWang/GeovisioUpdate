# GeoVisio 影像上傳系統

## 專案目的

把街景照片（含 GPS）大量上傳到自架的 GeoVisio (Panoramax) 2.16.0，並補寫照片屬性、辨識框與車頭方位角。上傳要能中斷續傳、不重複、不拖垮伺服器。三條路徑共用同一個 GeoVisio，但輸入與程式不同：

1. **交工 CSV（平面）**：交工案 CSV ＋ 照片資料夾 → `python -m src.main`。
2. **標準 JSONL（平面）**：AI 辨識輸出的 JSONL ＋ 照片資料夾 → `python -m src.main --adapter standard`。
3. **360 全景**：Insta360 全景影片 → 前處理成全景 JPG 與 JSONL（`src/video`）→ `python -m src.pano`。

一般平面上傳每次都做同一件事：**讀檔切成序列 → 去重 → 建序列 → 分批上傳 → 寫屬性與辨識框**。程式會先查資料庫，已經上傳的照片直接跳過，所以中斷後重跑同一個指令即可續傳。

三種方式的差異與資料格式範例見 [三種上傳方式與資料格式](#三種上傳方式與資料格式)；各步驟的細節見 [docs/README.md](docs/README.md) 的索引。

## 目錄

- [專案目的](#專案目的)
- [專案結構](#專案結構)
- [測試](#測試)
- [功能特色](#功能特色)
- [安裝與設定](#安裝與設定)
- [認證機制](#認證機制)
- [快速開始](#快速開始)
- [三種上傳方式與資料格式](#三種上傳方式與資料格式)
- [360 全景影像](#360-全景影像)
- [設定參數](#設定參數)
- [模組說明](#模組說明)
- [工具程式](#工具程式)
- [上傳流程](#上傳流程)
- [GeoVisio 伺服器端部署備註](#geovisio-伺服器端部署備註)
- [常見問題](#常見問題)
- [文件](#文件)

---

## 專案結構

```
GeovisioUpdate/
├── src/
│   ├── main.py              平面上傳入口：啟動 Docker 監控 ＋ 上傳流程（--mode upload|backfill、--adapter、--dry-run）
│   ├── upload_pipeline.py   上傳流程主控：序列迴圈、續傳判斷、去重、分批上傳
│   ├── adapters/            輸入轉接器：tms_csv（交工 CSV）、standard（標準 JSONL），欄位規格見 src/adapters/README.md
│   ├── models/              標準資料結構（StandardImageRecord、SequenceBatch）
│   ├── api/                 GeoVisio API 客戶端、串流上傳器（含指數退避重試）、自訂例外
│   ├── config/              Settings（所有環境變數的唯一入口）、日誌設定
│   ├── preprocessing/       CSV 編碼轉換、GPS 前處理與序列分割
│   ├── optimization/        去重檢查、資源監控（Job Queue 節流）、序列批次處理
│   ├── reporting/           失敗追蹤與報告
│   ├── monitoring/          Docker 容器監控（Hawser、Discord 告警）
│   ├── tools/               獨立工具：重複影像檢查與刪除、辨識結果轉標準 JSONL、補算方位角
│   ├── video/               360：全景影片前處理（抽幀、對齊 GPS、寫入 EXIF／XMP、轉換辨識框），見 src/video/README.md
│   └── pano/                360：獨立上傳程式（護欄、分批、續傳、後補模式），見 src/pano/README.md
├── tests/                   單元與整合測試（全部 mock，不連正式機）
├── docs/                    指南（guides）、流程圖（diagrams）、規劃（plans）、實測報告（reports）、範例（examples）、API 規格（api-specs）、交接檔（gemini-handoff）
├── scripts/                 實驗與對帳腳本（會對正式機寫入，使用前先讀說明）
├── config.toml              可調校參數（速度、批次、重試、[pano] 護欄）
├── .env                     環境特定值：網址、路徑、Token、資料庫（不進 git，範本見 .env.example）
├── CLAUDE.md                專案狀態與開發規範（給 Claude Code 與開發者）
└── requirements.txt         Python 依賴套件
```

分工原則：**環境特定值放 `.env`，可調校參數放 `config.toml`，程式一律透過 `Settings` 讀取**，不自己呼叫 `os.getenv()`。

## 測試

```powershell
.venv\Scripts\python.exe -m pytest -q
```

1. 測試全部用 mock，不連正式機、不寫資料庫。
2. 目前結果：346 通過、4 個既有失敗（`test_semantics_scope_flags.py` 1 個、`test_standard_upload_and_backfill.py` 3 個），與 360 無關。
3. 改 `src/pano` 時，另外確認平面相關檔案沒有差異：`git diff main --stat -- src/main.py src/upload_pipeline.py src/api src/adapters`。

---

## 功能特色

| 功能 | 說明 |
|------|------|
| **批次上傳** | 支援大量影像自動化上傳至 GeoVisio (Panoramax) 平台 |
| **GeoVisio JWT 認證** | 使用 GeoVisio 內部 HS256 JWT token 認證 |
| **智慧續傳** | 中斷後可自動從上次進度繼續上傳 |
| **去重檢查** | 支援 KeyName 和 MD5 雙重去重，避免重複上傳 |
| **資源監控** | 基於 Job Queue 的動態資源監控與調整 |
| **指數退避重試** | 網路錯誤時自動重試，採用指數退避策略 |
| **記憶體優化** | 流式上傳、LRU 快取、智慧 GC 回收 |
| **日期過濾** | 支援指定日期或截止日期過濾 |
| **Docker 監控** | 背景監控 GeoVisio 容器資源使用狀態 |
| **兩種輸入格式** | 交工 CSV（`tms_csv`，預設）與標準 JSONL（`standard`），由轉接器（Adapter）讀入後統一處理 |
| **回填模式** | 替已上傳的照片補寫屬性、辨識框、方位角；智慧覆寫、重跑不重複，支援 `--dry-run` 預覽 |
| **360 全景影像** | Insta360 全景影片前處理（`src/video`）與獨立上傳（`src/pano`）；平面與 360 兩支程式互不影響，詳見 [360 全景影像](#360-全景影像) |
| **UploadSet 上傳模式（選用）** | 一階段上傳，請求數約降 74%；預設關閉，限制與適用情況見[上傳邏輯新舊對照](docs/guides/上傳邏輯新舊對照.md) |

---

## 安裝與設定

### 1. 安裝相依套件

```bash
pip install -r requirements.txt
```

主要相依套件：

| 套件 | 用途 |
|------|------|
| `aiohttp` | 非同步 HTTP 客戶端 |
| `aiofiles` | 非同步檔案操作 |
| `asyncpg` | PostgreSQL 非同步驅動 |
| `pandas` | 資料處理 |
| `tenacity` | 重試機制 (指數退避) |
| `pyproj` | 座標轉換 (WGS84 ↔ TWD97) |
| `python-dotenv` | 環境變數管理 |
| `psutil` | 系統資源監控 |
| `chardet` | CSV 編碼偵測 |

### 2. 設定環境變數

在專案根目錄建立 `.env` 檔案（可參考 `.env.example`）：

```bash
# ========================================
# 必要設定
# ========================================
TMS_GEOVISIO_URL=http://192.168.61.1:3000   # 正式環境：強制認證的 api-gunicorn（GeoVisio 2.16.0）
CSV_FOLDER_PATH=D:\path\to\your\csv_folder
IMAGE_BASE_PATH=D:\path\to\your\images

# ========================================
# 認證設定
# ========================================
ENABLE_AUTH=true
GEOVISIO_API_TOKEN=eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9...

# ========================================
# 資料庫 (去重檢查用)
# ========================================
DATABASE_URL=postgresql://user:password@192.168.61.1:5446/geovisio   # 正式環境資料庫
```

---

## 認證機制

### 架構說明

GeoVisio (Panoramax) 的 API 認證使用**內部 HS256 JWT token**，而非直接使用 Keycloak OAuth token。

```
上傳腳本                     GeoVisio API                    PostgreSQL
   │                            │                               │
   │  Bearer <JWT token>        │                               │
   ├───────────────────────────►│                               │
   │                            │  用 FLASK_SECRET_KEY          │
   │                            │  解碼 JWT (HS256)             │
   │                            │                               │
   │                            │  取出 token id (sub)          │
   │                            │  查詢 tokens 表               │
   │                            ├──────────────────────────────►│
   │                            │  找到 account_id              │
   │                            │◄──────────────────────────────┤
   │                            │                               │
   │        200 OK              │                               │
   │◄───────────────────────────┤                               │
```

**重點：JWT token 的有效性只依賴兩個東西：**

1. `FLASK_SECRET_KEY`（docker-compose.yml 中設定，固定值）
2. PostgreSQL `tokens` 表中的記錄（有 volume 持久化）

與 Keycloak 完全無關。Keycloak 重啟不影響上傳 token。

### 產生 Token

Token 的產生需要在 GeoVisio **伺服器端** (Docker Host) 操作，共三個步驟：

#### Step 1: 確認帳號存在

```bash
docker exec geovisio_dev-db-pg-geovisio-1 psql -U gvs -d geovisio \
  -c "SELECT id, name, role FROM accounts;"
```

記下目標帳號的 `id`（例如 `7dbd6e37-0b34-4c7e-847f-0d6924f37ca5`）。

#### Step 2: 在 tokens 表建立記錄

```bash
docker exec geovisio_dev-db-pg-geovisio-1 psql -U gvs -d geovisio \
  -c "INSERT INTO tokens (account_id, description) VALUES ('<ACCOUNT_ID>', 'API upload token') RETURNING id;"
```

記下回傳的 token `id`（例如 `3e13b3d6-921c-4220-8d1a-f05222372717`）。

#### Step 3: 產生 JWT

```bash
docker exec geovisio_dev-api-1 bash -c "python -c \"from geovisio import create_app; app = create_app(); ctx = app.app_context(); ctx.push(); from geovisio.web.tokens import _generate_jwt_token; print(_generate_jwt_token('<TOKEN_ID>'))\""
```

> **注意：** `_generate_jwt_token()` 是 GeoVisio API 容器內部的函數，
> 位於容器內的 `/opt/geovisio/geovisio/web/tokens.py`，
> 不是本專案的程式碼。它使用 `FLASK_SECRET_KEY` 以 HS256 演算法簽發 JWT，
> JWT payload 包含 `{"iss": "geovisio", "sub": "<token_id>"}`。
> 必須透過 `docker exec` 在 API 容器內執行。

產生的 JWT 放入 `.env` 的 `GEOVISIO_API_TOKEN` 即可。

### 驗證 Token

```powershell
Invoke-WebRequest -Uri "http://192.168.61.1:3000/api/users/me" `
  -Headers @{"Authorization"="Bearer <YOUR_JWT_TOKEN>"}
```

回傳 200 並包含帳號資訊即表示 token 有效。

### Token 失效條件

| 情境 | 是否失效 |
|------|----------|
| Keycloak 重啟 | ❌ 不影響 |
| API 容器重啟 | ❌ 不影響 |
| `FLASK_SECRET_KEY` 變更 | ✅ 失效，需重新產生 |
| PostgreSQL 資料遺失 | ✅ 失效，需重新建立 |
| 手動 DELETE revoke token | ✅ 失效 |

---

## 快速開始

### 開始前：驗證設定

```bash
python -m src.config.settings   # 印出目前所有設定值並驗證，有錯誤會列出
```

### 指令總覽

```bash
python -m src.main [--mode {upload,backfill}] [--adapter {tms_csv,standard}] [--dry-run]
```

| 參數 | 預設 | 說明 | 對應設定 |
|------|:----:|------|----------|
| `--mode upload` | ✓ | 上傳照片並寫入屬性，支援續傳 | `PIPELINE_MODE` |
| `--mode backfill` | | 只替**已上傳**的照片補屬性、辨識框、方位角，不上傳照片 | 同上 |
| `--adapter tms_csv` | ✓ | 輸入為交工 CSV | `INPUT_ADAPTER` |
| `--adapter standard` | | 輸入為標準 JSONL／JSON | 同上 |
| `--dry-run` | | 回填預覽，不送出任何修改；**只能搭配 `--mode backfill`**，否則直接報錯 | `BACKFILL_DRY_RUN` |

- 命令列參數優先於 `.env` 與 `config.toml`。`python -m src.main -h` 可查看說明。
- 依預設設定，不帶任何參數等於 `--mode upload --adapter tms_csv`；若 `.env` 或 `config.toml` 改過 `PIPELINE_MODE`、`INPUT_ADAPTER`，以那裡的值為準。

### 常用情境

**上傳交工 CSV（預設）**

```bash
# .env 先設好 CSV_FOLDER_PATH（或 CSV_FILE_PATH）、IMAGE_BASE_PATH、DATABASE_URL
python -m src.main
```

**上傳標準 JSONL**

```bash
python -m src.main --adapter standard
```

- 資料夾模式：`CSV_FOLDER_PATH` 指向放 `.jsonl`／`.json` 的資料夾（變數名稱雖叫 CSV，對標準格式指的是 JSONL）。資料夾掃描不遞迴。
- 單檔模式：改用 `CSV_FILE_PATH`，並把 `CSV_FOLDER_PATH` 留空白（寫成 `CSV_FOLDER_PATH=`，不是移除整行）。
- 兩種輸入格式的欄位規格見 `src/adapters/README.md`，標準格式範例見 `docs/examples/standard_records.jsonl`。
- 兩種格式的照片都放在 `IMAGE_BASE_PATH` 同一層，檔名為 `{KeyName}.jpg`，不支援子資料夾。

**不改 `.env`，臨時覆寫設定**

```powershell
# PowerShell
$env:SPECIFIED_DATES = "2026-07-21"
python -m src.main
Remove-Item Env:SPECIFIED_DATES
```

```bash
# bash
SPECIFIED_DATES=2026-07-21 python -m src.main
```

**執行測試**

```bash
python -m pytest -q
```

目前已知有 4 個既有失敗的測試（`test_semantics_scope_flags` 1 個、`test_standard_upload_and_backfill` 3 個），尚未處理；新增程式碼時以「通過數不減少、不新增失敗」為準。

### 回填模式（只補屬性，不上傳照片）

```bash
# 先預覽（只列出預計變更，不寫入）
python -m src.main --mode backfill --adapter standard --dry-run
# 確認後正式寫入
python -m src.main --mode backfill --adapter standard
```

- 輸入是標準 JSONL（`--adapter standard`）或交工 CSV（`--adapter tms_csv`）。資料夾掃描不遞迴，檔案必須放在同一層。
- 可寫入照片屬性（`keyname`、`speed`、`case_no` 等）、辨識框、方位角；用 `.env` 或環境變數的功能開關決定寫哪些。
- 回填為冪等：重跑只補還沒寫的部分，已寫入的會判定「無需變更」。連線中斷造成的少量失敗，重跑即可補上。
- 正式環境的實際做法與結果：`docs/reports/破損標線辨識框回填評估.md`、`docs/reports/正式環境歷史照片回填報告.md`。

### UploadSet 上傳模式（選用）

```powershell
# PowerShell
$env:USE_UPLOAD_SET_API = "true"
python -m src.main
```

```bash
# bash
USE_UPLOAD_SET_API=true python -m src.main
```

- **預設關閉**，不要寫進 `config.toml`，需要時用環境變數臨時打開。
- 每個序列建 1 個 UploadSet、每張照片 1 次上傳請求。73 張實測請求數 304 次降到 79 次（約 74%），但時間只縮短一成多到近四成。
- **只適合全新序列**。UploadSet 無法補進既有序列：序列已有部分照片在既有序列中時，程式會自動退回舊流程補齊（僅單元測試驗證，未在正式機實測）。
- **有照片失敗時，該序列不會出現**（不呼叫 `complete`），重新執行同一個指令直到沒有失敗為止；中斷後重跑會自動接續同一個 UploadSet。
- 相關設定：`DEFAULT_VISIBILITY`、`RELATIVE_HEADING`、`UPLOAD_SET_POLL_MIN_SECONDS`、`UPLOAD_SET_POLL_SECONDS_PER_PHOTO`（見[功能開關](#功能開關configtoml可用-env-覆蓋)）。
- 與舊流程的完整差異、各情況的處理方式：[docs/guides/上傳邏輯新舊對照.md](docs/guides/上傳邏輯新舊對照.md)。

### 只上傳指定日期

在 `.env` 中設定（或用上面的臨時覆寫）：
```bash
SPECIFIED_DATES=2025-08-29,2025-08-30
```

也可用 `CUTOFF_DATE` 跳過早於某日的資料，優先順序見[日期過濾](#日期過濾env選用)。

### 檢查重複影像

```bash
python -m src.tools.check_duplicates
python -m src.tools.check_duplicates -f "20250829113426796_S9GLCPJ76.jpg"
```

---

## 三種上傳方式與資料格式

本系統有三種上傳方式。**平面照片**有兩種輸入格式（標準 JSONL、交工 CSV），共用同一支程式 `python -m src.main`；**360 全景**用另一支程式 `python -m src.pano`，輸入同為標準 JSONL。

| 項目 | ① 標準平面（`standard`） | ② 交工（`tms_csv`，預設） | ③ 360 全景 |
|---|---|---|---|
| 指令 | `python -m src.main --adapter standard` | `python -m src.main`（或 `--adapter tms_csv`） | `python -m src.pano ...` |
| 輸入檔 | `.jsonl`（每行一筆）或 `.json` 陣列 | `.csv`（自動偵測 UTF-8／CP950） | 標準 JSONL（由 `src/video` 產生） |
| 照片 | `IMAGE_BASE_PATH/{keyname}.jpg` | `IMAGE_BASE_PATH/{KeyName}.jpg` | 2:1 全景 JPG（如 7680×3840，檔內已有 GPS、XMP GPano） |
| 拍攝時間 | `capture_time`（ISO 8601，**必須帶時區**） | 從 `KeyName` 解析，視為台北時間 | `capture_time`（UTC） |
| 切序列 | 優先 `sequence_id`；無則依時間／距離閾值（預設 300 秒／100 公尺） | 依運具閾值（汽車 500 秒／200 公尺；機車 300 秒／20 公尺） | 一律用 `sequence_id`（整段一個序列） |
| 屬性 | `semantics` 任意 key/value | 固定：`speed`、`AIpercentage`、`keyname` | `semantics`（`speed`） |
| 辨識框 | `bbox_norm`、像素框或多邊形 `shape_px` | 僅矩形 `xc, yc, w, h`（YOLO，多列聚合） | `shape_px` 多邊形，整數像素 |
| 方位角 | 可提供 `heading`；缺值可自動計算 | CSV 無此欄，程式依相鄰點計算 | `heading`，以分數格式覆寫（見操作手冊） |
| 預設可見度 | 帳號預設（公開） | 帳號預設（公開） | 公開（`hide_new_sequences = false`） |
| 護欄 | 無 | 無 | 埠白名單、`--confirm-target`、標題前綴、單次 100 張 |
| 資料格式範例 | [standard_records.jsonl](docs/examples/standard_records.jsonl) | [tms_csv_records.csv](docs/examples/tms_csv_records.csv) | [standard_records_360.jsonl](docs/examples/standard_records_360.jsonl) |
| 欄位規格 | [src/adapters/README.md](src/adapters/README.md) 第三節 | 本節「② 交工上傳」 | 同標準 JSONL，另見 [360 操作手冊](docs/guides/360影像上傳操作手冊.md) |

### ① 標準平面上傳（`standard`）

1. 把辨識結果與照片位置整理成標準 JSONL，每行一張照片。必填：`keyname`、`capture_time`、`lon`、`lat`。選填：`heading`、`sequence_id`、`sequence_title`、`transport`、`semantics`、`annotations`。
2. 照片放在 `IMAGE_BASE_PATH` 同一層，檔名 `{keyname}.jpg`。
3. 先預覽再上傳：

```powershell
$env:CSV_FOLDER_PATH = "D:\data\ai_output"   # 變數名叫 CSV_，對標準格式指 .jsonl／.json 資料夾
$env:IMAGE_BASE_PATH = "D:\data\images"
python -m src.main --adapter standard                              # 上傳
python -m src.main --mode backfill --adapter standard --dry-run    # 只預覽補屬性，不寫入
```

4. 單筆範例（一行）：

```json
{"keyname": "IMG_2026_01", "capture_time": "2026-10-22T08:00:00.000Z", "lon": 121.5170, "lat": 25.0478, "heading": 90.0, "sequence_id": "seq_001", "semantics": [{"key": "speed", "value": "35"}], "annotations": [{"bbox_norm": [0.5, 0.5, 0.2, 0.3], "label_key": "detection_label", "label_value": "標線人行道", "confidence": 0.95, "model_name": "YOLOv11/1.0"}]}
```

5. 常見錯誤：時間沒有時區、`keyname` 重複、`lon`／`lat` 超出範圍。完整欄位與限制見 [src/adapters/README.md](src/adapters/README.md)。

### ② 交工上傳（`tms_csv`）

1. 輸入是交工案 CSV，固定 12 欄：

| 欄位 | 說明 |
|---|---|
| `KeyName` | 照片唯一識別碼，格式 `YYYYMMDDHHMMSSMMM_XXXXXXXXX`；前 17 碼是拍攝時間（台北時間），也是照片檔名 |
| `GPSTime` | 可空白；拍攝時間以 `KeyName` 為準 |
| `GPS_X`、`GPS_Y` | WGS84 經度、緯度 |
| `AIpercentage` | AI 信心度；預設不寫入 |
| `xc`、`yc`、`w`、`h`、`label` | YOLO 矩形框（中心點與寬高，0～1）與標籤；同一張照片多個框＝多列相同 `KeyName` |
| `speed` | 車速（寫入照片屬性 `speed`） |
| `url` | 原始影像網址；去重時沒有現成 MD5 才會下載計算 |

2. CSV 檔名（不含副檔名）會成為序列的「子專案」屬性。
3. `VEHICLE_TYPE`（`.env`，`CAR` 或 `MOTORCYCLE`）決定切序列的閾值。方位角不在 CSV，由程式依相鄰點計算。
4. 序列標題格式 `{專案} Date: {日期}; Sequence ID: {編號}`，編號每份 CSV 各自重編，**不保證全域唯一**；續傳靠內容檢查。
5. 指令：

```powershell
$env:CSV_FOLDER_PATH = "D:\data\csv"      # 或改用 CSV_FILE_PATH 指向單一檔
$env:IMAGE_BASE_PATH = "D:\data\images"
python -m src.main
```

6. 範例檔（合成資料；兩列同 `KeyName` 表示一張照片有兩個框）：[docs/examples/tms_csv_records.csv](docs/examples/tms_csv_records.csv)。

### ③ 360 全景上傳

1. 先用 `src/video` 把 Studio 匯出的全景 mp4 ＋ `.insv` 前處理成全景 JPG 與標準 JSONL，再用 `src/pano` 上傳。完整步驟見下一章「360 全景影像」與 [360 操作手冊](docs/guides/360影像上傳操作手冊.md)。
2. 360 的 JSONL 沿用標準欄位，另外：`sequence_id` 與 `sequence_title` 必填（整段共用）、`keyname` 為 `YYYYMMDDHHMMSSMMM_NNNNNNNNN`（前 17 碼為 UTC 擷取時間，後 9 碼為影格序號）、`heading` 取自 GPS 軌跡與方向驗證結果。
3. 單筆範例（一行）：

```json
{"keyname": "20250527025015000_000000001", "capture_time": "2025-05-27T02:50:15.000Z", "lon": 121.50517596, "lat": 25.03345978, "heading": 135.9, "sequence_id": "pano_005_006_20250527", "sequence_title": "全景影像巡檢測試", "semantics": [{"key": "speed", "value": "15"}]}
```

4. 指令（先 `--dry-run`）：

```powershell
$env:PANO_STATE_DIR = "F:\pano_prep\upload_state_專案名"
python -m src.pano --input <JSONL> --images <JPG資料夾> --dry-run --limit 100 --title-prefix "<前綴>"
python -m src.pano --input <JSONL> --images <JPG資料夾> --limit 100 --confirm-target "http://192.168.61.1:3000" --title-prefix "<前綴>"
```

### 如何選

1. 手上是交工 CSV → ②。
2. 手上是 AI 辨識輸出（JSONL）的平面照片 → ①。
3. 手上是 Insta360 全景影片 → ③。**不要**用 `src.main` 上傳 360 照片。
4. 兩種平面格式讀檔後轉成同一種內部結構，上傳邏輯（舊流程或 UploadSet）對兩者行為相同，見 [上傳邏輯新舊對照](docs/guides/上傳邏輯新舊對照.md)。

---

## 360 全景影像

Insta360 X4 拍攝的 360 全景影片，可前處理成全景 JPG 並上傳到 GeoVisio。**平面上傳（`python -m src.main`）與 360 上傳（`python -m src.pano`）是兩支獨立的程式**，輸入同為標準 JSONL；不要用 `src.main` 上傳 360 照片。

```
Studio 匯出全景 mp4 ＋ 原始 .insv
   → src/video 前處理（telemetry → select_frames → extract → geo_align → embed_metadata → convert_detections）
   → 凍結（SHA-256）
   → python -m src.pano 分批上傳（--dry-run 先預覽，--limit 100，--confirm-target，--title-prefix）
   → 驗證、公開或刪除
```

重點：

1. 預設目標是正式機 `:3000`（`allowed_ports = [3000]`），其他埠一律中止；非 dry-run 必須帶 `--confirm-target`（須與設定網址相同）與非空的 `--title-prefix`。
2. 單次最多處理 100 張，可中斷續傳；並發預設 1，上限 2。
3. 新序列預設直接公開（`hide_new_sequences = false`，與平面一致）。照片**未模糊**，公開前請自行確認。
4. 前處理輸出與狀態檔一律放 F 槽；上傳開始後不得重產 JSONL 或 JPG。
5. 其他模式：`--mode annotate|heading|visibility`（補辨識框、修方位角、公開或隱藏序列）。
6. 已完成實測：整段 1276 張上傳並通過逐張驗證（標籤 `V2.17.0`）。

文件（本專案以 `docs/` 內的 Markdown 取代 wiki）：

| 想知道 | 看 |
|--------|----|
| 從 Studio 匯出到上傳、驗證、公開、刪除的完整步驟與已知限制 | [docs/guides/360影像上傳操作手冊.md](docs/guides/360影像上傳操作手冊.md) |
| 前處理 6 個指令與參數 | [src/video/README.md](src/video/README.md) |
| 上傳程式的模式、護欄與 `[pano]` 設定表 | [src/pano/README.md](src/pano/README.md) |
| 流程圖（Mermaid）：系統總覽、平面上傳、輸入格式、360 前處理、360 上傳與護欄、序列可見度 | [docs/diagrams/README.md](docs/diagrams/README.md) |
| 設計決定與實測紀錄（P6、P7、預設值、合併與標籤） | [docs/plans/360影像上傳與影片前處理規劃.md](docs/plans/360影像上傳與影片前處理規劃.md)、[docs/reports/360單張上傳實測報告.md](docs/reports/360單張上傳實測報告.md) |

---

## 設定參數

> 以下預設值皆取自目前的 `config.toml`／`src/config/settings.py`，環境特定值只在 `.env` 設定，可調校參數的預設值集中在 `config.toml`（可用 `.env` 同名變數覆蓋）。

### 核心參數（.env，必填）

| 參數 | 預設值 | 說明 |
|------|--------|------|
| `TMS_GEOVISIO_URL` | - | GeoVisio API 位址 (必填) |
| `CSV_FOLDER_PATH` | - | 輸入 CSV 資料夾路徑，掃描資料夾內所有 `.csv`（優先於 `CSV_FILE_PATH`） |
| `CSV_FILE_PATH` | - | 輸入單一 CSV 檔案路徑（向下相容，`CSV_FOLDER_PATH` 未設定時使用） |
| `IMAGE_BASE_PATH` | - | 影像檔案根目錄 (必填) |
| `DATABASE_URL` | - | PostgreSQL 連線字串 (去重、續傳、資源監控用) |
| `PROJECT_NAME` | DefaultProject | 專案名稱（用於 Collection 標題） |

### 認證參數（.env）

| 參數 | 預設值 | 說明 |
|------|--------|------|
| `ENABLE_AUTH` | false | 啟用 API 認證 |
| `GEOVISIO_API_TOKEN` | - | GeoVisio 內部 JWT token |

### 日期過濾（.env，選用）

| 參數 | 預設值 | 說明 |
|------|--------|------|
| `SPECIFIED_DATES` | (空) | 指定要處理的日期，逗號分隔 (最高優先) |
| `CUTOFF_DATE` | (空) | 截止日期，跳過早於此日期的資料 |

優先順序：`SPECIFIED_DATES` > `CUTOFF_DATE` > 處理所有日期

### 效能參數（config.toml，可用 .env 覆蓋）

| 參數 | 預設值 | 說明 |
|------|--------|------|
| `MAX_CONCURRENT_UPLOADS` | 10 | 最大並發上傳數 |
| `UPLOAD_TIMEOUT` | 60 | 單張圖片上傳超時 (秒) |
| `SEQUENCE_DELAY` | 2 | 序列間延遲 (秒)，Job Queue 安全時自動跳過 |
| `BATCH_DELAY` | 120 | 日期組間 / CSV 檔案間延遲 (秒)，Job Queue 安全時自動跳過 |
| `MAX_POOL_SIZE` | 20 | HTTP 連線池大小（同時也是同主機連線上限） |

### 連線與重試（config.toml，可用 .env 覆蓋）

| 參數 | 預設值 | 說明 |
|------|--------|------|
| `DNS_CACHE_TTL` | 300 | DNS 快取時間 (秒) |
| `CONNECT_TIMEOUT` | 10 | 連線建立超時 (秒) |
| `READ_TIMEOUT` | 60 | 讀取回應超時 (秒) |
| `KEEPALIVE_TIMEOUT` | 30 | Keep-Alive 超時 (秒) |
| `RETRY_ATTEMPTS` | 3 | 最大重試次數（僅網路類錯誤會重試，程式邏輯錯誤不重試） |
| `RETRY_MIN_WAIT` | 1 | 重試最小等待時間 (秒，指數退避) |
| `RETRY_MAX_WAIT` | 30 | 重試最大等待時間 (秒，指數退避上限) |

### 批次處理

根據序列大小自動選擇策略（`Settings.BATCH_TIERS`）：

| 分類 | 張數 | 批次大小 | 批次延遲 | 並發數 |
|------|------|----------|----------|--------|
| 小型 | < 500 | 100 | 5s | 5 |
| 中型 | 500-2000 | 50 | 10s | 3 |
| 大型 | > 2000 | 30 | 15s | 2 |

### 資源監控（config.toml，可用 .env 覆蓋）

| 參數 | 預設值 | 說明 |
|------|--------|------|
| `JOB_QUEUE_SAFE_THRESHOLD` | 200 | Job Queue 安全閾值 |
| `JOB_QUEUE_WARNING_THRESHOLD` | 1000 | Job Queue 警告閾值 |
| `RESOURCE_CHECK_INTERVAL` | 60 | `wait_for_resources` 輪詢間隔 (秒) |
| `RESOURCE_QUEUE_CACHE_TTL` | 5 | Job Queue 查詢結果快取秒數，避免序列開頭連續呼叫重複查 DB |

### 去重設定（config.toml，可用 .env 覆蓋）

| 參數 | 預設值 | 說明 |
|------|--------|------|
| `DEDUP_MAX_CACHE_SIZE` | 100000 | KeyName/MD5 LRU 快取上限 |
| `DEDUP_FAILURE_BEHAVIOR` | continue | 去重檢查失敗時的行為：`continue`（繼續上傳）或 `skip`（保守跳過） |

> 啟動時預載入的 KeyName 快取數量固定為 `DEDUP_MAX_CACHE_SIZE` 的一半，不需另外設定。

### 功能開關（config.toml，可用 .env 覆蓋）

| 參數 | 預設值 | 說明 |
|------|--------|------|
| `ENABLE_DEDUPLICATION` | true | 啟用去重檢查 |
| `ENABLE_MD5_CHECK` | true | 啟用 MD5 檢查（關閉可加快速度） |
| `ENABLE_RESOURCE_MONITOR` | true | 啟用資源監控 |
| `VEHICLE_TYPE` | CAR | 車輛類型 (CAR / MOTORCYCLE，`.env` 設定) |
| `ENABLE_SEMANTICS_UPLOAD` | true | 寫入序列與照片層級 Semantics（`speed`、`ai_percentage` 等） |
| `ENABLE_COLLECTION_SEMANTICS_UPLOAD` | true | 上一項開啟時，是否也寫入序列層級屬性（專案、運具、拍攝日期等） |
| `ENABLE_KEYNAME_SEMANTIC` | true | 照片屬性是否帶 `keyname` 標籤。回填既有照片、不想多寫標籤時關閉 |
| `ENABLE_AI_PERCENTAGE_SEMANTIC` | true | 照片屬性是否帶 `ai_percentage`（辨識信心度）。這批資料先不寫時關閉 |
| `ENABLE_ANNOTATIONS_UPLOAD` | true | 寫入物件辨識外框與標註（Annotations） |
| `ENABLE_HEADING_CALCULATION` | true | 由前後 GPS 座標計算車頭方位角 |
| `OVERWRITE_EXISTING_SEMANTICS` | true | 更新既有屬性時，同 key 有不同舊值就先刪舊值再加新值 |
| `OVERWRITE_EXISTING_ANNOTATIONS` | true | 更新既有照片時，舊外框已不在新結果中就清除並更新 |
| `BACKFILL_DRY_RUN` | false | 回填預覽（等同 `--dry-run`），不送出任何修改 |

> 實際預設值以 `config.toml` 為準；`.env` 目前可能覆寫其中幾項（例如辨識框與 AI 信心度），用 `python -m src.config.settings` 確認生效值。

### UploadSet 模式（config.toml，可用 .env 覆蓋）

| 參數 | 預設值 | 說明 |
|------|--------|------|
| `USE_UPLOAD_SET_API` | false | 是否走 UploadSet 一階段上傳。預設關閉，用法見[快速開始](#uploadset-上傳模式選用) |
| `DEFAULT_VISIBILITY` | anyone | 可見度：`anyone`／`logged-only`／`owner-only`。照片本身的可見度另算，實測 `owner-only` 時照片仍是 `anyone` |
| `RELATIVE_HEADING` | 0.0 | 車頭與相機相對角度偏移（度）；0 表示由伺服器依軌跡計算方位角 |
| `UPLOAD_SET_POLL_MIN_SECONDS` | 600 | 等伺服器處理完 UploadSet 的最短上限（秒） |
| `UPLOAD_SET_POLL_SECONDS_PER_PHOTO` | 2.0 | 每張照片額外加算的等待秒數；實際上限為 `max(最短上限, 張數 × 此值)` |

### Docker 監控

監控主機自動採用 `TMS_GEOVISIO_URL` 的主機位址（假設 GeoVisio API 與 Docker 監控主機同一台），不需要另外設定監控主機 IP。

| 參數 | 預設值 | 說明 |
|------|--------|------|
| `DOCKER_CONTAINER_NAME` | geovisio_dev-api-1 | 目標容器名稱（config.toml，可用 .env 覆蓋） |
| `MONITOR_INTERVAL` | 300 | 監控回報頻率 (秒，config.toml，可用 .env 覆蓋) |
| `MONITOR_MEM_THRESHOLD_MB` | 3072 | 記憶體告警門檻 (MB，config.toml，可用 .env 覆蓋) |
| `DISCORD_BOT_TOKEN` | - | Discord 通知 Bot Token (.env，選用) |
| `DISCORD_CHANNEL_ID` | - | Discord 通知頻道 ID (.env，選用) |

---

## 模組說明

### API 層 (`src/api/`)

**GeoVisioAPIClient** — API 請求與認證封裝

- 使用靜態 GeoVisio JWT token 認證（Bearer token）
- 401 回應時自動重試
- 統一的請求/回應處理
- 主要方法：`create_collection()`、`get_all_collections()`、`get_collection_items()`、`get_uploaded_keynames()`、`find_collection_by_sequence()`

**ImageUploader** — 影像上傳管理

- 流式上傳（不預載入記憶體）
- 指數退避重試（tenacity）
- 去重檢查整合
- 批次處理與並發控制

### 設定層 (`src/config/`)

**Settings** — 集中管理所有環境變數

- 所有模組統一從此處讀取設定
- `get_auth_config()` 回傳認證配置（靜態 token）
- `get_batch_config()` 根據序列大小回傳批次策略
- `validate()` 驗證必要設定

### 資料前處理 (`src/preprocessing/`)

**GPSDataPreprocessor** — GPS 資料前處理

- 從 KeyName 解析 GPS 時間戳
- 計算相鄰影像的時間差和距離差
- 根據閾值自動分割序列（CAR: 500s/200m, MOTORCYCLE: 300s/20m）
- 支援 TWD97 ↔ WGS84 座標轉換

### 報告與追蹤 (`src/reporting/`)

**FailureTracker** — 失敗追蹤與報告

### 效能優化 (`src/optimization/`)

**DuplicateChecker** — 雙重去重檢查

- KeyName 快速檢查 + MD5 精確檢查
- LRU 快取機制
- 支援本地檔案和 URL 來源

**ResourceMonitor** — 基於 Job Queue 的動態調速

- 動態調整 batch size 和延遲
- Job Queue 積壓過多時自動減速
- 等待資源恢復機制

### 流程管理 (`src/upload_pipeline.py`)

**GeoVisioUploadPipeline** — 主流程控制器

- 模組初始化與資源管理（aiohttp Session 生命週期）
- CSV 前處理與日期分組
- 續傳邏輯判斷
- 統一的錯誤處理與清理

---

## 工具程式

### check_duplicates.py

```bash
# 完整檢查並產生報告
python -m src.tools.check_duplicates

# 查詢特定檔名
python -m src.tools.check_duplicates -f "20250829113426796_S9GLCPJ76.jpg"

# 指定輸出目錄
python -m src.tools.check_duplicates -o ./reports
```

輸出報告位於 `output/duplicate_reports/`：
- `{timestamp}_keyname_duplicates.csv`
- `{timestamp}_md5_duplicates.csv`
- `{timestamp}_keyname_md5_mismatch.csv`

### delete_all_duplicates.py

刪除重複報告 CSV 中出現的**所有 Collection（整個序列）**。務必先用 `--dry-run` 預覽。`--db-url` 可指定資料庫連線字串。

```bash
# 預覽模式
python -m src.tools.delete_all_duplicates -i keyname_duplicates.csv --dry-run

# 執行刪除 (需輸入 YES 確認)
python -m src.tools.delete_all_duplicates -i keyname_duplicates.csv
```

### broken_marking_to_standard.py

把破損標線辨識結果（匯出 JSON）轉成標準 JSONL，供回填辨識框使用。連線強制唯讀，資料庫位址必須用 `--database-url` 明確指定，**不會讀 `.env`**。完整說明見 `docs/reports/破損標線辨識框回填評估.md`。

```bash
python -m src.tools.broken_marking_to_standard \
    --input <辨識結果匯出檔>.json \
    --output data/broken_marking_final.jsonl \
    --database-url postgresql://gvs:密碼@主機:5446/geovisio
```

| 參數 | 說明 |
|------|------|
| `--input`、`--output` | 必填。輸入為匯出的 JSON（最外層為陣列），輸出為標準 JSONL |
| `--database-url` | 必填。GeoVisio 資料庫位址（唯讀查詢序列） |
| `--report` | 處理報告 JSON，預設為輸出檔名加 `.report.json` |
| `--model-name` | 預設模型名稱（預設 `TMS_TrafficLine_Broken`）；指定空字串則辨識框不帶模型溯源欄位 |
| `--model-override 類別=模型` | 依類別覆蓋模型，可重複指定（預設 `交通桿` → `TMS_RoadAssets`） |
| `--default-condition` | 沒有括號後綴的類別（標線）的破損狀態，預設「破損」；空字串則不寫 |
| `--case-level {photo,annotation,both}` | 案號寫在哪一層，預設 `photo` |
| `--short-case-year` | 短碼案號（1～99）所屬年份，預設 2025 |
| `--exclude-case 案號`／`--no-exclude-case` | 排除指定案號的列（預設排除 2026000，可重複指定）／不排除任何案號 |
| `--no-facility-id` | 辨識框不寫 `facility_id`（預設會寫） |
| `--fill-missing-heading` | 只替資料庫中方位角為空的照片補 `heading`（需 `--database-url`） |

### fill_missing_heading.py

找出資料庫中 `heading` 為空的照片，用同序列相鄰照片的相機位置推算，輸出標準 JSONL 與備份清單（唯讀）。算不出來的維持空值，不補 0。寫入步驟與回填設定見檔案開頭說明。

```bash
python -m src.tools.fill_missing_heading \
    --database-url postgresql://gvs:密碼@主機:5446/geovisio \
    --output data/heading_fill_in/heading_fill.jsonl \
    --backup data/heading_fill/backup_null_before.json
```

### scripts/（實驗與對帳用，會對正式機寫入，使用前先讀文件）

`scripts/` 是 2026-10-30 UploadSet 正式機實驗留下的工具，**不是日常工具**。它們都有護欄（目標不是 `:3000` 會拒絕、刪除只允許動指定的實驗照片組），但仍會對正式環境寫入。使用前請先讀 `docs/reports/UploadSet正式機實驗報告.md` 與 `docs/gemini-handoff/2026-10-30-geovisio-p3-uploadset-experiments-a-c.md`。

| 指令 | 作用 |
|------|------|
| `python -m scripts.p3_tools counts` | 唯讀：`pictures`、`sequences`、`upload_sets`、`annotations` 筆數 |
| `python -m scripts.p3_tools find-seq` | 唯讀：實驗照片所在的序列 |
| `python -m scripts.p3_tools backup <序列ID>` | 唯讀：備份序列與附屬表到 `data/p3_backup_seq_*.json` |
| `python -m scripts.p3_tools delete-seq <序列ID>` | 以 API 刪除序列；序列內有非實驗照片就拒絕 |
| `python -m scripts.p3_tools verify <備份檔>` | 唯讀：還原後比對 `heading`、semantics、辨識框、可見度 |
| `python -m scripts.p3_count_legacy` | 包裝 `src.main`，統計對 GeoVisio 發出的 HTTP 請求數與時間 |
| `python -m scripts.p3_uploadset_experiment run\|cleanup\|status\|b-partial\|b-resume` | UploadSet 實驗腳本 |

---

## 上傳流程

### 整體流程

以下是預設的舊流程（Collection + Items）。選用的 UploadSet 模式流程不同（每序列 1 個 UploadSet、每張照片 1 次請求、最後 `complete`），見 [docs/guides/上傳邏輯新舊對照.md](docs/guides/上傳邏輯新舊對照.md)。

```
main.py
  │
  ├── 驗證環境變數 (Settings.validate)
  ├── 啟動背景 Docker 監控 (HawserDockerMonitor)
  │
  └── GeoVisioUploadPipeline.run()
        │
        ├── 初始化 aiohttp Session & API Client (含 JWT token)
        ├── CSV 編碼轉換 & GPS 資料前處理 & 序列分割
        ├── 按日期分組
        │
        ├── 日期迴圈 ─────────────────────────────────────┐
        │   ├── 日期過濾 (SPECIFIED_DATES / CUTOFF_DATE)   │
        │   ├── 按 group_id 分組序列                       │
        │   │                                              │
        │   └── 序列迴圈 ─────────────────────────┐        │
        │       ├── 去重檢查 (KeyName / MD5)       │        │
        │       ├── 搜尋既有 Collection (續傳)     │        │
        │       ├── 建立或使用既有 Collection       │        │
        │       ├── 批次上傳影像 (並發控制)         │        │
        │       └── 資源監控 & 動態調速            │        │
        │       ───────────────────────────────────┘        │
        ────────────────────────────────────────────────────┘
        │
        ├── 產生處理報告 (logs/)
        └── 清理資源 (關閉 Session)
```

### 續傳邏輯

```
開始處理序列
    │
    ▼
檢查第一張 KeyName 是否存在（本地資料庫）
    │
    ├── 不存在 → 建立新 Collection → 上傳全部
    │
    └── 存在 → 搜尋既有 Collection（API）
                  │
                  ├── 找到 → 比對已上傳數量
                  │            │
                  │            ├── 已完成 → 跳過
                  │            └── 未完成 → 續傳（只上傳剩餘部分）
                  │
                  └── 未找到 → 建立新 Collection → 上傳全部
```

---

## GeoVisio 伺服器端部署備註

### 網路架構

```
上傳腳本（開發機）
    │
    ├── HTTP → 192.168.61.1:3000  (GeoVisio 2.16.0 api-gunicorn，強制認證，上傳目標)
    └── TCP  → 192.168.61.1:5446  (PostgreSQL，去重與回填查詢)

192.168.61.1 (Docker Host，D:\geovisio_dev)
    ├── api-gunicorn   (host port 3000，上傳用)
    ├── ssl-api        (host port 5000，不是上傳目標)
    ├── PostgreSQL     (host port 5446)
    └── Keycloak       (僅瀏覽器登入用，目前沒人使用)
    ※ 正式機沒有 background-worker 容器，圖片由 api-gunicorn 處理
    ※ 容器實際名稱以 `docker ps` 為準；下方指令中的 `geovisio_dev-api-1`、`geovisio_dev-db-pg-geovisio-1` 是測試環境與舊文件的名稱，在正式機請改成實際名稱
    ※ 外層 Nginx 由網管管理，不在本專案範圍
```

### Token 管理速查

```bash
# 查看帳號
docker exec geovisio_dev-db-pg-geovisio-1 psql -U gvs -d geovisio \
  -c "SELECT id, name, role FROM accounts;"

# 查看 tokens
docker exec geovisio_dev-db-pg-geovisio-1 psql -U gvs -d geovisio \
  -c "SELECT t.id, t.description, t.account_id FROM tokens t;"

# 建立新 token
docker exec geovisio_dev-db-pg-geovisio-1 psql -U gvs -d geovisio \
  -c "INSERT INTO tokens (account_id, description) VALUES ('<ACCOUNT_ID>', 'description') RETURNING id;"

# 產生 JWT
docker exec geovisio_dev-api-1 bash -c "python -c \"from geovisio import create_app; app = create_app(); ctx = app.app_context(); ctx.push(); from geovisio.web.tokens import _generate_jwt_token; print(_generate_jwt_token('<TOKEN_ID>'))\""

# 撤銷 token
docker exec geovisio_dev-db-pg-geovisio-1 psql -U gvs -d geovisio \
  -c "DELETE FROM tokens WHERE id = '<TOKEN_ID>';"
```

---

## 常見問題

### Q: Token 失效怎麼辦？

重新產生一個。參考 [產生 Token](#產生-token) 章節，用 psql 建立新 token 記錄，再用 `_generate_jwt_token()` 產生 JWT，更新 `.env` 中的 `GEOVISIO_API_TOKEN`。

### Q: 為什麼不用 Keycloak OAuth token？

GeoVisio API 的 Bearer token 驗證只支援自己產生的 HS256 JWT token。Keycloak 發的是 RS256 token，API 嘗試用 `FLASK_SECRET_KEY` 解碼時會報 `PEM MalformedFraming` 錯誤。Keycloak 僅用於瀏覽器 OAuth 登入流程。

### Q: 如何處理上傳中斷？

程式支援自動續傳。重新執行時會：
1. 檢查本地資料庫中已存在的 KeyName
2. 透過 API 搜尋對應的 Collection
3. 比對已上傳數量，只上傳未完成的部分

### Q: 開啟 UploadSet 模式後，有些序列在地圖上看不到？

UploadSet 模式下，序列內只要有照片重試後仍上傳失敗，程式就**不會**呼叫 `complete`，該序列在重跑成功前不會出現（舊流程則是先出現部分照片）。重新執行同一個指令，程式會自動找回未完成的 UploadSet，只補傳缺的照片。已知約 0.2% 的請求會 `Server disconnected`，所以大批次後請重跑到日誌沒有失敗為止。

### Q: 該用哪一種輸入格式？

- 交工案的 CSV：用預設的 `tms_csv`。
- 其他 AI 辨識輸出或自行產生的資料：用 `standard`（JSONL）。可自訂序列、屬性、辨識框與模型名稱，時間必須帶時區。

兩者的欄位差異與序列分組規則見 [docs/guides/上傳邏輯新舊對照.md](docs/guides/上傳邏輯新舊對照.md) 第四節與 `src/adapters/README.md`。

### Q: 如何只上傳特定日期？

在 `.env` 中設定：
```bash
SPECIFIED_DATES=2025-08-29,2025-08-30,2025-09-01
```

### Q: 如何調整上傳速度？

調整以下參數：
- 增加 `MAX_CONCURRENT_UPLOADS`（建議 5-20）
- 減少 `SEQUENCE_DELAY` 和 `BATCH_DELAY`
- 增加 `BATCH_SIZE_*` 參數

速度模式參考：

| 模式 | 並發數 | 日期延遲 | 序列延遲 |
|------|--------|----------|----------|
| 保守 | 3 | 300s | 5s |
| 一般 | 10 | 60s | 2s |
| 高速 | 20 | 30s | 1s |

### Q: 去重檢查失敗怎麼辦？

設定 `DEDUP_FAILURE_BEHAVIOR`：
- `continue`（預設）— 繼續上傳
- `skip` — 跳過該影像

### Q: 輸出的報告在哪裡？

| 報告 | 路徑 |
|------|------|
| 處理結果 | `logs/{timestamp}_processing_results.csv` |
| 失敗報告 | `logs/{timestamp}_upload_failures.csv` |
| 重複檢查 | `output/duplicate_reports/` |

---

## 文件

完整索引見 [docs/README.md](docs/README.md)。常用的幾份：

| 想知道 | 看 |
|--------|----|
| 舊流程與 UploadSet 的差異、各種情況怎麼處理、兩種輸入格式的區別 | [docs/guides/上傳邏輯新舊對照.md](docs/guides/上傳邏輯新舊對照.md) |
| 舊流程每一步做什麼、設定開關、使用方式 | [docs/guides/上傳流程說明.md](docs/guides/上傳流程說明.md) |
| 兩種輸入格式的欄位規格 | [src/adapters/README.md](src/adapters/README.md) |
| 各種上傳流程的流程圖與說明 | [docs/diagrams/README.md](docs/diagrams/README.md) |
| 360 全景影像從匯出到上傳的完整操作 | [docs/guides/360影像上傳操作手冊.md](docs/guides/360影像上傳操作手冊.md) |
| 某次正式機作業（升級、上傳、回填、實驗）的結果 | [docs/reports/](docs/reports/) |
| 專案狀態與開發規範（給 Claude Code 與開發者） | [CLAUDE.md](CLAUDE.md) |

---

## 授權

內部使用

## 維護者

TMS 開發團隊
