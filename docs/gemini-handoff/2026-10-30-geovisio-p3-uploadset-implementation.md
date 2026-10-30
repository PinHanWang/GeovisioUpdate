# P3（限縮版）：上傳引擎新增 UploadSet 模式（交付 Gemini 實作）

**專案：** GeovisioUpdate（Python 3.10、全非同步 `asyncio + aiohttp + asyncpg`）　**日期：** 2026-10-30
**取代：** `2026-10-22-geovisio-2-15-p3-upload-set-adaptation.md`（該文件的測試環境已拆除，且未納入實驗結果）

## 背景與實驗結論

2026-10-30 已在正式機以 9 張與 73 張照片做過實驗，完整結果見 `docs/P3_UPLOADSET_EXPERIMENT_REPORT.md`。本階段只依實驗**已證實**的行為實作：

| 已證實 | 對實作的意義 |
|---|---|
| `no_split: true` 讓所有照片進同一序列，序列標題直接取 UploadSet 的 `title` | 序列邊界與標題仍由我們控制，沿用 `{專案} Date: {日期}; Sequence ID: {n}` |
| 送 `relative_heading: 0` 且不送任何 heading，伺服器算的 `heading` 與現有結果 73/73 相同 | UploadSet 模式**不送** `override_Exif.GPSInfo.GPSImgDirection` |
| 伺服器以**檔案內容**判重：跨 UploadSet 重傳回 409 `The same picture has already been sent in a past upload` | 重跑**不能**另建 UploadSet 重傳；409 視為「已存在」跳過 |
| 同一 UploadSet 重傳回 409 `The item has already been added to this upload set`，附既有照片 ID | 同上，視為已收 |
| `GET /api/upload_sets/{id}/files` 列出伺服器已收的檔案；中斷後只補缺的即可，重複 `complete` 無害 | 續傳進度以這份清單為準 |
| 請求數降約 75%（73 張：UploadSet 77 次 vs legacy 302～312 次），**時間僅縮短 14%～38%** | 效益主要是請求數；不要對外宣稱「快 75%」 |
| files 端點的 `semantics` 欄位可用，會寫入照片 semantics | 照片 `keyname`、`speed` 與序列 5 項 semantics 都要自己帶 |
| UploadSet 設 `owner-only` 時，序列是 `owner-only`，但照片 `visibility` 仍是 `anyone` | 預設可見度用 `anyone`，與現有資料一致 |
| `GET /api/users/me/upload_sets` 回傳含 `metadata`；預設只列未派送（dispatched=false）的；單頁上限 100；可用 CQL2 過濾 `completed`／`dispatched` | 可用 `metadata` 找回進行中的 UploadSet（**`metadata` 能否原樣存取尚未實測，見 Task 2**） |

## 與原 P3 計畫的差異

| 項目 | 原計畫 | 本版 |
|---|---|---|
| UploadSet 上傳路徑 | 做 | **做** |
| 設定開關 | 4 個 | **3 個**：`USE_UPLOAD_SET_API`、`DEFAULT_VISIBILITY`、`RELATIVE_HEADING` |
| 姿態角 `pitch`／`roll`／`yaw` | 做 | **不做**（沒有資料來源，未驗證） |
| 回填改走直達路由 | 做 | **不做** |
| `ResourceMonitor` 改用 `/api/jobs/stats` | 做 | **不做**（節流邏輯不動） |
| `DuplicateChecker` 查 `upload_sets`／姿態欄位 | 做 | **不做**，改用 UploadSet `metadata` 找回進行中的 UploadSet |
| 重傳 409 處理 | 未提 | **新增** |
| 驗證環境 | 測試環境 | **正式機限量**（73 張照片組，有護欄與還原流程） |
| `get_all_collections` 分頁缺陷 | 順手修 | 保留，獨立 commit |

**範圍外（不要做）：** 上述「不做」項目、改 `Settings` 以外的設定機制、把 `USE_UPLOAD_SET_API` 改成 `true`、動 `adapters/`、動回填模式（`backfill_sequence`）。

