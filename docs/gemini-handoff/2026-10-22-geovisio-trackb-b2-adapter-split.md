# 軌 B2：統一上傳與交工邏輯的拆分收尾（需求 2，交付 Gemini 實作）

**專案：** GeovisioUpdate（Python 3.10、全非同步 `asyncio + aiohttp + asyncpg`）

**背景：** 需求 2 是把上傳邏輯拆成「統一上傳」與「交工額外邏輯」，讓其他專案或多模型 AI 辨識輸出，只要提供標準格式就能用同一套引擎上傳與回填。分支 `upgrade/geovisio-2.15` 已建立 `SequenceBatch`／`StandardImageRecord` 標準契約與 `TmsLegacyCsvAdapter`，但**拆分沒有真正完成**。已核對的事實：

| # | 事實（已用 grep 與讀碼核對） | 影響 |
|---|---|---|
| 1 | `BaseUploadAdapter` 定義了標準介面 `build_date_sequence_batches(df, source_path)`（輸出 `[(date, [SequenceBatch])]`），但**只有測試在呼叫，管線 `GeoVisioUploadPipeline` 完全沒用它** | 標準介面形同虛設 |
| 2 | 管線實際走舊路：`adapter.preprocess_to_dataframe()` 取得 TMS 格式 DataFrame，再自己讀 `GPSTime`、新增 `Date`、依 `group_id` 分組，最後呼叫 `SequenceBatch.from_dataframe(..., vehicle_type=Settings.VEHICLE_TYPE)` | 「統一」的管線綁著交工的 DataFrame 欄位 |
| 3 | `StandardImageRecord.from_row()` 直接讀交工 CSV 欄位：`KeyName`、`GPS_X`、`GPS_Y`、`GPSTime`、`speed`、`url`、`heading`、`AIpercentage`、`detections`、`xc/yc/w/h/label`、`semantics` | 標準層認得交工欄位名稱 |
| 4 | 計畫中的 `StandardSchemaAdapter`（讀取標準 JSON／JSONL／CSV，給其他專案與多模型 AI 輸出用）**沒有實作**。`src/adapters/` 只有 `base_adapter.py` 與 `tms_csv_adapter.py` | 沒有第二種輸入來源可證明拆分有效 |
| 5 | 交工相關用語（`VEHICLE_TYPE`、`AIpercentage`、`KeyName`）出現在 10 個檔案：`adapters/tms_csv_adapter.py`、`api/geovisio_api_client.py`、`api/image_uploader.py`、`config/logging_config.py`、`config/settings.py`、`models/schema.py`、`optimization/duplicate_checker.py`、`preprocessing/gps_preprocessor.py`、`reporting/failure_tracker.py`、`tools/check_duplicates.py`。**哪些是真的耦合、哪些只是通用識別名稱（`keyname` 是標準欄位名，可保留），尚未逐一判斷** | 需要稽核 |

**這份文件的目標：** 讓管線只認 `SequenceBatch`；把交工專屬的欄位與規則收進 `TmsLegacyCsvAdapter`；補上 `StandardSchemaAdapter`；用兩種輸入來源各跑一次相同的管線測試，證明拆分有效。**行為必須與現在完全一致（交工 CSV 的輸出不得改變）。**

## 全域限制

- **工作目錄與分支：** 用獨立的 git worktree，不要動主工作目錄。
  - 路徑：`D:\MyProject\GeovisioUpdate-b2`
  - 分支：`upgrade/geovisio-2.15-b2-adapter`（從 `upgrade/geovisio-2.15` 開出）
  - Python 直譯器沿用主目錄的虛擬環境：`D:\MyProject\GeovisioUpdate\.venv\Scripts\python.exe`，**在 worktree 目錄下執行**。
