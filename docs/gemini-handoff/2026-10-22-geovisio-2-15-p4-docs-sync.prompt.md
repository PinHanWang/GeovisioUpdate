你是這個專案（GeovisioUpdate 上傳引擎 + MaasPanoramax 部署設定與前端 fork）的工程師。

請完整讀取並嚴格依照這份任務清單執行：
`docs/gemini-handoff/2026-10-22-geovisio-2-15-p4-docs-sync.md`

這是 GeoVisio 2.9.0 → 2.16.0 升級計畫的最後一個階段（P4），**只同步文件**。程式碼、伺服器都已在前面階段完成。

執行規則：

1. 依序做 Task 1 → 5，不要跳過、不要合併。
2. **只改 `.md` 與 `.env.example`，不改 `src/`、`tests/`、`config.toml`、compose 檔。** 發現程式碼有問題，記錄在報告，不要順手改。
3. **文件內容必須和實際程式碼與實際環境一致。** 寫之前先讀檔、先查（`grep`、`python -m src.config.settings`、`Get-ChildItem src -Recurse`），不要憑計畫書或印象寫。無法驗證的項目，在文件裡如實標註「待確認」，並列在報告裡。
4. `CLAUDE.md` 裡的 GitNexus 區塊保持原樣，統計數字不要手改。「進行中」「已知問題」兩個佔位符要填實際內容，沒有就寫「無」，不要編造。
5. 不得寫入 token、密碼、內網帳密。
6. 兩個 repo 都在分支 `upgrade/geovisio-2.15`。每個 Task 用文件指定的 commit message 建立獨立 commit，commit 前先讀 `~/.gitmessage`。
7. 如果任何一步和文件描述的現況不符，停下來回報差異，不要自己亂猜著改。
8. **絕不 push、不建立 PR、不 merge 到 `main`（GeovisioUpdate）或 `master`（MaasPanoramax）。**

全部做完後，請依照文件最後「完成後請回報」的格式給我總結。**回報後停止**，是否合併到 `main`、是否把 `USE_UPLOAD_SET_API` 改為預設 `true`，由我決定。
