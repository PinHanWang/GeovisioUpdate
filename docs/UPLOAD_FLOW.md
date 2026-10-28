# 上傳流程說明：前後差異與使用方式

> **撰寫日期：** 2026-10-22；**2026-10-28 同步到 2.16.0 現況**
> **依據：** `main`（tag `V2.16.1`）。已合併 Adapter 拆分、`--dry-run`、回填模式、續傳前內容檢查。
> **舊版對照：** `main` 的 `e72b865`（2026-08-24），也就是 `192.168.61.2` 當時在跑的版本。
>
> **驗證狀態：** 現行行為已對正式環境（61.1，GeoVisio 2.16.0，`:3000`）實跑：第 6 期 7,321 張上傳、破損標線辨識框回填、歷史照片 `keyname`/`speed`/`heading` 回填。結果見 `docs/PROD_UPGRADE_AND_UPLOAD_2_16_REPORT.md`、`docs/PROD_6TH_UPLOAD_REPORT.md`、`docs/BROKEN_MARKING_BACKFILL.md`、`docs/PROD_HISTORICAL_BACKFILL_REPORT.md`。

---

## 一、前後差異總覽

| 項目 | 舊版（`e72b865`，61.2 當時跑的） | 現行（`main`） |
|---|---|---|
| 照片上傳送出的內容 | 位置、拍攝時間、經緯度、`isBlurred` | 同左，另加車頭方位角（EXIF 欄位） |
| 照片屬性（`speed`、`ai_percentage`） | 不寫入 | 寫入 semantics |
| 物件辨識框 | 不寫入 | 寫入 annotations（單框、多框、多邊形） |
| 序列屬性（專案、運具等） | 不寫入 | 寫入序列 semantics |
| 建立序列時送出的內容 | 標題、描述、keywords、extent | **只有標題**（2.9.0 與 2.16.0 的規格都只收 `title`） |
| 續傳 | 靠 `keywords` 找既有序列，在 2.9.0 其實找不到 | 靠資料庫的 `KeyName` 與標題反查 |
| 既有照片補屬性 | 沒有 | 回填模式 `--mode backfill` |
| 資料來源 | 只有交工 CSV | Adapter：交工 CSV（`tms_csv`）或標準 JSONL（`standard`） |
| 屬性有變更時 | — | 智慧覆寫：先刪舊值再加新值，不會重複 |
| 預覽 | 沒有 | `--dry-run`（只限回填模式） |
| 管線與交工欄位 | 管線直接讀 `GPSTime`、`group_id` 等欄位 | 管線只認標準序列，交工欄位全收進 `TmsLegacyCsvAdapter` |

**沒變的部分：** 分批、並發限制、重試、去重三層、資源感知降速、記憶體回收。這些在先前的效能優化就已存在。

**尚未做的部分：** UploadSet 一階段上傳（P3）、`/api/pictures/{id}` 直達路由、`/api/jobs/stats`。現在寫屬性仍是「上傳後再多打幾次請求」。

---

## 二、整體流程

```
python -m src.main
  │
  ├─ 驗證設定 → 背景啟動 Docker 監控（Hawser／Discord 告警）
  └─ 管線 run()
       ├─ 初始化：共用 HTTP 連線池、共用資料庫連線池、去重檢查器、資源監控、失敗記錄
       └─ 對每個輸入檔（依序，檔案之間等 batch_delay）
            └─ Adapter 讀檔 → 依「日期」分組 → 每個日期 → 每個序列（依序，序列之間等 sequence_delay）
                 ├─ ① 查資料庫：這個序列傳過多少
                 ├─ ② 建立或沿用序列（Collection）
                 └─ ③ 分批並發上傳照片 → 每張照片上傳後立刻寫屬性
```

**並行的程度：** 同一批次內的照片同時上傳；批次、序列、日期、檔案都是依序處理。

---

## 三、各階段詳解

### 1. 讀檔與切序列（Adapter）

