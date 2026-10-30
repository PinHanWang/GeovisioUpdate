# P3 UploadSet 小實驗報告（正式環境）

- **日期**：2026-10-30
- **目標**：正式環境 `192.168.61.1:3000`（GeoVisio 2.16.0，api-gunicorn）
- **目的**：在改動上傳流程前，先驗證 UploadSet 一階段上傳的實際行為
- **分支**：`experiment/p3-uploadset`；實驗腳本 `scripts/p3_uploadset_experiment.py`
- **範圍**：只新增腳本，`src/` 未修改；Peter 同意對正式機限量寫入，並同意刪除實驗資料

## 一、結論

UploadSet 在 2.16.0 正式機上可用，序列切分與標題可由我們控制，`heading` 與現有結果一致。
加速效果、中斷續傳、UploadSet 內帶辨識框，三項**尚未驗證**，不能據此決定全面改寫。

## 二、實驗過程

| 輪次 | 做法 | 結果 |
|---|---|---|
| 1 | 用已在庫的前 20 張原檔建立 UploadSet（`no_deduplication: true`） | 20 張全部 409 `The same picture has already been sent in a past upload`；`nb_items` 為 0；刪除空 UploadSet，筆數不變 |
| 2 | 備份後以 API 刪除序列 `e8304342-...`（9 張），再用同批 9 張原檔建立 UploadSet | 9 張全部 `prepared`，伺服器建出 1 個序列 |
| 3 | 刪除實驗 UploadSet | 序列軟刪除、照片移除、`upload_sets` 回到 0 |
| 4 | 以只含這 9 筆的暫存 CSV，走現有 `tms_csv` 流程還原 | 9 張成功，無失敗記錄 |

## 三、發現

1. **伺服器以檔案內容判重。** 重複檔案回 409，`no_deduplication: true` 擋不住這一層。
2. **序列由我們控制。** `no_split: true` 讓 9 張進同一序列；序列標題直接取 UploadSet 的 `title`，可沿用 `{專案} Date: {日期}; Sequence ID: {n}`。
3. **`heading` 一致。** 送 `relative_heading: 0`、不送任何 heading，伺服器算出的 9 張與現有值差 0 度。樣本只有 9 張、同一路段。
4. **屬性要自己帶。** 實驗只送測試用 semantics，所以新序列沒有 `keyname`、`speed`。
5. **可見度有落差。** UploadSet 與序列為 `owner-only`，但照片的 `visibility` 是 `anyone`。正式切換前要確認實際判斷方式。
6. **刪除 UploadSet 會連序列與照片一併移除。** 序列是軟刪除（`status = deleted`），所以 `sequences` 總數只增不減。磁碟圖檔是否清除，未檢查。
7. **請求數。** 9 張共 1 次建立、9 次上傳、1 次完成，加輪詢，約每張 1 次請求。legacy 對照見實驗 A（降幅約 75%）。

## 三之一、實驗 B：中斷續傳（2026-10-30）

做法：刪除前一輪還原的序列，建立 UploadSet 只傳前 5 張、不呼叫 `complete`，模擬中斷；再以伺服器端清單接續補傳。

| 項目 | 結果 |
|---|---|
| 中斷點 | 傳 5 張，`GET /api/upload_sets/{id}/files` 列出 5 張 |
| 接續補傳 | 由清單算出缺的 4 張，補傳後 9 張全部 `prepared` |
| 同一 UploadSet 重傳已收檔案 | 409 `The item has already been added to this upload set`，附既有照片 ID |
| 重複呼叫 `complete` | 兩次皆 200，沒有重複建立序列 |
| 資料庫確認 | 序列 1 個、9 張、9 個不重複檔名 |

對 P3 設計的意義：

1. 續傳進度以伺服器的 `files` 清單為準，不需要自己推算。
2. 跨 UploadSet 重傳會 409（見第一輪），所以重跑必須接續同一個 UploadSet，**不能重新建立**。
3. 實作時要把 UploadSet ID 持久化，才能在程式崩潰後找回；本實驗未測這一段。

## 三之二、實驗 A：請求數與時間對照（2026-10-30，Gemini 執行、Claude 對帳）

照片組：序列 `2c36c11c-...`（2026-07-21，序列 87）共 73 張，全屬 115 年 CSV、無辨識框。
做法：同一批照片，UploadSet 版（帶入原本的 semantics）與 legacy 版（還原動作）各跑一次，共 2 輪。

