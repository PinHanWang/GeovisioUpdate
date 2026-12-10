你要協助 Peter 在 GeovisioUpdate 專案實作 360 影像上傳功能的第四批：指定影格抽幀、跳過靜止影格、把現有辨識結果轉成標準 JSONL 的辨識框，並讓 `src/pano` 能寫入辨識框。本批只寫程式、跑本機轉換與單元測試，不做任何真實上傳。

請完整讀取並嚴格依照這份任務清單：
`docs/gemini-handoff/2026-12-09-360-pano-batch4-annotations.md`

背景請也讀：
- `docs/plans/360影像上傳與影片前處理規劃.md`（v2，Peter 已確認，第九節是本批依據）
- `docs/gemini-handoff/2026-12-09-360-pano-batch3-p5.md`（第三批，已完成）
- `CLAUDE.md`（專案規範）

規則：

1. 在 `feature/360-pano-upload` 工作。絕不 push、絕不 merge 到 `main`、不建 PR。
2. 只做文件列出的範圍。「範圍外」的項目一律不要碰。
3. **不得有任何真實上傳，不得連線任何 GeoVisio 伺服器、不得碰資料庫、不得印出 `.env` 內容與 token、不得執行 `python -m src.main`（只能 `--help`）。`python -m src.pano` 只能加 `--dry-run`。任何指令若會發出網路請求，立刻停止並回報。**
4. 平面上傳相關檔案、adapter 程式碼、API client、`schema.py` 一律不得修改；不得呼叫或匯入 `ImageUploader`。第一至第三批程式只能新增功能，不得改變既有預設行為。
5. 其他模組一律用 `Settings.ATTR`，不得呼叫 `os.getenv()`；不得新增第三方套件。
6. 護欄（埠白名單、標題前綴、張數上限、確認目標、並發上限）不得放寬，也不得新增繞過旗標。
7. 改任何既有 symbol 前先跑 GitNexus `impact`；commit 前跑 `detect_changes`。
8. 開始前先跑 `pytest -q` 記錄基準；你的修改不得讓通過數減少。既有失敗不要修。
9. `H:\DCIM\Camera01\` 與 `F:\pano_prep\` 既有產物、`detections.jsonl`、`traffic_sign_map.csv` 都是唯讀輸入，不得修改、移動、刪除。輸出只能寫在 `F:\pano_prep\ann_test\`，不得寫進 repo 或 D 槽。
10. 影格對應已確認：新 mp4 影格編號 ＝ 18934 ＋ `frame_idx`，不要重新討論。`class_id` 查不到對照表時整批中止，不得猜名稱。
11. 一個 Task 一個 commit；每個 Task 完成後先回報並停止，等審查通過才做下一個。
12. 回報要貼原始輸出與數字，不接受只寫「通過」，並列出你跑過的所有命令與「沒有發出任何網路請求」的聲明。遇到「停止條件」立刻停止，不要自己決定。
13. 完成後依文件最後一節回覆，然後停止。
