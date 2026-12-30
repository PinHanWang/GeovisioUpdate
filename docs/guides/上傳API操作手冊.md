# 上傳 API 操作手冊

> 這份手冊教你用 Swagger 網頁完成上傳，**不需要會寫程式**。
> 適用版本：V2.19.0 加上 360 前處理 API（開發中，尚未打標籤）。
> 服務還沒裝好，請先看 [Docker部署手冊](Docker部署手冊.md)；本手冊從「服務已經啟動」開始。
> 想看每一支 API 的**真實輸出**，請看 [上傳API範例教學](上傳API範例教學.md)：它用一組真實的 360 影片，把全部 31 支 API 實際跑過一遍。
> 每個欄位與錯誤的完整說明，也都寫在 Swagger 頁面裡（`http://localhost:8000/docs`）。

## 你想做什麼？看哪一節

| 我想… | 看這一節 |
|---|---|
| 第一次上傳一批照片（標準 JSONL） | [教學一](#3-教學一第一次上傳標準-jsonl) |
| 上傳交工 CSV | [教學二](#4-教學二交工-csv-上傳) |
| 上傳到一半停了，想接著傳 | [教學三](#5-教學三中斷與接續) |
| 照片已經在平台上，只想補屬性 | [教學四](#6-教學四為已上傳的照片回填屬性) |
| 上傳 360 全景照片 | [教學五](#7-教學五360-全景上傳) |
| 補辨識框、修方位角、改公開或隱藏 | [教學六](#8-教學六360-補辨識框修方位角設定可見度) |
| 上傳完之後確認結果有沒有對 | [教學七](#9-教學七360-逐張驗證) |
| 把 360 影片變成可以上傳的照片 | [教學八](#10-教學八360-影片前處理影片轉照片) |
| 出現錯誤訊息 | [錯誤速查](#13-錯誤速查) |
| 第一次上正式環境前，要檢查什麼 | [上線前檢查清單](#15-上線前檢查清單) |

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

| 觀念 | 白話說明 |
|---|---|
| **volume（掛載資料夾）** | 主機上的一個資料夾（例如 `F:\geovisio_volume`），掛進容器之後叫 `/volume`。**檔案不會透過 API 上傳**：你先把檔案放進這個資料夾，API 只需要知道「批次名稱」 |
| **批次** | 一份要上傳的資料：一個輸入檔（或資料夾），加上一個照片資料夾。把輸入與照片放在**同名**的子資料夾，請求只要寫 `"batch": "批次A"` |
| **種類** | 批次分三種，各有自己的資料夾與端點：`tms`（交工 CSV）、`standard`（標準 JSONL）、`pano`（360 全景）。360 的原始影片放在另一個地方（`video/<專案>/`，見教學八），它不是批次種類 |
| **預演** | 只檢查、只列出計畫，**不會寫入任何資料**。上傳、回填與 360 變更類的請求，`dry_run` 預設都是 `true`，也就是預設就是預演。平面預演會讀檔、切序列、查資料庫；360 預演不連線 |
| **任務** | 上傳、回填、360 變更與驗證的請求（包含預演）都不會馬上做完，而是回傳 `202` 與一個 `job_id`，工作在背景進行。你再用 `GET /jobs/{job_id}` 查進度與結果 |
| **金鑰** | 在 Swagger 右上角 **Authorize** 要輸入的是 `X-API-Key`（服務金鑰）。它跟 GeoVisio 的 token 是兩回事 |

**最重要的習慣：每次都先預演，看過計畫，再真的上傳。**

## 2. 認識 Swagger 畫面

打開 `http://localhost:8000/docs`（埠號以部署時印出的為準）：

1. **Authorize（右上角）**：按下去，輸入服務金鑰，再按 Authorize。之後所有請求都會自動帶上金鑰。沒輸入的話，除了 `/health` 以外都會回 `401`。
2. **分類**：端點依用途分成「服務與設定」「批次與檔案」「平面：交工」「平面：標準」「360 全景」「360 前處理」「任務」。
3. **展開端點**：點一支 API，會看到用途、參數與範例。**那段說明文字就是這支 API 的使用說明**，先讀它。
4. **試用**：按 **Try it out**，編輯請求內容（有範例的話，可以用下拉選單切換），再按 **Execute**。
5. **讀回應**：往下看 **Response body**（結果）與 **Response code**（`200`、`202` 或 `4xx`）。錯誤回應的格式固定，請看 `code` 判斷原因：

```json
{ "code": "BATCH_NOT_FOUND", "message": "找不到輸入: 批次Z", "details": { "available": ["批次A", "批次B"] } }
```

## 3. 教學一：第一次上傳（標準 JSONL）

情境：你有一份標準格式的 `records.jsonl` 與對應的照片，要上傳到 GeoVisio。

### 步驟 1：確認服務就緒

執行 `GET /ready`。回 `200` 而且 `ready` 是 `true`，才往下做。回 `503` 的話，看 `checks` 裡哪一項是 `false`（常見的是 `volume_mounted`、`state_writable`）。

想確認連得到 GeoVisio 與資料庫，再執行 `GET /geovisio/status`（只發 GET，不寫入）。

### 步驟 2：放檔案

在主機的 volume 資料夾裡，建立同名的兩個子資料夾：

```
F:\geovisio_volume\
├── input\standard\批次A\records.jsonl
└── images\standard\批次A\20261022023000000_000000001.jpg
                          20261022023000000_000000002.jpg
                          ...
```

1. 照片檔名是 `{keyname}.jpg`，必須和 `records.jsonl` 裡的 `keyname` 一致，而且全部放在**同一層**，不要再分子資料夾。
2. 建議用**搬移**，不要用複製，複製會占兩倍空間。
3. 放好之後，執行 `GET /batches?kind=standard`，確認清單裡出現「批次A」，`has_input` 與 `has_images` 都是 `true`，`image_count` 是你預期的張數。

### 步驟 3：預檢

`POST /batches/validate`

```json
{ "kind": "standard", "batch": "批次A" }
```

回應的 `ok` 是 `true` 才往下做。如果是 `false`，看 `errors`：

| 看到的內容 | 意思 | 怎麼處理 |
|---|---|---|
| `missing_images` 有內容 | 有些資料找不到照片 | 補齊照片，或確認檔名與 `keyname` 一致 |
| `WRONG_FILE_TYPE` | 資料夾裡放了不屬於這個種類的檔案（例如 `standard` 資料夾裡有 `.csv`） | 移到正確的種類資料夾 |
| `FILES_CHANGING` | 檔案還在複製 | 等複製完，再預檢一次 |
| `warnings` 有 `SUBDIRECTORY_IGNORED` | 照片資料夾裡有子資料夾，裡面的檔案不會被讀取 | 把照片移到同一層 |

也請看 `resolved`：它顯示系統**實際找到的資料夾**，要確認是你預期的那一個。

### 步驟 4：預演

`POST /standard/uploads`（預設就是預演，不用改任何欄位）

```json
{ "batch": "批次A" }
```

回傳 `202`：

```json
{ "job_id": "job_20261224T010000Z_ab12cd34", "type": "standard_upload", "status": "queued", "dry_run": true, ... }
```

複製 `job_id`，執行 `GET /jobs/{job_id}`，等 `status` 變成 `succeeded`（預演通常幾秒內就好）。再看 `result`：

| 欄位 | 怎麼看 |
|---|---|
| `plan` | 每個序列一筆。`action` 是 `create`（新建）、`resume`（已經傳了一部分，會接著傳）或 `skip`（已經全部上傳）；`total`、`already_uploaded`、`to_upload` 是張數 |
| `plan_summary` | 三種動作各有幾個序列 |
| `warnings` | **出現 `DEDUP_NOT_CHECKED` 就先不要上傳**：表示沒連到資料庫，查不到已上傳的照片，計畫把全部都當成新的，不可信。先用 `GET /geovisio/status` 檢查資料庫連線 |
| `effective` | 實際生效的設定（專案名稱、日期篩選等），確認沒有意外的值 |

計畫符合預期（序列數、張數）才進入下一步。

### 步驟 5：正式上傳

送出同一個請求，加上 `"dry_run": false`：

```json
{ "batch": "批次A", "dry_run": false }
```

再取得 `job_id`，用 `GET /jobs/{job_id}` 查進度（每隔幾秒查一次）：

1. `status`：`queued`（排隊中）→ `running`（執行中）→ `succeeded` 或 `failed`。
2. `progress`：`done_sequences`／`total_sequences` 是序列的進度，`failed_sequences` 是失敗數，`current_sequence` 是正在處理的序列。
3. 想看細節：`GET /jobs/{job_id}/events`（事件）、`GET /jobs/{job_id}/logs`（日誌）。

### 步驟 6：判讀結果

任務結束之後，看 `result.outcome`：

| `outcome` | 任務狀態 | 意思 | 下一步 |
|---|---|---|---|
| `ok` | `succeeded` | 全部成功 | 完成 |
| `partial` | `succeeded` | 部分序列失敗 | 看 `warnings`，以及 `GET /jobs/{id}/artifacts` 裡的失敗清單，排除原因後，重新送出同一個上傳請求（見教學三） |
| `failed` | `failed` | 所有序列都失敗 | 看 `error` 與日誌。最常見的原因是 GeoVisio 的 token 過期，更新 token 後 `resume` |

**注意**：`status` 是 `succeeded`，不代表沒有失敗，請一定要一起看 `outcome`。

### 步驟 7：取回結果檔

`GET /jobs/{job_id}/artifacts` 列出產出的檔案，再用 `GET /jobs/{job_id}/artifacts/{name}` 下載：

| 檔案 | 內容 |
|---|---|
| `result.json` | 完整結果 |
| `plan.json` | 預演的計畫 |
| `upload_failures.csv` | 上傳失敗的照片清單（有失敗才有；可以直接用 Excel 打開） |

## 4. 教學二：交工 CSV 上傳

流程和教學一一樣，差別在這幾點：

1. CSV 放在 `input\tms\批次A\`（交工 CSV 的 `KeyName` 欄位，對應照片 `{KeyName}.jpg`），照片放在 `images\tms\批次A\`。
2. 預檢用 `"kind": "tms"`，上傳用 `POST /tms/uploads`。
3. 可以多填這些欄位：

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
| `vehicle_type` | `CAR` 或 `MOTORCYCLE`，決定怎麼切序列（汽車：500 秒或 200 公尺；機車：300 秒或 20 公尺）。**只有交工有這個欄位**。不填就用設定檔的車種 |
| `project_name` | 專案名稱，會寫進序列屬性。不填就用設定檔的值 |
| `specified_dates` | 只處理這些日期。不填就處理全部日期 |
| `cutoff_date` | 略過比這一天更早的日期。和 `specified_dates` 一起填時，以 `specified_dates` 為準 |

單一 CSV 檔也可以：把 `批次A.csv` 直接放在 `input\tms\` 底下，同樣填 `"batch": "批次A"`（填 `"批次A.csv"` 也行）。

## 5. 教學三：中斷與接續

上傳可能被中斷：容器被停掉、電腦關機、token 過期、網路斷線。**已經上傳的照片不會重傳**（平面靠資料庫判斷，360 靠狀態檔），所以可以放心接續。

1. 找出需要接續的任務：`GET /jobs?status=interrupted`（被中斷的）或 `?status=failed`（失敗的）。
2. 執行 `POST /jobs/{job_id}/resume`，填入原本任務的 ID。回傳 `202` 與一個**新的** `job_id`。
3. 用新的 `job_id` 查進度。原本的任務維持原樣；新任務的 `resumed_from` 會指向它。

| 情況 | 怎麼做 |
|---|---|
| 上傳到一半，容器被停掉 | 重新啟動後，原任務會顯示 `interrupted`，執行 `resume` |
| 全部失敗（token 過期） | 更新 `.env` 的 token、重新啟動容器，再 `resume` |
| 部分序列失敗（`partial`） | 排除原因後，重新送出同一個上傳請求。任務狀態是 `succeeded`，所以不能 `resume`；也不要沿用上一次的 `Idempotency-Key` |

**取消**：`POST /jobs/{job_id}/cancel`。取消很安全，已經上傳的不受影響，之後還可以 `resume`。注意回應當下，任務的 `status` 通常還是 `running`，因為取消是「請求」，任務要停在安全的地方才會結束；請再用 `GET /jobs/{job_id}` 確認它變成 `cancelled`。已經結束的任務不能取消（回 `409`）。

**防止重複送出**：在請求標頭加上 `Idempotency-Key`（任意字串，每次「你自己按下送出」都用新的）。同一個 key 送出同樣的內容，只會建立一個任務；內容不一樣，會回 `409 IDEMPOTENCY_CONFLICT`。Swagger 的請求區有這個標頭的欄位。網路逾時、不確定有沒有送成功時，用同一個 key 重送，不會多出一個任務。

## 6. 教學四：為已上傳的照片回填屬性

照片已經在 GeoVisio 上，只是要補寫或更新屬性（語意標籤、辨識框、方位角）。

1. 只需要輸入檔，**不需要照片**：`input\standard\批次A\` 或 `input\tms\批次A\`。
2. **需要連到資料庫**（用來比對哪些照片已經上傳）。
3. 先預演：`POST /standard/backfills`（交工用 `/tms/backfills`）

```json
{ "batch": "批次A" }
```

預演只回報預計的變更數量（新增、刪除、更新各幾筆）。確認之後加上 `"dry_run": false`，才會真的寫入。重複執行，不會重複寫入。

4. 只想更新部分屬性時，用 `features`（只接受下列的布林值，沒填的，維持設定檔的值）：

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

可用的旗標：`enable_semantics_upload`、`enable_annotations_upload`、`enable_keyname_semantic`、`enable_ai_percentage_semantic`、`enable_heading_calculation`、`enable_collection_semantics_upload`、`overwrite_existing_semantics`、`overwrite_existing_annotations`。每一個的意思，見 [平面上傳說明](平面上傳說明.md) 第 6 節。

## 7. 教學五：360 全景上傳

360 影像會影響正式環境，所以**多了幾道護欄**。**正式上傳前，請先取得負責人同意。**

### 放檔案

```
input\pano\p1\records.jsonl
images\pano\p1\{keyname}.jpg      360 全景 JPG（長寬比 2:1，例如 7680×3840）
```

> 如果照片是用本服務**前處理**出來的（教學八），不必搬檔案：凍結之後，`batch` 直接填同一個專案名稱就可以。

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
| `confirm_target` | 必須與設定的 GeoVisio 網址**完全相同**（例如 `http://192.168.61.1:3000`），用來確認你清楚自己要寫入哪一台伺服器 |
| `title_prefix` | 序列標題的前綴，**不可以是空白**，用來讓這批序列容易辨認、日後容易清理 |
| `limit` | 這次最多處理幾張，1 到 100（單次上限固定是 100） |
| `concurrency` | 同時上傳幾張，只能是 1 或 2 |

不符合時，會**立刻回 `422 GUARD_REJECTED`，而且不會建立任務**。`details.guard` 會告訴你是哪一道護欄：

| `details.guard` | 意思 |
|---|---|
| `confirm_target` | 沒填，或與設定的網址不一樣 |
| `target_url` | 目標網址的埠不在白名單（預設只允許 3000），或在禁用清單（5000、5001、5446） |
| `title_prefix` | 標題前綴是空的 |
| `picture_limit`、`concurrency` | 超過固定上限 |
| `protected_collection` | 指定的序列是受保護的永久公開序列 |

這些護欄**沒有任何參數可以放寬**，續傳狀態的位置也無法由請求指定（服務固定存放）。

### 一批超過 100 張怎麼辦

單次最多 100 張。**重複送出同一個請求**就可以：狀態檔記錄了已經完成的照片，每次會接著處理下一批 100 張，直到全部完成。

實測的速度（容器內）：每張約 4.5 秒，每 100 張約 7.5 到 10 分鐘，所以 2309 張整批約要 3 小時。每一輪請用**新的** `Idempotency-Key`（同一個 key 會回到上一輪的任務）。

### 怎麼判讀

360 的任務在背景用另一個行程執行。進度看 `progress.done_pictures`／`total_pictures`，完整輸出在產出檔 `pano_cli_output.log`。任務 `failed` 而且錯誤碼是 `CLI_FAILED` 時，`error.details.tail` 是最後幾行輸出，通常已經寫明原因。

## 8. 教學六：360 補辨識框、修方位角、設定可見度

這三支都是用在**已經上傳**的 360 影像，不需要照片資料夾，規則和 360 上傳一樣：預設是預演；真正執行要有 `confirm_target` 與 `title_prefix`。

| 目的 | 端點 | 輸入檔 |
|---|---|---|
| 補寫辨識框（重複執行不會重複寫入） | `POST /pano/annotate` | `records_annotated.jsonl` |
| 修正方位角 | `POST /pano/heading` | `records.jsonl` |
| 設定公開或隱藏 | `POST /pano/visibility` | `records.jsonl` |

資料夾裡有上述檔名，就會自動選用；也可以用 `input` 直接指定單一檔案。

**設定可見度**要多填 `visible`：

```json
{
  "batch": "p1", "visible": false, "dry_run": false,
  "confirm_target": "http://192.168.61.1:3000", "title_prefix": "全景_"
}
```

**真正執行「公開」（`visible: true` 而且 `dry_run: false`）還必須加上 `"confirm_publish": true`**，否則回 `422`（`details.guard` 是 `confirm_publish`）。公開之後任何人都看得到，而且**照片沒有經過模糊處理**，請先確認。

`collection_id`（選填）是備援：本機的狀態檔找不到照片或序列時，才用它指定序列。不知道序列 ID 時，先用 `GET /pano/collections` 查（受保護的序列會被標出來）。

## 9. 教學七：360 逐張驗證

上傳之後，想確認伺服器上的結果與你的檔案一致，就用這支。它**只發 GET，不會寫入任何資料**，所以沒有 `dry_run`，也不需要 `confirm_target`。

`POST /pano/verify`

```json
{ "batch": "p1", "collection_id": "11111111-2222-3333-4444-555555555555" }
```

序列 ID 可以從 `GET /pano/collections`，或上傳任務的日誌取得。選填欄位：

| 欄位 | 說明 |
|---|---|
| `heading_tol` | 方位角允許的誤差（度），預設 1.0 |
| `tile_sample` | 抽查幾張照片的圖磚是否可以讀取（圖磚就是網頁縮放瀏覽時用的小圖塊），預設 20 |

怎麼看結果：

| `result.outcome` | 意思 |
|---|---|
| `ok`（`passed: true`） | 全部通過 |
| `verification_failed`（`passed: false`） | 驗證**有做完**，但有項目沒通過；完整報告在 `result.report`，會列出哪幾張的方位角或辨識框不符 |
| 任務 `failed`（`CLI_FAILED`） | 驗證工具本身異常結束，不是「驗證沒通過」 |

**實測提醒**：伺服器只存「整數度」的方位角。正北附近（357 度到 3 度）的照片，可能和預期差 1 到 2 度；2309 張的實測有 1 張差超過 2 度。遇到少數幾張時，可以先用 `heading_tol: 2.0` 再驗證一次，確認是不是只是取整數的誤差。

## 10. 教學八：360 影片前處理（影片轉照片）

把 Insta360 的原始影片，轉成可以上傳的全景照片。前處理會依序做：抽幀、算位置與方位角、**停下來等你確認方向**、寫入中繼資料、凍結。完成後，用同一個專案名稱做 360 上傳（教學五）。

> 這個流程需要 `ffmpeg`（映像檔已內建）。**前處理只會寫到 `output/prepare/<專案>/`，不會碰原始影片，也不會連線 GeoVisio。**

### 事前準備

1. **用 Insta360 Studio 匯出**（要手動做，不在 API 裡）：匯出整段全景 `.mp4`（7680×3840、29.97 fps），**方向鎖定一定要關閉**，否則畫面中央不是車頭，方位角就不成立。
2. **放檔案**：每個專案一個資料夾，放在 `video/` 之下。

```
video\專案A\VID_20250527_105015_00_005.insv      原始影片（依時間順序，最多 8 個）
video\專案A\VID_20250527_105015_00_006.insv
video\專案A\20250527_105015_005_006.mp4          Studio 匯出的整段全景
video\專案A\20250527_105015_005_006.gpx          選填，只和內嵌 GPS 比對
```

3. **一支 `.mp4` 對應幾個 `.insv`，就要把全部 `.insv` 放進同一個資料夾，並且在請求的 `insv` 裡依拍攝時間順序全部列出**。少列任何一個，影片長度對不上，前處理會在抽幀前停下。
4. **影片可以不放在 volume 裡面**：在 `.env` 設 `HOST_VIDEO_DIR`（底下放專案資料夾），容器會以**唯讀**方式掛載，不用複製幾十 GB。但影片必須在「**固定磁碟**」上：相機記憶卡與部分外接碟（Windows 視為抽取式的磁碟），Docker 掛載不到，掛進去是空的，請先複製到固定磁碟。
5. **空間**：輸出約 6 GB（2309 張實測 5.7 GB），開始前會檢查剩餘空間（預設至少 15 GiB）。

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

`insv`、`mp4`、`gpx` 只填**檔名**（不含路徑）。預演**不執行、也不寫檔**，用 `GET /jobs/{job_id}` 看 `result`：

| 欄位 | 看什麼 |
|---|---|
| `steps` | 將執行的步驟與指令。預覽和真正執行一樣，會停在方向確認，所以只會列出前四步（`will_stop_at_direction_check` 為 `true`） |
| `preflight.tools` | `ffmpeg`、`ffprobe`、`exiftool` 是否可用，要全部是 `true` |
| `preflight.inputs` | 各檔案的大小，確認是你要的影片 |
| `preflight.enough_space` | 剩餘空間夠不夠 |
| `preflight.frozen` | 是否已經凍結（凍結的專案不能重做） |
| `preflight.request` | `new`（新專案）、`match`（與先前相同，可以續跑）、`mismatch`（輸入或參數不一樣，會被拒絕） |

### 其他可選欄位

| 欄位 | 說明 |
|---|---|
| `interval_sec` | 每隔幾秒抽一張，預設 1。想先快速驗證流程，可以調大（例如 5），張數會少很多 |
| `min_move_m` | 離上一張不到這個公尺數，就略過（避開停車的重複畫面） |
| `gpx` | 外部 GPS 檔，只做比對 |
| `expected_duration_sec`、`duration_tolerance_sec`、`expected_timecode` | **通常不用填。** 抽幀前，系統會檢查 `.mp4` 的長度。不填的話，預期長度由 `.insv` 的 GPS 軌跡時間推算（容許誤差為 30 秒或 1%，取大的），而且不檢查 timecode。只有你想自己指定預期值時才填 |

### 步驟 2：開始前處理

送出同一個請求，加上 `"dry_run": false`。任務會依序做：讀 `.insv` 的 GPS → 挑出要抽的影格 → **用 `ffmpeg` 把影片抽成照片** → 算位置與方位角，然後**停下來等你確認方向**。

實測的耗時（容器內，3 個 `.insv` 加 1 支 `.mp4`，影片約 1 小時，共 2309 張，間隔 1 秒）：

| 步驟 | 耗時 |
|---|---|
| 讀取 GPS | 約 12 秒 |
| 抽幀 | 約 38 分鐘（每張約 1 秒） |
| 寫入中繼資料並凍結（步驟 4） | 約 6 分鐘 |

進度看 `progress.done_pictures`／`total_pictures`（抽幀時每 5 秒更新一次）。

可以隨時取消或中斷（關機、`docker compose stop` 都可以）。**重送同一個請求，或執行 `POST /jobs/{job_id}/resume`，就會接續**：已經完成的步驟與已抽好的照片不會重做。

任務結束時，狀態是 `succeeded`，但 `result.outcome` 是 **`awaiting_direction_confirmation`**，表示它**停在方向確認，還沒有做完**。`resolved.host_output_dir` 是輸出在主機上的位置（有設定 `SERVICE_HOST_VOLUME_LABEL` 才有）。

### 步驟 3：看方向檢查圖

在 Swagger 裡直接看：

1. `GET /pano/prepare/專案A/direction-check`：列出檢查圖（約 12 張）。每一組是車速最快的時刻、相隔約 3 秒的兩個影格（`a` 較早、`b` 較晚）。
2. `GET /pano/prepare/專案A/direction-check/{name}`：`name` 填清單裡的檔名，按 **Execute**，圖片會直接顯示在回應區。

怎麼判斷：

| 圖 | 判斷方式 |
|---|---|
| `*_front.jpg`（畫面中央四分之一寬） | 從 `a` 到 `b`，前方的東西應該**變大、往兩側擴張**，代表畫面中央是車頭 |
| `*_full.jpg`（整張縮圖） | 畫面沒有被旋轉或鏡射 |

**方向不對就不要繼續**：通常是 Studio 匯出時開了方向鎖定。關掉之後重新匯出，並改用新的專案名稱。方向錯的照片會被寫進檔案並上傳。

這支端點**只能在 Swagger 裡看圖**：瀏覽器直接開網址帶不了 `X-API-Key`，所以不能直接貼網址。

### 步驟 4：確認並繼續

`POST /pano/prepare/{job_id}/continue`，`job_id` 填步驟 2 的任務 ID：

```json
{ "direction_confirmed": true }
```

必須明確傳 `true`，表示你已經看過圖，確認畫面中央是車頭。它會建立新任務，完成這些事：**寫入中繼資料**（GPS、拍攝時間、方位角、全景標記）→ 產出 `records.jsonl` → **凍結**（把全部檔案的 SHA-256 記到 `SHA256SUMS.txt`）。

完成時，`result.outcome` 是 `ok`、`frozen` 是 `true`，`result.upload_batch` 就是可以上傳的批次名稱。

### 步驟 5：上傳

凍結之後，`pano` 批次直接用專案名稱，不必搬檔案：

1. `POST /batches/validate`：`{"kind": "pano", "batch": "專案A"}`，先預檢。
2. `POST /pano/uploads`：`{"batch": "專案A"}`，先預演；正式上傳照教學五做（**需要負責人同意**）。

**凍結之後不能重做**：開始上傳後，不能再重新產生 JSONL 或 JPG（照片在序列裡的順序會變，造成 409）。需要重做，請改用新的專案名稱。

### 前處理常見狀況

| 現象 | 原因與處理 |
|---|---|
| `404 BATCH_NOT_FOUND`，`available` 是空的 | `video/` 裡沒有專案。影片如果在抽取式磁碟，Docker 掛載不到，請先複製到固定磁碟；或是沒有設定 `HOST_VIDEO_DIR` |
| `409 PREPARE_OUTPUT_FROZEN` | 這個專案已經凍結，不能重做。請改用新的專案名稱 |
| `409 PREPARE_PARAMS_MISMATCH` | 同一個專案名稱，換了影片或參數。前處理的完成標記不記錄參數，續跑會混用舊資料，所以拒絕。請改用新的專案名稱 |
| `409 PREPARE_PARAMS_MISMATCH`（沒有請求指紋） | 資料夾裡有前處理的完成標記，但不是本服務產生的（例如用命令列跑到一半）。請改用新的專案名稱 |
| `409 JOB_STATE_CONFLICT` | 這個專案已經有進行中的前處理；或是 `continue` 的任務不是停在方向確認；或是輸出資料夾已經不在方向確認的狀態（被刪掉或重建過，`details.problems` 會列出缺什麼）。請重新開始前處理，看過新的檢查圖再確認 |
| 任務 `failed`，`details.tail` 寫「抽幀前影片檢查失敗」「總長度不符」 | `.mp4` 的長度與 `.insv` 軌跡的時間跨度，差距超過 30 秒或 1%（取大的）。通常是**少列了某個 `.insv`**（一支 `.mp4` 對應多個 `.insv` 時，要全部依序列入）、`.mp4` 被截短，或是拿到別次錄影的檔案。補齊之後，用**同一個專案名稱與同一組請求**重送，會從抽幀這一步繼續 |
| `422`（`sequence_id`、`sequence_title`） | `sequence_id` 不能以 `.` 或 `-` 開頭；`sequence_title` 不能以 `-` 開頭、不能含換行。`min_move_m`、`interval_sec` 不接受無限大或 NaN |
| `422 GUARD_REJECTED`（`direction_confirmed`） | `continue` 必須明確傳 `true` |
| `409 PREPARE_NOT_FROZEN` | 拿還沒完成的專案去上傳。請先完成步驟 4 |
| `503 PREPARE_TOOLS_MISSING` | 找不到 `ffmpeg` 等工具；`GET /ready` 的 `prepare_tools` 可以看 |
| `507 INSUFFICIENT_DISK_SPACE` | 輸出位置的剩餘空間不夠 |
| 任務 `failed`，`CLI_FAILED` | 看 `error.details.tail`（最後幾行）與產出檔 `prepare_cli_output.log`；最常見的是影片規格不符（解析度、影格率、長度、timecode） |

## 11. 日常維運

| 想做什麼 | 怎麼做 |
|---|---|
| 啟動服務 | `cd docker && ./deploy.sh`，等健康檢查通過，再開 `/docs` |
| 停止服務 | `./deploy.sh down`。進行中的任務會標成 `interrupted`，下次用 `resume` 接續 |
| 看有哪些任務 | `GET /jobs`；`?status=running` 看執行中的，`?status=failed` 看失敗的 |
| 任務卡住或很慢 | `GET /jobs/{id}/events` 看有沒有新事件；`GET /jobs/{id}/logs` 看日誌；`GET /geovisio/status` 看連線 |
| 看目前的設定 | `GET /config`（機密已經遮蔽） |
| 確認檔案放對位置 | `GET /files?path=input/standard`（只能看 `input/`、`images/`、`video/`） |
| 清理舊任務 | 任務資料不會自動清除。要整理，就在主機上刪掉 `state\jobs\` 底下舊任務的資料夾（先確認不需要再 `resume`） |
| 更新版本 | 有專案的機器：`git pull` 之後執行 `./deploy.sh rebuild`。用部署包的機器：換成新的部署包，把舊的 `.env` 與 `data` 複製過去，再執行 `./deploy.sh`（見 `docker/README.md`）。任務資料在 volume 裡，不會遺失 |
| 同時間只會有一個寫入任務 | 其他寫入任務會排隊（`queued`）；預演與驗證可以同時進行 |

volume 裡各資料夾的用途：

| 資料夾 | 內容 | 服務可以寫入嗎 |
|---|---|---|
| `input\`、`images\`、`video\` | 你放的輸入檔、照片與影片 | 不行（唯讀） |
| `state\jobs\` | 每個任務一個資料夾：`job.json`、`events.jsonl`、`job.log`、`artifacts\`；另外有 `_index.json`（任務列表的快取，可以刪除，會自動重建） | 可以 |
| `state\pano\` | 360 的續傳狀態（已經上傳了哪些照片）。**不要手動修改或刪除**，否則 360 會重傳 | 可以 |
| `output\prepare\` | 360 前處理的輸出 | 可以 |
| `output\reports\` | 報告 | 可以 |
| `logs\` | 服務日誌與處理結果 CSV | 可以 |

## 12. 不用 Swagger：用 PowerShell 或 curl 呼叫

給排程或其他系統呼叫用。以下以「標準上傳預演」為例。

**PowerShell**（批次名稱有中文時，要明確用 UTF-8 送出）：

```powershell
$headers = @{ "X-API-Key" = "你的金鑰" }
$json    = '{"batch": "批次A"}'
$bytes   = [System.Text.Encoding]::UTF8.GetBytes($json)

# 送出（預演），取得 job_id
$job = Invoke-RestMethod -Method Post -Uri "http://localhost:8000/api/v1/standard/uploads" `
        -Headers $headers -ContentType "application/json; charset=utf-8" -Body $bytes

# 一直查到結束為止
do {
    Start-Sleep -Seconds 3
    $status = Invoke-RestMethod -Uri "http://localhost:8000/api/v1/jobs/$($job.job_id)" -Headers $headers
} while ($status.status -in "queued", "running")

$status.status
$status.result.plan_summary
```

**curl**（Git Bash；內容有中文時，請先存成檔案再送，避免終端機編碼出問題）：

```bash
printf '%s' '{"batch":"批次A"}' > body.json
curl -s -H "X-API-Key: 你的金鑰" -H "Content-Type: application/json; charset=utf-8" \
     --data-binary @body.json http://localhost:8000/api/v1/standard/uploads
```

> 在 Windows 上，網址或參數直接帶中文，常會因為終端機編碼被弄壞（會回 404，訊息裡是亂碼）。有中文時，請用 Swagger 或 Python。

寫成程式或排程時的建議：

1. 每次送出都帶新的 `Idempotency-Key`，避免重試造成重複的任務。
2. 每隔 3 到 5 秒查一次就夠了；也可以用 `GET /jobs/{id}/events?after=<上一筆的序號>`，只取新的事件（一次最多 1000 筆，`has_more` 是 `true` 時，立刻再取一次）。
3. 依 `code`（錯誤碼）判斷錯誤，不要比對 `message` 的文字。
4. 完整規格可以從 `http://localhost:8000/openapi.json` 取得，用來自動產生呼叫用的程式碼。
5. 任務的 `status` 是小寫的英文字：`queued`、`running`、`succeeded`、`failed`、`cancelled`、`interrupted`。

## 13. 錯誤速查

| `code` | HTTP | 常見原因 | 處理方式 |
|---|---|---|---|
| `UNAUTHORIZED` | 401 | 沒按 Authorize，或金鑰錯誤 | 輸入正確的 `SERVICE_API_KEY` |
| `VALIDATION_ERROR` | 422 | 欄位格式不對、多填了不存在的欄位 | 看 `details.errors` 的欄位與原因 |
| `GUARD_REJECTED` | 422 | 360 護欄擋下 | 看 `details.guard` 與 `message` |
| `PATH_NOT_ALLOWED` | 403 | 路徑含 `..` 或控制字元、不在 `input/`、`images/`、`video/` 之下，或符號連結指向外面 | 改用批次名稱，或把檔案放進正確的資料夾 |
| `BATCH_NOT_FOUND` | 404 | 批次名稱打錯，或檔案放錯種類資料夾 | 看 `details.available` 列出的現有批次 |
| `AMBIGUOUS_NAME` | 409 | 同名同時有資料夾與檔案 | 改填完整檔名（例如 `批次A.csv`）或路徑 |
| `JOB_NOT_FOUND` | 404 | 任務 ID 不存在，或產出檔的檔名錯誤 | 用 `GET /jobs` 找正確的 ID |
| `JOB_STATE_CONFLICT` | 409 | 取消已經結束的任務，或接續不能接續的任務 | 看任務目前的 `status` |
| `IDEMPOTENCY_CONFLICT` | 409 | 同一個 `Idempotency-Key` 用在內容不同的請求 | 換一個新的 key |
| `SERVICE_STOPPING` | 503 | 服務正在關閉 | 等服務重新啟動後再送 |
| `PREPARE_OUTPUT_FROZEN` | 409 | 前處理專案已經凍結，卻要重做 | 改用新的專案名稱 |
| `PREPARE_PARAMS_MISMATCH` | 409 | 同一個專案名稱，換了影片或參數 | 改用新的專案名稱 |
| `PREPARE_NOT_FROZEN` | 409 | 拿還沒完成前處理的專案去上傳 | 先完成前處理（包含確認方向） |
| `PREPARE_TOOLS_MISSING` | 503 | 找不到 `ffmpeg`、`ffprobe` 或 `exiftool` | 看 `details.missing`，重新建置映像檔 |
| `INSUFFICIENT_DISK_SPACE` | 507 | 輸出位置剩餘空間不夠 | 清出空間，或調整 `SERVICE_PREPARE_MIN_FREE_GIB` |

任務失敗時，`error.code` 的意思：

| `error.code` | 意思 |
|---|---|
| `ALL_SEQUENCES_FAILED` | 所有序列都失敗（常見：token 過期、連不到 GeoVisio）。`result` 仍然有完整的統計 |
| `CLI_FAILED` | 360、驗證或前處理的子行程異常結束，`details.tail` 是最後幾行輸出 |
| `BATCH_NOT_FOUND` | 輸入資料夾裡沒有可以處理的檔案 |
| `INTERNAL_ERROR` | 未預期的錯誤，請看日誌 |
| `SERVICE_STOPPING`、`SERVICE_RESTARTED` | 服務關閉或重啟時，任務還沒做完（狀態是 `interrupted`），用 `resume` 接續 |

## 14. 常見問題

**Q：我按了 Execute，但什麼都沒上傳？**
A：預設是預演。確認 `dry_run` 是 `false`，才會真的寫入。預演的結果在 `GET /jobs/{id}` 的 `result.plan`。

**Q：預演顯示全部是 `create`，但我知道有些已經上傳過了。**
A：看 `result.warnings` 有沒有 `DEDUP_NOT_CHECKED`。有的話，表示沒連到資料庫，查不到已經上傳的照片。先用 `GET /geovisio/status` 檢查資料庫連線。

**Q：任務是 `succeeded`，但有照片沒傳上去？**
A：看 `result.outcome` 是不是 `partial`。失敗的照片清單在 `upload_failures.csv`（用 `GET /jobs/{id}/artifacts` 找）。

**Q：怎麼知道系統實際讀的是哪個資料夾？**
A：看回應的 `resolved`（建立任務時就會回傳）。它會顯示實際找到的輸入與照片資料夾。

**Q：可以一次送好幾個批次嗎？**
A：可以。寫入任務會自動排隊，一次執行一個；預演與驗證可以同時進行。

**Q：我想用絕對路徑指定資料夾。**
A：主機上的路徑（例如 `F:\...`）不能用，因為服務在容器裡看不到它。可以填的是**容器內**的路徑，而且只能在 `input/` 或 `images/` 之下：相對於 volume 根目錄（`"input": "input/standard/批次A"`）、從種類資料夾起算（`"input": "批次A/子資料夾"`），或是以 `/volume/` 開頭的容器內絕對路徑。含 `..` 的路徑一律拒絕。

**Q：照片很多的時候，預檢很慢？**
A：掛載的資料夾，讀取速度比原生磁碟慢。預檢會等 3 秒，確認檔案沒有在變動。1000 張約 3 到 4 秒；更大的批次會相對變久。

**Q：重新啟動之後，任務不見了？**
A：不會不見。任務資料存在 volume 的 `state\jobs\`，重新啟動後，所有任務紀錄都還在；原本排隊中或執行中的任務會標成 `interrupted`，已經結束的任務維持原本的狀態。

**Q：服務網址可以給同事用嗎？**
A：預設只讓本機連線（`127.0.0.1`）。要開放給區網使用，必須在 `docker/.env` 明確設定 `SERVICE_BIND_ADDRESS=0.0.0.0`（部署腳本會顯示警告），而且要確認金鑰夠強、用防火牆限制來源 IP；任何拿到金鑰的人，都能觸發上傳。

## 15. 上線前檢查清單

第一次在正式環境使用，或是換了一台機器，請依序確認：

- [ ] `GET /ready` 回 `200`，`ready` 是 `true`（`checks` 每一項的 `ok` 都是 `true`）。
- [ ] `GET /geovisio/status`：GeoVisio 連得到、`auth` 有效、資料庫連得到。
- [ ] `GET /config`：`geovisio_url` 是 `http://192.168.61.1:3000`（**埠是 3000**，不是 5000），`guards.allowed_ports` 是 `[3000]`。
- [ ] `GET /mounts`：`is_mount` 是 `true`，`host_label` 是你預期的主機資料夾。
- [ ] 先用**小批次**（幾十張）走完整個流程：預檢 → 預演 → 正式上傳 → 看結果；另外用一個被取消的任務，練習一次 `resume`。
- [ ] 預演的 `warnings` 是空的，`plan` 與預期一致。
- [ ] 360 正式上傳之前，已經取得負責人同意，並確認 `confirm_target` 與 `title_prefix`。建議第一次先用 `"limit": 5` 上傳少量，再用 `POST /pano/verify` 驗證，沒問題才繼續。
- [ ] 上傳完成後，用 `POST /pano/verify`（360）或抽查 GeoVisio 網頁，確認結果。
- [ ] 要做 360 前處理：`GET /ready` 的 `prepare_tools` 全部是 `true`；影片在**固定磁碟**上，`video/` 看得到專案；一支 `.mp4` 對應的所有 `.insv` 都已經放好。

## 16. 附錄：31 支 API 速查

所有路徑的前綴都是 `/api/v1`。除了 `GET /health`，都需要 `X-API-Key`。

| 分類 | 方法與路徑 | 用途 |
|---|---|---|
| 服務與設定 | `GET /health` | 健康檢查（免金鑰） |
| | `GET /ready` | 就緒檢查（全部通過回 200，否則 503） |
| | `GET /config` | 生效中的設定與護欄狀態（機密已遮蔽） |
| | `GET /mounts` | 掛載點與期望的資料夾結構 |
| | `GET /geovisio/status` | GeoVisio、認證、資料庫的連線狀態 |
| 批次與檔案 | `GET /batches` | 列出批次 |
| | `GET /batches/{kind}/{name}` | 單一批次的詳情 |
| | `POST /batches/validate` | 預檢（唯讀，同步回傳） |
| | `GET /files` | 唯讀瀏覽 `input/`、`images/`、`video/` |
| 平面：交工 | `POST /tms/uploads` | 交工 CSV 上傳（預設預演） |
| | `POST /tms/backfills` | 交工：為已上傳的照片回填屬性 |
| 平面：標準 | `POST /standard/uploads` | 標準 JSONL 上傳（預設預演） |
| | `POST /standard/backfills` | 標準：為已上傳的照片回填屬性 |
| 360 全景 | `POST /pano/uploads` | 360 上傳 |
| | `POST /pano/annotate` | 補寫辨識框 |
| | `POST /pano/heading` | 修正方位角 |
| | `POST /pano/visibility` | 設定公開或隱藏 |
| | `POST /pano/verify` | 逐張驗證（唯讀） |
| | `GET /pano/collections` | 本機登記的 360 序列 |
| 360 前處理 | `POST /pano/prepare` | 開始前處理（預設預演；會停在方向確認） |
| | `POST /pano/prepare/{job_id}/continue` | 確認方向，繼續並凍結 |
| | `GET /pano/prepare/{project}/direction-check` | 列出方向檢查圖 |
| | `GET /pano/prepare/{project}/direction-check/{name}` | 取得單張檢查圖（`image/jpeg`） |
| 任務 | `GET /jobs` | 任務列表 |
| | `GET /jobs/{job_id}` | 任務狀態、進度與結果 |
| | `GET /jobs/{job_id}/events` | 進度事件 |
| | `GET /jobs/{job_id}/logs` | 日誌尾端 |
| | `GET /jobs/{job_id}/artifacts` | 列出產出的檔案 |
| | `GET /jobs/{job_id}/artifacts/{name}` | 下載產出的檔案 |
| | `POST /jobs/{job_id}/cancel` | 取消任務 |
| | `POST /jobs/{job_id}/resume` | 接續任務 |
