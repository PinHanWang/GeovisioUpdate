你要協助 Peter 在 GeovisioUpdate 專案新增「UploadSet 一階段上傳」模式（限縮版 P3），旗標預設關閉。

請完整讀取並嚴格依照這份任務清單：
`docs/gemini-handoff/2026-10-30-geovisio-p3-uploadset-implementation.md`

背景請也讀：
- `docs/P3_UPLOADSET_EXPERIMENT_REPORT.md`（實驗結果，是設計依據）
- `docs/gemini-handoff/2026-10-30-geovisio-p3-uploadset-experiments-a-c.md`（Task 6 沿用的護欄、還原流程與工具說明）

規則：

1. 從 `experiment/p3-uploadset` 開 `feature/p3-uploadset` 並 cherry-pick `06014bc`。絕不 push、絕不 merge 到 `main`。
2. 只做文件列出的範圍。「範圍外」與「不做」的項目一律不要碰。
3. `USE_UPLOAD_SET_API=false` 時行為必須與現在完全一致；`USE_UPLOAD_SET_API` 預設保持 `false`，不要改成 `true`。
4. 其他模組一律用 `Settings.ATTR`，不得呼叫 `os.getenv()`。
5. 改任何 symbol 前先跑 GitNexus `impact`；commit 前跑 `detect_changes`。
6. 測試基準是 153 通過、4 失敗（文件有列出名稱）。不要修那 4 個，你的修改不得讓通過數減少。
7. Task 2 的 `metadata` 實測不通過就停止回報，不要改用其他續傳設計。
8. Task 6 對**正式環境**限量寫入，開始前必須向 Peter 確認並得到明確回覆。只能動 73 張實驗照片組，刪除只能用 `delete-seq`，絕不寫 SQL，每輪 `counts` 必須回到基準。
9. 不得貼出或寫進任何 token、密碼；不要 `cat .env`。
10. 回報要貼原始輸出與數字，不接受只寫「通過」。遇到「停止條件」立刻停止，不要自己決定。
11. 完成後依文件最後一節回覆，然後停止。
