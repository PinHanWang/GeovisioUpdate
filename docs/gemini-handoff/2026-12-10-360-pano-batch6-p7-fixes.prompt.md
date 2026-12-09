你要協助 Peter 在 GeovisioUpdate 專案修正 360 上傳程式在整段上傳（P7）第 1 批真實執行時發現的兩個問題：(1) 判斷序列是否已隱藏的條件與真實伺服器回應不一致；(2) 重跑時應重用註冊表內已建立的序列，避免留下空序列。本批只寫程式與單元測試，不做任何真實上傳。

請完整讀取並嚴格依照這份任務清單：
`docs/gemini-handoff/2026-12-10-360-pano-batch6-p7-fixes.md`

背景請也讀：
- `docs/gemini-handoff/2026-12-09-360-pano-batch5-resume-backfill-p7prep.md`（第五批，已完成）
- `docs/reports/360單張上傳實測報告.md`（P6 實測）
- `CLAUDE.md`（專案規範）

規則：

1. 在 `feature/360-pano-upload` 工作。絕不 push、絕不 merge 到 `main`、不建 PR。
2. 只做文件列出的範圍。「範圍外」的項目一律不要碰。
3. **不得有任何真實上傳或寫入伺服器，不得連線任何 GeoVisio 伺服器、不得碰資料庫、不得印出 `.env` 內容與 token、不得執行 `python -m src.main`（只能 `--help`）。`python -m src.pano` 只能加 `--dry-run`。任何指令若會發出網路請求，立刻停止並回報。**
4. 平面上傳相關檔案、adapter、API client（含 `GeoVisioAPIClient`）、`schema.py` 一律不得修改；不得匯入或呼叫 `ImageUploader`。`Settings` 與 `config.toml` 不得修改。
5. 判斷「已隱藏」只認 `geovisio:visibility == "owner-only"`；`geovisio:status` 是處理狀態，不是可見度。任何無法判斷的情況一律視為「未隱藏」（fail-closed）。
6. 護欄（埠白名單、禁用埠、標題前綴、確認目標、並發上限、單次上限、受保護清單、註冊表）不得放寬，也不得新增繞過旗標。
7. 改任何既有 symbol 前先跑 GitNexus `impact`；commit 前跑 `detect_changes`。
8. 開始前先跑 `pytest -q` 記錄基準；你的修改不得讓通過數減少。既有失敗不要修。
9. `F:\pano_prep\` 與 `H:\` 的既有產物一律唯讀。
10. 文件與程式檔一律用 LF 行尾；路徑字串用原始字串或 `pathlib`，不得出現被轉義吃掉的反斜線。
11. 一個 Task 一個 commit；每個 Task 完成後先回報並停止，等審查通過才做下一個。
12. 回報要貼原始輸出與數字，並列出你跑過的所有命令與「沒有發出任何網路請求」的聲明。遇到「停止條件」立刻停止，不要自己決定。
13. 完成後依文件最後一節回覆，然後停止。
