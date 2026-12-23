# 360 全景上傳模組 (`src/pano/`)

> [!CAUTION]
> **安全警語：正式機（`:3000`）為日常上傳目標（測試環境 `:13000` 已不存在），執行非 `--dry-run` 上傳仍須明確傳入 `--confirm-target` 並通過全部防呆護欄；禁用埠（`5000` / `5001` / `5446`）、無埠號網址與受保護序列清單仍一律阻擋。**

## 用途

讀取前處理模組（`src/video/`）產出的標準公定格式 `records.jsonl` 與帶 EXIF／XMP-GPano 的 2:1 全景 JPG，將 360 影像上傳至 GeoVisio（Collection ＋ Items 舊流程），並記錄本機續傳狀態檔與寫入照片語意標籤。

## 與平面上傳程式（`src/main.py`）的差異

| 項目 | 平面上傳 (`src/main.py`) | 360 上傳 (`src/pano/`) |
|---|---|---|
| **獨立性** | 維持既有平面管線 | 獨立入口，不修改、不匯入也不呼叫 `ImageUploader` |
| **去重與續傳** | `DuplicateChecker`（PostgreSQL + 台北時間 naive 比對） | 本機續傳狀態檔（`pano_upload_state.jsonl`）＋ 伺服器 HTTP 409（360 `keyname` 為 UTC，不重用 `DuplicateChecker`） |
| **影像尺寸與比例** | 允許回退 `1920×1080` | 以純標準庫 `jpeg_size.py` 讀取實際 JPEG SOF 寬高並強制檢查 2:1 |
| **全景表單欄位** | 不送 `GPano` | 預設不送 `GPano` 覆寫（`send_gpano_overrides=false`）；方位角覆寫預設開啟（`send_heading_override=true`），送 EXIF Rational 分數字串 `<整數>/10` 搭配 `GPSImgDirectionRef=T` |
| **上傳前檢查** | 無 | 批次非同步 `exiftool -json -n` 檢查 GPS、拍攝時間、XMP `GPano`（與實際尺寸一致）及方向，於 `create_collection` 前執行，任一缺失即拒絕上傳 |
| **辨識框 (annotations)** | 支援上傳與回填 | 上傳並 `ready` 後寫入（`[pano] write_annotations` 預設 `true`，單張上限 `max_annotations_per_picture=100`）；單框失敗不中止整張 |
| **上傳流程** | 支援 legacy 與 UploadSet | 僅使用 Collection ＋ Items 舊流程（不使用 UploadSet） |
| **照片傳送方式** | 檔案物件串流 | 預設以記憶體 bytes 送出（單張上限 50 MB），遇連線層錯誤重試時於 bytes 與檔案串流（stream）間輪流切換；原因與 P7 實測見 `docs/gemini-handoff/2026-12-10-360-pano-batch7-upload-body-from-memory.md` 與 `docs/gemini-handoff/2026-12-10-360-pano-batch8-upload-method-fallback.md`（兩份已於 2026-12-23 移除，可從 git 歷史取得） |

## 命令列用法

```powershell
# 預覽模式（絕不連線、不建立 ClientSession 與 GeoVisioAPIClient、不需要目標 URL 與 token）
.\.venv\Scripts\python.exe -m src.pano `
  --input "F:\pano_prep\pano_out\records.jsonl" `
  --images "F:\pano_prep\pano_out" `
  --dry-run `
  --limit 3
# 預覽模式（含辨識框的 JSONL，絕不連線）
.\.venv\Scripts\python.exe -m src.pano `
  --input "F:\pano_prep\ann_test\pano_out\records_annotated.jsonl" `
  --images "F:\pano_prep\ann_test\pano_out" `
  --dry-run `
  --limit 3

# 後補模式預覽（annotate / heading / visibility，絕不連線、不需 --images）
$env:PANO_STATE_DIR = "F:\pano_prep\upload_state"
.\.venv\Scripts\python.exe -m src.pano --mode annotate --input "F:\pano_prep\p6b\records.jsonl" --dry-run
.\.venv\Scripts\python.exe -m src.pano --mode heading --input "F:\pano_prep\p6b\records.jsonl" --dry-run
.\.venv\Scripts\python.exe -m src.pano --mode visibility --visible false --input "F:\pano_prep\p6b\records.jsonl" --dry-run
```

