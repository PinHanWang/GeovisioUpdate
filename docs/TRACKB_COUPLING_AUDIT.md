# 軌 B2：統一上傳與交工邏輯耦合稽核報告 (Task 1)

**日期：** 2026-10-22  
**工作目錄：** `D:\MyProject\GeovisioUpdate-b2`  
**分支：** `upgrade/geovisio-2.15-b2-adapter`

---

## 一、分類標準

| 分類 | 定義 | 處置方式 |
|---|---|---|
| **S 標準 (Standard)** | 標準契約本來就該有的概念（例如 `keyname` 作為照片唯一識別碼、`capture_time`、`lat`、`lon`、`heading`、`semantics`、`annotations`） | 保留 |
| **T 交工專屬 (TMS-specific)** | 只有交工 CSV 才有的欄位或規則（`GPS_X`／`GPS_Y`／`GPSTime` 原始欄名、`xc/yc/w/h/label` 原始欄名、`VEHICLE_TYPE` 的分割閾值、`group_id` 的產生方式、CSV 編碼處理、檔名時間解析、序列標題格式字串） | 移入 `TmsLegacyCsvAdapter` 或其專屬前處理模組 |
| **G 通用但帶交工色彩 (General / Legacy-named)** | 邏輯本身通用，但命名或預設值帶交工專案色彩（例如 `PROJECT_NAME`、`transport` 標籤的 `vehicle_type`、`speed`、`ai_percentage`、`gps_x`、`gps_y`、`gps_time`） | 保留不改名、不刪欄位，守住行為不變；註明欄位對應關係；新 Adapter 將標準欄位對應過去，其餘屬性走 semantics |

---

## 二、重點問題回答

### 1. 管線（`upload_pipeline.py`）有哪些地方依賴 DataFrame 欄位名稱？

- **`group_by_date(self, df)`**：檢查並讀取 `'GPSTime'` 欄位轉成 datetime，衍生建立 `'Date'` 欄位進行 `df.groupby('Date')`。
- **`upload_date_group(self, collection_date, group_data)`**：檢查 `'group_id' not in group_data.columns`，並執行 `group_data.groupby('group_id')`。
- **`upload_single_sequence(self, seq_data, ...)`**：支援傳入 `pd.DataFrame`，此分支直接呼叫 `SequenceBatch.from_dataframe(seq_df=seq_data, ...)`（內部又依賴 `GPSTime` 與 `KeyName`）。
- **全域常數與未解耦引用**：定義了 `_VEHICLE_THRESHOLDS` 常數（CAR 500s/200m、MOTORCYCLE 300s/20m），並在頂部引用了 `from src.preprocessing.gps_preprocessor import data_preprocessing`。

**處置建議：** 管線應改呼叫 `adapter.build_date_sequence_batches(...)`（或 `adapter.load_batches(...)`），直接獲得 `List[Tuple[date, List[SequenceBatch]]]`。管線只依賴 `date` 與 `SequenceBatch`，完全移除對 DataFrame、`GPSTime`、`Date`、`group_id` 的直接存取。

---

### 2. `DuplicateChecker`、`ImageUploader`、`FailureTracker` 是否依賴交工專屬概念？

- **`DuplicateChecker`**：
  - **不依賴**交工專屬欄位概念。
  - 其內部以 `keyname`（對應影像檔名 `keyname.jpg`）比對 PostgreSQL `pictures.metadata->>'originalFileName'`，以及以 `title` 反查序列。所有方法參數皆為 `keyname: str` 或 `keynames: List[str]`，屬於 S 標準概念。
  - 但請注意：`get_sequence_db_state(title)` 依賴標題精確比對，而標題格式原本是由交工約定生成（詳見下述第 4 節「標題格式耦合」）。
- **`FailureTracker`**：
  - **不依賴**交工專屬概念。
  - 其內部記錄結構使用 `'KeyName': keyname`，呼叫介面為 `record_failure(keyname: str, ...)`，純屬影像識別主鍵記錄，屬於 S 標準概念。
