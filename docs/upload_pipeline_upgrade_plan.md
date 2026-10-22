# `GeovisioUpdate` 上傳管線全面評估與升級計畫 (v2)

根據您的回饋，我們將升級架構進一步提升為 **「標準化資料契約 (Canonical Upload Schema) + 可插拔來源轉接器 (Input Adapters) + 雙模式核心引擎（上傳 & 回填）」**：

1. **固定一套核心上傳／回填邏輯與標準欄位格式**：核心上傳器只認「標準化資料模型」，不再與特定專案的 CSV 欄位耦合。
2. **將目前交工案 CSV 封裝為其中一種 Adapter (`tms_csv`)**：同時定義一套「通用標準格式 (`standard_json` / `standard_csv`)」，讓未來不同專案或多模型 AI 辨識 Pipeline（YOLO + 語意分割 + 分類模型）只要輸出標準欄位，就能直接無縫上傳或回填。
3. **支援已上傳照片的屬性回填模式 (`backfill`)**：針對資料庫中既有的 3,128+ 個序列，透過 PostgreSQL 批次比對 `KeyName` 取得 `(collection_id, picture_id, 影像寬高)`，直接補寫序列屬性、車頭方位角 `heading`、照片 `semantics` 與物件 `annotations`。

---

## 1. 整體架構設計：轉接器模式 + 雙模式核心引擎

```mermaid
flowchart LR
    subgraph Sources["多樣化資料來源 (Data Sources)"]
        S1["交工案原始 CSV<br/>(KeyName, AIpercentage, xc, yc...)"]
        S2["未來多模型 AI Pipeline<br/>(YOLO + SegFormer + OCR)"]
        S3["其他專案資料源<br/>(JSONL / 新版 CSV / DB)"]
    end

    subgraph Adapters["來源轉接器層 (src/adapters/)"]
        A1["TmsLegacyCsvAdapter<br/>(解析交工案 CSV + 自動分組 + 算方位角)"]
        A2["StandardSchemaAdapter<br/>(讀取標準固定格式 JSON / CSV)"]
    end

    subgraph Schema["標準化上傳資料契約 (src/models/schema.py)"]
        M["SequenceBatch<br/>├── SequenceMetadata (semantics)<br/>└── List[StandardImageRecord]<br/>      ├── 基礎定位 (lat, lon, time, heading, pos)<br/>      ├── Picture Semantics (key-value 清單)<br/>      └── Annotations (BBox / Polygon + 多模型標籤)"]
    end

    subgraph Core["固定核心引擎 (src/core/)"]
        E1["Mode 1: Upload & Resume<br/>(新照片上傳 + 自動附加 Semantics/Annotations)"]
        E2["Mode 2: Backfill Engine<br/>(針對已上傳照片批次補寫 Heading/Semantics/Annotations)"]
    end

    S1 --> A1 --> M
    S2 --> A2 --> M
    S3 --> A2
    M --> E1
    M --> E2
```

---

## 2. 標準化上傳資訊固定格式 (`src/models/schema.py`)

為了讓未來任何模型辨識（物件偵測 BBox、語意分割 Polygon、全圖分類/佔比）都能共用同一套上傳與回填邏輯，我們定義以下 **固定資料結構**（同時支援 Python Dataclass 與標準 JSON/CSV 匯入格式）：

### 2.1 Python 標準資料模型 (`StandardImageRecord` & `SequenceBatch`)

