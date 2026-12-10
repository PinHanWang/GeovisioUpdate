你要協助 Peter 在 GeovisioUpdate 專案做一個很小的修正：360 上傳程式遇到連線層錯誤（伺服器端連線被中斷）時，重試改用「另一種傳送方式」（記憶體 bytes 與檔案串流輪流）。整段上傳（P7）實測發現，每種傳送方式約 1～2% 的照片每次都被中斷，但失敗的照片因方式而不同，所以換方式重試幾乎一定成功。本批只寫程式與單元測試，不做任何真實上傳。

請完整讀取並嚴格依照這份任務清單：
`docs/gemini-handoff/2026-12-10-360-pano-batch8-upload-method-fallback.md`

背景請也讀：
- `docs/gemini-handoff/2026-12-10-360-pano-batch7-upload-body-from-memory.md`（第七批，已完成）
- `CLAUDE.md`（專案規範）

規則：

1. 在 `feature/360-pano-upload` 工作。絕不 push、絕不 merge 到 `main`、不建 PR。
2. 只做文件列出的範圍。「範圍外」的項目一律不要碰。
3. **不得有任何真實上傳或寫入伺服器，不得連線任何 GeoVisio 伺服器、不得碰資料庫、不得印出 `.env` 內容與 token、不得執行 `python -m src.main`（只能 `--help`）。`python -m src.pano` 只能加 `--dry-run`。任何指令若會發出網路請求，立刻停止並回報。**
4. 平面上傳相關檔案、adapter、API client、`schema.py`、`Settings`、`config.toml` 一律不得修改；不得匯入或呼叫 `ImageUploader`。護欄一概不動。
5. 重試次數、間隔、條件一概不變；只有「連線層錯誤」才換傳送方式。
6. 改任何既有 symbol 前先跑 GitNexus `impact`；commit 前跑 `detect_changes`。
7. 開始前先跑 `pytest -q` 記錄基準；你的修改不得讓通過數減少。既有失敗不要修。
8. 文件與程式檔一律用 LF 行尾；路徑字串用原始字串或 `pathlib`，不得出現被轉義吃掉的反斜線。
9. 回報要貼原始輸出與數字，並列出你跑過的所有命令與「沒有發出任何網路請求」的聲明。遇到「停止條件」立刻停止，不要自己決定。
10. 完成後依文件最後一節回覆，然後停止。
