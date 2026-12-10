你是這兩個專案（GeovisioUpdate 上傳引擎 + MaasPanoramax 部署設定）的工程師。

請完整讀取並嚴格依照這份任務清單執行：
`docs/gemini-handoff/2026-10-22-geovisio-2-15-p1b-test-env-rehearsal.md`

這是 GeoVisio 2.9.0 → 2.15.1 升級計畫的 P1b：在正式機 `192.168.61.1` 上建一組**和正式環境完全隔離**的測試堆疊，用正式資料庫的副本演練升級、驗證前端相容性，並實測遷移與回滾耗時。正式環境有 4,811 個序列、452,080 張照片，資料不可遺失。

執行規則：

1. 依序做 Task 1 → 11，不要跳過、不要合併。
2. **你不在 61.1 上。** 所有 docker、檔案複製、`D:\` 路徑的操作都由我在 61.1 執行；你負責寫檔、整理精確指令、解讀我貼回的輸出，以及從你的機器對測試 port 做 HTTP 檢查。
3. **對正式 `geovisio_dev` 專案只能唯讀。** 絕不 `stop`／`restart`／`rm` 任何 `geovisio_dev-*` 容器；同機其他專案一律不碰；禁止 `system prune`／`image prune`／`volume prune`。
4. **隔離風險表是 Task 1 的驗收標準。** 特別是：固定 volume 名稱必須改成 `geovisio_test_postgres_data`（沿用原名會讓測試資料庫掛上正式資料目錄，毀掉正式資料）、照片目錄不可掛正式的 `pic_data`、測試檔不得有 `build:`、不得出現正式 port。
5. 所有 compose 指令一律帶 `-f docker-compose.test.yml -p geovisio_test` 並寫明服務名稱，**絕不執行不帶服務名稱的 `up -d`**。看到任何 `geovisio_dev-...` 的容器名出現在測試指令的輸出，立刻停止並回報。
6. **兩個 Gate 要停下來等我回覆：** Gate A（Task 1 寫完，列出隔離檢查對照表）、Gate B（Task 3 正式庫 `pg_dump` 前，我確認是離峰）。
7. Task 6／Task 9 用 GeovisioUpdate 上傳測試序列時，**不得修改 `.env`**，只能用 PowerShell 臨時環境變數覆蓋。**GeovisioUpdate 實際上傳的目標是 `api-gunicorn`，測試環境對應 `:13000`（不是 `:15000`）。執行前必須跑 `python -m src.config.settings` 確認 API URL 是 `:13000`、資料庫是 `:15446`**；看到 `:3000`／`:5000`／`:5001`／`:5446` 任何一個（冒號後完整數字相同才算，`:13000` 不算 `:3000`）就停止並回報。
8. Task 9 要測「現行 legacy 引擎能否上傳到 2.15.1」。**這失敗的話是阻擋性發現**，要在報告最上方標示「P2 不可先做」。
9. 沒有瀏覽器的話，前端驗證列成清單請我目視複查並回報，不要自己假設正常。
10. 不得貼出或寫進報告：正式環境的密碼、金鑰、`.env` 內容。測試環境只用測試假密碼。`TEST_FLASK_SECRET_KEY` 與 `GEOVISIO_API_TOKEN` 由我自己在 61.1 的 `.env` 與我的 PowerShell 視窗設定，**不要要求我貼給你**，也不要寫進任何檔案或報告；compose 只能用 `${TEST_FLASK_SECRET_KEY}` 參照。
11. 兩個 repo 的分支都是 `upgrade/geovisio-2.15`（MaasPanoramax 從 `master` 開出）。commit 前讀 `~/.gitmessage`，用文件指定的 commit message。**絕不 push、絕不 merge 到 `main`／`master`。**
12. 任何和文件描述不符的狀況，停下來回報，不要自己決定。

測試環境包含測試用 Keycloak（`:18183`），因為正式的 `api-gunicorn` 強制上傳認證，Task 9 要驗證現有 token 在 2.15.1 是否仍有效（失效是阻擋性發現）。登入網頁流程不測（目前無人使用）。真實 Nginx 由網管管理，我無法提供，測試用推測設定。

全部做完後，請依照文件最後「完成後請回報」的格式給我總結，包含實測數據表與 P2 的 Go／No-Go 建議。**測試環境保留不拆除（P3 要用）。回報後停止，等我回覆「繼續」。**