```python
@dataclass(frozen=True)
class SemanticTag:
    """通用語意標籤 (適用於 Sequence / Picture / Annotation 三個層級)"""
    key: str          # 例如 "speed", "ai_percentage", "seg|sidewalk_ratio", "detection_model[label=標線人行道]"
    value: str        # 統一轉為字串 (上限 2048 字元)
    action: str = "add"  # "add" 或 "delete"

@dataclass(frozen=True)
class StandardAnnotation:
    """標準化局部標註 (支援 BBox 外框與語意分割 Polygon，以及多模型附加資訊)"""
    # 座標二選一：提供像素座標 shape_px，或提供 0~1 正規化 bbox_norm 由系統自動乘上圖片寬高
    shape_px: Optional[ Union[List[int], Dict[str, Any]] ] = None  # [minx, miny, maxx, maxy] 或 GeoJSON Polygon
    bbox_norm: Optional[Tuple[float, float, float, float]] = None  # (xc, yc, w, h) 正規化座標
    
    # 核心辨識結果與多模型溯源資訊 (自動展開為 GeoVisio annotation semantics)
    label_key: str = "detection_label"      # 主標籤 key，例如 "detection_label", "defect", "traffic_sign"
    label_value: str = ""                   # 主標籤值，例如 "標線人行道", "pothole"
    confidence: Optional[float] = None      # 模型信心度 (0~1 或百分比)
    model_name: Optional[str] = None        # 模型名稱與版本，例如 "YOLOv11/1.0"
    extra_semantics: Tuple[SemanticTag, ...] = ()  # 其他自訂屬性 (如 track_id, ocr_text, area_ratio)

@dataclass(frozen=True)
class StandardImageRecord:
    """單張照片的標準化上傳與回填契約"""
    keyname: str                            # 唯一識別碼 (對應檔名 {keyname}.jpg)
    capture_time: str                       # ISO 8601 時間字串
    lon: float                              # 經度 (WGS84 GPS_X)
    lat: float                              # 緯度 (WGS84 GPS_Y)
    position: int                           # 序列內順序 (1..N)
    image_path: Optional[str] = None        # 本地圖片路徑
    img_url: Optional[str] = None           # 遠端圖片 URL (選填)
    heading: Optional[float] = None         # 車頭方位角 (0~360°，可由 Adapter 自動計算)
    is_blurred: bool = True                 # 是否已完成隱私模糊化
    semantics: Tuple[SemanticTag, ...] = () # 照片層級全局標籤 (speed, ai_percentage, seg|*_ratio 等)
    annotations: Tuple[StandardAnnotation, ...] = ()  # 該照片上所有模型辨識出的物件/多邊形

@dataclass
class SequenceBatch:
    """單一序列的標準化封裝"""
    sequence_id: str
    title: str
    capture_date: datetime.date
    semantics: List[SemanticTag]            # 序列層級標籤 (project, subproject, transport, road_name 等)
    records: List[StandardImageRecord]      # 已排序且具備 1..N position 的照片清單
```

### 2.2 未來多模型 AI Pipeline 的標準對接格式 (`standard_json` / `standard_csv`)

當未來其他專案或新的多模型辨識 Pipeline 產出結果時，只需按照以下標準欄位提供 JSONL / JSON（或在 CSV 中提供 `semantics_json` / `annotations_json` 欄位），`StandardSchemaAdapter` 即可直接載入：

```json
{
  "keyname": "2025_0519_083559_027",
  "capture_time": "2025-05-19T08:35:59.000",
  "lon": 121.508763,
  "lat": 25.039813,
  "heading": 87.4,
  "semantics": [
    {"key": "speed", "value": "31"},
    {"key": "seg|road_ratio", "value": "0.42"},
    {"key": "seg|sidewalk_ratio", "value": "0.18"},
    {"key": "ai_pipeline_models", "value": "yolo11@1.2,segformer@2.0"}
  ],
  "annotations": [
    {
      "bbox_norm": [0.5868, 0.7137, 0.3171, 0.3180],
      "label_key": "detection_label",
      "label_value": "標線人行道",
      "confidence": 0.94,
      "model_name": "YOLOv11-sidewalk/1.2"
    },
    {
      "shape_px": {
        "type": "Polygon",
        "coordinates": [[[100, 800], [650, 800], [600, 1080], [100, 1080], [100, 800]]]
      },
      "label_key": "segmentation",
      "label_value": "sidewalk",
      "confidence": 0.89,
      "model_name": "SegFormer-B2/2.0",
      "extra_semantics": [{"key": "area_ratio", "value": "0.18"}]
    }
  ]
}
```

