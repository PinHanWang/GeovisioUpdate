# 360 全景上傳模組 (`src/pano/`)

> [!CAUTION]
> **安全警語：本程式在 P6（測試環境驗證）之前只能使用 `--dry-run`。任何真實上傳均須取得 Peter 明確同意，並嚴格遵守目標伺服器與防呆護欄規範，絕不對正式機（port 3000 / 5000 / 5001 / 5446）寫入。**

## 用途

讀取前處理模組（`src/video/`）產出的標準公定格式 `records.jsonl` 與帶 EXIF／XMP-GPano 的 2:1 全景 JPG，將 360 影像上傳至 GeoVisio（Collection ＋ Items 舊流程），並記錄本機續傳狀態檔與寫入照片語意標籤。

## 與平面上傳程式（`src/main.py`）的差異

| 項目 | 平面上傳 (`src/main.py`) | 360 上傳 (`src/pano/`) |
|---|---|---|
| **獨立性** | 維持既有平面管線 | 獨立入口，不修改、不匯入也不呼叫 `ImageUploader` |
| **去重與續傳** | `DuplicateChecker`（PostgreSQL + 台北時間 naive 比對） | 本機續傳狀態檔（`pano_upload_state.jsonl`）＋ 伺服器 HTTP 409（360 `keyname` 為 UTC，不重用 `DuplicateChecker`） |
| **影像尺寸與比例** | 允許回退 `1920×1080` | 以純標準庫 `jpeg_size.py` 讀取實際 JPEG SOF 寬高並強制檢查 2:1 |
| **全景表單欄位** | 不送 `GPano` | 可由 `[pano] send_gpano_overrides` 切換送出 `override_Xmp.GPano.*` |
| **辨識框 (annotations)** | 支援上傳與回填 | 本階段不處理（遇 annotations 僅記警告忽略） |
| **上傳流程** | 支援 legacy 與 UploadSet | 僅使用 Collection ＋ Items 舊流程（不使用 UploadSet） |

## 命令列用法

```powershell
# 預覽模式（絕不連線、不建立 ClientSession 與 GeoVisioAPIClient、不需要目標 URL 與 token）
.\.venv\Scripts\python.exe -m src.pano `
  --input "F:\pano_prep\pano_out\records.jsonl" `
  --images "F:\pano_prep\pano_out" `
  --dry-run `
  --limit 3
```

參數說明：
- `--input`（必填）：標準格式 `records.jsonl` 路徑。
- `--images`（必填）：360 全景 `.jpg` 所在資料夾。
  - **註**：呼叫 `StandardSchemaAdapter().load_batches(Path)` 前，`src.pano` 會在程式執行期暫時將 `Settings.IMAGE_BASE_PATH` 設為 `--images`（執行完畢還原），不需修改 `.env`。
- `--dry-run`：預覽目標 URL、前綴後標題、護欄狀態、前 3 張完整表單欄位與實際尺寸 2:1 檢查，不發出任何網路請求。
- `--limit N`：限制本次最多處理張數（不可超過上限 20）。
- `--confirm-target <URL>`：非 dry-run 必填，必須與 `Settings.TMS_GEOVISIO_URL`（去掉尾端 `/`）完全相符。
- `--title-prefix <字串>`：覆蓋序列標題前綴（非 dry-run 不可為空字串）。
- `--concurrency N`：覆蓋上傳並發數（僅允許 `1` 或 `2`）。

## 防呆護欄（fail-closed，無繞過旗標）

非 dry-run 執行於建立任何連線前強制依序檢查以下護欄，任一不符立即中止：

1. **埠白名單（第一層，fail-closed）**：`[pano] allowed_ports = [13000]`。目標 URL 不可為空、須為 `http`/`https`、須含主機名稱、**必須明確指定合法整數埠號**且位於白名單內。無埠號（`http://host`、`https://host`）或解析失敗（`http://host:abc`）一律中止。檢查通過後回傳去尾端 `/` 的已驗證 `base_url`，後續所有請求皆使用該回傳值。
2. **禁用埠黑名單（第二層）**：`[pano] blocked_ports = [3000, 5000, 5001, 5446]`。即使誤列入白名單仍一律中止。
3. **目標確認**：非 dry-run 必須傳 `--confirm-target <URL>` 且與已驗證 `base_url` 完全相同。
4. **標題前綴**：非 dry-run 時前綴不可為空字串（預設 `__test_360_`）。
5. **張數上限**：預設且硬上限為 `20` 張，超過必須以 `--limit N`（`1 <= N <= 20`）限制。
6. **並發上限**：預設 `1`，硬上限 `2`。
7. **狀態檔路徑安全**：`PANO_STATE_DIR` 不可為空，且不得位於 D 槽或專案 repo 內。
8. **不洩漏機密**：輸出與日誌絕不印出 token 或 `.env` 內容；`GeoVisioAPIClient` 建構時強制傳入 `dry_run=False`，`create_collection` 回 `None` 視為致命錯誤。

## 續傳狀態檔

於 `Settings.PANO_STATE_DIR`（例如 `F:\pano_prep\upload_state`）寫入 `pano_upload_state.jsonl`，每成功上傳一張即追加一行 JSON：

```json
{"keyname": "20250527025015000_000000001", "collection_id": "...", "picture_id": "...", "uploaded_at": "2026-12-09T08:00:00.000Z", "sequence_id": "pano_20250527_105015"}
```

重跑時：
- 狀態檔內已存在的 `keyname` 直接跳過，不重複上傳。
- 相同 `sequence_id` 沿用已記錄的 `collection_id`，不重建序列。

## `[pano]` 設定表

| `Settings` 屬性 | `config.toml` / 來源 | 預設值 | 說明 |
|---|---|---|---|
| `PANO_STATE_DIR` | `.env`（環境特定值） | `""` | 續傳狀態檔資料夾（範例 `F:\pano_prep\upload_state`） |
| `PANO_TITLE_PREFIX` | `pano.title_prefix` | `"__test_360_"` | 序列標題前綴 |
| `PANO_MAX_CONCURRENT` | `pano.max_concurrent` | `1` | 上傳並發數（硬上限 `2`） |
| `PANO_MAX_PICTURES_PER_RUN` | `pano.max_pictures_per_run` | `20` | 單次張數上限（硬上限 `20`） |
| `PANO_ALLOWED_PORTS` | `pano.allowed_ports` | `(13000,)` | 允許目標埠白名單（無 env 覆蓋） |
| `PANO_BLOCKED_PORTS` | `pano.blocked_ports` | `(3000, 5000, 5001, 5446)` | 禁用目標埠黑名單（無 env 覆蓋） |
| `PANO_SEND_GPANO_OVERRIDES` | `pano.send_gpano_overrides` | `True` | 表單是否附送 `override_Xmp.GPano.*` |
| `PANO_IS_BLURRED` | `pano.is_blurred` | `True` | 表單 `isBlurred`（暫定值） |
