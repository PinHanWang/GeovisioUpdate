# 上傳 API 操作手冊

> 適用版本：V2.19.0 加上 360 前處理 API（開發中，尚未打標籤）。這份手冊教你用 Swagger 網頁完成上傳，**不需要會寫程式**。
> 部署（安裝 Docker、設定 `.env`）請先看 [Docker部署手冊](Docker部署手冊.md)；本手冊從服務已經啟動開始。
> 完整的欄位與錯誤說明都在 Swagger 頁面裡（`http://localhost:8000/docs`），每支 API 都有用途、範例與可能的錯誤。
> 想看每支 API 的**真實輸出**：[上傳API範例教學](上傳API範例教學.md)用一組真實的 360 影片實際跑過全部 31 支端點。

## 目錄

1. [先認識幾個觀念](#1-先認識幾個觀念)
2. [認識 Swagger 畫面](#2-認識-swagger-畫面)
3. [教學一：第一次上傳（標準 JSONL）](#3-教學一第一次上傳標準-jsonl)
4. [教學二：交工 CSV 上傳](#4-教學二交工-csv-上傳)
5. [教學三：中斷與接續](#5-教學三中斷與接續)
6. [教學四：為已上傳的照片回填屬性](#6-教學四為已上傳的照片回填屬性)
7. [教學五：360 全景上傳](#7-教學五360-全景上傳)
8. [教學六：360 補辨識框、修方位角、設定可見度](#8-教學六360-補辨識框修方位角設定可見度)
9. [教學七：360 逐張驗證](#9-教學七360-逐張驗證)
10. [教學八：360 影片前處理（影片轉照片）](#10-教學八360-影片前處理影片轉照片)
11. [日常維運](#11-日常維運)
12. [不用 Swagger：用 PowerShell 或 curl 呼叫](#12-不用-swagger用-powershell-或-curl-呼叫)
13. [錯誤速查](#13-錯誤速查)
14. [常見問題](#14-常見問題)
15. [上線前檢查清單](#15-上線前檢查清單)
16. [附錄：31 支 API 速查](#16-附錄31-支-api-速查)

---

## 1. 先認識幾個觀念

| 觀念 | 說明 |
|---|---|
| **volume（掛載資料夾）** | 主機上的一個資料夾（例如 `F:\geovisio_volume`），掛進容器的 `/volume`。**檔案不經過 API 上傳**，你先把檔案放進這個資料夾，API 只需要知道批次名稱。 |
| **批次** | 一份要上傳的資料：一個輸入檔（或資料夾）加上一個影像資料夾。輸入與影像放**同名**子資料夾，請求只要填 `"batch": "批次A"`。 |
| **種類** | 批次分三種，各有自己的資料夾與端點：`tms`（交工 CSV）、`standard`（標準 JSONL）、`pano`（360 全景）。360 的原始影片放在另外的 `video/<專案>/`（見教學八），不是批次種類。 |
| **預演** | 預設的行為（上傳、回填與 360 變更類端點的 `dry_run` 預設都是 `true`）。**只檢查並產生計畫，不寫入任何資料**：平面上傳會讀檔、切序列、查資料庫比對已上傳的照片；360 預演不連線。 |
| **任務** | 上傳、回填、360 變更與驗證請求（含預演）都回傳 `202` 與 `job_id`，真正的工作在背景執行。你用 `GET /jobs/{job_id}` 查進度與結果。 |
| **金鑰** | 右上角 **Authorize** 要輸入 `X-API-Key`（服務金鑰），與 GeoVisio 的 token 無關。 |

**最重要的習慣：每次都先預演，看過計畫再真的上傳。**

## 2. 認識 Swagger 畫面

開啟 `http://localhost:8000/docs`：

1. **Authorize（右上角）**：按下去，輸入服務金鑰，按 Authorize。之後所有請求都會自動帶上。沒輸入的話，除了 `/health` 以外都會回傳 `401`。
2. **分類**：端點依用途分成「服務與設定」「批次與檔案」「平面：交工」「平面：標準」「360 全景」「任務」。
3. **展開端點**：點一支 API 會看到用途、參數與範例。**說明文字就是這支 API 的使用說明**，先讀它。
4. **試用**：按 **Try it out** → 編輯請求內容（下拉選單可以切換不同範例）→ **Execute**。
5. **讀回應**：往下看 **Response body**（結果）與 **Response code**（`200`、`202`、`4xx`）。錯誤回應長這樣，請依 `code` 判斷：

```json
{ "code": "BATCH_NOT_FOUND", "message": "找不到輸入: 批次Z", "details": { "available": ["批次A", "批次B"] } }
```

## 3. 教學一：第一次上傳（標準 JSONL）

情境：你有一份標準格式的 `records.jsonl` 與對應的照片，要上傳到 GeoVisio。

### 步驟 1：確認服務就緒

呼叫 `GET /ready`。回傳 `200` 且 `ready` 為 `true` 才往下；`503` 時看 `checks` 哪一項是 `false`（常見：`volume_mounted`、`state_writable`）。

想確認連得到 GeoVisio 與資料庫，再呼叫 `GET /geovisio/status`（只發 GET，不寫入）。

### 步驟 2：放檔案

在主機的 volume 資料夾裡，建立同名的兩個子資料夾：

```
F:\geovisio_volume\
├── input\standard\批次A\records.jsonl
└── images\standard\批次A\20261022023000000_000000001.jpg
                          20261022023000000_000000002.jpg
                          ...
```

- 影像檔名是 `{keyname}.jpg`，必須與 `records.jsonl` 裡的 `keyname` 一致，全部放在**同一層**（不要再分子資料夾）。
- 建議用**搬移**而不是複製，複製會佔雙倍空間。
- 放好後呼叫 `GET /batches?kind=standard`，確認列表裡出現「批次A」，`has_input` 與 `has_images` 都是 `true`、`image_count` 是你預期的張數。

### 步驟 3：預檢

`POST /batches/validate`

```json
{ "kind": "standard", "batch": "批次A" }
```

回應的 `ok` 為 `true` 才往下。如果是 `false`，看 `errors`：

| 看到 | 意思 | 處理 |
|---|---|---|
| `missing_images` 有內容 | 有些資料找不到影像 | 補齊影像，或確認檔名與 `keyname` 一致 |
| `WRONG_FILE_TYPE` | 資料夾裡放了不屬於這個種類的檔案（例如 `standard` 資料夾裡有 `.csv`） | 移到正確的種類資料夾 |
| `FILES_CHANGING` | 檔案還在複製 | 等複製完再預檢一次 |
| `warnings` 有 `SUBDIRECTORY_IGNORED` | 影像資料夾裡有子資料夾，不會被讀取 | 把影像移到同一層 |

另外確認 `resolved`：它顯示**實際解析到的資料夾**，要是你預期的那個。

### 步驟 4：預演

`POST /standard/uploads`（預設就是預演，不用改任何欄位）

```json
{ "batch": "批次A" }
```

回傳 `202`：

```json
{ "job_id": "job_20261224T010000Z_ab12cd34", "type": "standard_upload", "status": "queued", "dry_run": true, ... }
```

複製 `job_id`，呼叫 `GET /jobs/{job_id}`，等 `status` 變成 `succeeded`（預演通常幾秒內）。看 `result`：

| 欄位 | 怎麼看 |
|---|---|
| `plan` | 每個序列一筆：`action` 是 `create`（新建）、`resume`（已有部分，續傳）或 `skip`（已經全部上傳）；`total`、`already_uploaded`、`to_upload` 是張數 |
| `plan_summary` | 三種動作各有幾個序列 |
| `warnings` | **有 `DEDUP_NOT_CHECKED` 就先不要上傳**：表示沒連到資料庫，查不到已上傳的照片，計畫把全部都當成新的，不可信。先用 `GET /geovisio/status` 檢查資料庫連線 |
| `effective` | 實際生效的設定（專案名稱、日期篩選等），確認沒有意外的值 |

計畫符合你的預期（序列數、張數）才進到下一步。

### 步驟 5：正式上傳

同一個請求，加上 `"dry_run": false`：

```json
{ "batch": "批次A", "dry_run": false }
```

再次取得 `job_id`，用 `GET /jobs/{job_id}` 輪詢（每隔幾秒一次）：

- `status`：`queued`（排隊）→ `running`（執行中）→ `succeeded` 或 `failed`。
- `progress`：`done_sequences`／`total_sequences` 是序列進度，`failed_sequences` 是失敗數，`current_sequence` 是正在處理的序列。
- 想看細節：`GET /jobs/{job_id}/events`（事件）、`GET /jobs/{job_id}/logs`（日誌）。

### 步驟 6：判讀結果

任務結束後看 `result.outcome`：

| `outcome` | 任務狀態 | 意思 | 下一步 |
|---|---|---|---|
| `ok` | `succeeded` | 全部成功 | 完成 |
| `partial` | `succeeded` | 部分序列失敗 | 看 `warnings` 與 `GET /jobs/{id}/artifacts` 的失敗清單，排除原因後重新送出同一個上傳請求（見教學三） |
| `failed` | `failed` | 所有序列都失敗 | 看 `error` 與日誌；最常見是 GeoVisio 的 token 過期。更新 token 後 `resume` |

**注意**：`status` 是 `succeeded` 不一定代表沒有失敗，請一併看 `outcome`。

### 步驟 7：取回結果檔

`GET /jobs/{job_id}/artifacts` 列出產出檔案，再用 `GET /jobs/{job_id}/artifacts/{name}` 下載：

| 檔案 | 內容 |
|---|---|
| `result.json` | 完整結果 |
| `plan.json` | 預演的計畫 |
| `upload_failures.csv` | 上傳失敗的照片清單（有失敗才有；可直接用 Excel 開） |

## 4. 教學二：交工 CSV 上傳

流程與教學一相同，差別在這裡：

1. 檔案放在 `input\tms\批次A\` 的 `.csv`（交工 CSV 的 `KeyName` 欄位對應影像 `{KeyName}.jpg`），影像放在 `images\tms\批次A\`。
2. 預檢與上傳都用 `"kind": "tms"`／`POST /tms/uploads`。
3. 可以多填：

```json
{
  "batch": "批次A",
  "vehicle_type": "MOTORCYCLE",
  "project_name": "交工專案_115年",
  "specified_dates": ["2026-10-22"],
  "dry_run": false
}
```

| 欄位 | 說明 |
|---|---|
| `vehicle_type` | `CAR` 或 `MOTORCYCLE`，決定怎麼切序列（汽車 500 秒／200 公尺；機車 300 秒／20 公尺）。**只有交工有這個欄位**。不填就用設定檔的車種。 |
| `project_name` | 專案名稱，寫進序列屬性。不填就用設定檔的值。 |
| `specified_dates` | 只處理這些日期。不填就處理全部日期。 |
| `cutoff_date` | 略過比這一天更早的日期。與 `specified_dates` 同時給時以 `specified_dates` 為準。 |

單一 CSV 檔案也可以：把 `批次A.csv` 直接放在 `input\tms\`，同樣填 `"batch": "批次A"`（填 `"批次A.csv"` 也可以）。

## 5. 教學三：中斷與接續

上傳可能被中斷：容器被停止、電腦關機、token 過期、網路中斷。**已上傳的照片不會重傳**（平面靠資料庫去重，360 靠狀態檔），所以放心接續。

1. 找出需要接續的任務：`GET /jobs?status=interrupted`（被中斷的）或 `?status=failed`（失敗的）。
2. `POST /jobs/{job_id}/resume`，填入原任務的 ID。回傳 `202` 與一個**新的** `job_id`。
3. 用新的 `job_id` 查進度。原任務保持原樣；新任務的 `resumed_from` 指向它。

什麼時候用：

| 情境 | 做法 |
|---|---|
| 上傳到一半停了容器 | 重新啟動後，原任務會是 `interrupted` → `resume` |
| 全部失敗（token 過期） | 更新 `.env` 的 token、重啟容器 → `resume` |
| 部分序列失敗（`partial`） | 排除原因 → 重新送出同一個上傳請求（任務是 `succeeded`，不能 `resume`；也不要沿用上次的 `Idempotency-Key`） |

**取消**：`POST /jobs/{job_id}/cancel`。取消是安全的，已上傳的不受影響，之後可以 `resume`。已經結束的任務不能取消（回傳 `409`）。

**防止連按兩次**：在請求標頭加 `Idempotency-Key`（任意字串，每次「人為送出」用新的）。同一個 key 送出相同內容只會建立一個任務；內容不同會回傳 `409 IDEMPOTENCY_CONFLICT`。Swagger 的請求區有這個標頭欄位。

## 6. 教學四：為已上傳的照片回填屬性

照片已經在 GeoVisio，只是要補寫或更新屬性（語意標籤、辨識框、方位角）。

1. 檔案只需要輸入檔，**不需要影像**：`input\standard\批次A\` 或 `input\tms\批次A\`。
2. **需要連到資料庫**（用來比對哪些照片已上傳）。
3. 先預演：`POST /standard/backfills`（交工用 `/tms/backfills`）

```json
{ "batch": "批次A" }
```

預演只回報預計的變更數量（新增、刪除、更新各幾筆）。確認後加 `"dry_run": false` 真正寫入。重跑不會重複寫入。

4. 只想更新部分屬性時，用 `features`（只接受下列布林，沒填的維持設定檔的值）：

```json
{
  "batch": "批次A",
  "dry_run": false,
  "features": {
    "enable_annotations_upload": true,
    "enable_semantics_upload": false,
    "enable_heading_calculation": false
  }
}
```

可用的旗標：`enable_semantics_upload`、`enable_annotations_upload`、`enable_keyname_semantic`、`enable_ai_percentage_semantic`、`enable_heading_calculation`、`enable_collection_semantics_upload`、`overwrite_existing_semantics`、`overwrite_existing_annotations`。

## 7. 教學五：360 全景上傳

360 影像會影響正式環境，所以**有額外的護欄**。**正式上傳前請先取得負責人同意。**

### 放檔案

```
input\pano\p1\records.jsonl
images\pano\p1\{keyname}.jpg      360 全景 JPG（長寬比 2:1，例如 7680×3840）
```

> 照片若是用本服務**前處理**出來的（教學八），不必搬檔案：凍結之後，`batch` 直接填同一個專案名稱即可。

### 預演（預設）

`POST /pano/uploads`

```json
{ "batch": "p1" }
```

預演**不連線、不需要 token、不寫入**，只檢查檔案並列出計畫。

### 正式上傳

必須同時給 `confirm_target` 與 `title_prefix`：

```json
{
  "batch": "p1",
  "dry_run": false,
  "confirm_target": "http://192.168.61.1:3000",
  "title_prefix": "全景_",
  "limit": 100,
  "concurrency": 1
}
```

| 欄位 | 規則 |
|---|---|
| `confirm_target` | 必須與設定的 GeoVisio 網址**完全相同**（例如 `http://192.168.61.1:3000`），用來確認你知道自己在對哪台伺服器寫入 |
| `title_prefix` | 序列標題前綴，**不可為空**。用來讓這批序列容易辨認與清理 |
| `limit` | 本次最多處理幾張，1 到 100（單次上限固定 100） |
| `concurrency` | 並行數，只能是 1 或 2 |

不符合時**立刻回傳 `422 GUARD_REJECTED`，而且不會建立任務**。`details.guard` 告訴你是哪一道：

| `details.guard` | 意思 |
|---|---|
| `confirm_target` | 沒給，或與設定的網址不符 |
| `target_url` | 目標網址的埠不在白名單（預設只允許 3000），或在禁用清單（5000、5001、5446） |
| `title_prefix` | 標題前綴是空的 |
| `picture_limit`、`concurrency` | 超過固定上限 |
| `protected_collection` | 指定的序列是受保護的永久公開序列 |

這些護欄**沒有任何參數可以放寬**，也不能由請求指定續傳狀態的位置（服務固定存放）。

### 一批超過 100 張怎麼辦

單次最多 100 張。**重複送出同一個請求**即可：狀態檔記錄了已完成的照片，每次會接著處理下一批 100 張，直到全部完成。

### 判讀

360 的任務在背景以子行程執行。進度看 `progress.done_pictures`／`total_pictures`；完整輸出在產出檔案 `pano_cli_output.log`。任務 `failed` 且錯誤碼是 `CLI_FAILED` 時，`error.details.tail` 是最後幾行輸出，通常已經寫明原因。

## 8. 教學六：360 補辨識框、修方位角、設定可見度

這三支都用於**已經上傳**的 360 影像，不需要影像資料夾，規則和 360 上傳一樣：預設預演；真正執行要 `confirm_target` 與 `title_prefix`。

| 目的 | 端點 | 輸入檔 |
|---|---|---|
| 補寫辨識框（重跑不會重複寫入） | `POST /pano/annotate` | `records_annotated.jsonl` |
| 修正方位角 | `POST /pano/heading` | `records.jsonl` |
| 設定公開或隱藏 | `POST /pano/visibility` | `records.jsonl` |

資料夾裡有上述檔名就會自動選用；也可以用 `input` 直接指定單一檔案。

**設定可見度**要多填 `visible`：

```json
{
  "batch": "p1", "visible": false, "dry_run": false,
  "confirm_target": "http://192.168.61.1:3000", "title_prefix": "全景_"
}
```

**真正執行公開（`visible: true` 且 `dry_run: false`）還必須加 `"confirm_publish": true`**，否則回傳 `422`（`details.guard` 是 `confirm_publish`）。公開後任何人都看得到，**照片未經模糊處理**，請先確認。

`collection_id`（選用）是備援：當本機狀態檔找不到照片或序列時，才用它指定序列。不知道序列 ID 時，先用 `GET /pano/collections` 查（會標示哪些是受保護的）。

## 9. 教學七：360 逐張驗證

上傳後想確認伺服器上的結果與你的檔案一致。**只發 GET，不寫入任何資料**，所以沒有 `dry_run`，也不需要 `confirm_target`。

`POST /pano/verify`

```json
{ "batch": "p1", "collection_id": "11111111-2222-3333-4444-555555555555" }
```

序列 ID 可以從 `GET /pano/collections` 或上傳任務的日誌取得。可選：`heading_tol`（方位角容許的角度誤差，預設 1.0 度）、`tile_sample`（抽查幾張照片的圖磚（網頁縮放瀏覽用的小圖塊）是否可讀，預設 20）。

判讀：

| `result.outcome` | 意思 |
|---|---|
| `ok`（`passed: true`） | 全部通過 |
| `verification_failed`（`passed: false`） | 驗證**完成**但有項目沒通過；完整報告在 `result.report`，列出哪幾張的方位角或辨識框不符 |
| 任務 `failed`（`CLI_FAILED`） | 驗證工具本身異常結束，不是「驗證不通過」 |

## 10. 教學八：360 影片前處理（影片轉照片）

把 Insta360 的原始影片轉成可以上傳的全景照片：**抽幀、算位置與方位角、停在方向確認、寫入中繼資料、凍結**。完成後用同一個專案名稱做 360 上傳（教學五）。

> 這一節的流程需要 `ffmpeg`（映像檔已內建）。**前處理只會寫到 `output/prepare/<專案>/`，不會碰原始影片，也不會連線 GeoVisio。**

### 事前準備

1. **Studio 匯出**（人工，不在 API 內）：匯出整段全景 `.mp4`（7680×3840、29.97 fps），**方向鎖定必須關閉**，否則畫面中央不是車頭，方位角不成立。
2. **放檔案**：每個專案一個資料夾，放在 `video/` 之下。

```
video\專案A\VID_20250527_105015_00_005.insv      原始影片（依時間順序，最多 8 個）
video\專案A\VID_20250527_105015_00_006.insv
video\專案A\20250527_105015_005_006.mp4          Studio 匯出的整段全景
video\專案A\20250527_105015_005_006.gpx          選用，只與內嵌 GPS 比對
```

3. **影片不在 volume 裡也可以**：在 `.env` 設 `HOST_VIDEO_DIR`（底下放專案資料夾），容器會以**唯讀**掛載它，不必複製幾十 GB。**但影片必須在「固定磁碟」上**：相機記憶卡與部分外接碟（Windows 視為抽取式）Docker 無法掛載，掛進去是空的，請先複製到固定磁碟。
4. **空間**：輸出約 7 GB，開始前會檢查剩餘空間（預設至少 15 GiB）。

### 步驟 1：預演（預設）

`POST /pano/prepare`

```json
{
  "project": "專案A",
  "insv": ["VID_20250527_105015_00_005.insv", "VID_20250527_105015_00_006.insv"],
  "mp4": "20250527_105015_005_006.mp4",
  "sequence_id": "pano_projA",
  "sequence_title": "全景影像巡檢"
}
```

`insv`、`mp4`、`gpx` 只填**檔名**（不含路徑）。預演**不執行也不寫檔**，用 `GET /jobs/{job_id}` 看 `result`：

| 欄位 | 看什麼 |
|---|---|
| `steps` | 將執行的步驟與指令。預覽和真正執行一樣停在方向確認為止，所以只有前四步（`will_stop_at_direction_check` 為 `true`） |
| `preflight.tools` | `ffmpeg`、`ffprobe`、`exiftool` 是否可用，要全是 `true` |
| `preflight.inputs` | 各檔案大小，確認是你要的影片 |
| `preflight.enough_space` | 剩餘空間是否足夠 |
| `preflight.frozen` | 是否已凍結（已凍結的專案不能重做） |
| `preflight.request` | `new`（新專案）、`match`（與先前相同，可續跑）、`mismatch`（輸入或參數不同，會被拒絕） |

### 步驟 2：開始前處理

同一個請求加上 `"dry_run": false`。任務會依序做：讀 `.insv` 的 GPS → 挑影格 → **用 `ffmpeg` 抽出照片** → 算位置與方位角，然後**停下來等你確認方向**。

- 抽幀最久：逐張約 4.4 秒（原生磁碟實測），整段約 1276 張要 **1.5 小時**。容器內的速度尚未實測，請先用短片確認。
- 進度看 `progress.done_pictures`／`total_pictures`（抽幀時每 5 秒更新）。
- 可以取消或中斷（關機、`docker compose stop`）。**重跑同一個請求（或 `POST /jobs/{job_id}/resume`）就會接續**：已完成的步驟與已抽好的照片不會重做。

任務結束時狀態是 `succeeded`，但 `result.outcome` 是 **`awaiting_direction_confirmation`**，這表示**停在方向確認**，還沒有完成。任務的 `resolved.host_output_dir` 是輸出在主機上的位置（有設定 `SERVICE_HOST_VOLUME_LABEL` 才有）。

### 步驟 3：看方向檢查圖

在 Swagger 裡直接看：

1. `GET /pano/prepare/專案A/direction-check` 列出檢查圖（約 12 張）。每組是速度最高處、相隔約 3 秒的兩個影格（`a` 較早、`b` 較晚）。
2. `GET /pano/prepare/專案A/direction-check/{name}`，`name` 填清單裡的檔名，按 **Execute**，圖片會顯示在回應區。

怎麼判斷：

| 圖 | 判斷 |
|---|---|
| `*_front.jpg`（畫面中央 1/4 寬） | 從 `a` 到 `b`，前方的物體應該**變大、向兩側擴張**。這代表畫面中央是車頭 |
| `*_full.jpg`（整張縮圖） | 畫面沒有被旋轉或鏡射 |

**方向不對就不要繼續**：通常是 Studio 匯出時開了方向鎖定。關閉後重新匯出，並改用新的專案名稱。方向錯的照片會被寫進檔內並上傳。

這支端點**只能在 Swagger 裡看**：瀏覽器直接開網址帶不了 `X-API-Key`，所以不能直接貼網址。

### 步驟 4：確認並繼續

`POST /pano/prepare/{job_id}/continue`，`job_id` 填步驟 2 的任務 ID：

```json
{ "direction_confirmed": true }
```

必須明確傳 `true`，表示你已看過圖、確認畫面中央是車頭。它會建立新任務，做完：**寫入中繼資料**（GPS、拍攝時間、方位角、全景標記）→ 產出 `records.jsonl` → **凍結**（記錄全部檔案的 SHA-256 到 `SHA256SUMS.txt`）。

完成時 `result.outcome` 是 `ok`、`frozen` 是 `true`，`result.upload_batch` 就是可以上傳的批次名稱。

### 步驟 5：上傳

凍結後，`pano` 批次直接用專案名稱，不必搬檔案：

1. `POST /batches/validate`：`{"kind": "pano", "batch": "專案A"}` 預檢。
2. `POST /pano/uploads`：`{"batch": "專案A"}` 先預演；正式上傳照教學五（**需要負責人同意**）。

**凍結後不能重做**：開始上傳後不得再重產 JSONL 或 JPG（序列內的順序會變，造成 409）。需要重做請改用新的專案名稱。

### 前處理常見狀況

| 現象 | 原因與處理 |
|---|---|
| `404 BATCH_NOT_FOUND`，`available` 是空的 | `video/` 內沒有專案。影片若在抽取式磁碟，Docker 掛載不到，請先複製到固定磁碟；或沒設 `HOST_VIDEO_DIR` |
| `409 PREPARE_OUTPUT_FROZEN` | 這個專案已凍結，不能重做。改用新的專案名稱 |
| `409 PREPARE_PARAMS_MISMATCH` | 同一個專案名稱換了影片或參數。前處理的完成標記不記錄參數，續跑會混用舊資料，所以拒絕。改用新的專案名稱 |
| `409 JOB_STATE_CONFLICT` | 這個專案已有進行中的前處理；`continue` 的任務不是停在方向確認的；或輸出資料夾已不在方向確認的狀態（被刪掉、重建，`details.problems` 會列出缺少什麼）。請重新開始前處理，看過新的檢查圖再確認 |
| 任務 `failed`，`details.tail` 寫「抽幀前影片檢查失敗」「總長度不符」 | `.mp4` 的長度與 `.insv` 軌跡的時間跨度差超過 max(30 秒, 1%)：通常是少列了某個 `.insv`（一支 `.mp4` 對應多個 `.insv` 時要全部依序列入）、`.mp4` 被截短，或拿到別次錄影的檔案。補齊後用**同一個專案名稱與同一組請求**重送，會從 `extract` 繼續。要自己指定預期長度才填 `expected_duration_sec`（與 `duration_tolerance_sec`、`expected_timecode`） |
| `409 PREPARE_PARAMS_MISMATCH`（沒有請求指紋） | 資料夾有前處理的完成標記但不是本服務產生的（例如用命令列跑到一半）。改用新的專案名稱 |
| `422`（`sequence_id`、`sequence_title`） | `sequence_id` 不能以 `.` 或 `-` 開頭；`sequence_title` 不能以 `-` 開頭、不能含換行。`min_move_m`、`interval_sec` 不接受無限大或 NaN |
| `422 GUARD_REJECTED`（`direction_confirmed`） | `continue` 必須明確傳 `true` |
| `409 PREPARE_NOT_FROZEN` | 拿還沒完成的專案去上傳。先完成步驟 4 |
| `503 PREPARE_TOOLS_MISSING` | 找不到 `ffmpeg` 等工具；`GET /ready` 的 `prepare_tools` 可以看 |
| `507 INSUFFICIENT_DISK_SPACE` | 輸出位置的剩餘空間不足 |
| 任務 `failed`，`CLI_FAILED` | 看 `error.details.tail`（最後幾行）與產出檔案 `prepare_cli_output.log`；最常見是影片規格不符（解析度、影格率、長度、timecode） |

## 11. 日常維運

| 想做什麼 | 怎麼做 |
|---|---|
| 啟動服務 | `cd docker && ./deploy.sh`，等 healthy 後開 `/docs` |
| 停止服務 | `docker compose down`。進行中的任務會標成 `interrupted`，下次 `resume` |
| 看有哪些任務 | `GET /jobs`；`?status=running` 看執行中、`?status=failed` 看失敗的 |
| 任務卡住或很慢 | `GET /jobs/{id}/events` 看有沒有新事件；`GET /jobs/{id}/logs` 看日誌；`GET /geovisio/status` 看連線 |
| 看目前設定 | `GET /config`（機密已遮蔽） |
| 確認檔案放對位置 | `GET /files?path=input/standard`（只能看 `input/`、`images/`、`video/`） |
| 清理舊任務 | 任務資料不會自動清除。要整理就在主機上刪 `state\jobs\` 下舊任務的資料夾（先確認不需要再 `resume`） |
| 更新版本 | 取得新的部署包，解開後把舊的 `.env` 與 `data` 複製過去再執行 `./deploy.sh`（見 `docker/README.md`）。任務資料在 volume，不會遺失 |
| 同時間只會有一個寫入任務 | 其他寫入任務會排隊（`queued`），預演與驗證可以並行 |

volume 內各資料夾的用途：

| 資料夾 | 內容 | 服務可寫入 |
|---|---|---|
| `input\`、`images\` | 你放的輸入檔與影像 | 否（唯讀） |
| `state\jobs\` | 每個任務一個資料夾：`job.json`、`events.jsonl`、`job.log`、`artifacts\`；另有 `_index.json`（列表索引，可刪除，會自動重建） | 是 |
| `state\pano\` | 360 的續傳狀態（已上傳哪些照片）。**不要手動改或刪**，會讓 360 重傳 | 是 |
| `output\reports\` | 報告 | 是 |
| `logs\` | 服務日誌與處理結果 CSV | 是 |

## 12. 不用 Swagger：用 PowerShell 或 curl 呼叫

給排程或其他系統呼叫用。以下以標準上傳預演為例。

**PowerShell**（中文批次名稱要明確用 UTF-8 送出）：

```powershell
$headers = @{ "X-API-Key" = "你的金鑰" }
$json    = '{"batch": "批次A"}'
$bytes   = [System.Text.Encoding]::UTF8.GetBytes($json)

# 送出（預演），取得 job_id
$job = Invoke-RestMethod -Method Post -Uri "http://localhost:8000/api/v1/standard/uploads" `
        -Headers $headers -ContentType "application/json; charset=utf-8" -Body $bytes

# 輪詢直到結束
do {
    Start-Sleep -Seconds 3
    $status = Invoke-RestMethod -Uri "http://localhost:8000/api/v1/jobs/$($job.job_id)" -Headers $headers
} while ($status.status -in "queued", "running")

$status.status
$status.result.plan_summary
```

**curl**（Git Bash；中文請放進檔案再送，避免終端機編碼問題）：

```bash
printf '%s' '{"batch":"批次A"}' > body.json
curl -s -H "X-API-Key: 你的金鑰" -H "Content-Type: application/json; charset=utf-8" \
     --data-binary @body.json http://localhost:8000/api/v1/standard/uploads
```

寫成程式或排程時的建議：

1. 每次送出都帶新的 `Idempotency-Key`，避免重試造成重複任務。
2. 輪詢間隔 3 到 5 秒即可；用 `GET /jobs/{id}/events?after=<last_seq>` 只取新事件（一次最多 1000 筆，`has_more` 為 `true` 時立刻再取一次）。
3. 依 `code`（錯誤碼）判斷錯誤，不要比對 `message` 文字。
4. 完整規格可由 `http://localhost:8000/openapi.json` 取得，用來產生用戶端程式。

## 13. 錯誤速查

| `code` | HTTP | 常見原因 | 處理 |
|---|---|---|---|
| `UNAUTHORIZED` | 401 | 沒按 Authorize，或金鑰錯誤 | 輸入正確的 `SERVICE_API_KEY` |
| `VALIDATION_ERROR` | 422 | 欄位格式不對、多填了不存在的欄位 | 看 `details.errors` 的欄位與原因 |
| `GUARD_REJECTED` | 422 | 360 護欄擋下 | 看 `details.guard` 與 `message` |
| `PATH_NOT_ALLOWED` | 403 | 路徑含 `..`、不在 `input/`／`images/` 之下，或符號連結指向外面 | 改用批次名稱，或把檔案放進正確的資料夾 |
| `BATCH_NOT_FOUND` | 404 | 批次名稱打錯，或檔案放錯種類資料夾 | 看 `details.available` 列出的現有批次 |
| `AMBIGUOUS_NAME` | 409 | 同名同時有資料夾與檔案 | 改填完整檔名（例如 `批次A.csv`）或路徑 |
| `JOB_NOT_FOUND` | 404 | 任務 ID 不存在，或產出檔案的檔名錯誤 | 用 `GET /jobs` 找正確的 ID |
| `JOB_STATE_CONFLICT` | 409 | 取消已結束的任務，或接續不能接續的任務 | 看任務目前的 `status` |
| `IDEMPOTENCY_CONFLICT` | 409 | 同一把 `Idempotency-Key` 用在內容不同的請求 | 換一個新的 key |
| `SERVICE_STOPPING` | 503 | 服務正在關閉 | 等服務重新啟動後再送 |
| `PREPARE_OUTPUT_FROZEN` | 409 | 前處理專案已凍結，要重做 | 改用新的專案名稱 |
| `PREPARE_PARAMS_MISMATCH` | 409 | 同一個專案名稱換了影片或參數 | 改用新的專案名稱 |
| `PREPARE_NOT_FROZEN` | 409 | 拿還沒完成前處理的專案去上傳 | 先完成前處理（包含確認方向） |
| `PREPARE_TOOLS_MISSING` | 503 | 找不到 `ffmpeg`、`ffprobe` 或 `exiftool` | 看 `details.missing`；重建映像檔 |
| `INSUFFICIENT_DISK_SPACE` | 507 | 輸出位置剩餘空間不足 | 清出空間，或調整 `SERVICE_PREPARE_MIN_FREE_GIB` |

任務失敗時 `error.code` 的意思：

| `error.code` | 意思 |
|---|---|
| `ALL_SEQUENCES_FAILED` | 所有序列都失敗（常見：token 過期、連不到 GeoVisio）。`result` 仍有完整統計 |
| `CLI_FAILED` | 360、驗證或前處理的子行程異常結束，`details.tail` 是最後幾行輸出 |
| `BATCH_NOT_FOUND` | 輸入資料夾裡沒有可處理的檔案 |
| `INTERNAL_ERROR` | 未預期的錯誤，請看日誌 |
| `SERVICE_STOPPING`／`SERVICE_RESTARTED` | 服務關閉或重啟時任務尚未完成（狀態是 `interrupted`），用 `resume` 接續 |

## 14. 常見問題

**Q：我按了 Execute，但什麼都沒上傳？**
A：預設是預演。確認 `dry_run` 是 `false` 才會真正寫入。預演的結果在 `GET /jobs/{id}` 的 `result.plan`。

**Q：預演顯示全部是 `create`，但我知道有些已經上傳過了。**
A：看 `result.warnings` 有沒有 `DEDUP_NOT_CHECKED`。有的話表示沒連到資料庫，查不到已上傳的照片。先用 `GET /geovisio/status` 檢查資料庫連線。

**Q：任務 `succeeded` 但有照片沒傳上去？**
A：看 `result.outcome` 是不是 `partial`。失敗的照片清單在 `upload_failures.csv`（`GET /jobs/{id}/artifacts`）。

**Q：怎麼知道系統實際讀取的是哪個資料夾？**
A：看回應的 `resolved`（建立任務時就會回傳）。它顯示實際解析到的輸入與影像資料夾。

**Q：可以一次送出好幾個批次嗎？**
A：可以。寫入任務會自動排隊，一次跑一個；預演與驗證可以並行。

**Q：我想用絕對路徑指定資料夾。**
A：主機上的路徑（例如 `F:\...`）不能用，因為服務在容器裡看不到。可以填的是**容器內**的路徑，而且只能在 `input/` 或 `images/` 之下：相對於 volume 根目錄（`"input": "input/standard/批次A"`）、從種類資料夾起算（`"input": "批次A/子資料夾"`），或以 `/volume/` 開頭的容器內絕對路徑。含 `..` 的路徑一律拒絕。

**Q：影像很多時預檢很慢？**
A：掛載資料夾讀取比原生磁碟慢。預檢會等 3 秒確認檔案沒有在變動。1000 張約 3 到 4 秒；更大的批次會相應變久。

**Q：重啟後任務不見了？**
A：不會。任務資料存在 volume 的 `state\jobs\`，重啟後所有任務紀錄都還在；原本排隊中或執行中的任務會標成 `interrupted`，已結束的任務維持原狀態。

**Q：服務網址能給同事用嗎？**
A：預設只綁定本機（`127.0.0.1`）。要讓區網使用必須在 `docker/.env` 明確設 `SERVICE_BIND_ADDRESS=0.0.0.0`（部署腳本會顯示警告），並確認金鑰夠強、用防火牆限制來源 IP；任何拿到金鑰的人都能觸發上傳。

## 15. 上線前檢查清單

第一次在正式環境使用，或換了一台機器，請依序確認：

- [ ] `GET /ready` 回傳 `200`，`ready` 為 `true`（`checks` 每一項的 `ok` 都是 `true`）。
- [ ] `GET /geovisio/status`：GeoVisio 連得到、`auth` 有效、資料庫連得到。
- [ ] `GET /config`：`geovisio_url` 是 `http://192.168.61.1:3000`（**埠 3000**，不是 5000），`guards.allowed_ports` 是 `[3000]`。
- [ ] `GET /mounts`：`is_mount` 為 `true`，`host_label` 是你預期的主機資料夾。
- [ ] 先用**小批次**（幾十張）走完整個流程：預檢 → 預演 → 正式上傳 → 查結果；另外用一個被取消的任務練習 `resume`。
- [ ] 預演的 `warnings` 是空的，`plan` 與預期一致。
- [ ] 360 正式上傳前已取得負責人同意，並確認 `confirm_target` 與 `title_prefix`。
- [ ] 上傳完成後用 `POST /pano/verify`（360）或抽查 GeoVisio 網頁確認結果。
- [ ] 要做 360 前處理：`GET /ready` 的 `prepare_tools` 全是 `true`；影片在**固定磁碟**上，`video/` 看得到專案；先用短片走完整個流程（預演 → 開始 → 看圖 → 確認 → 凍結），並量一次容器內的抽幀速度。

## 16. 附錄：31 支 API 速查

所有路徑前綴為 `/api/v1`。除了 `GET /health`，都需要 `X-API-Key`。

| 分類 | 方法與路徑 | 用途 |
|---|---|---|
| 服務與設定 | `GET /health` | 健康檢查（免金鑰） |
| | `GET /ready` | 就緒檢查（全部通過 200，否則 503） |
| | `GET /config` | 生效設定與護欄狀態（機密已遮蔽） |
| | `GET /mounts` | 掛載點與期望的資料夾結構 |
| | `GET /geovisio/status` | GeoVisio、認證、資料庫的連線狀態 |
| 批次與檔案 | `GET /batches` | 列出批次 |
| | `GET /batches/{kind}/{name}` | 單一批次詳情 |
| | `POST /batches/validate` | 預檢（唯讀，同步回傳） |
| | `GET /files` | 唯讀瀏覽 `input/`、`images/`、`video/` |
| 平面：交工 | `POST /tms/uploads` | 交工 CSV 上傳（預設預演） |
| | `POST /tms/backfills` | 交工回填屬性 |
| 平面：標準 | `POST /standard/uploads` | 標準 JSONL 上傳（預設預演） |
| | `POST /standard/backfills` | 標準回填屬性 |
| 360 全景 | `POST /pano/uploads` | 360 上傳 |
| | `POST /pano/annotate` | 補寫辨識框 |
| | `POST /pano/heading` | 修正方位角 |
| | `POST /pano/visibility` | 設定公開或隱藏 |
| | `POST /pano/verify` | 逐張驗證（唯讀） |
| | `GET /pano/collections` | 本機登記的 360 序列 |
| 360 前處理 | `POST /pano/prepare` | 開始前處理（預設預演；停在方向確認） |
| | `POST /pano/prepare/{job_id}/continue` | 確認方向，繼續並凍結 |
| | `GET /pano/prepare/{project}/direction-check` | 列出方向檢查圖 |
| | `GET /pano/prepare/{project}/direction-check/{name}` | 取得單張檢查圖（`image/jpeg`） |
| 任務 | `GET /jobs` | 任務列表 |
| | `GET /jobs/{job_id}` | 任務狀態、進度與結果 |
| | `GET /jobs/{job_id}/events` | 進度事件 |
| | `GET /jobs/{job_id}/logs` | 日誌尾端 |
| | `GET /jobs/{job_id}/artifacts` | 列出產出檔案 |
| | `GET /jobs/{job_id}/artifacts/{name}` | 下載產出檔案 |
| | `POST /jobs/{job_id}/cancel` | 取消任務 |
| | `POST /jobs/{job_id}/resume` | 接續任務 |