- **`ImageUploader`**：
  - 上傳與回填核心（`upload_single_image`、`write_picture_metadata`）**只依賴 `StandardImageRecord`**（讀取 `record.keyname`、`record.formatted_gps_time`、`record.gps_x`、`record.gps_y`、`record.build_picture_semantics()`、`record.build_annotation_payloads()`）。
  - **唯一耦合處：** `ImageUploader._normalize_to_records(self, data)` 包含接受 `pd.DataFrame` 的分支，直接檢查 `row.get("KeyName")`、`row.get("GPSTime")` 並呼叫 `StandardImageRecord.from_row(row, seq=seq_pos)`。此分支為舊式相容代碼。
  - **處置建議：** 在 Task 3/4 重構時，將 `upload_sequence` 統一轉為接收 `SequenceBatch` 或 `List[StandardImageRecord]`；DataFrame 分支若仍需保留向下相容，應改由 Adapter 轉換或標註 Deprecated。

---

### 3. `Settings.VEHICLE_TYPE` 在標準層的使用範圍

- **標準模型層（`models/schema.py`）**：
  - `SequenceBatch` 具有屬性 `vehicle_type: str = ""`。
  - 在 `build_collection_semantics()` 中，若有 `vehicle_type`，會將其映射為 GeoVisio STAC 的語意標籤 `transport: car / motorcycle / bike / foot`。這是標準語意（屬於 G 類，通用交通方式標籤）。
- **交工轉接與前處理層（`tms_csv_adapter.py` / `gps_preprocessor.py`）**：
  - `Settings.VEHICLE_TYPE`（CAR / MOTORCYCLE）被用來選取 `TMS_VEHICLE_THRESHOLDS`（時間 300s/500s、距離 20m/200m）做軌跡分段（產生 `group_id`）。
  - **這是交工案專屬邏輯（T 類）。**
- **處置建議：** 序列分段閾值應完全封閉在 `TmsLegacyCsvAdapter` 內讀取 `Settings.VEHICLE_TYPE`；未來的 `StandardSchemaAdapter` 絕不可引用 `Settings.VEHICLE_TYPE` 作為分割閾值依據。

---

### 4. 標題格式耦合（新增補充）

- **現況分析**：
  - `SequenceBatch.from_dataframe` 產生的序列標題格式為：`"{project_name} Date: {collection_date}; Sequence ID: {seq_id}"`。
  - `GeoVisioAPIClient.find_collection_by_sequence(project_name, collection_date, seq_id)` 內部透過正規表示式或字串比對解析標題中的 `Sequence ID: {seq_id}` 來找到既有的 Collection。
  - `DuplicateChecker.get_sequence_db_state(title)` 依據完整的 `title` 反查 PostgreSQL `collections.title`。
  - 這些都是交工專案特有的標題約定。
- **處置原則**：
  - **標題產生邏輯移入 `TmsLegacyCsvAdapter`**：交工 CSV 的標題繼續維持上述既有格式，確保既有資料庫中的 Collection 能百分之百反查成功。
  - **`find_collection_by_sequence` 行為保持不變**：本輪重構不改動 API Client 的搜尋邏輯，只記錄為「剩餘耦合 (Remaining Coupling)」。
  - **Task 5 標準設計要求**：Task 5 的 `StandardSchemaAdapter` 必須定義其序列標題生成規則，確保**確定性 (Deterministic) 且唯一 (Unique)**，並說明續傳與回填如何安全依賴此標題。

---

### 5. 欄位分類修正與對應關係（新增補充）

為守住「行為完全不變」，本輪重構**不改名、不刪除** `StandardImageRecord` 上的既有欄位：