## 全域限制

1. **分支：** 從 `experiment/p3-uploadset` 開新分支 `feature/p3-uploadset`，並 `git cherry-pick 06014bc`（辨識框信心度語意鍵修正，在 `fix/annotation-confidence-key`）。**絕不 push、絕不 merge 到 `main`。**
2. 設定集中在 `Settings`，其他模組用 `Settings.ATTR`，**不得呼叫 `os.getenv()`**。可調參數放 `config.toml` + `Settings`（用 `_env_str/_env_int/_env_bool`，比照現有 `[features]`、`[upload]`）；環境特定值放 `Settings` + `.env.example`。
3. 非同步用 `async/await + aiohttp`；`ClientSession` 由 `GeoVisioUploadPipeline` 建立並注入，子模組不得自建。重試用 `tenacity`，不手寫 sleep-retry。
4. 程式碼注釋、commit 說明用繁體中文。Commit 前讀 `~/.gitmessage`；首行 ≤ 50 字元；一個 commit 一件事。
5. **改任何 symbol 前先跑 GitNexus `impact`**（沒有就 grep 全部呼叫端並列在 commit 說明）；HIGH／CRITICAL 先回報再改。commit 前跑 `detect_changes`。
6. **`USE_UPLOAD_SET_API=false` 時，行為必須和現在完全一致**，不得為了讓測試過而改舊測試。
7. 不要額外加功能或做範圍外的修改。既有 ruff 錯誤不要順手改，只確保新增程式碼不增加錯誤。
8. 單元測試一律用 mock，沿用 `unittest.IsolatedAsyncioTestCase` 風格，不新增 pytest 設定檔。
9. **測試基準：** 開始前先跑 `pytest -q` 並記錄。目前基準是 **153 通過、4 失敗**（失敗的 4 個是 `test_semantics_scope_flags.py::test_settings_default_keeps_ai_percentage` 與 `test_standard_upload_and_backfill.py` 的 3 個 backfill 測試，依賴 `.env` 的開關，與本階段無關，**不要修、不要調查**）。你的修改不得讓通過數減少、不得新增失敗。
10. 每個 Task 結束前跑冒煙測試：`python -m src.main --help` 與 `python -m src.config.settings`（測試全綠不代表程式能啟動）。
11. 不得貼出或寫進 token、密碼；不要 `cat .env`。

## Task 0：開分支與基準

1. `git checkout experiment/p3-uploadset`，`git checkout -b feature/p3-uploadset`，`git cherry-pick 06014bc`。
2. 記錄 `pytest -q` 與 `ruff check src tests` 的基準輸出。

## Task 1：新增設定

**檔案：** `src/config/settings.py`、`config.toml`、`.env.example`（如需要）

| 設定 | 預設 | 說明 |
|---|---|---|
| `USE_UPLOAD_SET_API` | `false` | 是否走 UploadSet 一階段上傳 |
| `DEFAULT_VISIBILITY` | `"anyone"` | UploadSet 的可見度，允許 `anyone`／`logged-only`／`owner-only` |
| `RELATIVE_HEADING` | `0.0` | UploadSet 的 `relative_heading` |

在 `Settings.validate()` 加入 `DEFAULT_VISIBILITY` 合法值檢查。**驗證：** `python -m src.config.settings` 印出新設定；`pytest -q` 不退步。
**Commit：** `feat(config): 新增 UploadSet 模式相關設定`

## Task 2：API 客戶端 + 先實測 metadata

**檔案：** `src/api/geovisio_api_client.py`

新增（沿用 `_request`、共用 session、既有錯誤處理；欄位以 `docs/api-specs/geovisio-2.16.0-specs.json` 為準）：

