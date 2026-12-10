# GeoVisio / Panoramax 平台能力調查

> [!NOTE]
> **資料來源**：公開實例 `panoramax.openstreetmap.fr` 的 OpenAPI 規格（**GeoVisio 2.15.1**）、官方文件 docs.panoramax.fr、web-viewer 的 GitLab 原始碼和文件、npm registry（`@panoramax/web-viewer` **5.3.1**）。
>
> 你們自架的 `192.168.61.1:5001` 這次打 `/api/*` 只回傳前端 SPA 的 HTML，沒拿到 API 規格，所以**無法確認你們的伺服器版本**。下面提到的功能有些要比較新的版本才有，請先用 `GET /api/configuration`（看 `version` 欄位）或 `/api/docs/swagger` 確認。

---

## 1. 平台定位

Panoramax 是法國 IGN 和 OSM-France 主導的開源街景平台。GeoVisio 是它的後端 API（Python/Flask + PostgreSQL/PostGIS）。

- **標準相容**：API 符合 **STAC API**（SpatioTemporal Asset Catalog）。sequence 對應 STAC Collection，照片對應 STAC Item。
- **聯邦式架構**：每個機構自架實例，再由 meta-catalog（explore.panoramax.fr）彙整瀏覽。
- **授權**：後端 AGPL；前端 viewer 是 **MIT**，可以自由嵌入自家系統。

---

## 2. 後端 API 服務總覽（2.15.1）

| 類別 | 主要端點 | 用途 |
|------|---------|------|
| **上傳（新）** | `POST /api/upload_sets` → `POST /api/upload_sets/{id}/files` → `POST .../complete` | 官方推薦的上傳方式。伺服器端自動切 sequence、去重、排序，支援平行上傳 |
| **上傳（舊）** | `POST /api/collections`、`POST /api/collections/{cid}/items` | **本專案目前用的方式**，官方已標為 legacy |
| 瀏覽/查詢 | `GET /api/collections`、`/items`、`/api/search`（GET/POST）、`/api/pictures/{id}` | STAC 查詢，支援 bbox、datetime、CQL2 filter |
| 影像衍生檔 | `/api/pictures/{id}/thumb.jpg`、`sd.jpg`、`hd.jpg`、`tiled/{col}_{row}.jpg` | 縮圖、標準畫質、高畫質、360° 切片 |
| 地圖 | `/api/map/{z}/{x}/{y}.mvt`、`/api/map/style.json`、`/api/users/{id}/map/...` | **向量圖磚**（可直接接 MapLibre/QGIS），也有個別使用者的圖磚 |
| 編輯 | `PATCH /api/collections/{cid}`、`PATCH .../items/{iid}`、`PATCH /api/pictures/{iid}` | 修改 metadata、可見性、semantics |
| 語意標註 | `POST/PATCH/DELETE .../items/{iid}/annotations`、`/api/annotations/{id}` | 在照片上框選物件並加上標籤 |
| 後製 | `POST .../items/{iid}/prepare`、`POST /api/collections/{cid}/prepare` | 重新觸發模糊化和衍生檔產生 |
| 狀態 | `/api/collections/{cid}/geovisio_status`、`/api/jobs/stats` | 匯入進度、Job Queue 統計 |
| 治理 | `/api/reports`、`/api/configuration/excluded_areas`、`/api/users/me/excluded_areas` | 問題回報、禁拍區域（全域或個人） |
| 帳號/Token | `/api/users/me/tokens`（POST/GET/DELETE） | **可以用 API 直接產生 JWT token**，不必 `docker exec` |
| 實例間搬移 | `POST /api/transfers` | 從其他實例轉移 collection |
| 輸出格式 | `GET /api/collections?format=rss` 等 | STAC JSON、RSS、CSV |
| 自訂頁面 | `/api/pages/{page}/{lang}` | 服務條款、自訂 banner 等多語系 HTML |

> [!TIP]
> `/api/jobs/stats` 是官方提供的 Job Queue 統計 API。本專案的 `ResourceMonitor` 目前直接連 DB 跑 `SELECT COUNT(*) FROM job_queue`，可以考慮改用這支 API，就不必再開 DB 連線。

---

## 3. 照片上可以額外加哪些資訊（重點）

總共有五層，用途和可修改程度都不同：