參數說明：
- `--mode {upload,annotate,heading,visibility}`：執行模式，預設 `upload`。
  - `upload`：標準 360 上傳流程（必填 `--images`）。
  - `annotate`：照片已在伺服器上，事後以冪等方式補寫辨識框（不重傳照片；遇 `ItemNotReadyError` 先以 `wait_item_ready` 輪詢）。
  - `heading`：修復工具，讀回伺服器 `view:azimuth` 並以圓周差（預設容差 `1.0°`）比對，超差才送 `PATCH heading`（不重傳照片）。
  - `visibility`：設定序列可見度（必填 `--visible true|false`，body 一律以字串送出並 `GET` 確認；`--visible true` 公開序列必須同時帶 `--confirm-publish`）。
- `--input`（必填）：標準格式 `records.jsonl`（或含辨識框的 `records_annotated.jsonl`）路徑。
- `--images`（`upload` 必填、後補模式選填）：360 全景 `.jpg` 所在資料夾。
  - **註**：呼叫 `StandardSchemaAdapter().load_batches(Path)` 前，`src.pano` 會在程式執行期暫時將 `Settings.IMAGE_BASE_PATH` 設為 `--images`（執行完畢還原），不需修改 `.env`。
- `--collection-id <UUID>`（選填）：後補模式於狀態檔找不到照片或序列時使用之備援序列 ID（仍須通過完整預期標題比對）。
- `--visible {true,false}` 與 `--confirm-publish`：`--mode visibility` 專用；公開序列（`--visible true`）未帶 `--confirm-publish` 一律中止。
- `--dry-run`：預覽目標 URL、前綴後完整標題、護欄狀態、前 3 張完整表單欄位、實際尺寸 2:1 檢查、上傳前中繼資料（EXIF／XMP `GPano`）檢查結果、辨識框或後補動作預覽，不建立 `ClientSession` 亦不發出任何網路請求。
- **非 `upload` 模式序列與照片保護（fail-closed）**：寫入任何資料前，自組 `GET /api/collections/{cid}` 驗證伺服器標題必須與「完整預期標題（`--title-prefix`＋`sequence_title` 或預設 `batch.title`）」完全相等（不接受僅前綴相符），否則整批中止；寫入單張照片前亦驗證照片 `keyname` 語意與 JSONL 一致，不符即略過。
- `--limit N`：限制本次最多處理（尚未完成）張數（不可超過單次上限 100；重複執行會自動跳過已完成記錄往後推進）。
- `--confirm-target <URL>`：非 dry-run 必填，必須與 `Settings.TMS_GEOVISIO_URL`（去掉尾端 `/`）完全相符。
- `--title-prefix <字串>`：覆蓋序列標題前綴（非 dry-run 不可為空字串）。
- `--concurrency N`：覆蓋上傳並發數（僅允許 `1` 或 `2`）。

## 防呆護欄（fail-closed，無繞過旗標）

非 dry-run 執行於建立任何連線前強制依序檢查以下護欄，任一不符立即中止：

1. **埠白名單（第一層，fail-closed）**：`[pano] allowed_ports = [3000]`（正式機為日常目標，舊測試環境 `:13000` 已不存在）。目標 URL 不可為空、須為 `http`/`https`、須含主機名稱、**必須明確指定合法整數埠號**且位於白名單內。無埠號（`http://host`、`https://host`）或解析失敗（`http://host:abc`）一律中止。檢查通過後回傳去尾端 `/` 的已驗證 `base_url`，後續所有請求皆使用該回傳值。
2. **禁用埠黑名單（第二層）**：`[pano] blocked_ports = [5000, 5001, 5446]`。即使誤列入白名單仍一律中止。
3. **目標確認**：非 dry-run 必須傳 `--confirm-target <URL>` 且與已驗證 `base_url` 完全相同。
4. **標題前綴**：非 dry-run 時前綴不可為空字串（預設 `__test_360_`）。
5. **張數上限**：預設且硬上限為 `100` 張（以待處理張數計），超過必須以 `--limit N`（`1 <= N <= 100`）限制。
6. **並發上限**：預設 `1`，硬上限 `2`。
7. **狀態檔路徑安全**：`PANO_STATE_DIR` 不可為空，且不得位於 D 槽或專案 repo 內。
8. **受保護永久公開序列清單（fail-closed，無覆蓋旗標）**：`[pano] protected_collection_ids` 預設保護已永久公開的序列（`a581d3fe…`、`f5b47c7f…`）；任何模式（`upload`、`annotate`、`heading`、`visibility`）遇到受保護序列皆立即中止。
9. **本機序列註冊表（`pano_collections.jsonl`）**：`upload` 模式於 `create_collection` 成功後、上傳任何照片前立即寫入 `{collection_id, sequence_id, title, created_at}`；`--collection-id` 僅接受存在於註冊表且非受保護的序列 ID，後補模式除完整標題外亦強制核對 JSONL `sequence_id` 對應的 `collection_id` 一致。
10. **不洩漏機密**：輸出與日誌絕不印出 token 或 `.env` 內容；`GeoVisioAPIClient` 建構時強制傳入 `dry_run=False`，`create_collection` 回 `None` 視為致命錯誤。

