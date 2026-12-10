# 360 影像：第八批 連線被中斷時改用另一種傳送方式重試（交付 Gemini 實作）

**專案：** GeovisioUpdate（Python 3.10，全非同步）　**日期：** 2026-12-10　**分支：** `feature/360-pano-upload`
**審查：** geovisioupdate 的 Claude 審查；通過才算完成。**本批只有一個很小的修正。**

## 本批的性質

**只寫程式與單元測試，不做任何真實上傳，不連線任何 GeoVisio 伺服器。** 修正完成並審查通過後，由 Claude 用它補傳剩餘與失敗的照片。

## 發生了什麼（P7 整段上傳，2026-12-10）

整段上傳 1276 張，每種「傳送方式」都有約 1～2% 的照片**每次都**以 `ClientOSError: [WinError 64] 指定的網路名稱無法使用` 失敗（伺服器端連線被中斷），**但失敗的照片因傳送方式而不同**。比較實驗（正式機，隱藏測試序列，同一張照片、同一組欄位）：

| 照片（`seq`） | aiohttp 檔案串流 | aiohttp 記憶體 bytes | curl |
|---|---|---|---|
| 116、138、271 | **失敗** | 成功 | 成功（116） |
| 445、470 | 成功 | **失敗** | 成功 |

第七批把傳送方式從「檔案串流」改為「記憶體 bytes」後，原本失敗的 116、138、271、384、389 全部成功，但出現了新的失敗（445、470）。**每種方式約 1～2% 的照片會失敗，且失敗的照片互不相同**，因此「同一張照片換一種傳送方式重試」幾乎一定成功。（成因推測是網路路徑上的某個設備對特定位元組型態與傳送分段的組合不相容，未查明。）

## 已定案的決定（直接採用，不要重新討論）

1. 上傳同一張照片遇到**連線層錯誤**（`aiohttp.ClientOSError`、`ServerDisconnectedError`、連線中斷類的 `ClientConnectionError`，即目前會被轉成可重試的那一類）時，重試改用**另一種傳送方式**，在兩種方式之間輪流：
   1. 第 1 次嘗試：記憶體 bytes（第七批的做法，預設）。
   2. 第 2 次嘗試：檔案串流（`FormData` 內放已開啟的檔案物件，第七批之前的做法）。
   3. 第 3 次嘗試：記憶體 bytes。
2. **總嘗試次數、重試間隔、重試條件一概不變**（沿用 `Settings.RETRY_ATTEMPTS`、`RETRY_MIN_WAIT`、`RETRY_MAX_WAIT`）；若 `RETRY_ATTEMPTS` 大於 3，依序輪流（奇數次用 bytes、偶數次用串流）。
3. 只有連線層錯誤才換方式；409、4xx、5xx 的處理與現在完全相同（409 跳過、其他 4xx 不重試、5xx 照現有規則重試，重試時方式的選擇同上輪流即可）。
4. 日誌要標明每次嘗試使用的方式（`bytes` 或 `stream`），並在成功時記錄「第幾次嘗試、用哪種方式成功」，方便統計；**日誌不得出現 token**。
5. 50 MB 的檔案大小保護對兩種方式都適用（第七批已實作於 bytes 路徑，串流路徑也必須先檢查）。
6. 護欄、狀態檔、辨識框、隱藏等其餘行為一概不變。

## 全域限制