### 2.3 現有交工案 CSV 轉接器 (`TmsLegacyCsvAdapter`)
將目前 [`GPSDataPreprocessor`](file:///D:/MyProject/GeovisioUpdate/src/preprocessing/gps_preprocessor.py#L46-L340) 升級並接上 `TmsLegacyCsvAdapter`：
1. **自動偵測 UTF-8 / CP950 編碼**（修復先前轉 UTF-8 後又用 CP950 讀取導致中文 `label` 亂碼的 Bug）。
2. **同 `KeyName` 多列物件自動聚合**：在 `drop_duplicates(subset=['KeyName'])` 前，將同一張照片的所有 `(xc, yc, w, h, label)` 轉為 `StandardAnnotation` 清單。
3. **自動計算車頭方位角 `heading`** 與分組 `group_id`，並將 `speed`、`AIpercentage` 轉為 `StandardImageRecord.semantics`，輸出為統一的 `SequenceBatch`。

---

## 3. 已上傳照片的屬性回填引擎 (`BackfillEngine`)

針對伺服器上已經上傳的 **3,128+ 個序列**，我們新增獨立的回填模式（可透過設定或 CLI 參數 `--mode backfill` 執行），**完全共用同一套 Adapter 與 `SequenceBatch` 資料結構**：

```mermaid
sequenceDiagram
    participant Adapter as Input Adapter (CSV / JSON)
    participant Backfill as BackfillEngine
    participant DB as PostgreSQL (192.168.61.1:5446)
    participant API as GeoVisio 2.9.0 API (:5000)

    Adapter->>Backfill: 產出標準化 SequenceBatch 清單
    loop 每個 SequenceBatch
        Backfill->>DB: 批次查詢 KeyName 清單<br/>SELECT seq_id, pic_id, width, height, filename
        DB-->>Backfill: 回傳已存在照片的 (collection_id, picture_id, 1920x1080)
        alt 找到對應之 collection_id
            Backfill->>API: PATCH /api/collections/{cid}<br/>(補寫 project, subproject, transport 等序列 semantics)
            par 批次併發回填每張已上傳照片 (受 Semaphore & ResourceMonitor 控制)
                Backfill->>API: PATCH /api/collections/{cid}/items/{pic_id}<br/>(補寫 heading 方位角 + speed, ai_percentage 等 semantics)
                Backfill->>API: POST /api/collections/{cid}/items/{pic_id}/annotations<br/>(將 bbox_norm 乘上 DB 查出的寬高轉像素，寫入 BBox/Polygon 與標籤)
            end
        else DB 中尚未上傳該照片
            Backfill-->>Backfill: 記錄至未上傳清單 (可選擇略過或交由 Upload 模式補傳)
        end
    end
```

### 回填引擎的優勢：
1. **免重新上傳圖片檔**：直接從 PostgreSQL `pictures` 與 `sequences_pictures` 表批次查出 `picture_id` 與原圖像素寬高（`metadata->>'width'`, `metadata->>'height'`，預設 fallback `1920x1080`），不需重傳數百萬張 JPG。
2. **支援冪等性 (Idempotent) 與斷點續填**：
   - GeoVisio `2.9.0` 的 `PATCH .../semantics`（`action: "add"`）與 `POST .../annotations`（相同 `shape` 自動合併標籤）具備天然冪等性。
   - 若透過 DB 預檢發現該照片已有對應的 `pictures_semantics` / `annotations`，還可直接跳過 API 呼叫，讓中斷重跑瞬間完成。

---

## 4. 續傳機制與效能優化（核心引擎層）

在統一為 `SequenceBatch` 與 `StandardImageRecord` 後，原有的續傳與效能問題也一併在核心層徹底解決：

1. **PostgreSQL 毫秒級續傳反查**（取代壞掉的 `find_collection_by_sequence`）：
   - 在 [`DuplicateChecker`](file:///D:/MyProject/GeovisioUpdate/src/optimization/duplicate_checker.py#L97-L136) 新增 `get_sequence_db_state(keynames, title)`，一次查詢取得既有 `collection_id` 以及每張 `keyname` 對應的 `(picture_id, width, height)`。
2. **Resource-Aware 批次延遲**：
   - [`ImageUploader.upload_sequence`](file:///D:/MyProject/GeovisioUpdate/src/api/image_uploader.py#L571-L573) 在 `ResourceMonitor` 狀態為 `safe` 時不再死睡 5~15 秒。
3. **非同步 MD5 計算 (`asyncio.to_thread`) + 批次預載 (`ANY($1::uuid[])`)**。
4. **共用單一 `asyncpg.Pool` 資料庫連線池**。
5. **預綁定 `tenacity` 重試裝飾器** 並修復序列內 `position` 編號（使用 `1..N` 序列內連續排序，而非 DataFrame 全域 index）。

---

## 5. 預計新增與修改檔案清單

| 模組分類 | 檔案路徑 | 變更說明 |
| :--- | :--- | :--- |
| **標準資料契約** | `src/models/schema.py` *(新增)* | 定義 `SemanticTag`、`StandardAnnotation`、`StandardImageRecord`、`SequenceBatch` 及 YOLO 正規化座標轉像素座標工具 |
| **來源轉接器** | `src/adapters/base_adapter.py` *(新增)*<br>`src/adapters/tms_csv_adapter.py` *(新增)*<br>`src/adapters/standard_adapter.py` *(新增)* | • `BaseUploadAdapter` 抽象介面<br>• `TmsLegacyCsvAdapter`：轉換目前交工案 CSV（含多筆辨識聚合與方位角計算）<br>• `StandardSchemaAdapter`：支援未來多模型固定格式 JSON / CSV |
| **資料預處理** | [`src/preprocessing/gps_preprocessor.py`](file:///D:/MyProject/GeovisioUpdate/src/preprocessing/gps_preprocessor.py) | 修正 UTF-8/CP950 讀取邏輯、新增 `aggregate_detections()` 保留一對多辨識框與 `AIpercentage`、新增 `calculate_headings()` 計算車頭方位角 |
| **API 客戶端** | [`src/api/geovisio_api_client.py`](file:///D:/MyProject/GeovisioUpdate/src/api/geovisio_api_client.py) | 對齊 `2.9.0` 簡化 `create_collection`；新增 `patch_collection_semantics()`、`patch_item()`（支援 `heading` 與 `semantics`）、`post_item_annotation()` |
| **DB 檢查與續傳** | [`src/optimization/duplicate_checker.py`](file:///D:/MyProject/GeovisioUpdate/src/optimization/duplicate_checker.py) | 新增 `get_sequence_db_state()`（供續傳與回填使用）、`asyncio.to_thread` MD5 計算、`preload_md5s()` 批次預載、支援注入共用 `db_pool` |
| **核心上傳與回填** | [`src/api/image_uploader.py`](file:///D:/MyProject/GeovisioUpdate/src/api/image_uploader.py) | 改為接收 `StandardImageRecord`；上傳時送出 `override_Exif.GPSInfo.GPSImgDirection` 並在取得 `picture_id` 後自動寫入 `semantics` 與 `annotations`；新增 `backfill_sequence()` 回填模式 |
| **流程與設定** | [`src/upload_pipeline.py`](file:///D:/MyProject/GeovisioUpdate/src/upload_pipeline.py)<br>[`src/config/settings.py`](file:///D:/MyProject/GeovisioUpdate/src/config/settings.py)<br>[`config.toml`](file:///D:/MyProject/GeovisioUpdate/config.toml)<br>[`main.py`](file:///D:/MyProject/GeovisioUpdate/main.py) | 支援選擇 `PIPELINE_MODE` (`upload` / `backfill`) 與 `INPUT_ADAPTER` (`tms_csv` / `standard`)，並集中管理屬性上傳開關 |
| **單元測試** | [`tests/`](file:///D:/MyProject/GeovisioUpdate/tests) | 新增 Schema 轉換、Adapter 聚合、方位角計算、API 呼叫與 Backfill 流程的完整測試 |

---

## 實作確認

若這套 **「標準資料契約 + Adapter 轉接器 + 上傳/回填雙模式」** 的架構設計符合您的規劃，請確認後我們就立即開始實作！