## 續傳狀態檔

於 `Settings.PANO_STATE_DIR`（例如 `F:\pano_prep\upload_state`）寫入 `pano_upload_state.jsonl`，每成功上傳一張即追加一行 JSON：

```json
{"keyname": "20250527025015000_000000001", "collection_id": "...", "picture_id": "...", "uploaded_at": "2026-12-09T08:00:00.000Z", "annotations_done": true, "sequence_id": "pano_20250527_105015"}
```

重跑時：
- 狀態檔內已存在且 `annotations_done` 為 `true`（或無辨識框）的 `keyname` 直接跳過，不重複上傳也不重寫辨識框。
- 若前次圖片已上傳但 `annotations_done` 為 `false`，且本次啟用 `write_annotations=true`，僅補寫辨識框而不重傳圖片。
- 相同 `sequence_id` 沿用已記錄的 `collection_id`，不重建序列。

## P6a 實測結論、表單覆寫開關與上傳前檢查

依據 2026-12-09 單張上傳實測（詳見 `docs/reports/360單張上傳實測報告.md`）：

1. **為何方位角覆寫改採分數格式並預設開啟（`send_heading_override = true`）**：P6a 實測整數與小數格式會讓伺服器將方向存成空字串、導致 `view:azimuth` 歸零；P6c 實測改送分數字串 `f"{round(h * 10) % 3600}/10"` 搭配 `GPSImgDirectionRef=T` 後，伺服器直接採用我們的方位角，且相鄰上傳與 PATCH 皆不覆蓋。因此 `[pano] send_heading_override` 預設改為 `true`，並於每個序列最後一批結束時提供唯讀驗證（`verify_heading_at_end = true`，容差 `heading_tolerance_deg = 1.0`，只讀不 PATCH，不影響結束碼）。
2. **為何預設不送 GPano 覆寫（`send_gpano_overrides = false`）**：實測只靠檔內嵌入的 XMP `GPano`（`ProjectionType=equirectangular`、`FullPanoWidthPixels`、`FullPanoHeightPixels`），伺服器就會正確標示為 360 全景並完成切片，無須再送表單 `override_Xmp.GPano.*`，因此預設改為 `false`（開關保留）。
3. **為何強制執行上傳前中繼資料檢查（於 `create_collection` 之前）**：實測沒有任何 EXIF 與 XMP 的原始影格加上表單覆寫會導致連線被中斷（`WinError 64`），且先建序列再失敗會留下空序列。本模組於建立序列之前先以非同步批次 `exiftool -json -n`（不修改任何檔案、不阻塞事件迴圈）檢查以下項目：
   - 實際圖檔為合法 JPEG 且寬高比為 2:1；
   - 檔內具 `GPSLatitude`、`GPSLongitude` 與 `DateTimeOriginal`；
   - XMP `GPano:ProjectionType` 等於 `equirectangular`，且 `FullPanoWidthPixels`、`FullPanoHeightPixels` 與實際圖檔尺寸一致；
   - 若記錄有 `heading`，檔內須具 `GPSImgDirection`。
   - 任一項缺失即拒絕上傳該張（記為失敗、不中止整批）；若整個序列無任何一張通過檢查，則**不呼叫 `create_collection`**，避免留下空序列。`--dry-run` 同樣會執行此本機檢查並顯示每張結果。