```mermaid
flowchart TD
    US["UploadSet 層: metadata (任意 JSON) + semantics"] --> SEQ["Sequence / Collection 層: title, semantics, relative_heading, sortby, visibility"]
    SEQ --> PIC["Picture / Item 層: EXIF/XMP 覆寫 + semantics + 核心欄位 PATCH"]
    PIC --> ANN["Annotation 層: 照片內的框選區域 + semantics"]
```

### 3.1 上傳時覆寫 EXIF / XMP（寫進檔案的中繼資料）

舊版上傳 API（`POST /api/collections/{cid}/items`，multipart）支援以下欄位：

| 欄位 | 說明 |
|------|------|
| `override_capture_time` | RFC 3339 時間（本專案已在用） |
| `override_latitude` / `override_longitude` | WGS84 座標（本專案已在用） |
| `isBlurred` | `true` 表示已模糊化，伺服器不再跑人臉/車牌模糊 |
| `position` | 照片在序列中的順序（從 1 開始） |
| `id` | 預先指定的照片 UUID |
| **`override_Exif.*` / `override_Xmp.*`** | **任何 Exiv2 標籤名稱都可以**，例如 `override_Exif.GPSInfo.GPSImgDirection`（方位角）、`override_Exif.Image.Make`（相機廠牌）、`override_Xmp.GPano.ProjectionType`（全景投影）、`override_Exif.Image.Artist` |

新版 UploadSet 的 `files` 端點同樣支援 `override_*`（`extra_exif`），而且**會把覆寫值寫回影像檔的 EXIF**。

> [!IMPORTANT]
> EXIF/XMP 只能放**標準標籤**。平台會讀取並使用其中幾個（GPS、時間、方位、pitch/roll、相機型號、GPS 精度等），會影響地圖顯示、品質分數和方向。像「專案代號」「速度」這類業務資訊，建議放 semantics，不要塞 EXIF。

### 3.2 Semantics（語意標籤）—— 自訂資訊的主要管道

這是一組 **key/value 標籤**，概念類似 OSM tags，**沒有固定 schema，可以自訂任何 key**：

```json
"semantics": [
  { "key": "transport", "value": "car" },
  { "key": "project", "value": "交工案-第一分案" },
  { "key": "osm|highway", "value": "street_lamp" },
  { "key": "wd|P31", "value": "Q125191" },
  { "key": "detection_model[osm|traffic_sign=yes]", "value": "SGBlur-yolo11s/0.1.0" },
  { "key": "detection_confidence[osm|traffic_sign=yes]", "value": "0.875" }
]
```

**語法規則：**
- 無前綴是 Panoramax 原生 tag（例如 `transport=car|walk|bike|...`）；`osm|` 前綴對應 OSM tag；`wd|` 前綴對應 Wikidata
- **Qualifier（限定詞）**：`some_key[被修飾的 tag]=value`，用來記錄 AI 模型版本、信心度等
- 同一個 key 可以出現多次（例如多個 `hashtag`），但 key+value 組合不可重複

**可以掛在哪裡、怎麼寫入：**

| 層級 | 寫入方式 |
|------|---------|
| UploadSet | `POST /api/upload_sets` 的 `semantics`，會套用到所有產生的 sequence |
| Sequence | `PATCH /api/collections/{cid}`，JSON body 帶 `semantics` |
| Picture（上傳時） | UploadSet `files` 端點的 `semantics` form part（`;type=application/json`） |
| Picture（上傳後） | `PATCH /api/collections/{cid}/items/{iid}`，**只接受 JSON**，不收 form-data |
| Annotation | `POST .../annotations`，同時帶 `semantics` 和 `shape` |

**更新邏輯是差異式的**：每個 tag 帶 `action: add | delete`（預設 add），只需要送有變動的 tag。要「修改」一個值，就先 delete 舊值，再 add 新值。

**權限**：*任何登入使用者*都可以新增、修改、刪除 semantics（這是協作設計）。核心欄位（座標、時間、方位）的修改權限則由擁有者的 `collaborative_metadata` 設定控制。

**查詢**：`GET /api/search?filter="semantics.project"='交工案'`（CQL2 語法）。

> [!WARNING]
> 搜尋目前**只支援 `=` 和 `IN`，不支援用 `AND` 組合多個 tag**。可以用 `"semantics.key" IS NOT NULL` 查「有這個 key 的照片」。