| 欄位名稱 | 原分類 | 修正分類 | 說明與跨 Adapter 對應關係 |
|---|---|---|---|
| `gps_x` | S | **G** | 實質代表經度 (lon)。新標準格式輸入 `lon` 對應至 `record.gps_x`。 |
| `gps_y` | S | **G** | 實質代表緯度 (lat)。新標準格式輸入 `lat` 對應至 `record.gps_y`。 |
| `gps_time` | S | **G** | 實質代表拍攝時間 (capture_time)。新標準格式輸入 `capture_time` 對應至 `record.gps_time`。 |
| `speed` | S/T | **G** | 速度屬性，保留於 `StandardImageRecord`，自動轉入 picture semantics `speed`。 |
| `ai_percentage` | T | **G** | AI 辨識比例，保留於 `StandardImageRecord`，自動轉入 picture semantics `ai_percentage`。 |
| 其他擴充屬性 | - | **S** | `StandardSchemaAdapter` 中其餘非標準幾何定位屬性，一律裝入 `semantics: Tuple[SemanticTag, ...]`。 |

---

## 三、各檔案詳細稽核清單

### 1. `src/adapters/tms_csv_adapter.py`

| 函式／區塊名稱 | 用語／邏輯 | 分類 | 建議處置 | 風險 |
|---|---|---|---|---|
| 全域常數 `TMS_VEHICLE_THRESHOLDS` | `CAR` (500s, 200m), `MOTORCYCLE` (300s, 20m) | **T** | 保留在本模組內，作為交工案專用分群閾值 | 低 |
| `TmsLegacyCsvAdapter.__init__` | `self.vehicle_type`, `Settings.VEHICLE_TYPE`, `self.project_name` | **T / G** | 保留於此 Adapter，由建構式或 Settings 提供預設 | 低 |
| `TmsLegacyCsvAdapter.preprocess_to_dataframe` | 呼叫 `data_preprocessing` 解析交工 CSV 欄位 | **T** | 屬於交工前處理標準流程，保留於此 Adapter | 低 |
| `TmsLegacyCsvAdapter.build_date_sequence_batches` | 檢查與使用 `GPSTime`、`Date`、`group_id`，產生交工格式標題，呼叫 `SequenceBatch` 建構 | **T** | 保留於此 Adapter 作為 DataFrame 轉標準 Batch 的核心邏輯 | 低 |
| `get_upload_adapter` | `adapter_name`, 預設 `tms_csv` | **S / G** | 保留工廠函式，後續擴充註冊 `standard` | 低 |

---

### 2. `src/api/geovisio_api_client.py`

| 函式／區塊名稱 | 用語／邏輯 | 分類 | 建議處置 | 風險 |
|---|---|---|---|---|
| `GeoVisioAPIClient.get_uploaded_keynames` | `get_uploaded_keynames(collection_id)`，解析 items 的 `original_file_name`（去掉 `.jpg`）收集為 set | **S** | 保留。`keyname` 作為影像唯一識別名稱，為系統標準概念 | 低 |
| `GeoVisioAPIClient.find_collection_by_sequence` | 比對與解析 `title` 中的 `Sequence ID:` | **T / G** | 記錄為剩餘耦合，本輪維持現狀不變，以確保交工舊資料續傳不壞 | 低 |

---

### 3. `src/api/image_uploader.py`

| 函式／區塊名稱 | 用語／邏輯 | 分類 | 建議處置 | 風險 |
|---|---|---|---|---|
| `ImageUploader.write_picture_metadata` | `record.keyname`, `record.build_picture_semantics()`, `record.build_annotation_payloads()` | **S** | 保留，完全依賴標準化契約 | 低 |
| `ImageUploader.upload_single_image` | `record.keyname`, `record.formatted_gps_time`, `record.gps_x`, `record.gps_y`, `image_path = f"{keyname}.jpg"` | **G / S** | 保留。`keyname` 為影像主鍵，座標為經緯數值 | 低 |
| `ImageUploader._normalize_to_records` | `isinstance(data, pd.DataFrame)` 分支，檢查 `row.get("KeyName")`、`row.get("GPSTime")`、呼叫 `StandardImageRecord.from_row` | **T** | 標註 Deprecated；未來主流程只傳入 `SequenceBatch` 或 `List[StandardImageRecord]` | 中 |

