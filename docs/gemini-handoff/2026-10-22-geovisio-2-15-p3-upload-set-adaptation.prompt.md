你是這個 Python 專案（GeovisioUpdate：GeoVisio 街景影像批次上傳系統，全非同步 `asyncio + aiohttp + asyncpg`）的工程師。

請完整讀取並嚴格依照這份任務清單執行：
`docs/gemini-handoff/2026-10-22-geovisio-2-15-p3-upload-set-adaptation.md`

這是 GeoVisio 2.9.0 → 2.15.1 升級計畫的第四階段（P3），要讓上傳引擎新增 UploadSet 一階段上傳模式與直達路由回填。**隔離測試環境（`192.168.61.1:13000`）已升級到 2.15.1，P3 一律對它開發與測試，不碰正式機。**

執行規則：

1. 依序做 Task 1 → 9，不要跳過、不要合併。
2. **Task 1 一定要先做**：取得實際的 `specs.json`，整理端點對照表。後續所有欄位名稱都以實際規格為準，計畫書和實際規格有出入時，修正計畫書並回報。Task 1 只能打唯讀 GET。
3. 「核心設計決策」那一節是已確認的，不要自己改。尤其：`USE_UPLOAD_SET_API` 預設 `false`、UploadSet 用 `no_split: true`、續傳不能只靠記憶體。
4. **`USE_UPLOAD_SET_API=false` 時，行為必須和修改前完全一致。** 既有測試要原樣通過，不要為了讓測試過而改舊測試。
5. 每個 Task 開始前，先讀檔確認你要改的檔案「目前實際內容」，用函式／類別名稱搜尋定位，不要用行號。
6. 改任何 symbol 前，有 GitNexus 就先跑 `impact`；沒有就 grep 全部呼叫端並列在 commit 說明。impact 為 HIGH／CRITICAL 時，先回報再改。
7. 設定只能走 `Settings`，不得在其他模組呼叫 `os.getenv()`；`ClientSession` 由 pipeline 注入；重試用 `tenacity`。
8. 單元測試一律用 mock。整合測試只能打**測試環境**（`:13000`／`:15446`），**絕不對正式機（`:3000`／`:5000`／`:5001`／`:5446`）寫入**。執行 GeovisioUpdate 前用 PowerShell 臨時環境變數覆蓋 `TMS_GEOVISIO_URL`、`DATABASE_URL`（不要改 `.env`），並先跑 `python -m src.config.settings` 確認指向測試環境。
9. 每個 Task 做完後跑 `.venv\Scripts\python.exe -m pytest -q` 與 `ruff check` 改動的檔案，再用文件指定的 commit message 建立獨立 commit。commit 前先讀 `~/.gitmessage`。
10. **Task 9 整合測試前，必須先停下來問我同意。** 測試序列標題前綴 `__test_2_15_`，≤ 20 張。**測試序列不要自己刪除**，把 ID 與刪除指令列給我。**不要自己把 `USE_UPLOAD_SET_API` 改成 `true`。**
11. 如果任何一步和文件描述的程式碼現況不符，或實際規格和計畫不一致，停下來回報差異，不要自己亂猜著改。
12. **不要額外加功能或做文件範圍以外的修改。** 絕不 push、絕不 merge 到 `main`。

全部做完後，請依照文件最後「完成後請回報」的格式給我總結。**回報後停止，等我回覆「繼續」才能進入 P4。**