| 步驟 | 內容 |
|---|---|
| 找檔案 | `CSV_FOLDER_PATH` 掃描資料夾，**副檔名由 Adapter 決定**（`tms_csv` 收 `.csv`；`standard` 收 `.jsonl`、`.json`）；或 `CSV_FILE_PATH` 指定單一檔案（不限副檔名） |
| 讀檔 | 自動偵測 UTF-8／CP950，不覆寫原檔 |
| 時間 | 從 `KeyName`（`YYYYMMDDHHMMSSMMM_XXXXXXXXX`）解析拍攝時間 |
| 切序列 | 算相鄰照片的時間差與距離差，超過閾值就切開。**汽車 500 秒／200 公尺；機車 300 秒／20 公尺** |
| 分組 | 依日期分組；`SPECIFIED_DATES`、`CUTOFF_DATE` 決定哪些日期要處理 |
| 組成標準序列 | 標題、序列屬性、照片清單（位置 1..N、車頭方位角、屬性、辨識框） |

同一張照片的多列辨識框，會依 `KeyName` 聚合成一張照片的多個框。序列的子專案名稱取自檔名（不含副檔名）。

### 2. 每個序列：查資料庫、決定續傳

用**一次**資料庫查詢取得整個序列的狀態：

| 查到的內容 | 用途 |
|---|---|
| 這些 `KeyName` 是否已在 `pictures` | 決定已上傳哪些 |
| 所屬的 `collection_id` | 沿用既有序列 |
| `picture_id`、影像寬高 | 之後寫辨識框時轉像素 |
| 照片與辨識框現有的屬性 | 智慧覆寫時比對差異 |

| 情況 | 動作 |
|---|---|
| 找不到序列 | `POST /api/collections`，只送標題 |
| 找到，且已全部上傳 | 同步序列屬性後跳過 |
| 找到，但只傳了一部分 | **續傳**：只上傳還沒傳的，保留原本的位置編號 |

建立或沿用序列後，會寫入序列屬性（專案、子專案、運具、拍攝日期、序列編號）。屬性已存在且相同時**直接跳過不發請求**；有變動時先刪舊值再加新值。

若沒有連資料庫，會退回用 API 搜尋既有序列（備用路徑，只比對標題與 keywords）。

**重用既有序列前的檢查（`35fed34`）：** 不論是由照片反查，還是由標題 Fallback 找到既有序列，都會先檢查裡面有沒有別批資料——不在本序列 CSV 內、且拍攝時間超出本序列範圍（前後 `collection_reuse_time_margin` 秒，預設 600）的照片。有就不重用，改建新序列，並且只上傳尚未在庫的照片。原因：標題由「專案 + 日期 + 序列編號」組成，編號每份 CSV 各自重編，不同 CSV 的序列可能標題相同；舊邏輯因此把第 6 期 150 張照片漏傳、56 張混入別的序列（詳見 `PROD_6TH_UPLOAD_REPORT.md`）。

### 3. 分批並發上傳

| 序列大小 | 每批張數 | 批次間隔 | 並發 |
|---|---|---|---|
| < 500 張（小型） | 100 | 5 秒 | 5 |
| 500～2,000 張（中型） | 50 | 10 秒 | 3 |
| ≥ 2,000 張（大型） | 30 | 15 秒 | 2 |

**實際並發數由序列大小分級決定。** `[upload] max_concurrent = 10` 主要影響連線池大小。

每一批開始前：
1. **資源檢查：** 查伺服器的 `job_queue`。小於 200 全速；大於或等於 1,000 降速；不安全就等待，最多 300 秒。批次大小與延遲會依此動態調整。
2. **預載去重資料：** 用一次查詢取得這批所有 `KeyName` 的存在狀態，取代逐張查詢。

### 4. 單張照片

| 步驟 | 內容 |
|---|---|
| ① 去重 | 先查 `KeyName`（最快），已存在就跳過。再算本地檔案的 MD5，與資料庫的 `original_content_md5` 比對。去重本身出錯時，依 `[dedup] failure_behavior`：`continue` 照傳、`skip` 保守跳過 |
| ② 找檔案 | `IMAGE_BASE_PATH/{KeyName}.jpg`。**必須放在同一層，不支援子資料夾** |
| ③ 送出 | `POST /api/collections/{id}/items`（multipart），欄位：位置、`isBlurred`、拍攝時間、經緯度。啟用方位角時再加 `override_Exif.GPSInfo.GPSImgDirection` 與 `...DirectionRef=T`。有認證就帶 token |
| ④ 判斷結果 | 200／201／202 成功；**409 視為成功**（已存在）；5xx 與網路錯誤重試；其他 4xx 失敗且不重試 |
| ⑤ 重試 | 指數退避，最多 3 次，每次等 1～30 秒。單張逾時 60 秒 |
| ⑥ 寫屬性 | 成功後從回應取得 `picture_id` 與影像寬高（取不到就用預設 1920×1080），立刻寫屬性 |

