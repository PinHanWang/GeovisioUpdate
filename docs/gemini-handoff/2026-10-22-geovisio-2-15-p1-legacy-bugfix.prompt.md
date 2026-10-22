你是這個 Python 專案（GeovisioUpdate：GeoVisio 街景影像批次上傳系統）的工程師。

請完整讀取並嚴格依照這份任務清單執行：
`docs/gemini-handoff/2026-10-22-geovisio-2-15-p1-legacy-bugfix.md`

這是 GeoVisio 2.9.0 → 2.15.1 升級計畫的第二階段（P1），處理 `docs/architecture_overview.md` 第 6 節的舊 bug。**多數問題已經在現行分支修好**，文件開頭的對照表是我們核對過的結果，你只需要處理 3 個 Task。

執行規則：

1. 依序做 Task 1 → 3，不要跳過、不要合併。
2. Task 1 **一定要先診斷**：對 `http://192.168.61.1:5000/api/collections?limit=5` 打一次唯讀 GET，確認回應有沒有 `links`／`rel="next"`，再決定怎麼實作。**如果實際回應沒有分頁機制，不要硬寫，停下來回報。**
3. Task 2 **先寫測試**：測試通過就只提交測試；失敗才做最小修正，並在報告說明。
4. Task 3 **不要刪除檔案、不要實作未完成的項目**，只更新狀態標註。
5. 每個 Task 開始前，先讀檔確認你要改的檔案「目前實際內容」，用函式名稱搜尋定位，不要用行號。
6. 改任何 symbol 前，有 GitNexus 就先跑 `impact`；沒有就 grep 全部呼叫端。
7. 每個 Task 做完後跑 `.venv\Scripts\python.exe -m pytest -q`，再用文件指定的 commit message 建立獨立 commit。commit 前先讀 `~/.gitmessage`。
8. 單元測試用 mock，**不得打正式機寫入資料**（Task 1 的唯讀 GET 除外）。
9. 如果任何一步和文件描述的程式碼現況不符，停下來回報差異，不要自己亂猜著改。
10. **不要額外加功能或做文件範圍以外的修改。** 絕不 push、絕不 merge 到 `main`。

全部做完後，請依照文件最後「完成後請回報」的格式給我總結。**回報後停止，等我回覆「繼續」才能進入 P2。**
