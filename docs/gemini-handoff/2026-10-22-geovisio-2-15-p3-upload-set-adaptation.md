# GeoVisio 2.16.0 升級 P3：上傳引擎適配 UploadSet 與直達路由（交付 Gemini 實作）

> [!WARNING]
> **已被取代（2026-10-30）。** 本文件的測試環境已拆除，且未納入正式機實驗結果。請改用 `2026-10-30-geovisio-p3-uploadset-implementation.md`（限縮版）。本文件僅保留作為原始計畫紀錄，**不要依此實作**。

**專案：** GeovisioUpdate（Python 3.10、全非同步 `asyncio + aiohttp + asyncpg`）

**前置條件：** P0、P1、P1b 已完成（隔離測試環境已升到 2.16.0 並通過驗證），且 Peter 已回覆「繼續」。**P2（正式機升級）不是前置條件**：P3 的開發與整合測試一律對**測試環境**（`http://192.168.61.1:13000`、資料庫 `:15446`）進行，不碰正式機。P2 完成後才可能對正式機做簡短的冒煙測試，且需 Peter 另外同意。

**另一個前置條件：** 軌 B2（Adapter 拆分，分支 `upgrade/geovisio-2.15-b2-adapter`）已合併回 `upgrade/geovisio-2.15`。P3 在合併後的程式碼上進行，避免與 `schema.py`、`upload_pipeline.py` 的改動衝突。

**背景：** 2.9.0 的上傳流程，每張照片要 2~5 次 HTTP 請求（建 collection → PATCH semantics → POST item → PATCH item → 逐一 POST annotations）。2.16.0 的 UploadSet 可以在 `POST /api/upload_sets/{id}/files` 一次帶齊圖片、GPS、時間、照片層級 semantics 與 annotations；回填也有 `/api/pictures/{id}`、`/api/annotations/{id}` 直達路由。本階段在**不破壞現有 legacy 流程**的前提下新增 UploadSet 模式。主計畫是 `docs/geovisio_2_15_upgrade_plan.md` 的 Part B，這份文件以它為基礎，**但欄位名稱一律以 Task 1 查到的實際規格為準**。

## 全域限制

- 分支必須是 `upgrade/geovisio-2.15`。**絕不 push、絕不 merge 到 `main`。**
- 設定集中在 `Settings`，其他模組用 `Settings.ATTR`，不得呼叫 `os.getenv()`。
- 新增設定的位置：可調參數放 `config.toml` + `Settings`（用 `_env_str/_env_int/_env_bool`，格式比照現有 `[features]`、`[upload]`）；環境特定值放 `Settings` + `.env.example`。
- 非同步用 `async/await + aiohttp`；`ClientSession` 由 `GeoVisioUploadPipeline` 建立並注入，子模組不得自建。
- 重試用 `tenacity`（沿用 `RetryableUploadError`／`ImageAlreadyExistsError`），不手寫 sleep-retry。
- 程式碼注釋、commit 說明用繁體中文。Commit 前讀 `~/.gitmessage`；首行 ≤ 50 字元；一個 commit 一件事。
- 驗證：`.venv\Scripts\python.exe -m pytest -q`，加上 `.venv\Scripts\python.exe -m ruff check <改動的檔案>`。
- **改任何 symbol 前，有 GitNexus 就先跑 `impact`；沒有就 grep 全部呼叫端，列在 commit 說明。** impact 為 HIGH／CRITICAL 時，先回報再改。
- **每個 Task 結束前，除了 `pytest -q`，一定要跑冒煙測試：** `python -m src.main --help` 與 `python -m src.config.settings`。測試全綠不代表程式能啟動：B2 的 Task 6 曾在 `main.py` 留下 `keyword argument repeated: default` 的語法錯誤，程式根本啟動不了，但 25 個測試全過，因為沒有任何測試載入 `main.py`。合併 B1 後才被它的 CLI 測試抓到。
- **單元測試一律用 mock。** 只有 Task 9 的整合測試可以打**測試環境**（API `:13000`、資料庫 `:15446`）。**絕不對正式機（`:3000`／`:5000`／`:5001`／`:5446`）做任何寫入。** 執行 GeovisioUpdate 前，必須用 PowerShell 臨時環境變數覆蓋 `TMS_GEOVISIO_URL`、`DATABASE_URL`（不要改 `.env`），並先跑 `python -m src.config.settings` 確認指向測試環境。測試環境的 `api-gunicorn`（`:13000`）和正式一樣強制上傳認證：`ENABLE_AUTH=true`，`GEOVISIO_API_TOKEN` 由 Peter 在自己的視窗設定，**不要要求他貼給你**，也不要寫進任何檔案。
- **不要刪除或改變 legacy 流程的行為**，`USE_UPLOAD_SET_API=false` 時必須和現在完全一致。
- 修改前先讀檔確認目前實際內容，用函式／類別名稱搜尋定位，不要用行號。
- **測試風格：** 現有測試繼承 `unittest.IsolatedAsyncioTestCase`（P0 實測 6 個全過），新測試沿用同一風格，**不要新增 `asyncio_mode` 設定、不要新增 pytest 設定檔**。
- **ruff：** P0 基準有 411 個既有錯誤。只確保**你新增的程式碼不增加錯誤**，既有錯誤與既有風格（例如 `typing.List`／`Optional`）不要順手改；新程式碼風格比照周邊程式。
- 不要額外加功能或做文件範圍以外的修改。

