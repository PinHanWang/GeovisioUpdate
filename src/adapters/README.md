# 資料來源轉接器模組 (src/adapters/)

本模組負責將不同來源或標案的外部資料格式，轉換為核心引擎統一處理的標準化合約：
`List[Tuple[datetime.date, List[SequenceBatch]]]`。

透過轉接器層（Adapter Pattern），GeoVisio 的上傳與回填管線完全與特定專案的 DataFrame 欄位名稱、CSV 編碼及私有分割規則解耦。

---

## 一、Adapter 架構與介面說明

```
             ┌──────────────────────────────────────────────┐
             │         BaseUploadAdapter (抽象基底)          │
             │  - load_batches(file_path)                   │
             │  - preprocess_to_dataframe(file_path)        │
             │  - build_date_sequence_batches(df, path)     │
             └──────────────────────┬───────────────────────┘
                                    │
          ┌─────────────────────────┴─────────────────────────┐
          │                                                   │
┌─────────▼──────────────┐                         ┌──────────▼─────────────┐
│  TmsLegacyCsvAdapter   │                         │  StandardSchemaAdapter │
│ (交工案專案 CSV 轉接)   │                         │ (多模型 AI 標準 JSONL)  │
└────────────────────────┘                         └────────────────────────┘
```

### 核心契約

- **`BaseUploadAdapter.load_batches(file_path: Path) -> List[Tuple[date, List[SequenceBatch]]]`**：
  管線的核心載入入口。將單一輸入檔案解析並封裝為按日期分組的 `SequenceBatch` 清單。
- **`SequenceBatch`**：
  單一序列封裝，包含序列 ID、標題、拍攝日期、專案名稱、運具標籤與標準照片清單（`List[StandardImageRecord]`）。
- **`StandardImageRecord`**：
  單張照片標準契約，包含唯一照片識別碼 `keyname`、經緯座標（`gps_x`, `gps_y`）、拍攝時間（`gps_time`）、連續序號（`seq` 1..N）、方位角（`heading`）、照片層級 `semantics` 與局部標註物件 `annotations`。

---

## 二、轉接器對比：`tms_csv` vs `standard`

| 特性 | `TmsLegacyCsvAdapter` (`tms_csv`) | `StandardSchemaAdapter` (`standard`) |
|---|---|---|
| **輸入格式** | CSV 檔案（自動偵測 UTF-8 / CP950 編碼） | JSONL（行分割 JSON）與 JSON 陣列 |
| **欄位名稱契約** | 舊交工欄位（`KeyName, GPSTime, GPS_X, GPS_Y, speed, url, AIpercentage, xc, yc, w, h, label`） | 標準契約（`keyname, capture_time, lon, lat, heading, semantics, annotations`） |
| **拍攝時間解析** | 從 `KeyName` 命名解析時間（假設為台北時間轉 UTC） | 嚴格要求 ISO 8601 時間字串，且**必須帶時區（Z 或 ±hh:mm）** |
| **序列分組依據** | 讀取 `Settings.VEHICLE_TYPE` 套用交工閾值（CAR: 500s/200m、MOTO: 300s/20m） | 優先依 `sequence_id`；若無則依通用閾值（預設 300s / 100m，哈弗賽距離）自動分組 |
| **序列標題格式** | `{project} Date: {date}; Sequence ID: {id}` | 優先使用 `sequence_title`；顯式 ID 為 `{project} [{date}] Sequence: {id}`；自動分組為 `{project} [{date}] Auto: {first_keyname}` |
| **屬性傳遞** | `speed`, `AIpercentage` 硬編碼為 picture semantics | 任意屬性一律透過 `semantics: [{key, value}]` 彈性傳遞 |
| **標註物件支援** | 僅支援 YOLO 矩形框（自動聚合多列為多框） | 同時支援正規化框 `bbox_norm`、像素框或多邊形 `shape_px` (GeoJSON Polygon)，支援多模型溯源 |

---

## 三、標準輸入格式規格 (`standard`)