第 ⑥ 步依序做：
0. **先等照片處理完成**：輪詢 `GET` 照片的 `geovisio:status`，等到 `ready` 才繼續（上限 `item_ready_timeout`，預設 60 秒）。GeoVisio 2.9.0 對處理中的照片拒絕任何 `PATCH`（HTTP 400），而處理中的 `GET` 會回 `102 PROCESSING`。等不到就略過寫入並記為「屬性寫入失敗」。回填模式不等待，因為照片早已 ready。
1. `PATCH` 照片屬性（`speed`、`ai_percentage`、`keyname`）。
2. 對每個辨識框 `POST` 一次：正規化座標乘以影像寬高轉成像素，附上標籤、信心度、模型名稱。

**失敗不會被吞掉：** 最終統計有「序列屬性寫入失敗」與「屬性寫入失敗(照片已上傳)」兩行。這兩種都不會重傳照片；重跑續傳會補寫序列屬性，照片屬性用回填模式補寫。

**請求數：** 舊版每張照片 1 次；現行是 1 次上傳，加 1 次屬性，加「辨識框數」次。每張平均 2 個框就是約 4 次。

> 車頭方位角在**上傳模式只靠第 ③ 步的 EXIF 欄位**，不另外 `PATCH`。只有回填模式才會 `PATCH` 方位角。

### 5. 失敗與輸出

| 輸出 | 內容 |
|---|---|
| `logs/{時間}_processing_results.csv` | 每個日期的序列成功與失敗數 |
| `logs/{時間}_upload_failures.csv` | 失敗的照片清單 |
| 最終摘要 | 檔案、日期、序列、照片的統計 |

單張失敗不影響其他張；單一序列、日期、檔案失敗也會繼續處理下一個。

---

## 四、回填模式（`--mode backfill`）

| 項目 | 上傳模式 | 回填模式 |
|---|---|---|
| 讀 CSV 與切序列 | 一樣 | 一樣 |
| 資料庫查詢 | 找已上傳的 | 找已上傳的，**沒有任何已上傳照片就跳過整個序列** |
| 上傳照片 | 做 | **不做，也不需要照片檔** |
| 方位角 | 上傳時用 EXIF | `PATCH`（與現有值不同才送） |
| 屬性與辨識框 | 新增 | 智慧覆寫：相同外框座標比對標籤差異，新結果沒有的舊框清除 |

---

## 五、設定開關

| 設定（`config.toml` 的 `[features]`） | 作用 |
|---|---|
| `enable_semantics_upload` | 寫入序列與照片屬性 |
| `enable_annotations_upload` | 寫入物件辨識框 |
| `enable_ai_percentage_semantic` | 照片屬性是否帶 `ai_percentage`（辨識信心度） |
| `enable_keyname_semantic` | 照片屬性是否帶 `keyname` 標籤 |
| `enable_collection_semantics_upload` | 是否寫入序列層級屬性（回填既有序列時建議關閉） |
| `enable_heading_calculation` | 計算並寫入車頭方位角 |
| `overwrite_existing_semantics` | 同 key 有不同舊值時，先刪舊值再加新值 |
| `overwrite_existing_annotations` | 舊外框不在新結果中時清除 |

要退回舊行為，把前三個設為 `false`。

標準 JSONL 的專用設定在 `[adapter.standard]`：自動分組閾值（預設 300 秒／100 公尺）、時區（預設 `Asia/Taipei`）、`fallback_image_size`（預設不回退）。

---

## 六、使用方式

**情境 A：交工 CSV 新上傳（與今天相同）**

```powershell
# .env：TMS_GEOVISIO_URL（指向 api-gunicorn）、CSV_FOLDER_PATH、IMAGE_BASE_PATH、
#       DATABASE_URL、VEHICLE_TYPE、PROJECT_NAME、ENABLE_AUTH、GEOVISIO_API_TOKEN
python -m src.main
```

**情境 B：既有照片回填屬性**

```powershell
python -m src.main --mode backfill
python -m src.main --mode backfill --dry-run   # 預覽，不寫入
```