## 核心設計決策（已確認，不要自己改）

1. `USE_UPLOAD_SET_API` 預設 **`false`**。整合測試通過、Peter 同意後，才會改成 `true`。
2. 本專案已用 `GPSDataPreprocessor` 分好序列，所以建立 UploadSet 時用 **`no_split: true`**，由我們控制序列邊界。
3. 去重維持由本專案 `DuplicateChecker` 負責（KeyName + MD5）。`no_deduplication` 預設傳 `true`，避免伺服器端去重和本地行為不一致導致照片數對不上。**實際規格若沒有這個欄位，以規格為準並回報。**
4. `heading`：UploadSet 的 files 端點沒有單張 `override_heading`。預設 `relative_heading: 0`，由伺服器在 complete 時依 GPS 軌跡計算；只有在 `StandardImageRecord` 帶有明確 heading／pitch／roll／yaw 且設定為強制覆寫時，才在取得 `picture_id` 後呼叫 `PATCH /api/pictures/{id}`。
5. **續傳不能只靠記憶體。** 中斷後重跑要能靠 PostgreSQL 反查（`get_sequence_db_state`）與 `GET /api/upload_sets/{id}` 接續。

## 規格事實（已用 `docs/api-specs/` 的 2.9.0 與 2.16.0 規格比對）

| 項目 | 2.9.0 | 2.16.0 |
|---|---|---|
| `POST /api/upload_sets/{id}/files` 欄位 | `extra_exif`、`file`、`isBlurred`、`override_*` | 另有 **`semantics`、`annotations`、`picture_id`** |
| `POST /api/upload_sets` 欄位 | 無 `semantics`、`relative_heading`、`visibility` | 新增這三個 |
| `PATCH` 照片欄位 | `capture_time`、`heading`、`latitude`、`longitude`、`semantics`、`visible` | 另有 `pitch`、`roll`、`yaw`、`visibility` |
| `POST` 標註的 body | `account_id`、`picture_id`、`semantics`、`shape` | **只有 `id`、`semantics`、`shape`**（`account_id`、`picture_id` 已移除）。現行分支只送 `shape` 與 `semantics`，兩版皆相容 |
| 直達路由 | 無 | `PATCH /api/pictures/{itemId}`、`POST /api/pictures/{itemId}/annotations`、`GET/PATCH/DELETE /api/annotations/{annotationId}`、`GET /api/pictures/{pictureId}` |
| 其他 | 無 | `GET /api/jobs/stats`、`GET/POST /api/users/me/tokens`、`/api/transfers` |
| 舊端點 | — | **沒有任何路徑或方法被移除**，舊端點請求欄位皆為超集 |

其他已知行為（Gemini 研究，待實測）：2.16.0 起 `PICTURE_PROCESS_DERIVATES_STRATEGY` 預設為 `PREPROCESS`；360° 切片上限與品質降低；`pictures` 時間欄位改 IANA 時區（只影響新寫入）。

## 現有符號（已核對，供定位）

| 檔案 | 現有符號 |
|---|---|
| `src/models/schema.py` | `SemanticTag`、`StandardAnnotation`、`StandardImageRecord`（含 `build_picture_semantics`、`build_annotation_payloads`、`from_row`）、`SequenceBatch`（含 `build_collection_semantics`、`from_dataframe`）、`PictureDBRecord`、`SequenceDBState`、`compute_semantics_upsert_diff` |
| `src/api/geovisio_api_client.py` | `GeoVisioAPIClient`：`_request`、`create_collection`、`update_collection_semantics`、`update_item_metadata`、`create_item_annotation`、`patch_item_annotation`、`get_collection_items`、`get_uploaded_keynames` |
| `src/api/image_uploader.py` | `ImageUploader`：`_apply_post_upload_attributes`、`_upload_single_image_impl`、`safe_upload_image`、`_normalize_to_records`、`upload_sequence`、`backfill_sequence` |
| `src/optimization/resource_monitor.py` | `ResourceMonitor.get_job_queue_count`（目前 `SELECT COUNT(*) FROM job_queue`） |
| `src/optimization/duplicate_checker.py` | `DuplicateChecker.get_sequence_db_state` |