### 3.3 Annotations（照片內的物件框選）

```json
POST /api/collections/{cid}/items/{iid}/annotations
{
  "semantics": [{ "key": "osm|traffic_sign", "value": "stop" }],
  "shape": [100, 250, 600, 900]
}
```
- `shape` 用**像素座標**、原點在左上角，可以是 bbox `[minx, miny, maxx, maxy]` 或 GeoJSON Polygon
- 建立後**幾何形狀不能改**，只能改 tag；要改形狀得刪掉重建
- UploadSet 上傳時可以直接附上 `annotations`（JSON form part）
- 適合做 AI 偵測結果回寫（例如道路標線、號誌、人孔蓋），也能拿來當訓練資料

### 3.4 上傳後可以 PATCH 的照片核心欄位

`PATCH /api/collections/{cid}/items/{iid}` 可以改這些欄位：`capture_time`、`latitude`、`longitude`、`heading`、`pitch`、`roll`、`yaw`、`visibility`（`anyone` / `owner-only` / `logged-only`）、`semantics`。

> [!NOTE]
> 這些修改**不會回寫到 EXIF**（官方註明 "for the moment"），只存在 DB。

Sequence 可以 PATCH 的欄位：`title`、`relative_heading`（相對行進方向的偏角，例如側拍相機設 90°）、`sortby`、`visibility`、`semantics`。

### 3.5 UploadSet 的 `metadata`

`POST /api/upload_sets` 的 `metadata` 欄位**可以放任意 JSON 物件**，例如批次號、來源 CSV 檔名、承包商等。另外還有這些伺服器端處理參數：
- `split_distance` / `split_time`：自動切 sequence（相當於本專案 `GPSDataPreprocessor` 在做的事）
- `duplicate_distance` / `duplicate_rotation` / `no_deduplication`：伺服器端去重
- `no_split`、`sort_method`、`relative_heading`、`visibility`、`estimated_nb_files`

### 3.6 平台自動產生的照片屬性（唯讀，可用來查詢）

STAC Item 的 `properties` 包含：`original_file:name`（本專案續傳就靠這個欄位）、`original_file:size`、`datetimetz`、`created`、`updated`、`geovisio:rank_in_collection`、`geovisio:status`、`geovisio:visibility`、`geovisio:producer`、`quality:horizontal_accuracy`（GPS 精度）、`panoramax:horizontal_pixel_density`、`view:azimuth`、`pers:interior_orientation` 等。

---

## 4. 前端套件 `@panoramax/web-viewer`

- **版本**：5.3.1；授權 MIT；原始碼在 `gitlab.com/panoramax/clients/web-viewer`
- **技術**：**Lit** Web Components + **MapLibre GL 6**（地圖）+ **Photo Sphere Viewer 5**（360° 和平面照片）+ PMTiles
- **框架相容**：Web Components 不綁特定框架，Vue、React、Angular、原生 HTML 都能用；Next.js 這類不支援 import map 的環境改用 CJS bundle

### 4.1 安裝

```bash
npm install @panoramax/web-viewer
```
```html
<!-- 或用 CDN（ESM，需要 import map） -->
<script type="module" src="https://cdn.jsdelivr.net/npm/@panoramax/web-viewer/build/esm/index.js"></script>
<!-- 只需要看照片的話，可以用較輕量的版本 -->
<script type="module" src="https://cdn.jsdelivr.net/npm/@panoramax/web-viewer/build/esm/index_photoviewer.js"></script>
```

### 4.2 四個核心元件

| 元素 | 用途 | 範例 |
|------|------|------|
| `<pnx-viewer>` | **完整瀏覽器**：地圖 + 照片 + 全部工具列 | `<pnx-viewer endpoint="http://192.168.61.1:5001/api" metacatalog="false">` |
| `<pnx-photo-viewer>` | 只有照片，可在序列內和附近照片間跳轉 | 帶 `sequence="..." picture="..."` |
| `<pnx-coverage-map>` | 只有地圖，顯示資料涵蓋範圍 | 適合放在 dashboard |
| `<pnx-editor>` | 聚焦單一序列，預覽編輯結果 | 帶 `sequence` |