### 1. 欄位定義

每筆記錄為一個 JSON 物件（在 `.jsonl` 檔案中每行一個）：

- **`keyname`** (`str`, 必填)：照片唯一識別碼（對應影像檔名 `{keyname}.jpg`）。同檔內不可重複。
- **`capture_time`** (`str`, 必填)：ISO 8601 時間字串，**必須包含時區資訊**（例如 `2026-10-22T08:00:00.000Z` 或 `2026-10-22T16:00:00+08:00`）。
- **`lon`** (`float`, 必填)：WGS84 經度 (-180.0 ~ 180.0)。
- **`lat`** (`float`, 必填)：WGS84 緯度 (-90.0 ~ 90.0)。
- **`heading`** (`float`, 選填)：車頭方位角 (0.0 ~ 360.0°)。缺值時且啟用 `auto_heading` 則自動由相鄰點計算。
- **`sequence_id`** (`str`, 選填)：顯式序列分組識別碼。強烈建議提供。
- **`sequence_title`** (`str`, 選填)：自訂序列標題。
- **`transport`** (`str`, 選填)：運具類型（如 `car`, `motorcycle`, `bike`, `foot`）。
- **`sequence_semantics`** (`List[Dict]`, 選填)：序列層級語意標籤。同一序列內照片若有提供必須保持一致。
- **`semantics`** (`List[Dict]`, 選填)：照片全局標籤 `[{"key": "...", "value": "..."}]`。key ≤ 256 字元，value ≤ 2048 字元。
- **`annotations`** (`List[Dict]`, 選填)：標註物件陣列：
  - `bbox_norm`: `[xc, yc, w, h]` (0.0 ~ 1.0)。若影像寬高未知且無 fallback，則略過。
  - `shape_px`: 像素框 `[minx, miny, maxx, maxy]` 或 GeoJSON Polygon（外環至少 4 點且首尾閉合）。
  - `label_key`: 標籤 key（預設 `"detection_label"`）。
  - `label_value`: 標籤值（如 `"標線人行道"`）。
  - `confidence`: 信心度 (0.0 ~ 1.0)。
  - `model_name`: 模型名稱與版本（如 `"YOLOv11/1.0"`）。
  - `extra_semantics`: 局部自訂標籤清單。

### 2. 範例檔案

請參考 [docs/examples/standard_records.jsonl](../../docs/examples/standard_records.jsonl)。

---

### 3. 輸入檔案探索與執行範例

資料夾掃描的副檔名由 Adapter 宣告（`input_extensions`）：`tms_csv` 收 `.csv`；`standard` 收 `.jsonl` 與 `.json`。
掃描不遞迴、不分大小寫、依檔名排序；單檔模式（`CSV_FILE_PATH`）不限副檔名。

**方式 A：資料夾模式**（資料夾內放多個 `.jsonl`／`.json`）

```powershell
$env:CSV_FOLDER_PATH = "D:\data\ai_output"     # 變數名稱雖叫 CSV_，對標準格式指的是 .jsonl／.json 資料夾
$env:IMAGE_BASE_PATH = "D:\data\images"        # 上傳模式需要；回填模式必須非空但不會讀取照片
python -m src.main --adapter standard
```

**方式 B：單檔模式**

```powershell
# .env：CSV_FOLDER_PATH 要「留空白」（寫成 CSV_FOLDER_PATH=），不是移除整行
#       CSV_FILE_PATH=D:\data\ai_output.jsonl
python -m src.main --adapter standard
```

**回填既有照片：**

```powershell
python -m src.main --mode backfill --adapter standard
python -m src.main --mode backfill --adapter standard --dry-run   # 預覽，不寫入
```