---

## Task 1：取得 2.16.0 實際規格並建立對照表

**檔案：** `docs/geovisio_2_15_upgrade_plan.md`、新增 `docs/api-specs/geovisio-2.16.0-endpoints.md`

1. 取得規格（唯讀）：優先使用 P1b 已存好的 `docs/api-specs/geovisio-2.16.0-specs.json`；若不存在，再 `Invoke-RestMethod http://192.168.61.1:13000/api/docs/specs.json`（**測試環境**，不是正式的 `:5000`）。
2. 只整理本階段要用的端點，寫成對照表（方法、路徑、必填欄位、選填欄位、型別、回應重點）：
   - `POST /api/upload_sets`（`title`、`estimated_nb_files`、`no_split`、`no_deduplication`、`relative_heading`、`visibility`、`semantics`、`metadata`）
   - `POST /api/upload_sets/{id}/files`（`file`、`override_latitude`、`override_longitude`、`override_capture_time`、`isBlurred`、`semantics`、`annotations`，以及有沒有 `position`）
   - `POST /api/upload_sets/{id}/complete`
   - `GET /api/upload_sets/{id}`
   - `PATCH /api/pictures/{id}`、`POST /api/pictures/{id}/annotations`、`PATCH /api/annotations/{id}`
   - `GET /api/jobs/stats`
3. 和 `docs/geovisio_2_15_upgrade_plan.md` Part B 的欄位逐項比對。**另外與內網 2.9.0 的實測規格 `docs/api-specs/geovisio-2.9.0-specs.json` 比對**，註明各端點從哪個版本起出現。已知 2.9.0 已有精簡版 `/api/upload_sets`：files 端點只收 `extra_exif`、`file`、`isBlurred`、`override_*`（沒有 `semantics`／`annotations`），`POST /api/upload_sets` 沒有 `semantics`／`relative_heading`／`visibility`；也沒有 `/api/pictures/{id}` 的 PATCH 與 `/api/annotations/{id}` 直達路由。**有出入的地方，修正計畫書**，並在新文件記錄差異。
4. 特別確認並記錄：semantics 與 annotations 在 multipart 裡的欄位格式（是否需要 `;type=application/json`）、`annotations.shape` 格式、重複上傳同一檔案（409）的行為、complete 之後序列是否立即可查詢。

**不要打任何寫入型端點。**

**驗證：** 目視確認對照表涵蓋上述全部端點。

**Commit：** `docs(api): 整理 2.16.0 UploadSet 端點規格對照`

## Task 2：新增設定項

**檔案：** `src/config/settings.py`、`config.toml`、`.env.example`（如有需要）

新增（比照現有 `[features]`、`[upload]` 的風格與 `_env_*` 用法）：

| 設定 | 預設 | 說明 |
|---|---|---|
| `USE_UPLOAD_SET_API` | `false` | 是否走 UploadSet 一階段上傳；`false` 維持 legacy |
| `DEFAULT_VISIBILITY` | `"anyone"` | 建立 UploadSet／序列的可見度（允許 `anyone`／`logged-only`／`owner-only`） |
| `RELATIVE_HEADING` | `0.0` | UploadSet 的 `relative_heading` |
| `USE_JOBS_STATS_API` | `false` | ResourceMonitor 是否改用 `/api/jobs/stats` |

同時在 `Settings.validate()` 加入合法值檢查（visibility 不合法要報錯）。`python -m src.config.settings` 要能印出新設定。

**驗證：** `python -m src.config.settings` 無錯誤；`pytest -q` 全綠。

**Commit：** `feat(config): 新增 2.16.0 UploadSet 相關設定`

## Task 3：擴充標準化資料契約

**檔案：** `src/models/schema.py`