- `create_upload_set(title, estimated_nb_files, semantics, metadata, relative_heading, visibility)`：固定帶 `no_split: true`、`no_deduplication: true`。
- `get_upload_set(id)`、`complete_upload_set(id)`、`list_upload_set_files(id)`（`GET /api/upload_sets/{id}/files`）。
- `find_open_upload_set(first_keyname)`：用 `GET /api/users/me/upload_sets?limit=100`，翻頁找 `metadata` 內 `tms_first_keyname` 等於 `first_keyname` 的**未派送**項目；有多筆時取最新並記 warning。
- 多段式上傳（files 端點）放在 `ImageUploader`（要和現有串流上傳一致，不要把整張圖讀進記憶體）。

**先做一個實測，結果決定整個續傳設計能不能成立：** 以 `scripts/` 寫一個小腳本（可放在 `scripts/p3_metadata_probe.py`），對**正式機**建立一個 UploadSet（標題 `__test_p3_meta`、`metadata: {"tms_first_keyname": "probe"}`、不傳任何檔案），再用列表 API 找回並確認 `metadata` 原樣回傳，最後 `python -m scripts.p3_uploadset_experiment cleanup` 風格的 `DELETE /api/upload_sets/{id}` 刪掉。**不通過就停止並回報**（不要自己改用其他續傳設計）。

另外順手修 P1 審查發現的缺陷（**獨立 commit**）：`get_all_collections` 在第 2 頁以後請求失敗時目前會 `break` 並把不完整清單快取成完整結果。改成記錄 warning 且**不寫入快取**，補單元測試。
**Commit：** `feat(api): 新增 UploadSet 端點封裝`、`fix(api): 分頁中途失敗時不快取不完整結果`

## Task 3：資料契約

**檔案：** `src/models/schema.py`

- `StandardImageRecord.to_upload_set_file_payload()`：回傳 files 端點的 `semantics` 欄位（JSON 字串，重用 `build_picture_semantics`，不要重複實作）；`annotations` 只在 `ENABLE_ANNOTATIONS_UPLOAD` 為真且有辨識框時才帶（重用 `build_annotation_payloads`）。
- `SequenceBatch` 新增選填欄位 `upload_set_id`。

**驗證：** 單元測試涵蓋 payload 格式（`keyname`、`speed` 與開關組合）、舊資料仍可建立。
**Commit：** `feat(models): 新增 UploadSet 檔案載荷`

## Task 4：UploadSet 上傳路徑與續傳

**檔案：** `src/api/image_uploader.py`、必要時 `src/upload_pipeline.py`

`USE_UPLOAD_SET_API=true` 時，`upload_sequence` 走新流程。演算法（**照這個順序，不要自己改**）：

1. 去重照舊（`DuplicateChecker`：KeyName + MD5），已存在者跳過。
2. 以序列第一張的 KeyName 呼叫 `find_open_upload_set`。
   - 找到 → 沿用該 UploadSet（續傳）。
   - 沒找到 → `create_upload_set`，`title` 沿用現有序列標題格式，`semantics` 用 `SequenceBatch.build_collection_semantics`，`metadata` 至少含 `{"tms_first_keyname": <第一張KeyName>}`，`estimated_nb_files` 為待傳張數，`visibility`／`relative_heading` 取自 `Settings`。
3. `list_upload_set_files` 取得伺服器已收清單，**只上傳不在清單內的照片**。
4. 逐張 POST `/files`：欄位 `isBlurred`、`override_capture_time`、`override_latitude`、`override_longitude`、`semantics`（`to_upload_set_file_payload()`），以及串流的 `file`。**不送 heading。**
   - 回 409（任一種訊息）→ 視為已存在，跳過並計入「已存在」，**不算失敗**。
   - 其他 4xx／5xx 沿用既有 `tenacity` 重試與 `FailureTracker`。
5. 全部處理完呼叫 `complete_upload_set`，輪詢 `GET /api/upload_sets/{id}` 至 `completed` 且 `dispatched` 且 `ready`，**設上限（例如 10 分鐘）**，逾時記錄 warning 並結束，不得無限等。
6. 沿用既有並發控制（Semaphore）、`ResourceMonitor` 節流、批次策略、日誌與結果 CSV。

