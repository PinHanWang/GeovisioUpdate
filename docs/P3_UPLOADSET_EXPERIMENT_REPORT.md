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
7. **請求數。** 9 張共 1 次建立、9 次上傳、1 次完成，加輪詢，約每張 1 次請求。legacy 的請求數沒有實測，「降 75%」仍是估算。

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

1. UploadSet 內帶 `annotations`（辨識框）。
2. 刪除後磁碟圖檔與衍生檔是否清除。
3. 加速效果（需要同一批資料的 legacy 對照量測）。通過門檻已定為「請求數降 50% 以上」。
4. 程式崩潰後如何找回 UploadSet ID（實驗 B 只測了同一程序內的接續）。

## 六、後續建議

1. 依序補驗證第五節的 3（實驗 A）與 1（實驗 C），再決定是否全面改寫上傳流程。
2. 切換前先處理照片 `visibility` 的落差。
3. 實作時沿用 `docs/gemini-handoff/2026-10-22-geovisio-2-15-p3-upload-set-adaptation.md`，`USE_UPLOAD_SET_API` 預設維持 `false`。

## 七、備份

被刪除序列的資料庫紀錄備份在 `data/p3_backup_seq_e8304342.json`（`data/` 被 git 忽略，只在本機）。