> **`bbox_norm`（正規化外框）如何換算成像素：**
> - 讀檔時若能取得影像寬高（`IMAGE_BASE_PATH/{keyname}.jpg` 的檔案標頭，或 `[adapter.standard] fallback_image_size`），立刻換算。
> - 取不到時**不會丟棄**，會保留 `bbox_norm`，等寫入時再用實際寬高換算：上傳模式用伺服器回應的影像尺寸，回填模式用資料庫 `pictures.metadata` 的寬高（所以回填不需要照片檔）。
> - 只有寫入時兩邊都取不到寬高，才會套用 `config.toml` 的 `default_image_width`／`default_image_height`（預設 1920×1080）。
> - `shape_px`（像素外框或多邊形）本來就不需要寬高。

---

## 360 全景輸入

標準 JSONL 是平面與 360 全景共用的公定格式，**360 不新增任何欄位**，完全沿用第三節的欄位定義。

### 與平面的差異

| 項目 | 平面 | 360 全景 |
|---|---|---|
| **照片規格** | 一般比例照片 | 2:1 等距長方全景照片（例如 `7680×3840`） |
| **`heading` 意義** | 車頭方位角（0～360°） | 同為車頭方位角（0～360°）；全景畫面中央對應車頭方向 |
| **XMP `GPano`** | 不使用 | 檔內含 `XMP-GPano:ProjectionType=equirectangular`、`FullPanoWidthPixels`、`FullPanoHeightPixels` |
| **上傳程式** | `python -m src.main` | `python -m src.pano` |

### `keyname` 命名規則（360）

- 格式：`YYYYMMDDHHMMSSMMM_NNNNNNNNN`（例如 `20260101000000000_000000001`）。
- 前 17 碼為該張影格的 **UTC 擷取時間（精確到毫秒）**，後段為 9 位補零影格序號。
- 實際拍攝時間一律以 `capture_time`（帶時區 ISO 8601）為準。

### 360 範本檔

請參考 [docs/examples/standard_records_360.jsonl](../../docs/examples/standard_records_360.jsonl)。

---

## 四、預期處理規模與記憶體特性

> [!NOTE]
> `StandardSchemaAdapter` 為了保證序列切分與標題生成的**絕對確定性 (Deterministic)**，會先對整個輸入檔案執行前置校驗，並將記錄載入至記憶體嚴格依照 `(collection_date, capture_time, keyname)` 排序後再切分序列。

- **適用規模**：單一檔案 1,000 ~ 50,000 筆影像記錄（一般單日街景辨識任務）。
- **超大規模建議**：若單次處理筆數超過 100,000 筆，建議在資料產出端先按「日期」或「拍攝批次」拆分為獨立的 `.jsonl` 檔案，由 Pipeline 逐檔處理與釋放記憶體。

---

## 五、如何新增第三種輸入來源（逐步指南）

若未來有新標案或第三方系統（例如某市府專案的 Shapefile/GeoPackage、或特定雲端辨識輸出的 XML）：

1. **建立 Adapter 類別**：
   在 `src/adapters/` 下新增檔案（例如 `my_project_adapter.py`），繼承 `BaseUploadAdapter`：
   ```python
   from pathlib import Path
   from src.adapters.base_adapter import BaseUploadAdapter
   from src.models.schema import SequenceBatch

   class MyProjectAdapter(BaseUploadAdapter):
       def load_batches(self, file_path: Path) -> list[tuple[datetime.date, list[SequenceBatch]]]:
           # 1. 讀取並驗證檔案
           # 2. 封裝 StandardImageRecord 與 SequenceBatch
           # 3. 回傳 [(date, [SequenceBatch, ...]), ...]
           ...
   ```
2. **在工廠函式註冊**：
   在 `src/adapters/tms_csv_adapter.py`（或 `src/adapters/__init__.py`）的 `get_upload_adapter` 加入名稱匹配：
   ```python
   if name in ("my_project", "my_custom"):
       from src.adapters.my_project_adapter import MyProjectAdapter
       return MyProjectAdapter()
   ```
3. **在 CLI 參數支援**：
   在 `src/main.py` 的 `--adapter` choices 加入新轉接器名稱。
4. **撰寫測試驗證**：
   在 `tests/` 下新增單元測試，驗證 `load_batches` 能產出符合管線標準的 `SequenceBatch`。