1. `StandardImageRecord` 新增選填欄位：`pitch`、`roll`、`yaw`（float，None）、`visibility`（`Optional[Literal[...]]`）。**不得破壞既有欄位與 `from_row` 的行為**；`frozen=True` 要維持。
2. 新增 `to_upload_set_file_payload()`：產出符合 Task 1 對照表的 `semantics`、`annotations` JSON 字串（重用 `build_picture_semantics`、`build_annotation_payloads`，不要重複實作）。
3. `SequenceBatch` 新增：`relative_heading`、`visibility`、`upload_set_id`（皆選填）。`SequenceDBState` 視需要新增 `upload_set_id`。
4. 角度範圍檢查（pitch −90~90、roll −180~180、yaw −180~180）：超出範圍的值**丟棄並記錄 warning**，不要讓整張照片失敗。

**驗證：** 新增單元測試涵蓋：欄位預設值、payload 格式（和 Task 1 對照表一致）、角度越界、舊資料（沒有新欄位）仍可建立。`pytest -q` 全綠。

**Commit：** `feat(models): 擴充姿態角與 UploadSet 載荷欄位`

## Task 4：API 客戶端新增 2.16.0 端點

**檔案：** `src/api/geovisio_api_client.py`

新增方法（沿用 `_request`、共用 session、既有的錯誤處理與重試風格；欄位以 Task 1 對照表為準）：

- `create_upload_set(...)`、`add_file_to_upload_set(...)`、`complete_upload_set(...)`、`get_upload_set(...)`
- `patch_picture(...)`、`create_picture_annotation(...)`、`patch_annotation(...)`
- `get_jobs_stats()`

注意：
- `add_file_to_upload_set` 是 multipart，**要和現有 `ImageUploader` 的串流上傳方式一致**（不要把整張圖讀進記憶體）。必要時方法放在 `ImageUploader`，`ApiClient` 只提供建立／完成／查詢；先讀現有程式再決定，並在 commit 說明理由。
- 不改既有方法的簽名與行為。

**驗證：** 新增單元測試（mock `_request`／session），涵蓋成功、4xx、5xx（可重試）、409。`pytest -q` 全綠。

**Commit：** `feat(api): 新增 UploadSet 與直達路由端點封裝`

**另外順手修正 P1 審查發現的缺陷（獨立 commit）：** `get_all_collections` 在第 2 頁以後的請求失敗時，目前會 `break` 並把不完整的清單快取成完整結果，而且沒有警告。改成：記錄 warning，且**不寫入快取**（呼叫端才不會把殘缺清單當成完整）。補單元測試（mock 第 2 頁失敗）。
**Commit：** `fix(api): 分頁中途失敗時不快取不完整結果`

## Task 5：`ImageUploader` 支援 UploadSet 一階段上傳

**檔案：** `src/api/image_uploader.py`、必要時 `src/upload_pipeline.py`

1. `upload_sequence`：當 `Settings.USE_UPLOAD_SET_API` 為 `true`，走新流程：
   `create_upload_set`（`no_split: true`、`relative_heading`、`visibility`、序列層級 semantics）→ 逐張 `add_file_to_upload_set`（圖片＋GPS＋時間＋`to_upload_set_file_payload()`）→ `complete_upload_set`。
2. 沿用既有並發控制（Semaphore）、`ResourceMonitor` 節流、批次策略（`SequenceBatchHandler`）、`FailureTracker`、去重、`tenacity` 重試。
3. **續傳：** 重跑時先用 `get_sequence_db_state` 與 `get_upload_set` 判斷哪些已上傳；已存在的 UploadSet 要能接續（不要每次都建新的），已上傳的照片跳過。
4. 若 `StandardImageRecord` 有明確 `heading`／姿態角且啟用覆寫，上傳後呼叫 `patch_picture`。
5. `backfill_sequence`：優先走 `/api/pictures/{id}`、`/api/annotations/{id}` 直達路由；`USE_UPLOAD_SET_API=false` 時維持現行路徑。
6. `USE_UPLOAD_SET_API=false` 時，行為必須和修改前完全一致。

**驗證：** 新增單元測試涵蓋：UploadSet 流程呼叫順序、續傳（部分已存在）、單張失敗不影響其他、`false` 時走 legacy。**既有測試必須原樣通過（不要為了讓測試過而改舊測試）。** `pytest -q` 全綠。

**Commit：** `feat(upload): 新增 UploadSet 一階段上傳模式`
（回填的直達路由改動拆成獨立 commit：`feat(upload): 回填改用直達路由更新`）

## Task 6：`ResourceMonitor` 支援 `/api/jobs/stats`

**檔案：** `src/optimization/resource_monitor.py`

