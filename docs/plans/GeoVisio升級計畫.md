# GeoVisio `2.9.0` ➔ `2.15.1` 全系統升級與 `GeovisioUpdate` 適配規劃書

> [!IMPORTANT]
> **目標版本更新（2026-10-22）：** 查證 Docker Hub，`panoramax/api` 最新正式版是 **2.16.0**（2026-10-01），本文件中的 2.15.1 為當時的假設，現為**備案**。執行以 `docs/gemini-handoff/` 下的交接文件為準。內網 2.9.0 實測已有精簡版 `/api/upload_sets`（見 `docs/api-specs/geovisio-2.9.0-specs.json`），本文件「UploadSet 是 2.15.1 新功能」的說法不精確。


本規劃書評估將現行街景平台從 **GeoVisio `2.9.0`** 直接升級至最新穩定版 **`2.15.1`** 的完整工程方案，涵蓋兩大核心部分：
1. **Part A — 伺服器端升級規劃**（`D:\MyProject\MaasPanoramax\docker-compose.yml` / 正式機 `192.168.61.1` `D:\geovisio_dev`）
2. **Part B — 上傳與回填引擎升級規劃**（`D:\MyProject\GeovisioUpdate` 全面切換至 `2.15.1` 原生 `UploadSet` 一階段上傳與直達路由）

> [!IMPORTANT]
> **目前進度狀態 (`feat/standard-upload-and-backfill`)**：
> 先前實作的標準化資料結構（`StandardImageRecord` / `SequenceBatch`）、`TmsLegacyCsvAdapter`、UTF-8/CP950 自動偵測、同圖多物件辨識框聚合，以及回填智慧覆寫（Smart Upsert）已完成整理並分為 3 個 Commit 提交：
> - `7a13a2f`: `feat(models,adapters): 建立標準化上傳資料契約與 TMS CSV 轉換介面`
> - `6e34d32`: `feat(api,optimization): 支援屬性與標註回填、智慧覆寫 (Smart Upsert) 與共用連線池`
> - `69d2557`: `test(pipeline): 新增標準化結構、多物件聚合與智慧覆寫回填單元測試`
>
> 本規劃書經審查確認後，才會開始執行 `2.15.1` 升級與程式碼適配。

---

## Part A：GeoVisio 伺服器升級評估與規劃（`2.9.0` ➔ `2.15.1`）

### A.1 現況部署架構盤點

根據 `D:\MyProject\MaasPanoramax\docker-compose.yml` 與 `D:\MyProject\MaasPanoramax\README.md`，目前伺服器架構如下：

| 服務名稱 | 目前映像檔 / 版本 | 埠號與角色 | 升級影響評估 |
| :--- | :--- | :--- | :--- |
| `api` / `api-gunicorn` | `panoramax/api:latest` (目前實際為 `2.9.0`) | Host `5000` (`ssl-api`) / Host `3000` (`gunicorn`，掛載子路徑 `/GeovisioBackend`) | **核心升級對象**：明確鎖定版本標籤 `GEOVISIO_IMAGE_TAG=2.15.1` |
| `background-worker` | `panoramax/api:latest` (5 Replicas) | 背景縮圖、模糊化與衍生圖處理 (`picture-worker`) | **核心升級對象**：與 `api` 共用同一個映像檔標籤 `2.15.1` |
| `migrations` | `panoramax/api:latest` (`command: db-upgrade`) | 啟動時自動執行資料庫 Schema 遷移 | **核心升級對象**：啟動時會自動透過 `yoyo-migrations` 將 PostgreSQL 由 `2.9.0` 遷移至 `2.15.1` |
| `db-pg-geovisio` | `postgis/postgis:16-3.4` | Host `5446` ➔ Container `5432`<br>Volume: `geovisio_postgres_data_v16_dev` | **無需更換映像檔**：PostgreSQL 16 + PostGIS 3.4 完全符合 `2.15.1` 要求 |
| `website` | `tms-panoramax-website:geovisio-3.7.1` | Host `5001` ➔ Container `3000`<br>掛載子路徑 `/Geovisio/`（含 TMS 白標化） | **向後相容**：現有 `3.7.1` 前端可直接讀寫 `2.15.1` API；可選擇維持 `3.7.1` 或後續獨立升級前端 |
| `auth` | `quay.io/keycloak/keycloak:20.0.1` | Host `8183` | **無需變更**：OIDC 協定與設定完全相容 |

---

### A.2 資料庫與實體照片遷移風險評估

1. **實體照片檔案（`/host_mnt/d/geovisio_dev/pic_data`）**：
   - **零變動風險**：`2.9.0` 至 `2.15.1` 的衍生圖與原圖儲存目錄結構（`/data/geovisio`）完全相同，既有照片不需重新切圖或搬移。