---

### 4. `src/config/logging_config.py`

| 函式／區塊名稱 | 用語／邏輯 | 分類 | 建議處置 | 風險 |
|---|---|---|---|---|
| 註解與日誌範例 | `KeyName: %s`、`src.preprocessing.gps_preprocessor` logger 配置 | **S / G** | 保留，僅為日誌字串格式與既有模組 logger 設定 | 無 |

---

### 5. `src/config/settings.py`

| 函式／區塊名稱 | 用語／邏輯 | 分類 | 建議處置 | 風險 |
|---|---|---|---|---|
| `Settings.PROJECT_NAME` | `PROJECT_NAME: str = os.getenv("PROJECT_NAME", "DefaultProject")` | **G** | 保留。通用專案識別名稱，序列預設標籤使用 | 低 |
| `Settings.VEHICLE_TYPE` | `VEHICLE_TYPE: str = os.getenv("VEHICLE_TYPE", "CAR")` | **T** | 保留設定項，但僅由 `TmsLegacyCsvAdapter` 使用，標準層不依賴其決定分段閾值 | 低 |
| `Settings.INPUT_ADAPTER` | `INPUT_ADAPTER: str = _env_str("INPUT_ADAPTER", ..., "tms_csv")` | **S** | 保留。供系統決定載入哪一個 Adapter | 低 |

---

### 6. `src/models/schema.py`

| 函式／區塊名稱 | 用語／邏輯 | 分類 | 建議處置 | 風險 |
|---|---|---|---|---|
| `StandardImageRecord` 欄位 | `keyname`, `gps_time`, `gps_x`, `gps_y`, `seq`, `heading`, `speed`, `ai_percentage`, `semantics`, `annotations` | **G / S** | 保留不更動欄位名稱與型別，守住行為不變 | 低 |
| `StandardImageRecord.from_row` | 讀取交工專屬欄位：`KeyName`, `GPSTime`, `GPS_X`, `GPS_Y`, `speed`, `url`, `heading`, `AIpercentage`, `detections`, `xc/yc/w/h/label` | **T** | **核心重構點**：交工 CSV 欄位讀取與轉換邏輯移入 `TmsLegacyCsvAdapter`；`from_row` 保留為 Deprecated 薄包裝 | 中 |
| `SequenceBatch` 屬性 `vehicle_type` 與 `build_collection_semantics` | `vehicle_type` 轉 `transport: car/motorcycle/bike/foot` | **G** | 保留。符合 STAC / GeoVisio 規範的通用運具語意標籤 | 低 |
| `SequenceBatch.from_dataframe` | 依 `GPSTime` 排序、依賴 `KeyName` 與固定標題格式字串 | **T** | **核心重構點**：移入 `TmsLegacyCsvAdapter`；`from_dataframe` 保留為 Deprecated 薄包裝 | 中 |
| `SequenceDBState.uploaded_keynames` | 回傳已上傳 `keyname` 集合 | **S** | 保留。標準識別主鍵 | 低 |

---

### 7. `src/optimization/duplicate_checker.py`

| 函式／區塊名稱 | 用語／邏輯 | 分類 | 建議處置 | 風險 |
|---|---|---|---|---|
| `preload_keynames` / `check_keyname_exists` / `get_sequence_db_state` | 接收 `keyname` 或 `keynames`，查詢 PostgreSQL 比對檔名與標題 | **S / T** | 保留。依賴檔名主鍵與標題反查，標題格式由 Adapter 提供 | 低 |

---

### 8. `src/preprocessing/gps_preprocessor.py`