| 輪 | UploadSet 請求（含輪詢） | legacy 請求 | 降幅 | UploadSet 秒數 | legacy 秒數 | 時間縮短 |
|---|---|---|---|---|---|---|
| 1 | 77 | 312 | 75.3% | 39.7 | 64.5 | 38% |
| 2 | 77 | 302 | 74.5% | 46.6 | 54.2 | 14% |

1. 請求數降幅 74.5%～75.3%，通過「降 50% 以上」的門檻，和計畫書估算（75%）吻合。
2. 時間只縮短 14%～38%，遠低於請求數降幅。瓶頸很可能是伺服器端處理圖片（正式機由單執行緒的 `api-gunicorn` 處理），不在請求次數；這是推論，未量測。兩輪差異大，73 張的樣本不足以判斷穩定的加速比。
3. 兩輪的 `verify`（`heading`、照片與序列 semantics、辨識框、可見度）皆全部相同。UploadSet 版的比對結果取自 Gemini 回報；Claude 獨立驗證的是最終還原狀態。

## 三之三、實驗 C：UploadSet 帶辨識框

做法：對第一張照片多帶 1 個合成辨識框（`shape_px=[100, 200, 300, 400]`），使用現行 `StandardAnnotation` 產生載荷。

1. 伺服器接受：`items_status` 無 `rejected`／`broken`，`annotations` 增加 1 筆，刪除 UploadSet 後回到基準 41,831（辨識框隨照片級聯清除）。
2. `shape` 存成閉合的 GeoJSON Polygon，與既有資料格式相同。
3. **語意鍵不一致：** 本次寫入的是 `confidence[osm|traffic_sign=...]`，既有線上樣本是 `detection_confidence[osm|traffic_sign=...]`。原因在現行 `src/models/schema.py` 輸出的鍵名，不是 UploadSet 造成的。尚未查明既有資料是哪一批、用哪個鍵寫入；**正式使用辨識框前要先決定哪個鍵為準。** Gemini 回報的「完全一致」不正確。

## 三之四、實驗 D：磁碟圖檔是否清除

由 Peter 在 61.1 執行（唯讀）。圖檔在磁碟區 `geovisio_dev_pic_data`（容器內 `/data/geovisio`），依照片 ID 前 8 碼分層：`derivates/<2>/<2>/<2>/<2>/` 與 `permanent/<2>/<2>/<2>/<2>/`。`api-1` 與 `api-gunicorn-1` 掛載同一個磁碟區。

| 項目 | 結果 |
|---|---|
| 對照組（現存照片） | `derivates` 有目錄、`permanent` 有 1,419,495 位元組的 `.jpg`，方法有效 |
| 以 API 刪除序列後的 9 張舊照片 | `derivates`、`permanent` 皆 `No such file or directory`，連目錄都不存在 |

結論：`DELETE /api/collections/{id}` 會清掉磁碟上的原檔與衍生檔。
**尚未驗證：** `DELETE /api/upload_sets/{id}` 的磁碟清除（本次檢查的 9 張是用刪除序列的方式刪除）。

## 四、資料庫對帳

| 時點 | `pictures` | `sequences` | `upload_sets` |
|---|---|---|---|
| 實驗前 | 462,081 | 5,223 | 0 |
| 刪除原序列後 | 462,072 | 5,223 | 0 |
| 實驗序列刪除後 | 462,072 | 5,224 | 0 |
| 還原後 | 462,081 | 5,225 | 0 |

還原後的序列 ID 為 `1397e256-9e2e-4c7c-a5cf-806c01b4961d`（原 `e8304342-...` 留有軟刪除紀錄）。
標題、序列 semantics、照片 semantics（17 組）與 9 張 `heading` 都和備份相同。

## 五、尚未驗證

1. 程式崩潰後如何找回 UploadSet ID（實驗 B 只測了同一程序內的接續）。
2. `DELETE /api/upload_sets/{id}` 後的磁碟圖檔是否清除（實驗 D 只驗了刪除序列）。
3. 辨識框的語意鍵（`confidence` 或 `detection_confidence`）以哪個為準。
4. 更大樣本下的穩定加速比（目前 73 張，兩輪時間差異大）。

## 六、後續建議

1. 請求數降幅已達標（約 75%），但時間只縮短 14%～38%。是否值得改寫核心上傳流程，取決於更在意請求數還是上傳時間。
2. 切換前先處理照片 `visibility` 的落差。
3. 實作時沿用 `docs/gemini-handoff/2026-10-22-geovisio-2-15-p3-upload-set-adaptation.md`，`USE_UPLOAD_SET_API` 預設維持 `false`。

## 七、備份

被刪除序列的資料庫紀錄備份在 `data/p3_backup_seq_e8304342.json`（`data/` 被 git 忽略，只在本機）。