- **絕不 push、絕不 merge 到 `main`。** 完成後合併回 `upgrade/geovisio-2.15` 由 Peter 決定（P3 要等 B2 合併後才開始）。
- **這份文件的所有工作都不需要連任何伺服器。** 不得連線 `192.168.61.x` 的任何 API、資料庫或 Docker；單元測試一律用 mock。不要建立或修改 `.env`。
- **行為保持不變是硬性要求。** 重構前先建立「黃金測試」（見 Task 2），重構後輸出必須逐筆相同。
- 設定集中在 `Settings`，其他模組用 `Settings.ATTR`，不得呼叫 `os.getenv()`。新增設定：可調參數放 `config.toml` + `Settings`。
- 非同步用 `async/await + aiohttp`；`ClientSession` 由 pipeline 注入；重試用 `tenacity`。
- **改任何 symbol 前，有 GitNexus 就先跑 `impact`，並把結果（直接呼叫端、受影響流程、風險等級）寫進 commit 說明；沒有 GitNexus 就 grep 全部呼叫端。** HIGH／CRITICAL 時先回報再改。
- 驗證：`D:\MyProject\GeovisioUpdate\.venv\Scripts\python.exe -m pytest -q`。新測試沿用 `unittest.IsolatedAsyncioTestCase` 風格，不新增 `asyncio_mode` 或 pytest 設定檔。
- ruff：P0 基準有 411 個既有錯誤。只確保**你新增的程式碼不增加錯誤**，既有錯誤與既有風格不要順手改。
- 回應、注釋、commit 說明一律繁體中文。Commit 前讀 `~/.gitmessage`，首行 ≤ 50 字元，一個 commit 一件事。
- 不要額外加功能或做範圍以外的修改。任何和文件描述不符的狀況，**停下來回報，不要自己決定。**

---

## Task 1：耦合稽核（唯讀，不改程式）

**輸出：** `docs/TRACKB_COUPLING_AUDIT.md`

逐一檢視上面事實 #5 的 10 個檔案，以及 `src/upload_pipeline.py`、`src/main.py`。每一處交工相關用語，分類為：

| 分類 | 定義 | 處置 |
|---|---|---|
| **S 標準** | 標準契約本來就該有的概念（例如 `keyname` 作為照片唯一識別、`capture_time`、`lat`、`lon`、`heading`、`semantics`、`annotations`） | 保留 |
| **T 交工專屬** | 只有交工 CSV 才有的欄位或規則（`GPS_X`／`GPS_Y`／`GPSTime` 欄名、`AIpercentage`、`xc/yc/w/h/label` 欄名、`VEHICLE_TYPE` 的分割閾值、`group_id` 的產生方式、CSV 編碼處理） | 移入 `TmsLegacyCsvAdapter` 或其前處理 |
| **G 通用但命名帶交工色彩** | 邏輯是通用的，只是名稱或預設值帶交工色彩（例如 `PROJECT_NAME`） | 保留，必要時改文件說明，不改行為 |

每項列出：檔案與函式名稱（**不要用行號**）、用語、分類、建議處置、風險。

**稽核重點必須回答：**
1. 管線（`upload_pipeline.py`）有哪些地方依賴 DataFrame 欄位名稱？
2. `DuplicateChecker`、`ImageUploader`、`FailureTracker` 是否依賴交工專屬概念，還是只依賴標準的 `StandardImageRecord`／`SequenceBatch`？
3. `Settings.VEHICLE_TYPE` 在標準層的使用範圍。

### 🚦 Gate：稽核完成後停止

把稽核結論（T 類項目清單與建議處置的摘要）交給 Peter。**等 Peter 回覆「可以開始重構」才進 Task 2。**

## Task 2：建立黃金測試（重構前，不改程式）

**檔案：** `tests/test_golden_tms_pipeline_input.py`（新增）

重構前先把「現在的輸出」固定下來，重構後必須逐筆相同：

1. 準備 2 組小型交工 CSV 測試資料（寫在測試內或 `tests/fixtures/`），涵蓋：CP950 與 UTF-8 各一、同一 KeyName 多列辨識框、缺 `speed`／`url` 欄位、跨日、機車與汽車兩種 `VEHICLE_TYPE`（序列分割閾值不同）。
2. 用**現行流程**（`preprocess_to_dataframe` → 依日期與 `group_id` 分組 → `SequenceBatch.from_dataframe`）產生所有 `SequenceBatch`。
3. 將每個 `SequenceBatch` 序列化為可比對的結構（序列標題、日期、序列 semantics、每張照片的 keyname、位置、座標、時間、heading、semantics、annotations 的 shape 與 semantics），存成 golden 檔 `tests/fixtures/golden_tms_batches.json`。
4. 測試：現行流程的輸出必須等於 golden 檔。

**驗證：** `pytest -q` 全綠。
**Commit：** `test(adapter): 建立交工輸入的黃金輸出測試`