## `[pano]` 設定表

| `Settings` 屬性 | `config.toml` / 來源 | 預設值 | 說明 |
|---|---|---|---|
| `PANO_STATE_DIR` | `.env`（環境特定值） | `""` | 續傳狀態檔資料夾（範例 `F:\pano_prep\upload_state`） |
| `PANO_TITLE_PREFIX` | `pano.title_prefix` | `"__test_360_"` | 序列標題前綴 |
| `PANO_MAX_CONCURRENT` | `pano.max_concurrent` | `1` | 上傳並發數（硬上限 `2`） |
| `PANO_MAX_PICTURES_PER_RUN` | `pano.max_pictures_per_run` | `100` | 單次張數上限（硬上限 `100`，以待處理張數計） |
| `PANO_ALLOWED_PORTS` | `pano.allowed_ports` | `(3000,)` | 允許目標埠白名單（無 env 覆蓋；正式機 `:3000` 為日常目標，舊測試環境 `:13000` 已不存在） |
| `PANO_BLOCKED_PORTS` | `pano.blocked_ports` | `(5000, 5001, 5446)` | 禁用目標埠黑名單（無 env 覆蓋，第二層防護） |
| `PANO_SEND_GPANO_OVERRIDES` | `pano.send_gpano_overrides` | `False` | 表單是否附送 `override_Xmp.GPano.*`（實測檔內 XMP 即足夠，預設關閉） |
| `PANO_SEND_HEADING_OVERRIDE` | `pano.send_heading_override` | `True` | 表單是否附送分數字串 `override_Exif.GPSInfo.GPSImgDirection`（`<整數>/10`）與 `Ref=T`（P6c 實測定案，預設開啟） |
| `PANO_IS_BLURRED` | `pano.is_blurred` | `True` | 表單 `isBlurred`（暫定值） |
| `PANO_WRITE_ANNOTATIONS` | `pano.write_annotations` | `True` | 照片 `ready` 後是否寫入辨識框 (`annotations`) |
| `PANO_MAX_ANNOTATIONS_PER_PICTURE` | `pano.max_annotations_per_picture` | `100` | 單張照片最多寫入的辨識框數量上限（超過只寫前 N 個並記警告） |
| `PANO_HIDE_NEW_SEQUENCES` | `pano.hide_new_sequences` | `False` | 新建立序列於上傳任何照片前是否先以 `PATCH {"visible": "false"}` 設為隱藏並以 `GET` 確認 `geovisio:visibility == "owner-only"`；預設 `False` 直接公開（與平面上傳一致），設為 `true` 時先隱藏再上傳，續傳既有序列或重用註冊表空隱藏序列皆絕不變更可見度 |
| `PANO_PROTECTED_COLLECTION_IDS` | `pano.protected_collection_ids` | 兩個永久公開序列 ID | 受保護序列 ID 清單（與內建預設取聯集，無覆蓋旗標；任何模式命中立即中止） |
| `PANO_INTER_PICTURE_DELAY_SEC` | `pano.inter_picture_delay_sec` | `0.0` | 每張上傳完成後等待秒數（`0.0` 不等待） |
| `PANO_PAUSE_EVERY_N` | `pano.pause_every_n` | `0` | 每處理 N 張定期暫停一次（`0` 關閉） |
| `PANO_PAUSE_SEC` | `pano.pause_sec` | `0.0` | 定期暫停秒數 |
| `PANO_MAX_CONSECUTIVE_FAILURES` | `pano.max_consecutive_failures` | `5` | 連續上傳失敗（不含 409 與狀態檔跳過）達此次數立即中止執行 |
| `PANO_VERIFY_HEADING_AT_END` | `pano.verify_heading_at_end` | `True` | 每個序列最後一批結束時是否只讀查詢驗證全部照片方位角（只報告不 PATCH，不影響結束碼） |
| `PANO_HEADING_TOLERANCE_DEG` | `pano.heading_tolerance_deg` | `1.0` | 方位角圓周差容差（度），用於序列結束唯讀驗證與 `--mode heading` |
