# 上傳邏輯對照：舊流程 vs UploadSet，以及輸入格式差異

> **撰寫日期：** 2026-10-30
> **依據：** 分支 `feature/p3-uploadset-guards`（尚未合併），正式環境 `192.168.61.1:3000`（GeoVisio 2.16.0）的實測，以及程式碼閱讀。
> **關聯文件：** `docs/UPLOAD_FLOW.md`（舊流程詳解）、`docs/P3_UPLOADSET_EXPERIMENT_REPORT.md`（實驗與整合測試）、`src/adapters/README.md`（輸入格式規格）。

## 零、先講結論

1. 現在有**兩套上傳邏輯**，由 `USE_UPLOAD_SET_API` 切換，**預設 `false`（走舊流程）**。UploadSet 是選用的新路徑，尚未合併、尚未預設啟用。
2. 有**兩種輸入格式**（交工 CSV `tms_csv`、標準 JSONL `standard`），由 `--adapter` 切換。兩者在讀檔後都轉成同一種內部結構，**和上傳邏輯互相獨立**。
3. UploadSet 的好處是**請求數少約 74%**；上傳時間只縮短一成多到近四成。它**不能補進既有序列**，所以舊流程留下的半成品序列要退回舊流程處理（已加防護）。

---

## 一、兩套上傳邏輯的差異

「舊流程」指 `main` 目前的 Collection + Items 路徑（`docs/UPLOAD_FLOW.md` 所述）。更早的 `e72b865` 版本請看該文件第一節。

| 項目 | 舊流程（Collection + Items） | UploadSet 模式 |
|---|---|---|
| 切換 | `USE_UPLOAD_SET_API=false`（預設） | `USE_UPLOAD_SET_API=true` |
| 建立序列 | `POST /api/collections`，只送標題 | `POST /api/upload_sets`，一次帶標題、序列 semantics、`metadata`、可見度、`no_split` |
| 每張照片 | `POST items`；等伺服器處理完（輪詢 `GET`）；`PATCH` 寫屬性；有辨識框再逐框 `POST` | 1 次 `POST /upload_sets/{id}/files`，位置、時間、`semantics`（與選用的 `annotations`）一起送 |
| 完成 | 不需要 | 全部送完呼叫 `complete`，再輪詢到 `completed`＋`dispatched`＋`ready` |
| 請求數（73 張實測） | **304 次**（156 GET、73 PATCH、73 POST item、1 PATCH collection、1 POST collection） | **79 次**（73 POST files、其餘 6 次建立／查詢／完成／輪詢），**降 74.0%** |
| 時間（73 張實測） | 54～65 秒 | 40～53 秒（縮短約 13%～38%，兩輪差異大） |
| 車頭方位角 | 程式算好後用 EXIF 欄位（`GPSImgDirection`）送出 | **不送**，伺服器依軌跡以 `relative_heading: 0` 計算。73 張實測與舊流程結果 73/73 相同 |
| 序列邊界與標題 | 由我們控制 | 同樣由我們控制（`no_split: true`，標題格式不變） |
| 續傳依據 | 資料庫反查 `KeyName`、`collection_id`，**補進同一個序列** | 以 UploadSet 的 `metadata` 找回未完成的 UploadSet，再以伺服器 `files` 清單與資料庫去重決定要補傳哪些 |
| 能否補進既有序列 | 可以 | **不行**。UploadSet 一旦 `complete` 就定案，只能新建序列 |
| 有照片失敗時 | 其他照片照常出現在序列中 | **不 `complete`**，序列在重跑成功前**不會出現** |
| 重複檔案 | 三層去重；伺服器回 409 視為成功 | 同樣三層去重；伺服器**依檔案內容**判重，回 409 計入「略過」 |
| 序列內混有別批資料 | 有「重用前內容檢查」，不重用混批 Collection | 不重用任何 Collection，不會發生 |
| 可見度 | 預設 | 預設 `anyone`（`DEFAULT_VISIBILITY`），與既有資料一致 |
| 對伺服器負擔 | 請求多，每張約 4 次 | 請求少，每張約 1 次；圖片處理仍由單執行緒的 `api-gunicorn` 負責 |

**沒變的部分：** 分批與並發限制、資源感知降速（仍查資料庫 `job_queue`）、重試（指數退避）、去重三層、失敗追蹤、記憶體回收、`--mode backfill`（回填不受旗標影響）。

---

## 二、流程示意

### 舊流程

```
讀檔 → 依日期分序列 → 每個序列：
  ① 查資料庫（這個序列傳過哪些）
  ② 沿用既有序列，或 POST /collections 建新的
  ③ 分批並發：每張 POST item → 等處理完 → PATCH 屬性 → (逐框 POST 辨識框)
```

### UploadSet 模式

