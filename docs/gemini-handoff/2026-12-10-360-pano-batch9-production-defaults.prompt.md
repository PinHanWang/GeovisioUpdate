你要協助 Peter 在 GeovisioUpdate 專案修改 360 上傳程式的兩組預設值：(1) 正式機 `:3000` 成為預設可上傳的目標（`allowed_ports` 預設 `[3000]`、`blocked_ports` 預設 `[5000, 5001, 5446]`）；(2) 新序列預設直接公開（`hide_new_sequences` 預設 `false`）。兩項都已由 Peter 親自確認。本批只改預設值、測試與文件說明，不做任何真實上傳。

請完整讀取並嚴格依照這份任務清單：
`docs/gemini-handoff/2026-12-10-360-pano-batch9-production-defaults.md`

背景請也讀：
- `docs/guides/360影像上傳操作手冊.md`（第四節「護欄」）
- `docs/reports/360單張上傳實測報告.md`（第十四節）
- `CLAUDE.md`（專案規範）

規則：

1. 在 `feature/360-pano-upload` 工作。絕不 push、絕不 merge 到 `main`、不建 PR。
2. 只做文件列出的範圍。「範圍外」的項目一律不要碰。
3. **不得有任何真實上傳或寫入伺服器，不得連線任何 GeoVisio 伺服器、不得碰資料庫、不得印出 `.env` 內容與 token、不得執行 `python -m src.main`（只能 `--help`）。`python -m src.pano` 只能加 `--dry-run`。任何指令若會發出網路請求，立刻停止並回報。**
4. 平面上傳相關檔案、adapter、API client、`schema.py` 一律不得修改；不得匯入或呼叫 `ImageUploader`。`Settings` 與 `config.toml` **只允許改 `allowed_ports`、`blocked_ports`、`hide_new_sequences` 這三組既有預設值**。
5. **除了這兩組預設值，其餘護欄一概不動，也不得放寬。** 白名單維持 fail-closed：埠號必須明確存在且在白名單內；不得讓任何其他埠號被放行；`protected_collection_ids` 保留不動。
6. 因預設值改變而需要修改的既有測試，逐一列出每個斷言與原因，不得削弱任何檢查。
7. 改任何既有 symbol 前先跑 GitNexus `impact`；commit 前跑 `detect_changes`。
8. 開始前先跑 `pytest -q` 記錄基準；你的修改不得讓通過數減少。既有失敗不要修。
9. 文件與程式檔一律用 LF 行尾；路徑字串用原始字串或 `pathlib`，不得出現被轉義吃掉的反斜線。
10. 回報要貼原始輸出與數字，並列出你跑過的所有命令與「沒有發出任何網路請求」的聲明。遇到「停止條件」立刻停止，不要自己決定。
11. 完成後依文件最後一節回覆，然後停止。