回填只需要交工 CSV 與資料庫連線，不需要照片檔。

**情境 C：其他專案或 AI 模型輸出（標準 JSONL）**

```powershell
python -m src.main --adapter standard
```

資料夾模式：`CSV_FOLDER_PATH` 指向放 `.jsonl`／`.json` 的資料夾；單檔模式：`CSV_FILE_PATH` 指定檔案，且 `CSV_FOLDER_PATH` 在 `.env` 留空白。完整範例見 `src/adapters/README.md`。

格式範例在 `docs/examples/standard_records.jsonl`，欄位說明在 `src/adapters/README.md`。

---

## 七、已知缺口與注意事項

| # | 項目 | 說明 |
|---|---|---|
| 1 | ~~`--dry-run` 尚未併入主線~~ | **已解決**：已合併進 `upgrade/geovisio-2.15`（`0b5d4ad`） |
| 2 | ~~標準 JSONL 用資料夾掃描會抓不到檔案~~ | **已解決**（`5e5bf92`）：資料夾掃描依 Adapter 宣告的副檔名；順帶修正舊 glob 會把名為 `xxx.csv` 的資料夾也算進去 |
| 3 | ~~缺少完整的執行範例~~ | **已解決**：`src/adapters/README.md` 新增資料夾、單檔、回填三種執行範例 |
| 4 | 照片必須放在同一層 | `IMAGE_BASE_PATH/{KeyName}.jpg`，不支援子資料夾 |
| 5 | 影像寬高來源 | 上傳模式：伺服器回應的影像尺寸，取不到才用預設 1920×1080。回填模式：資料庫的寬高（測試庫 452,080 張全部有，皆 1920×1080）。標準格式的 `bbox_norm` 在讀檔時有寬高就立刻換算，否則保留到寫入時換算 |
| 6 | 機車的 20 公尺閾值很小 | 小資料也可能被切成多個序列 |
| 7 | 屬性寫入佔用並發額度 | 寫屬性會讓整體上傳變慢，可在 `config.toml` 關掉辨識框或屬性寫入 |
| 8 | 標題不保證唯一 | 交工格式 `{專案} Date: {日期}; Sequence ID: {編號}` 在同一天多個檔案時會重複。測試庫（正式庫副本）中有 776 個重複標題，多出 784 個序列，部分可能來自同日不同車次。**第 6 期上傳已因此漏傳與混序列**，已加上續傳前的內容檢查（見第三節第 2 點），但兩批時間範圍重疊且標題相同時仍無法區分 |
| 9 | ~~標準 JSONL 的 `bbox_norm` 需要影像寬高~~ | **已解決**：讀檔時保留 `bbox_norm`，寫入時用伺服器回應或資料庫的實際寬高換算；回填不需要照片檔，辨識框不再遺失 |

## 八、尚未驗證的事項

- 新的屬性寫入、回填、智慧覆寫：**已對測試環境副本（2.9.0）與正式環境（2.16.0）實跑**（正式環境結果見上方各報告）。
- 同一個 `PATCH` 重複新增已存在的標籤會回 400，所以連線中斷後不能直接重送。上傳 2,680 張中有 2 張照片屬性與 1 個序列屬性因 `Server disconnected` 失敗，目前靠重跑／回填補寫，尚未做自動重試。
- 回填模式比對方位角時要求完全相等，但伺服器端會有 ±1° 的取整差異，導致約八成照片被判定要更新。回填交工 CSV 時請關閉 `enable_heading_calculation`；要補方位角請先用 `python -m src.tools.fill_missing_heading` 算好再以標準格式回填（見 `docs/PROD_HISTORICAL_BACKFILL_REPORT.md`）。
- 2.16.0 逐筆寫入仍會有約 0.2% 的 `Server disconnected`（歷史回填 45 萬張實測）。回填為冪等，重跑即可補上，尚未做自動重試。
- 照片檢視器與新照片上傳後的顯示。
- 舊版續傳在 2.9.0 是否真的會另建重複序列（需做中斷續傳的對照實驗）。

**61.2 的部署版本我沒有重新確認**，不建議在未驗證下更新 61.2 上的程式。目前正式環境的上傳與回填都從開發機對 `:3000` 執行；測試請對測試環境（`:13000`）進行。
