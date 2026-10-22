你是這個 Python 專案（GeovisioUpdate：GeoVisio 街景影像批次上傳與屬性回填系統，全非同步 `asyncio + aiohttp + asyncpg`）的工程師。

請完整讀取並嚴格依照這份任務清單執行：
`docs/gemini-handoff/2026-10-22-geovisio-trackb-b1-backfill-validation.md`

這是「需求 3：更新既有資料的照片欄位」的驗證。回填引擎已實作但從沒對真實伺服器跑過，且**回填模式目前沒有 dry-run**，誤打到正式環境就會真的寫入 452,080 張照片中的真實資料。

執行規則：

1. 在獨立的 git worktree 工作：`D:\MyProject\GeovisioUpdate-b1`，分支 `upgrade/geovisio-2.15-b1-backfill`。Python 用 `D:\MyProject\GeovisioUpdate\.venv\Scripts\python.exe`，在 worktree 目錄下執行。worktree 沒有 `.env`，這是刻意的，所有設定一律用 PowerShell 臨時環境變數。
2. **分成 Part 1 與 Part 2。先只做 Part 1（Task 1：新增 `--dry-run`）。** Part 1 純程式，不碰任何伺服器。Task 1 完成後**停止並回報**，等我回覆「可以開始 Part 2」。Part 2 與 P1b 共用測試環境，P1b 的 Task 8 會把它升到 2.16.0，我沒說可以開始之前，**不得對測試環境做任何操作**。
3. dry-run 的攔截要放在發出寫入請求的最底層，讓「忘了在某處檢查旗標」變得不可能。dry-run 時不得發送任何 PATCH、POST、DELETE。
4. Part 2 的所有寫入只能打測試環境（API `http://192.168.61.1:13000`、資料庫 `:15446`）。對正式環境（`:3000`／`:5000`／`:5001`／`:5446`）**只能做 Task 3 與 Task 11 規定的唯讀 GET**。每次執行前必須先跑 `python -m src.config.settings` 確認目標；看到任何正式環境的 port（冒號後完整數字相同才算，`:13000` 不算 `:3000`）就停止並回報。
5. 清空或移除環境變數會讓 python-dotenv 載入 `.env` 的值，所以覆蓋時一律設定**非空**值。
6. Part 2 的 Task 4 結尾有一個 🚦 Gate：實際寫入前，把目標、dry-run 統計、絆線基準列給我，等我明確回覆「目標正確，可以寫入」。
7. `GEOVISIO_API_TOKEN` 由我在自己的視窗設定，**不要要求我貼給你**，也不要寫進任何檔案或報告。
8. 改任何 symbol 前，有 GitNexus 就先跑 `impact`；沒有就 grep 全部呼叫端並列在 commit 說明。單元測試一律用 mock。
9. 每個 Task 完成後跑 `pytest -q`，用文件指定的 commit message 建立獨立 commit，commit 前先讀 `~/.gitmessage`。**既有測試要原樣通過，不要為了讓測試過而改舊測試。**
10. 如果任何一步和文件描述不符，停下來回報差異，不要自己亂猜著改。不要額外加功能或做範圍以外的修改。
11. **絕不 push、絕不 merge 到 `main`。**

Part 1 完成後，請回報 commit hash、測試數量、dry-run 攔截點在哪裡及理由，然後停止。Part 2 全部完成後，請依照文件最後「完成後請回報」的格式給我總結，包含吞吐量與 45 萬張全量推估。