**`<pnx-viewer>` 常用屬性：** `endpoint`、`picture`、`sequence`、`map-options`（例如 `{'background':'aerial','theme':'age'}`）、`psv-options`、`map-style`（自訂 MapLibre style，可以換成台灣底圖）、`fetch-options`（帶認證，例如 `{"credentials":"include"}`）、`widgets="false"`、`metacatalog="false"`（**內網部署務必關掉**，不然會去連 explore.panoramax.fr）、`geocoder`（nominatim、ban，或任何 GeocodeJSON API 的 URL）、`lang`、`url-parameters`、`keyboard-shortcuts`、`share-base-url`。

**事件：** `select`（`detail.seqId` / `detail.picId`）、`ready`、`broken`、`focus-changed`、`menu-opened/closed`。也可以用前綴監聽子元件事件，例如 `psv:picture-loading`、`api:ready`。

**JS 方法：** `select(seqId, picId)`、`onceReady()`、`moveCenter()`、`setPopup()`、`setBottomDrawer()`；可存取的子元件屬性有 `viewer.map`（MapLibre 實例）、`viewer.psv`、`viewer.api`。

### 4.3 自訂 UI（slot 機制）

```html
<pnx-viewer endpoint="..." widgets="false">
  <pnx-widget-zoom slot="top-right"></pnx-widget-zoom>
  <div slot="bottom-right">你們自己的元件（例如顯示 KeyName、速度）</div>
  <a slot="editors" href="https://your.tool/">在內部系統開啟</a>
</pnx-viewer>
```
可用的 slot：`top-left`、`top`、`top-right`、`bottom-left`、`bottom`、`bottom-right`、`editors`。另外「語意篩選」選單和「分享」選單有 `extra` slot，可以塞自訂控制項。

### 4.4 可單獨重用的子元件

| 分類 | 元件 |
|------|------|
| `components.ui` | `Map`、`MapMore`、`Photo`、`SearchBar`、**`SemanticsEditor`**（tag 編輯輸入框）、**`SemanticsTable`**、`AnnotationsSwitch`、**`TimeTravel`**（同地點不同日期比對）、`QualityScore`、`Grade`/`GradeFilter`、`Popup`、`ProgressBar`、`Switch` 等 |
| `components.ui.widgets` | `Player`（播放序列）、`Zoom`、`GeoSearch`、`CopyCoordinates`、`Fullscreen`、`Legend`、`MapFiltersButton`、`MapLayersButton`、`SemanticsFiltersButton`、`OSMEditors`、`LevelSelect`（室內樓層） |
| `components.menus` | `PictureMetadata`（完整 EXIF 和中繼資料面板）、`SemanticsList`、`SemanticsMetadata`、`SemanticsFilters`、`MapFilters`、`MapLayers`、`ReportForm`、`ShareMenu` 等 |
| `components.layout` | `CorneredGrid`、`BottomDrawer`、`Mini`、`Tabs` |
| `utils` | **`API`**（JS 版 API client：`getPicturesAroundCoordinates`、`sendPictureSemantics`、`createPictureAnnotation`、`editPictureAnnotation` 等）、`MapStyleComposer`、**`SemanticsMapProtocol`**（把 semantics 疊成地圖圖層）、`PresetsManager`（tag 預設集）、`URLHandler`、`ClickAndGo` |

官方另有這些教學：自訂 widget、認證、自訂地圖樣式、**航照底圖**、室內地圖。

---

## 5. 周邊生態

| 工具 | 用途 |
|------|------|
| **Panoramax Website** | 完整的前端網站（上傳頁、個人頁、地圖），你們 5001 現在回應的應該就是它 |
| **panoramax_cli**（Python, `pip install panoramax_cli`） | 官方上傳 CLI，支援 `--semantics key=value`，走 UploadSet 流程 |
| **SGBlur** | 人臉和車牌模糊化服務，也能做號誌偵測並自動寫入 annotations |
| **Prolix CLI** | 偵測、分類、分享照片中的物件（目前以法國交通號誌為主） |
| OSM iD / JOSM / QGIS | 可以把 Panoramax 當街景圖層，用於 OSM 編輯和 GIS 分析 |

---

## 6. 對本專案的意義與建議

### 6.1 可以馬上用的機會