| 函式／區塊名稱 | 用語／邏輯 | 分類 | 建議處置 | 風險 |
|---|---|---|---|---|
| 全模組 (`GPSDataPreprocessor`) | 檔名時間解析 (`parse_keyname_to_gpstime`)、多框聚合、交工欄位、CAR/MOTORCYCLE 閾值切分 (`split_groups`) | **T** | 保留為交工專屬前處理模組，僅由 `TmsLegacyCsvAdapter` 調用，管線不再直接引用 | 低 |

---

### 9. `src/reporting/failure_tracker.py`

| 函式／區塊名稱 | 用語／邏輯 | 分類 | 建議處置 | 風險 |
|---|---|---|---|---|
| `record_failure` 及內部字典 | `keyname: str`, 記錄字典 `'KeyName': keyname` | **S** | 保留。純字串標識符，供追蹤失敗影像 | 低 |

---

### 10. `src/tools/check_duplicates.py`

| 函式／區塊名稱 | 用語／邏輯 | 分類 | 建議處置 | 風險 |
|---|---|---|---|---|
| `check_keyname_duplicates` / `check_keyname_md5_mismatch` | 比對 PostgreSQL 中的 `originalFileName` 去副檔名作為 keyname | **S** | 保留。維運排錯獨立腳本，不影響主管線架構 | 低 |

---

### 11. `src/upload_pipeline.py`

| 函式／區塊名稱 | 用語／邏輯 | 分類 | 建議處置 | 風險 |
|---|---|---|---|---|
| 全域常數 `_VEHICLE_THRESHOLDS` | CAR (500s/200m), MOTORCYCLE (300s/20m) | **T** | 自管線移除，閾值由 Adapter 自行管理 | 低 |
| 頂部 import | `from src.preprocessing.gps_preprocessor import data_preprocessing` | **T** | 自管線移除，管線只透過 Adapter 介面取得資料 | 低 |
| `group_by_date` | 檢查並轉換 `GPSTime`，新增 `Date` 欄位 | **T** | 重構移除或廢棄，管線改直接自 Adapter 取得以 `datetime.date` 分組的清單 | 中 |
| `upload_date_group` | 檢查 `'group_id'` 欄位並執行 `group_data.groupby('group_id')` | **T** | 改為接收已分組之 `List[SequenceBatch]` 迴圈處理，完全不碰 DataFrame 與 `group_id` | 中 |
| `upload_single_sequence` | `SequenceBatch.from_dataframe(...)` 分支，傳遞 `Settings.VEHICLE_TYPE` | **T** | 簡化為只處理 `SequenceBatch`（若保留相容分支，則轉交 Adapter 處理） | 中 |
| `_process_single_csv` | 呼叫 `process_csv_file` 取得 DataFrame 再自行分日期與序列 | **T** | 改為直接呼叫 `adapter.build_date_sequence_batches(...)`（或 `load_batches`），直接取得 `[(date, [SequenceBatch])]` | 中 |

---

### 12. `src/main.py`

| 函式／區塊名稱 | 用語／邏輯 | 分類 | 建議處置 | 風險 |
|---|---|---|---|---|
| `parse_args` / `main` | `--adapter` 參數，設定 `Settings.INPUT_ADAPTER` 並傳入 Pipeline | **S** | 保留。符合架構設計，後續支援 `--adapter standard` | 低 |

---

## 四、Task 1 稽核結論與重構處置摘要

1. **S 類（標準概念，全數保留）**：
   - `keyname`：作為照片唯一標識符（檔名不含 `.jpg`），貫穿全管線。
   - 方位角（`heading`）、`semantics`、`annotations` 均為標準契約核心。