- `get_job_queue_count`：`USE_JOBS_STATS_API=true` 時改呼叫 `get_jobs_stats()`；`false` 時維持直連 DB。
- 沿用現有 5 秒快取與 safe／warning／critical 判斷，**不改閾值邏輯**。
- API 失敗時要有明確的 fallback（退回 DB 查詢或視為 warning，擇一，並寫進 commit 說明），**不得靜默吞掉錯誤**。
- 先用 Task 1 的規格確認 `/api/jobs/stats` 回傳哪個欄位代表「待處理任務數」，與 `job_queue` 的 `COUNT(*)` 語意是否一致，不一致要在 commit 說明。

**驗證：** 單元測試涵蓋兩種來源與 fallback。`pytest -q` 全綠。

**Commit：** `feat(monitor): 支援以 jobs/stats API 取得佇列量`

## Task 7：`DuplicateChecker` 納入 UploadSet 狀態

**檔案：** `src/optimization/duplicate_checker.py`

`get_sequence_db_state` 擴充查詢 `upload_sets` 關聯與 `visibility`、`pitch/roll/yaw`，供續傳與智慧覆寫（Upsert）使用。**先用 `\d upload_sets`、`\d pictures` 之類的唯讀查詢（或 P2 記錄的 schema）確認實際欄位名稱，再寫 SQL。** 不得假設欄位存在。

**驗證：** 單元測試（mock）；Task 9 整合測試再驗證真實 schema。`pytest -q` 全綠。

**Commit：** `feat(dedup): 續傳狀態查詢納入 upload_sets 與姿態欄位`

## Task 8：彙整測試與靜態檢查

**檔案：** `tests/`

1. 確認 Task 3～7 的測試都在 `tests/` 下，命名與現有風格一致。
2. 執行完整 `pytest -q` 與 `ruff check src tests`，**只修你這次新增的程式碼造成的 ruff 問題**；既有問題不動。
3. 手動檢查 `Settings` 沒有被繞過（`grep -rn "os.getenv" src` 只能出現在 `settings.py`）。

**Commit（有改動才需要）：** `test(upload): 補齊 UploadSet 模式測試覆蓋`

---

## Task 9：整合測試（對測試環境，🚦 需要 Peter 同意才能執行）

**開始前先停下來，向 Peter 確認：**「要對測試環境（`192.168.61.1:13000`）建立測試序列，標題前綴 `__test_2_15_`，≤ 20 張照片。是否同意？」**沒有明確回覆不得執行。**

**安全檢查（不通過不得執行）：** 用 PowerShell 臨時環境變數把 `TMS_GEOVISIO_URL` 設為 `http://192.168.61.1:13000`、`DATABASE_URL` 設為測試庫（`:15446`），執行 `.venv\Scripts\python.exe -m src.config.settings`，輸出必須是 `:13000` 與 `:15446`。看到 `:3000`、`:5000`、`:5001`、`:5446` 任何一個就停止並回報。

1. 選 1 個很小的序列（≤ 20 張），標題加前綴 `__test_2_15_`。
2. `USE_UPLOAD_SET_API=true` 上傳。
3. 驗證：照片數、序列 semantics、照片 semantics、annotations、`heading` 都正確；前端 `http://192.168.61.1:5001` 可正常瀏覽。
4. 驗證中斷續傳：上傳到一半手動中斷，再重跑，確認不會重複建立 UploadSet、不會重複上傳。
5. 驗證回填直達路由：對測試序列的一張照片做一次回填，確認 semantics／annotation 正確。
6. 驗證 `USE_UPLOAD_SET_API=false` 的 legacy 路徑仍可用（再傳一個 ≤ 20 張的測試序列）。
7. 驗證 `USE_JOBS_STATS_API=true` 時節流行為正常。
8. **測試序列不要自己刪除。** 把測試序列的 ID 與刪除指令列給 Peter，由 Peter 決定。
9. 把 `USE_UPLOAD_SET_API` 保持預設 `false`，**不要自己改成 `true`。**

---

## 完成後請回報

請給 Peter 一份總結，包含：

1. Task 1：規格與計畫書的差異表（有改計畫書的地方要列出）。
2. 每個 Task 的 commit hash 與首行。
3. `pytest -q` 最終結果（通過數量，是否有既有測試被修改）。
4. `ruff check` 結果（只列你新增程式碼的問題）。
5. Task 9 的測試結果表（每項：通過／失敗／未執行）、測試序列 ID、刪除指令。
6. `USE_UPLOAD_SET_API=true` 下實際的 HTTP 請求次數對比（legacy vs UploadSet，以測試序列實測）。
7. 任何和文件描述不符、你停下來沒處理的地方；以及你做的、文件沒要求的決定。

**回報後停止，等 Peter 回覆「繼續」才能進入 P4。**