## Task 3：管線改用 Adapter 標準介面

**檔案：** `src/adapters/base_adapter.py`、`src/adapters/tms_csv_adapter.py`、`src/upload_pipeline.py`、`src/main.py`（視需要）

**目標：** 管線只認 `adapter.build_date_sequence_batches(...)` 的輸出 `[(date, [SequenceBatch])]`；管線內**不再出現** `GPSTime`、`Date`、`group_id`、`GPS_X` 這類 DataFrame 欄位名稱，也不再直接呼叫 `SequenceBatch.from_dataframe`。

做法（可調整，但要在 commit 說明理由）：
1. 在 `BaseUploadAdapter` 新增（或調整成）單一入口，例如 `load_batches(file_path) -> List[Tuple[date, List[SequenceBatch]]]`，內部由各 Adapter 自行決定如何前處理與分組。保留 `preprocess_to_dataframe`／`build_date_sequence_batches` 作為 `TmsLegacyCsvAdapter` 的內部步驟，**不要破壞既有測試對它們的呼叫**。
2. `SPECIFIED_DATES`／`CUTOFF_DATE` 日期篩選仍在管線，但改用 `date` 物件，不碰 DataFrame。
3. `Settings.VEHICLE_TYPE` 與 `PROJECT_NAME` 的傳遞：序列分割閾值屬於交工專屬（T 類），由 `TmsLegacyCsvAdapter` 讀取；`PROJECT_NAME` 等序列 semantics 由 Adapter 填進 `SequenceBatch.semantics`，管線只轉交。
4. 管線接受 `SequenceBatch`（已有 `isinstance(seq_data, SequenceBatch)` 分支），簡化為只處理 `SequenceBatch`。舊的 DataFrame 分支若仍被其他程式使用，先確認呼叫端再決定，**有疑問就保留並回報**。

**驗證：**
- Task 2 的黃金測試**原樣通過**（輸出逐筆相同）。這是硬性驗收標準。
- 既有測試原樣通過，不要為了讓測試過而改舊測試。
- `grep -n "GPSTime\|group_id\|GPS_X\|from_dataframe" src/upload_pipeline.py` 應無結果（或只剩有充分理由並在 commit 說明的項目）。
- `pytest -q` 全綠。

**Commit：** `refactor(pipeline): 管線改用 Adapter 標準介面`

## Task 4：把交工欄位讀取移進 `TmsLegacyCsvAdapter`

**檔案：** `src/models/schema.py`、`src/adapters/tms_csv_adapter.py`、`src/preprocessing/gps_preprocessor.py`（視稽核結果）

**目標：** `models/schema.py` 只描述標準契約，不認得交工欄位名稱。

1. 把 `StandardImageRecord.from_row()` 與 `SequenceBatch.from_dataframe()` 中讀取交工欄位（`KeyName`、`GPS_X`、`GPS_Y`、`GPSTime`、`AIpercentage`、`xc/yc/w/h/label`、`detections`）的邏輯移到 `TmsLegacyCsvAdapter`（建構 `StandardImageRecord`／`SequenceBatch` 的轉換函式）。
2. 若 `from_row`／`from_dataframe` 仍被既有測試或其他程式呼叫，保留為薄包裝並標註 `Deprecated`，內部委派給 Adapter；**先 grep 全部呼叫端並列在 commit 說明**。
3. `StandardImageRecord` 與 `SequenceBatch` 保留標準欄位與已有的行為（`build_picture_semantics`、`build_annotation_payloads`、`build_collection_semantics`）。

**驗證：** 黃金測試與既有測試原樣通過；`pytest -q` 全綠。
**Commit：** `refactor(models): 交工欄位讀取移入 TmsLegacyCsvAdapter`

## Task 5：`StandardSchemaAdapter` 設計提案（🚦 先停下來）

**不要直接寫程式。** 先提出設計給 Peter 確認。設計依據是 `docs/upload_pipeline_upgrade_plan.md` §2.2 的標準格式，欄位：

```
keyname, capture_time (ISO 8601), lon, lat, heading?, position?, image_path?, is_blurred?,
semantics: [{key, value, action?}],
annotations: [{ bbox_norm | shape_px, label_key?, label_value, confidence?, model_name?, extra_semantics? }]
```