2. **PostgreSQL 資料庫 Schema 變更（`db-upgrade`）**：
   - `2.9.0` ➔ `2.15.1` 的資料庫遷移均為**新增型（Additive）與索引最佳化**：
     - `pictures` / `sequences` / `upload_sets` 新增 `visibility` 欄位（遷移腳本會自動將既有狀態轉換為對應的可見度 `'anyone'` / `'owner-only'`）。
     - `pictures` 新增 3D 姿態角欄位（`pitch`、`roll`、`yaw`）。
     - 新增所有權移轉紀錄表（`transfers`）與統計視圖。
   - `GeovisioUpdate` 在 `src/optimization/duplicate_checker.py` 查詢的核心資料表（`pictures`、`sequences`、`sequences_pictures`、`pictures_semantics`、`annotations`、`annotations_semantics`、`sequences_semantics`、`job_queue`）欄位結構均保留向後相容。

---

### A.3 伺服器升級標準作業程序（SOP）與無損回滾方案

> [!CAUTION]
> 執行 `migrations` (`db-upgrade`) 前，**必須先完成 PostgreSQL 完整備份與舊版 Docker Image 標籤鎖定**，確保萬一發生問題可在 3 分鐘內無損回滾。

#### Step 1：升級前備份（於正式機 `192.168.61.1` 執行）
```powershell
# 1. 鎖定目前運行中的 2.9.0 映像檔，防止拉取新版後舊版 image tag 遺失
docker tag panoramax/api:latest panoramax/api:2.9.0-backup

# 2. 備份 PostgreSQL 資料庫 (容器內直接輸出 custom dump 格式至 volume 或宿主機)
docker exec -t geovisio_dev-db-pg-geovisio-1 pg_dump -U gvs -d geovisio -F c -f /var/lib/postgresql/data/geovisio_pre_2_15_1.dump
```

#### Step 2：更新設定與拉取 `2.15.1` 映像檔
1. 在 `D:\MyProject\MaasPanoramax\docker-compose.yml`（以及正式機的 `D:\geovisio_dev\docker-compose-new.yml`）中：
   - 將 `image: panoramax/api:${GEOVISIO_IMAGE_TAG:-2.15.1}` 預設標籤明確指定為 `2.15.1`（避免使用不確定的 `latest`）。
   - 若環境不需本地重編後端 Dockerfile，移除或註解 `x-base-geovisio` 底下的 `build:` 區塊，直接拉取官方釋出的 `panoramax/api:2.15.1` 映像檔。

#### Step 3：執行平滑升級與驗證
```powershell
cd D:\geovisio_dev
# 1. 拉取官方 2.15.1 映像檔
docker pull panoramax/api:2.15.1

# 2. 先執行資料庫遷移並確認成功退出 (Exit 0)
docker compose -f docker-compose-new.yml up migrations

# 3. 重啟 API 與背景 Worker
docker compose -f docker-compose-new.yml up -d api api-gunicorn background-worker

# 4. 驗證 API 版本是否已升為 2.15.1
curl http://localhost:5000/api
```

#### Step 4：萬一異常之快速回滾程序（Rollback Plan）
若升級後發現非預期問題：
```powershell
# 1. 停止 2.15.1 API 與 Worker
docker compose -f docker-compose-new.yml stop api api-gunicorn background-worker

# 2. 還原 PostgreSQL 備份
docker exec -t geovisio_dev-db-pg-geovisio-1 pg_restore -U gvs -d geovisio --clean --if-exists /var/lib/postgresql/data/geovisio_pre_2_15_1.dump

# 3. 將 GEOVISIO_IMAGE_TAG 指回 2.9.0-backup 並重啟服務
$env:GEOVISIO_IMAGE_TAG="2.9.0-backup"
docker compose -f docker-compose-new.yml up -d api api-gunicorn background-worker
```

---

## Part B：`GeovisioUpdate` 升級至 `2.15.1` 原生架構規劃

當伺服器升級至 `2.15.1` 後，我們可以徹底淘汰舊版分步請求的瓶頸，將 `GeovisioUpdate` 升級為 **`2.15.1` 原生一階段原子上傳架構**。

### B.1 新舊上傳流程架構對比 (`2.9.0` vs. `2.15.1`)

