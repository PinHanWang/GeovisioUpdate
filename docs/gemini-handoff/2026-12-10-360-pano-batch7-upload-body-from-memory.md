# 360 影像：第七批 上傳請求改為從記憶體送出照片（交付 Gemini 實作）

**專案：** GeovisioUpdate（Python 3.10，全非同步）　**日期：** 2026-12-10　**分支：** `feature/360-pano-upload`
**審查：** geovisioupdate 的 Claude 審查；通過才算完成。**本批只有一個很小的修正。**

## 本批的性質

**只寫程式與單元測試，不做任何真實上傳，不連線任何 GeoVisio 伺服器。** 修正完成並審查通過後，由 Claude 用它補上傳 P7 剩餘與失敗的照片。

## 發生了什麼（P7 整段上傳，2026-12-10 清晨）

整段上傳 1276 張，約 1% 的照片**每次都**以 `ClientOSError: [WinError 64] 指定的網路名稱無法使用` 失敗（伺服器端連線被中斷），重試 3 次與兩輪續傳結果相同；例如 `seq` 116、138、271。伺服器上沒有殘留，健康檢查正常。其餘約 99% 正常。

**比較實驗（2026-12-10，正式機，隱藏測試序列，同一張照片、同一組表單欄位）：**

| 傳送方式 | `seq` 116 | `seq` 138 | `seq` 271 |
|---|---|---|---|
| aiohttp，`FormData` 內放**已開啟的檔案物件**（串流讀檔，目前程式的做法） | 失敗 | 失敗 | 失敗 |
| aiohttp，`FormData` 內放**記憶體中的 bytes**（`Path.read_bytes()`） | **成功 202** | **成功 202** | **成功 202** |
| curl，`-F picture=@檔案` | **成功 202** | — | — |
| aiohttp 檔案物件，檔案結尾多 1 個位元組 | 失敗 | — | — |
| aiohttp 檔案物件，檔案用 ffmpeg 重新編碼（中繼資料保留） | 失敗 | — | — |

**結論：問題與照片內容、中繼資料、檔案雜湊都無關，在於「以檔案物件串流送出」這種傳送方式**（推測是串流寫入的分段方式與網路路徑上的某個設備不相容，尚未查明）。**同樣的位元組從記憶體一次送出就成功。**

## 已定案的決定（直接採用，不要重新討論）

1. 上傳 `picture` 欄位改為**傳入記憶體中的 `bytes`**（先讀入整個檔案），不再傳入已開啟的檔案物件。全景照片約 2～4 MB，記憶體負擔可忽略。
2. 其餘上傳行為（表單欄位、重試、護欄、狀態檔、辨識框、隱藏等）一概不變。

## 全域限制

1. **分支：** 在 `feature/360-pano-upload` 工作。**絕不 push、絕不 merge 到 `main`、不建 PR。**
2. **不得有任何真實上傳或寫入伺服器**，不得連線任何 GeoVisio 伺服器、不得碰資料庫、不得印出 `.env` 內容與 token、**不得執行 `python -m src.main`**（只能 `--help`）。`python -m src.pano` 只能加 `--dry-run`。任何指令若會發出網路請求，立刻停止並回報。
3. **不得修改：** `src/main.py`、`src/upload_pipeline.py`、`src/api/*`、`src/adapters/*`、`src/models/schema.py`、`src/preprocessing/*`、`src/optimization/*`、`Settings`、`config.toml`。不得匯入或呼叫 `ImageUploader`。
4. **允許修改：** `src/pano/uploader.py` 與 `src/pano/README.md`（只補一句說明），以及對應測試檔。
5. 不得新增第三方套件。型別標注、繁體中文注釋與 commit 說明，commit 首行 ≤ 50 字元，讀 `~/.gitmessage`。檔案一律用 LF 行尾；路徑字串用原始字串或 `pathlib`。
6. 改既有 symbol 前先跑 GitNexus `impact`；commit 前跑 `detect_changes`。
7. **測試基準：** 開始前先跑 `pytest -q` 並貼出結果（目前預期 338 通過、4 個既有失敗）。你的修改不得讓通過數減少；若需要修改既有測試，逐一列出原因。
8. 每個 Task 結束前跑冒煙測試：`python -m src.main --help` 與 `python -m src.config.settings`。
9. `F:\pano_prep\` 與 `H:\` 的既有產物一律唯讀。
10. 回報要貼原始輸出與數字，並列出你跑過的所有命令與「沒有發出任何網路請求」的聲明。遇到「停止條件」立刻停止，不要自己決定。

## Task 0：確認起點

1. 分支是 `feature/360-pano-upload`，`git status` 乾淨，列出 `git log --oneline -3`。
2. `pytest -q` 貼出通過與失敗數與既有失敗名稱。
3. 唯讀調查並回報：`PanoImageUploader._post_picture_once`（`src/pano/uploader.py`）目前如何組 `FormData`、如何開啟並傳入檔案（列出行號），以及有哪些測試斷言了這個行為（列出測試檔與函式）。

**停止條件：** 分支不對、基準不符。

## Task 1：`picture` 欄位改為記憶體 bytes

1. 在 `_post_picture_once`（或其呼叫鏈）中，以 `image_path.read_bytes()` 讀入整個檔案，傳給 `FormData.add_field("picture", <bytes>, filename=<原檔名>, content_type="image/jpeg")`；**不得再傳入已開啟的檔案物件**。
2. 重試時（`tenacity` 重新呼叫 `_post_picture_once`）要重新組 `FormData`（`FormData` 只能送出一次），bytes 可以重用或重讀，二者皆可，但不得重用已被消耗的 `FormData`。
3. 檔案不存在或讀取失敗時，維持既有的錯誤處理（回報失敗、不中止整批）。
4. 保護：若檔案大小超過 50 MB，拒絕上傳並回報原因（防止誤把大檔讀進記憶體）；全景照片實際約 2～4 MB。
5. 其餘行為完全不變：表單欄位、順序、重試條件、回應處理（200／201／202 成功、409 跳過、5xx 與網路例外重試、其他 4xx 不重試）、日誌（不得出現 token）。
6. 在 `src/pano/README.md` 補一句說明：「照片以記憶體 bytes 送出，原因與 P7 實測見 `docs/gemini-handoff/2026-12-10-360-pano-batch7-upload-body-from-memory.md`」。

**完成條件：** 單元測試（全部 mock，不得有真實網路）涵蓋：
1. 組出的 `FormData` 中 `picture` 欄位的值是 `bytes`、不是檔案物件（以檢查 `FormData` 的欄位內容或攔截送出的 payload 斷言）。
2. 重試時重新組 `FormData`，第二次嘗試也是 bytes 且內容完整（模擬第一次連線例外、第二次成功）。
3. 檔案不存在時回報失敗、不丟出未處理例外。
4. 超過 50 MB 的檔案被拒絕（用小型暫存檔與可調的上限常數，或 mock `stat`，不得建立大檔）。
5. 其他既有的表單欄位、順序、回應處理測試全部維持通過；需要修改的既有測試逐一列出原因。

**停止條件：** 需要修改 `src/api/*`、`Settings`、`config.toml`，或需要放寬任何護欄。

## 範圍外（不要做）

1. 任何真實上傳、對伺服器的寫入或刪除。
2. 調查網路設備為何中斷串流上傳（Claude 另行處理）。
3. 修改重試次數、間隔、並發等其他行為。

## 回報格式

完成後回報：commit hash、測試結果與 `pytest -q` 最新結果、與本文件不符之處、`git status` 與 `git diff --stat`、你跑過的所有命令與「沒有發出任何網路請求」的聲明。