1. **分支：** 在 `feature/360-pano-upload` 工作。**絕不 push、絕不 merge 到 `main`、不建 PR。**
2. **不得有任何真實上傳或寫入伺服器**，不得連線任何 GeoVisio 伺服器、不得碰資料庫、不得印出 `.env` 內容與 token、**不得執行 `python -m src.main`**（只能 `--help`）。`python -m src.pano` 只能加 `--dry-run`。任何指令若會發出網路請求，立刻停止並回報。
3. **不得修改：** `src/main.py`、`src/upload_pipeline.py`、`src/api/*`、`src/adapters/*`、`src/models/schema.py`、`src/preprocessing/*`、`src/optimization/*`、`Settings`、`config.toml`。不得匯入或呼叫 `ImageUploader`。
4. **允許修改：** `src/pano/uploader.py` 與 `src/pano/README.md`（只補一句說明），以及對應測試檔。
5. 不得新增第三方套件。型別標注、繁體中文注釋與 commit 說明，commit 首行 ≤ 50 字元，讀 `~/.gitmessage`。檔案一律用 LF 行尾；路徑字串用原始字串或 `pathlib`。
6. 改既有 symbol 前先跑 GitNexus `impact`；commit 前跑 `detect_changes`。
7. **測試基準：** 開始前先跑 `pytest -q` 並貼出結果（目前預期 342 通過、4 個既有失敗）。你的修改不得讓通過數減少；若需要修改既有測試，逐一列出原因。
8. 每個 Task 結束前跑冒煙測試：`python -m src.main --help` 與 `python -m src.config.settings`。
9. `F:\pano_prep\` 與 `H:\` 的既有產物一律唯讀。
10. 回報要貼原始輸出與數字，並列出你跑過的所有命令與「沒有發出任何網路請求」的聲明。遇到「停止條件」立刻停止，不要自己決定。

## Task 0：確認起點

1. 分支是 `feature/360-pano-upload`，`git status` 乾淨，列出 `git log --oneline -3`。
2. `pytest -q` 貼出通過與失敗數與既有失敗名稱。
3. 唯讀調查並回報：`PanoImageUploader.upload_one` 與 `_post_picture_once`（`src/pano/uploader.py`）目前的重試結構（`AsyncRetrying`、哪些例外被轉成 `RetryableUploadError`、第七批新增的 bytes 路徑位置），以及如何取得「目前是第幾次嘗試」。

**停止條件：** 分支不對、基準不符。

## Task 1：連線層錯誤時換傳送方式重試

依「已定案的決定」實作。建議做法（可自行調整，只要符合決定與測試）：

1. `_post_picture_once` 新增參數 `method`（`"bytes"` 或 `"stream"`），由重試迴圈依嘗試次數傳入。
2. `"stream"`：以 `with image_path.open("rb") as f:` 開檔後放入 `FormData`（第七批之前的寫法），**每次嘗試都重新組 `FormData`**。
3. 嘗試次數由 `tenacity` 的 `retry_state.attempt_number`（或等價的方式）決定；不得改變 `stop`／`wait`／`retry` 條件。

**完成條件：** 單元測試（全部 mock，不得有真實網路）涵蓋：
1. 第 1 次用 bytes 連線例外、第 2 次用 stream 成功：總共 2 次嘗試，第 2 次的 `FormData` 中 `picture` 欄位是檔案物件（非 bytes）。
2. 第 1 次 bytes、第 2 次 stream 都連線例外、第 3 次 bytes 成功：共 3 次，三次的方式依序為 `bytes`、`stream`、`bytes`。
3. 三次都連線例外：重試耗盡，回報失敗，行為與現在相同。
4. 第 1 次就成功：只用 bytes，沒有重試。
5. 409 不重試且不換方式；其他 4xx 不重試；5xx 依現有規則重試。
6. 每次嘗試都是全新的 `FormData`（不會重用已消耗的）。
7. 50 MB 保護對 bytes 與 stream 兩條路徑都有效。
8. 日誌含方式名稱，且不含 token。
9. 既有的表單欄位、順序、回應處理測試全部維持通過；需要修改的既有測試逐一列出原因。

**停止條件：** 需要修改 `src/api/*`、`Settings`、`config.toml`，或需要放寬任何護欄。

## 範圍外（不要做）

1. 任何真實上傳、對伺服器的寫入或刪除。
2. 調查網路設備為何中斷（Claude 另行處理）。
3. 修改重試次數、間隔、並發等其他行為。
4. 加入 curl 或其他外部程式的傳送方式。

## 回報格式

完成後回報：commit hash、測試結果與 `pytest -q` 最新結果、與本文件不符之處、`git status` 與 `git diff --stat`、你跑過的所有命令與「沒有發出任何網路請求」的聲明。