```mermaid
flowchart TB
    subgraph Legacy_2_9["現行 2.9.0 相容流程（每張照片 2~5 次 HTTP 請求）"]
        direction LR
        L1["1. POST /api/collections<br/>建立空序列"] --> L2["2. PATCH /api/collections/{cid}<br/>寫入序列 semantics"]
        L2 --> L3["3. POST .../items<br/>僅上傳圖片與經緯度"]
        L3 --> L4["4. PATCH .../items/{iid}<br/>寫入 heading 與照片 semantics"]
        L4 --> L5["5. POST .../annotations (×N 次)<br/>逐一建立每個 BBox 與標籤"]
    end

    subgraph Modern_2_15["升級 2.15.1 UploadSet 原生流程（每張照片僅 1 次 HTTP 請求！）"]
        direction LR
        M1["1. POST /api/upload_sets<br/>一次建立批次 + 序列 semantics<br/>+ relative_heading + visibility"] --> M2["2. POST /api/upload_sets/{id}/files<br/>單次請求同時上傳：<br/>• 圖片檔 + GPS + 時間<br/>• 照片級 semantics<br/>• 所有 annotations (BBox/Polygon)"]
        M2 --> M3["3. POST /api/upload_sets/{id}/complete<br/>完成批次並自動發布為序列"]
    end
```

### B.2 四大核心升級設計

#### 1. 全面導入 `UploadSet` 一階段原子上傳（`src/api/geovisio_api_client.py` & `src/api/image_uploader.py`）

根据 `2.15.1` OpenAPI 規範：
- **`POST /api/upload_sets`（Schema: `GeoVisioPostUploadSet`）**：
  建立批次時可一次傳入：
  ```json
  {
    "title": "20231107133329",
    "estimated_nb_files": 500,
    "no_split": true,
    "no_deduplication": false,
    "relative_heading": 0,
    "visibility": "anyone",
    "semantics": [
      {"key": "camera_support", "value": "car", "action": "add"}
    ]
  }
  ```
- **`POST /api/upload_sets/{upload_set_id}/files`（Schema: `GeoVisioAddToUploadSet`）**：
  單次 Multipart 表單請求可直接傳入：
  - `file`：圖片二進位內容
  - `override_latitude` / `override_longitude` / `override_capture_time`：外部高精度 GPS 與 ISO8601 時間
  - `isBlurred`：`"true"` / `"false"`
  - **`semantics`**（JSON 字串）：`[{"key": "detection_count", "value": "3", "action": "add"}, ...]`
  - **`annotations`**（JSON 字串）：
    ```json
    [
      {
        "shape": [120, 340, 260, 510],
        "semantics": [
          {"key": "osm:traffic_sign", "value": "maxspeed=50", "action": "add"},
          {"key": "osm:traffic_sign[confidence=0.94][detection_model=YOLOv9/1.0]", "value": "maxspeed=50", "action": "add"}
        ]
      }
    ]
    ```
- **關於 `heading`（車頭方位角）的處理策略**：
  - `GeoVisioAddToUploadSet` 本身不直接收單張 `override_heading`，而是提供兩種方式：
    1. **UploadSet 自動計算（0 額外請求）**：在 `POST /api/upload_sets` 設定 `relative_heading: 0`，GeoVisio 會在 `complete` 時自動根據該序列的前後點 GPS 軌跡算出每張照片的 `heading`。
    2. **自算或外部 IMU 覆寫（選配）**：若 `StandardImageRecord` 帶有明確的 `heading`、`pitch`、`roll`、`yaw` 且設定為強制覆寫，則在上傳返回 `picture_id` 後呼叫 `PATCH /api/pictures/{picture_id}`。
- **效能提升估算**：
  假設一個序列有 1,000 張照片、平均每張有 2 個物件框：
  - `2.9.0` 需要發送：`1000 (上傳) + 1000 (PATCH 照片) + 2000 (POST 標註框) = 4,000` 次 HTTP 請求。
  - `2.15.1` 僅需發送：**`1,000` 次 HTTP 請求**（減少 **75%** 的網路 I/O 與資料庫 Transaction 開銷）。

#### 2. 回填與更新（Backfill）支援頂層直達路由 `/api/pictures/{id}` 與 `/api/annotations/{id}`
在 `src/api/geovisio_api_client.py` 新增 `2.15.1` 直達端點：
- `PATCH /api/pictures/{itemId}`（Schema: `GeoVisioPatchItem`）：直接更新照片 `heading`、`pitch`、`roll`、`yaw`、`visibility` 與 `semantics`（**不再需要傳入 `collectionId`**）。
- `POST /api/pictures/{itemId}/annotations`：直接對指定 `picture_id` 新增標註框與語意標籤。
- `PATCH /api/annotations/{annotationId}`：直接根據 `annotation_id` 修改或刪除既有標註框標籤（當標籤全部 `delete` 時，GeoVisio 會自動刪除該空框）。