2. **T 類（交工專屬，集中收斂至 `TmsLegacyCsvAdapter`）**：
   - 欄位名稱依賴：`GPSTime`, `GPS_X`, `GPS_Y`, `group_id`, `AIpercentage`, `xc, yc, w, h, label`，以及從 `KeyName` 命名解析時間之邏輯，全部只留在 `src/adapters/tms_csv_adapter.py` 與 `src/preprocessing/gps_preprocessor.py`。
   - 標題格式：`{project_name} Date: {date}; Sequence ID: {seq_id}` 生成邏輯由 `TmsLegacyCsvAdapter` 掌管。
   - 分割閾值：`_VEHICLE_THRESHOLDS` 自 `upload_pipeline.py` 移除，由 `TmsLegacyCsvAdapter` 自行按 `vehicle_type` 管理。
   - 物件模型解耦：`StandardImageRecord.from_row` 與 `SequenceBatch.from_dataframe` 內之交工欄位解析移入 `TmsLegacyCsvAdapter`，原方法保留為 Deprecated 薄轉發。
   - 管線標準化：`upload_pipeline.py` 改由 `adapter.build_date_sequence_batches`（或 `load_batches`）取得 `[(date, [SequenceBatch])]`，徹底剔除 `GPSTime`、`Date`、`group_id`。
3. **G 類（通用但帶交工色彩，保留語意，不改名不刪欄位）**：
   - `speed`、`ai_percentage`、`gps_x`、`gps_y`、`gps_time`、`PROJECT_NAME`、`vehicle_type`。本輪重構維持既有命名與屬性，新 Adapter（`StandardSchemaAdapter`）負責將 `lon`/`lat`/`capture_time` 對應映射。


---

## 五、實際處置與驗證結果 (Task 8 補充)

截至 2026-10-22，全案 8 個 Task 已全數落地完成，驗證結果如下：

1. **黃金測試原樣通過 (Task 2 / Task 3 / Task 4)**：
   - 建立 `tests/test_golden_tms_pipeline_input.py` 固定現行輸出（含 CAR/MOTORCYCLE、CP950/UTF-8、跨日、多框聚合、缺失選填欄位）。
   - 在 Task 3 管線改用 Adapter 標準介面與 Task 4 移轉交工欄位至 `TmsLegacyCsvAdapter` 後，黃金測試原樣 100% 逐筆比對完全相同，保證了交工案舊輸出的絕對不變。
2. **管線徹底解耦 (Task 3)**：
   - `upload_pipeline.py` 改由 `adapter.load_batches(...)` 作為唯一資料載入合約，直接取得 `[(date, [SequenceBatch])]`。
   - 執行 `grep -n "GPSTime\|group_id\|GPS_X\|from_dataframe" src/upload_pipeline.py` 結果為 **0 筆**。
   - 移除了管線頂部的 `_VEHICLE_THRESHOLDS` 常數與 `gps_preprocessor` 引入。
3. **模型層純粹化 (Task 4)**：
   - `models/schema.py` 移除所有交工 CSV 欄位名稱（`KeyName, GPSTime, GPS_X, GPS_Y, AIpercentage, xc/yc/w/h/label`）。
   - `from_row` 與 `from_dataframe` 保留為 Deprecated 薄轉發包裝，實質邏輯與標題生成全部集中在 `src/adapters/tms_csv_adapter.py`。
4. **標準轉接器落地 (Task 6)**：
   - 新增 `StandardSchemaAdapter` (`src/adapters/standard_adapter.py`)，支援標準 JSONL / JSON。
   - 實作前置 Fail-fast 嚴格校驗（時區必須、多邊形閉合、keyname 唯一、屬性長度邊界）。
   - 自動分組採用哈弗賽距離（300s / 100m），標題格式為 `{project} [{date}] Auto: {first_keyname}`，不依賴 `VEHICLE_TYPE`。
5. **雙來源等價性驗證 (Task 7)**：
   - 新增 `tests/test_pipeline_two_adapters.py`，驗證同一管線在 `upload` 與 `backfill` 模式下，吃交工 CSV 與標準 JSONL 產生的 API 載荷（Collection Semantics, Picture Semantics, Annotations）逐項完全相等。
6. **最終測試結果**：
   - 全套測試 24 個單元測試全數通過（`24 passed in 1.51s`），既有測試無一被破壞。