`USE_UPLOAD_SET_API=false` 時完全走舊流程。
**驗證：** 單元測試涵蓋：呼叫順序、沿用既有 UploadSet（續傳）、清單內照片不重傳、409 不算失敗、單張失敗不影響其他、輪詢逾時、`false` 時走 legacy。既有測試原樣通過。
**Commit：** `feat(upload): 新增 UploadSet 一階段上傳模式`

## Task 5：彙整檢查

1. `pytest -q`（對照基準）、`ruff check src tests`（只管新增程式碼）。
2. `grep -rn "os.getenv" src` 只能出現在 `settings.py`。
3. 兩個冒煙測試。

## Task 6：正式機限量整合測試（🚦 開始前先向 Peter 確認）

**開始前停下來問 Peter：**「要對正式機做 UploadSet 模式整合測試，只動 73 張實驗照片組（序列 `2c36c11c-...`，2026-07-21）。是否同意？」**沒有明確回覆不得執行。**

護欄**沿用** `2026-10-30-geovisio-p3-uploadset-experiments-a-c.md` 的「全域限制」「共用流程 R0～R6」「停止條件」與工具（`scripts/p3_tools.py`、`scripts/p3_count_legacy.py`）。重點：只能動 `data\p3_photoset.txt` 的 73 張；刪除只能用 `delete-seq`；絕不寫 SQL；每輪結束 `counts` 必須回到基準（`pictures` 462081、`upload_sets` 0、`annotations` 41831）。

測試項目（每項都要貼原始輸出）：

| 項 | 做法 | 通過條件 |
|---|---|---|
| T1 | R0～R2 後，`$env:USE_UPLOAD_SET_API="true"; $env:SPECIFIED_DATES="2026-07-21"`，執行 `python -m scripts.p3_count_legacy`（它包裝 `src.main`，會統計請求數） | 73 張全部上傳；`verify` 全部相同；序列 `sequence_id` 為 87 |
| T2 | 同 T1，但上傳到一半（約 30 張）用 Ctrl+C 中斷，再**不改任何設定**重跑同一指令 | 沿用同一個 UploadSet（不建新的）；最終 73 張、1 個序列、無重複檔名；`upload_sets` 最後為 0 以外的殘留需說明 |
| T3 | T1 的請求統計與 legacy（302～312 次）比較 | 請求數降 **50% 以上** |
| T4 | 還原（`USE_UPLOAD_SET_API` 設回 `false`，用 R5 的 legacy 還原指令） | `verify` 全部相同；`counts` 回到基準 |
| T5 | `USE_UPLOAD_SET_API=false` 的 legacy 路徑（T4 的還原即是） | 與修改前行為一致 |

**注意：** 完成上傳後 UploadSet 本身會留著（已派送）。測完用 `python -m scripts.p3_uploadset_experiment cleanup` 風格的 API 刪除該 UploadSet（會連序列與照片一併移除），再還原。**不要自己決定刪除範圍以外的東西。**

## 停止條件（出現任何一項，立刻停止並回報，不要自己決定）

1. Task 2 的 `metadata` 實測不通過。
2. `counts` 回不到基準，或 `delete-seq` 被防呆拒絕。
3. `verify` 有任何一項不相同；還原後 `sequence_id` 不是 87 或張數不是 73。
4. T2 續傳時建立了新的 UploadSet，或出現重複照片。
5. 任何 401／403／500，或 `Server disconnected` 連續 3 次（已知約 0.2% 會斷線，單次可重跑）。
6. 任何你不確定會不會寫到實驗照片組以外資料的指令。

## 完成後請回報

1. 每個 Task 的 commit hash 與首行。
2. `pytest -q` 最終結果（與基準 153／4 對照）；`ruff check` 新增程式碼的結果。
3. Task 6 的結果表（每項：通過／失敗／未執行）與原始輸出，T3 的請求數對比。
4. 每一輪最終的 `counts` 原始輸出。
5. 任何和文件不符、你停下來沒處理的地方，以及你做的、文件沒要求的決定。

**回報後停止。`USE_UPLOAD_SET_API` 保持預設 `false`，不要改成 `true`。**