#### 3. 擴充標準化資料契約 `StandardImageRecord` 與 `SequenceBatch` (`src/models/schema.py`)
在不破壞現有欄位的前提下，於 `src/models/schema.py` 擴充 `2.15.1` 新增的實體屬性：
- **`StandardImageRecord` 新增欄位**：
  - `pitch: Optional[float] = None`（俯仰角，-90° ~ +90°）
  - `roll: Optional[float] = None`（翻滾角，-180° ~ +180°）
  - `yaw: Optional[float] = None`（偏航角，-180° ~ +180°）
  - `visibility: Optional[Literal["anyone", "logged-only", "owner-only"]] = None`
  - 新增 `to_upload_set_file_payload() -> Dict[str, Any]` 方法，直接產出符合 `2.15.1` `GeoVisioAddToUploadSet` 的 `semantics` 與 `annotations` JSON 字串。
- **`SequenceBatch` 新增欄位**：
  - `relative_heading: Optional[float] = 0.0`
  - `visibility: Optional[Literal["anyone", "logged-only", "owner-only"]] = None`
  - `upload_set_id: Optional[str] = None`

#### 4. `ResourceMonitor` 支援官方 `/api/jobs/stats` 佇列監控 (`src/optimization/resource_monitor.py`)
- 在 `src/optimization/resource_monitor.py` 中，除了保留原有的 `asyncpg` 查詢 `job_queue` 外，新增透過 `GET /api/jobs/stats` 取得待處理任務數量的支援，讓不開放 PostgreSQL 埠號的環境也能自動背壓控流（Backpressure Throttling）。

---

### B.3 `GeovisioUpdate` 預計修改檔案與影響範圍評估

| 模組檔案 | 預計變更內容 | 風險等級 |
| :--- | :--- | :--- |
| `src/models/schema.py` | `StandardImageRecord` 新增 `pitch`、`roll`、`yaw`、`visibility` 與 `to_upload_set_file_payload()`；`SequenceBatch` 新增 `relative_heading`、`visibility`、`upload_set_id`；`SequenceDBState` 新增 `upload_set_id` | 🟢 低（純欄位與方法擴充，完全向後相容） |
| `src/api/geovisio_api_client.py` | 新增 `2.15.1` 完整 `UploadSet` API（`create_upload_set`、`add_file_to_upload_set`、`complete_upload_set`、`get_upload_set`）與頂層直達路由（`patch_picture`、`create_picture_annotation`、`patch_annotation`、`get_jobs_stats`） | 🟡 中（核心 API 封裝層，需單元測試完整覆蓋） |
| `src/api/image_uploader.py` | `upload_sequence` 支援 `UploadSet` 一階段上傳模式（在 `add_file_to_upload_set` 直接送出圖片 + `semantics` + `annotations`）；`backfill_sequence` 優先使用 `/api/pictures/{id}` 與 `/api/annotations/{id}` 直達路由更新 | 🟡 中（核心上傳流程，透過 `USE_UPLOAD_SET_API` 設定保留 `legacy_stac` fallback 以策安全） |
| `src/optimization/duplicate_checker.py` | `get_sequence_db_state` 擴充支援查詢 `upload_sets` 關聯與 `visibility`、`pitch/roll/yaw` 狀態，確保斷點續傳與智慧覆寫（Upsert）無縫銜接 | 🟢 低 |
| `src/config/settings.py` & `config.toml` | 新增 `USE_UPLOAD_SET_API = true`、`DEFAULT_VISIBILITY = "anyone"`、`RELATIVE_HEADING = 0.0` 等 `2.15.1` 專屬設定項 | 🟢 低 |
| `tests/test_standard_upload_and_backfill.py` | 新增 `2.15.1` `UploadSet` 一階段帶框/標籤上傳測試、3D 姿態角與直達路由回填測試 | 🟢 低 |

---

## 待確認決策事項（確認後即可分階段執行）

1. **伺服器升級執行分工**：
   - 是否先由我們修改本地 `D:\MyProject\MaasPanoramax\docker-compose.yml` 鎖定 `panoramax/api:2.15.1`，再配合您在正式機（`192.168.61.1` 的 `D:\geovisio_dev`）執行備份與容器更新指令？
2. **前端網站（`website-geovisio`）是否要同步更新？**
   - **選項 A（建議）**：先升級後端 API 至 `2.15.1`，前端維持目前穩定的 `tms-panoramax-website:geovisio-3.7.1`（完全相容，且不必重改白標化與 `/Geovisio/` 子路徑設定）。
   - **選項 B**：前、後端同時升級至最新版（需依 `MaasPanoramax/README.md` 第 8 節重新套用子路徑與 TMS 白標化 Patch）。
3. **分支策略**：
   - `GeovisioUpdate` 的 `2.15.1` 適配修改，要直接接續在目前的 `feat/standard-upload-and-backfill` 分支上實作，還是另開新分支（如 `feat/geovisio-2.15-upgrade`）？