```
讀檔 → 依日期分序列 → 每個序列：
  ① 查資料庫。只有「已進序列」的照片才算完成：
       全部已進序列 → 跳過
       部分已進序列（舊流程留下的半成品）→ 退回舊流程補進原序列
       其餘 → 繼續
  ② 去重（KeyName + MD5），已在庫的略過
  ③ 用 metadata 找未完成的 UploadSet；沒有就新建（no_split、標題、semantics、metadata）
  ④ 取伺服器已收清單，只上傳還沒收的照片（每張 1 次 POST）
  ⑤ 有照片失敗 → 不 complete，保留 UploadSet 等下次重跑
     全部成功 → complete → 輪詢到 ready（上限依照片數量調整）
```

---

## 三、不同情況怎麼處理

「驗證」欄：**實測**＝在正式機實際跑過；**單元測試**＝只有 mock 測試；**程式碼**＝只讀程式碼推論。

| # | 情況 | 舊流程 | UploadSet 模式 | 驗證 |
|---|---|---|---|---|
| 1 | 全新序列（庫裡完全沒有） | 建 Collection，逐張上傳並寫屬性 | 建 UploadSet，逐張上傳，`complete`，輪詢 ready | 實測（73 張） |
| 2 | 序列已全部在庫 | 同步序列屬性後跳過 | 直接跳過 | 單元測試 |
| 3 | 序列只傳了一部分（舊流程留下） | 補進原序列 | **退回舊流程**補進原序列（避免拆成兩個序列） | 單元測試 |
| 4 | UploadSet 上傳到一半程式中斷 | — | 重跑時以 `metadata` 找回同一個 UploadSet，只補傳缺的照片 | **實測**（中斷於 64 張，重跑補 9 張，最終 1 個序列 73 張） |
| 5 | 照片都送完、`complete` 前中斷 | — | 重跑時找回未完成的 UploadSet 並 `complete`，不會因「全部已在庫」而提前結束 | 單元測試 |
| 6 | 某張照片重試 3 次仍失敗 | 記入失敗清單，其他照片照常出現 | 該序列**不 `complete`**，保留 UploadSet；重跑補傳後才 `complete` | 單元測試 |
| 7 | 伺服器 `Server disconnected`（約 0.2%） | 重試；仍失敗則記入失敗清單，重跑補上 | 同左，但失敗後序列延到重跑才出現 | 已知現象；失敗路徑為單元測試 |
| 8 | 同一檔案曾在別處上傳過（內容相同） | 伺服器回 409，視為已存在 | 伺服器回 409，計入略過，**不會加進新序列** | 實測（409） |
| 9 | 同一 UploadSet 內重傳已收的檔案 | — | 回 409，附既有照片 ID，計入略過 | 實測 |
| 10 | `complete` 呼叫失敗 | — | 記錄錯誤、不輪詢、回報失敗；UploadSet 保持未完成 | 單元測試 |
| 11 | 輪詢逾時 | — | 記警告並回報失敗（此時 UploadSet 已 `complete`，重跑會另建一個，因內容相同被 409 擋掉，可能留下空的 UploadSet） | 單元測試；殘留空 UploadSet 為推論 |
| 12 | 超大序列的等待時間 | — | 上限 = `max(600 秒, 張數 × 2.0 秒)`，可在 `config.toml` 調整 | 公式為單元測試；2.0 秒/張由 73 張實測（約 0.7 秒/張）外推 |
| 13 | 照片檔案不存在 | 該張失敗，記入失敗清單 | 同左（不重試） | 程式碼 |
| 14 | 去重檢查本身出錯 | 依 `[dedup] failure_behavior`：`continue` 照傳、`skip` 保守跳過 | 同左 | 程式碼 |
| 15 | 有辨識框 | 上傳後逐框 `POST`（`ENABLE_ANNOTATIONS_UPLOAD` 為真時） | 隨照片一起送（同一開關；目前 `.env` 為 `false`，不寫） | 合成辨識框**實測**；真實批次未測 |
| 16 | `--mode backfill`（補屬性） | 走回填路徑 | **不受旗標影響**，同樣走回填路徑 | 程式碼 |
| 17 | 序列內混有別批資料的既有 Collection | 重用前做內容檢查，不重用混批的 | 不重用 Collection，不會發生 | 程式碼 |
| 18 | 刪除測試用序列／UploadSet | `DELETE /api/collections/{id}`：磁碟原檔與衍生檔會一併清除 | `DELETE /api/upload_sets/{id}`：序列與照片移除；**磁碟檔案是否清除未驗證** | 前者實測；後者未驗證 |

---

## 四、輸入格式差異：交工 CSV vs 標準 JSONL

兩種格式由轉接器（Adapter）讀入，之後都變成同一種內部結構（`SequenceBatch` 與 `StandardImageRecord`）。**所以上傳邏輯（舊流程或 UploadSet）對兩種格式的行為相同。**