設計提案必須回答：
1. **輸入格式：** JSONL（每行一張照片）為主；是否同時支援 JSON 陣列、CSV（含 `semantics_json`／`annotations_json` 欄位）？建議的最小集合與理由。
2. **序列分組：** 標準輸入若有選填欄位 `sequence_id`／`sequence_title` 就直接用；沒有時怎麼分？**不得沿用機車／汽車的交工閾值。** 提出通用的時間與距離閾值預設值，說明理由與如何在 `config.toml` 設定。
3. **座標轉換：** `bbox_norm`（0~1）轉像素需要影像寬高。上傳模式從哪取得（影像檔本身）？回填模式從哪取得（資料庫 `PictureDBRecord`）？缺寬高時的行為。
4. **驗證與錯誤處理：** 欄位缺失、型別錯誤、座標越界、時間格式錯誤時的處置（建議：先收集前 N 筆錯誤並附行號，全部通過才進入上傳，預設 fail-fast）。
5. **與 `TmsLegacyCsvAdapter` 的行為差異清單。**
6. 範例檔案（`docs/examples/standard_records.jsonl`）的內容草稿，含單框、多框、多邊形、多模型（YOLO 加分割）各一筆。

### 🚦 Gate：提案完成後停止

**等 Peter 回覆「設計確認」才進 Task 6。**

## Task 6：實作 `StandardSchemaAdapter`

依 Task 5 確認的設計實作。

**檔案：** `src/adapters/standard_adapter.py`（新增）、`src/adapters/tms_csv_adapter.py` 的 `get_upload_adapter`（註冊名稱 `standard`）、`src/main.py`（`--adapter standard`）、`src/config/settings.py`／`config.toml`（通用分割閾值，若 Task 5 確認需要）、`docs/examples/standard_records.jsonl`

要求：
- 輸出與 `TmsLegacyCsvAdapter` 相同的 `[(date, [SequenceBatch])]`。
- 不得引用任何交工欄位名稱或 `VEHICLE_TYPE` 閾值。
- 錯誤訊息用繁體中文，附檔名與行號。

**驗證：** 單元測試涵蓋：單框、多框、多邊形、多模型、`bbox_norm` 與 `shape_px` 兩種座標、缺選填欄位、各種錯誤輸入（欄位缺失、型別錯誤、時間格式錯誤、座標越界）、依 `sequence_id` 分組與自動分組。`pytest -q` 全綠。

**Commit：** `feat(adapter): 新增標準格式 StandardSchemaAdapter`

## Task 7：雙來源管線測試

**檔案：** `tests/test_pipeline_two_adapters.py`（新增）

證明拆分有效：用 mock 的 API 客戶端與資料庫，讓**同一份管線與同一個上傳引擎**分別吃：
1. 交工 CSV（`tms_csv`）。
2. 內容語意等價的標準 JSONL（`standard`）。

斷言：兩者產生的「送往 API 的 payload」（序列 semantics、照片 semantics、annotations 的 shape 與 semantics）逐項相同。同樣檢查上傳模式與回填模式。

**驗證：** `pytest -q` 全綠。
**Commit：** `test(pipeline): 驗證兩種輸入來源產生相同 API 載荷`

## Task 8：文件

**檔案：** `src/adapters/README.md`（新增）、`src/config/README.md`（如有新設定）、`docs/TRACKB_COUPLING_AUDIT.md`（補上實際處置結果）

內容：Adapter 介面說明、如何新增第三種輸入來源（逐步）、`standard` 格式規格與範例、`tms_csv` 與 `standard` 的差異。

**Commit：** `docs(adapter): 說明 Adapter 介面與標準輸入格式`

---

## 完成後請回報

1. 每個 Task 的 commit hash 與首行。
2. 稽核結論：T 類項目原本散在哪裡、現在移到哪裡。
3. 黃金測試是否在重構前後都原樣通過（這是最重要的證據）。
4. `grep` 驗證：管線內是否還有交工欄位名稱。
5. 雙來源測試的結果。
6. `pytest -q` 最終結果（通過數量，是否有既有測試被修改）。
7. 保留的 Deprecated 薄包裝清單與理由。
8. 任何和文件描述不符、你停下來沒處理的地方。

**回報後停止。** 合併 `upgrade/geovisio-2.15-b2-adapter` 回 `upgrade/geovisio-2.15` 由 Peter 決定。
