你要協助 Peter 在 GeovisioUpdate 專案實作 360 影像上傳功能的第五批：辨識框冪等寫入、後補模式（辨識框／方位角／可見度）、新序列預設隱藏、長時間執行保護，以及整段影片的本機資料準備。本批只寫程式、單元測試與本機資料準備，不做任何真實上傳。

請完整讀取並嚴格依照這份任務清單：
`docs/gemini-handoff/2026-12-09-360-pano-batch5-resume-backfill-p7prep.md`

背景請也讀：
- `docs/reports/360單張上傳實測報告.md`（P6 實測，特別是第三、七、八、九節）
- `docs/plans/360影像上傳與影片前處理規劃.md`（v2）
- `docs/gemini-handoff/2026-12-09-360-pano-batch4-annotations.md`（第四批，已完成）
- `CLAUDE.md`（專案規範）

規則：

1. 在 `feature/360-pano-upload` 工作。絕不 push、絕不 merge 到 `main`、不建 PR。
2. 只做文件列出的範圍。「範圍外」的項目一律不要碰。
3. **不得有任何真實上傳或寫入伺服器，不得連線任何 GeoVisio 伺服器、不得碰資料庫、不得印出 `.env` 內容與 token、不得執行 `python -m src.main`（只能 `--help`）。`python -m src.pano` 只能加 `--dry-run`。任何指令若會發出網路請求，立刻停止並回報。**
4. 平面上傳相關檔案、adapter、API client（含 `GeoVisioAPIClient`）、`schema.py` 一律不得修改；不得匯入或呼叫 `ImageUploader`。需要 API client 沒有的呼叫時，在 `src/pano` 內用注入的 `ClientSession` 自己組。
5. `Settings` 與 `config.toml` 只能新增行，不改既有行（唯一例外：單次上限的兩行預設值，見交接檔「單次上限決定」一節；以及 Task 3b 的 `send_heading_override` 兩行預設值）；其他模組一律用 `Settings.ATTR`，不得呼叫 `os.getenv()`；不得新增第三方套件。
6. 護欄（埠白名單、禁用埠、標題前綴、確認目標、並發上限、單次張數上限）不得放寬，也不得新增繞過旗標；所有新模式都要經過同一組護欄。護欄的預設值一律不動（**唯一例外：單次上限改為 100**，見交接檔「單次上限決定」一節，並附測試）。
7. 隱藏序列的 PATCH body 是 `{"visible": "false"}`，**必須是字串**；布林 `false` 會被伺服器拒絕。
8. 改任何既有 symbol 前先跑 GitNexus `impact`；commit 前跑 `detect_changes`。
9. 開始前先跑 `pytest -q` 記錄基準；你的修改不得讓通過數減少。既有失敗不要修。
10. `H:\DCIM\Camera01\` 與 `F:\pano_prep\` 既有產物、`detections.jsonl` 都是唯讀輸入，不得修改、移動、刪除。輸出只能寫在 `F:\pano_prep\full\`，不得寫進 repo 或 D 槽。
11. 文件與程式檔一律用 LF 行尾；路徑字串請用原始字串或 `pathlib`，不得出現被轉義吃掉的反斜線。
12. 一個 Task 一個 commit；每個 Task 完成後先回報並停止，等審查通過才做下一個。
13. 回報要貼原始輸出與數字，不接受只寫「通過」，並列出你跑過的所有命令與「沒有發出任何網路請求」的聲明。遇到「停止條件」立刻停止，不要自己決定。
14. 完成後依文件最後一節回覆，然後停止。