| 項目 | 交工 CSV（`--adapter tms_csv`，預設） | 標準 JSONL（`--adapter standard`） |
|---|---|---|
| 檔案 | `.csv`，自動偵測 UTF-8／CP950 | `.jsonl`（每行一筆）或 `.json` 陣列 |
| 必要欄位 | `KeyName`、`GPS_X`、`GPS_Y` 等交工欄位 | `keyname`、`capture_time`、`lon`、`lat` |
| 拍攝時間 | 從 `KeyName`（`YYYYMMDDHHMMSSMMM_XXXXXXXXX`）解析，視為台北時間 | 必須提供 ISO 8601 且**帶時區**（`Z` 或 `+08:00`） |
| 序列怎麼分 | 依 `VEHICLE_TYPE` 套用閾值（汽車 500 秒／200 公尺；機車 300 秒／20 公尺） | 優先用 `sequence_id`；沒有時用通用閾值（預設 300 秒／100 公尺）自動分組 |
| 序列標題 | `{專案} Date: {日期}; Sequence ID: {編號}` | 優先用 `sequence_title`；有 ID 時 `{專案} [{日期}] Sequence: {編號}`；自動分組時 `{專案} [{日期}] Auto: {第一張KeyName}` |
| 序列編號 | 每份 CSV 各自重新編號，**不保證全域唯一**（不同 CSV 會出現相同編號與標題） | 由資料提供者決定 |
| 照片屬性 | 固定欄位：`speed`、`AIpercentage`、`keyname`；各自受開關控制（目前 `keyname` 寫入、AI 信心度不寫） | 任意屬性，用 `semantics: [{key, value}]` 傳 |
| 序列屬性 | 固定五項：專案、子專案（取自 CSV 檔名）、運具、拍攝日期、序列編號 | 用 `sequence_semantics` 自訂，同序列內須一致 |
| 方位角 | 不在 CSV，由程式依相鄰點計算 | 可提供 `heading`；缺值且啟用 `auto_heading` 時自動計算 |
| 辨識框 | 僅 YOLO 矩形框（`xc, yc, w, h`，多列聚合成多框） | 正規化框 `bbox_norm`、像素框或多邊形 `shape_px`；可附信心度與模型名稱 |
| 照片來源 | 上傳讀本機 `{KeyName}.jpg`。CSV 的 `url` 欄位是原始影像網址，去重時若沒有現成的 MD5，會下載該網址計算 | 上傳讀本機 `{keyname}.jpg`；去重所需的影像網址由 `img_url` 提供（選填） |
| 影像檔位置 | `IMAGE_BASE_PATH` 同一層，不支援子資料夾 | 同左 |

**兩種輸入格式共通的限制：**

1. 資料夾模式的環境變數仍叫 `CSV_FOLDER_PATH`，對標準格式指的是 `.jsonl`／`.json` 資料夾。
2. 同一檔內 `keyname` 不可重複。
3. 兩種格式的照片都以 `{keyname}.jpg` 為檔名。

---

## 五、驗證狀態

**已在正式機實測：**
- 兩套邏輯各自的完整上傳（73 張）：舊流程 304 次請求、UploadSet 79 次。
- UploadSet 中斷後以 `metadata` 找回並續傳。
- 重傳回 409 的兩種情況；重複 `complete` 無害。
- 序列標題、序列與照片 semantics、`heading` 與可見度，UploadSet 版與舊流程版逐項相同。
- 辨識框可隨檔案帶入（合成資料）。
- 刪除序列後磁碟原檔與衍生檔清除。

**只有單元測試，未實測：**
- 部分在庫時退回舊流程；照片送完但 `complete` 前中斷；有照片失敗不 `complete`；`complete` 失敗；輪詢逾時；輪詢上限隨張數調整。

**完全未測：**
- `standard`（JSONL）格式搭配 UploadSet 的**上傳**（回填模式用過 JSONL，上傳模式沒用過）。
- 超過 73 張的序列；一個 UploadSet 帶數百張以上。
- 真實辨識框批次經 UploadSet 寫入。
- 刪除 UploadSet 後的磁碟檔案清除。

---

## 六、建議用法

1. **預設維持舊流程。** 舊流程已在正式環境完成數萬張上傳與回填。
2. 要用 UploadSet 時，用環境變數臨時打開，不要寫進 `config.toml`：
   ```powershell
   $env:USE_UPLOAD_SET_API = "true"
   python -m src.main --adapter tms_csv
   ```
3. 只用在**全新**的序列。舊流程留下的半成品會自動退回舊流程，但這條路徑沒有實測過，建議先用小 CSV 驗證。
4. 大批次後一定要重跑到沒有失敗為止，否則有失敗的序列不會出現。
5. 要不要預設啟用，取決於你更在意請求數（降約 74%）還是上傳時間（只縮短一成多到近四成），以及是否願意承擔上述未實測的路徑。