1. **把 CSV 欄位寫成 semantics**：`speed`、`KeyName`、`PROJECT_NAME`、`VEHICLE_TYPE`（可對應原生 tag `transport=car`）、分案名稱等，用 `PATCH .../items/{iid}` 補上。之後就能用 `/api/search?filter=` 篩選，viewer 的 Tags 分頁也會直接顯示。
2. **用 sequence 層的 semantics 取代 keywords 做續傳比對**，可靠又可查詢，例如 `{"key":"tms:sequence_id","value":"36"}` 和 `{"key":"tms:date","value":"2025-06-01"}`。
3. **補上方位角**：用 `override_Exif.GPSInfo.GPSImgDirection` 送 heading，viewer 的行進方向才會正確。
4. **前端**：內部系統可以直接嵌 `<pnx-viewer endpoint="http://192.168.61.1:5001/api" metacatalog="false">`，再用 slot 加上自家的資訊面板和 TimeTravel 比對。

### 6.2 風險：續傳比對可能根本沒作用

> [!CAUTION]
> 2.15.1 的規格裡，`POST /api/collections` **只接受 `title` 和 `id`**，回應的 Collection schema 裡**也沒有 `keywords`**。
> 本專案的 [`create_collection`](file:///D:/MyProject/GeovisioUpdate/src/api/geovisio_api_client.py#L189-L221) 有送 `keywords` / `description` / `extent`，但 [`find_collection_by_sequence`](file:///D:/MyProject/GeovisioUpdate/src/api/geovisio_api_client.py#L317-L364) **只比對 `keywords`**。如果你們的版本也忽略 keywords，續傳搜尋會一直找不到，每次重跑都會**另建新的 Collection**，只能靠逐張去重擋下重複照片。
>
> 建議先到你們的實例確認：`GET /api/collections/{某個已建立的 id}` 的回應裡有沒有 `keywords`。如果沒有，可以改成比對 `title`（裡面本來就有 Date 和 Sequence ID），或改用 semantics。

### 6.3 中長期：考慮改用 UploadSet API

舊 API 已被官方標為 legacy。改用 UploadSet 可以做到：
- 上傳時一次帶齊 `semantics`、`annotations`、`extra_exif`，不必事後再 PATCH
- 伺服器端負責切 sequence 和去重，本專案的 `GPSDataPreprocessor` 和 `DuplicateChecker` 可以大幅簡化
- 在 `metadata` 記錄批次資訊，方便追溯

前提是你們的 GeoVisio 版本有支援 UploadSet。


---

## 7. 內網實例實測規格與跨專案整合紀錄（`GeovisioUpdate` ↔ `road-inspection-app`）

### 7.1 內網伺服器真實端點與版本確認
透過比對 `D:\MyProject\road-inspection-app` 的 [`server/proxy.ts`](file:///D:/MyProject/road-inspection-app/server/proxy.ts#L40-L44) 並直接查驗內網 OpenAPI 規格（`http://192.168.61.1:5000/api/docs/specs.json`）：
- **GeoVisio 後端 API**：`http://192.168.61.1:5000`（版本 **`2.9.0`**，認證預設 `enabled: false`）
- **客製化前端 SPA**：`http://192.168.61.1:5001`
- **PostgreSQL / PostGIS 資料庫**：`192.168.61.1:5446`（db: `geovisio`）
- **STAC Item 實測回傳欄位**（`GET /api/search?limit=1`）：
  - `properties.annotations`: `[]`（多邊形像素標註與語意標籤陣列）
  - `properties.semantics`: `[]`（照片層級語意標籤陣列）
  - `properties["pers:interior_orientation"].sensor_array_dimensions`: `[1920, 1080]`（原圖像素寬高）

---

### 7.2 多模型 AI 辨識與語意分割寫入規範（GeoVisio `2.9.0`）

當單張照片經過多個 AI 模型（如語意分割、物件偵測、細分類/OCR）處理時，可分 4 個層級寫入：

| 層級 | 端點（GeoVisio `2.9.0`） | 可寫入資訊與格式 |
| :--- | :--- | :--- |
| **1. 局部物件／分割區域**<br>(`Annotations`) | `POST /api/collections/{cid}/items/{iid}/annotations` | • **物件外框 (BBox)**：`shape: [minx, miny, maxx, maxy]`（整數像素，左上角 `0,0`）<br>• **分割多邊形 (Polygon)**：`shape: {"type": "Polygon", "coordinates": [[[x1,y1], [x2,y2], ..., [x1,y1]]]}`（首尾閉合、至少 4 點）<br>• **語意與多模型溯源 (`semantics`)**：`key` 上限 256 字元、`value` 上限 2048 字元；支援 Qualifier 限定詞語法（如 `detection_model[defect=pothole]=YOLOv11/1.0`、`detection_confidence[defect=pothole]=0.94`、`classification_model[...]=...`）與 `track_id`、`area_ratio`。<br>• **相同 `shape` 自動合併**：不同模型對同一 `shape` 再次 POST 時，會自動將新標籤疊加至同一 Annotation。 |
| **2. 單張照片全局屬性**<br>(Picture `Semantics`) | `PATCH /api/collections/{cid}/items/{iid}` | • **全圖語意分割佔比**：如 `seg|road_ratio=0.41`、`seg|sidewalk_ratio=0.12`<br>• **場景分類與物件計數**：如 `weather=sunny`、`count|pothole=2`、`has_defect=true`<br>• **模型執行紀錄**：如 `ai_pipeline_models=yolo11@1.0,segformer@2.1` |
| **3. 相機姿態與 EXIF**<br>(Picture 核心欄位) | `POST /api/collections/{cid}/items` 或 `PATCH` | • `override_Exif.GPSInfo.GPSImgDirection` 或 `PATCH` `heading`（車頭方位角 0~360°，供前端 `view:azimuth` 使用）<br>• `isBlurred="true"`（若 Pipeline 已完成人臉/車牌打碼，跳過伺服器端模糊化） |
| **4. 路段序列彙整**<br>(Collection `Semantics`) | `PATCH /api/collections/{cid}` | • 序列歸屬：如 `road_name=信義路五段`、`district=信義區`、`subproject=第一分案` |

---

### 7.3 前端（`road-inspection-app`）語意分割渲染方案

1. **方案一：Polygon 向量輪廓渲染（推薦，零額外檔案儲存）**
   - 將分割遮罩透過 `cv2.findContours` + `cv2.approxPolyDP` 轉成 Polygon 寫入 GeoVisio `annotations`。
   - 前端於 [`GeovisioOverviewMap.tsx`](file:///D:/MyProject/road-inspection-app/src/components/Geovisio/GeovisioOverviewMap.tsx) 與 [`DashcamViewerPanel.tsx`](file:///D:/MyProject/road-inspection-app/src/components/Road/DashcamViewerPanel.tsx) 的照片 `<img>` 上方疊加 `<svg viewBox="0 0 1920 1080">`，繪製 `<polygon>` 半透明色塊，支援分類圖層開關與滑鼠 Hover 顯示信心度。
2. **方案二：全圖 Pixel Mask PNG 疊圖 + 統計值存 `semantics`**
   - 各類別佔比存照片 `semantics`；彩色半透明遮罩 PNG 透過 Express 代理提供並疊在 `<img>` 上。

---

### 7.4 多條件照片篩選器設計方案

1. **GeoVisio `2.9.0` 原生 `GET /api/search` 支援參數**：
   - `filter`（CQL2 語法，支援 `=`、`IN`、`IS NOT NULL`、`OR`，自動涵蓋照片、序列與 Annotation 上的 `semantics`）
   - `bbox`、`intersects`（空間範圍）、`datetime`（時間範圍）、`collections`（指定序列）
   - `place_position` + `place_distance` + `place_fov_tolerance`（搜尋距離特定座標 $N$ 公尺內且鏡頭正對該點的照片）
2. **突破原生 CQL2 不支援跨 key `AND` 與數值比較 (`>`/`<`) 的兩種做法**：
   - **做法 A（API 初篩 + 前端記憶體二次過濾）**：先以主標籤 + `bbox` 呼叫 `/api/search`，前端對回傳之 `properties.semantics` 與 `properties.annotations` 執行 `.filter()`，即時支援多模型 `AND` 交集與信心度／佔比滑桿。
   - **做法 B（PostGIS `192.168.61.1:5446` 唯讀 SQL 查詢）**：於 `road-inspection-app` 後端直接查詢 `pictures_semantics` / `annotations_semantics`，支援任意複合 SQL 與數值轉型比較。
