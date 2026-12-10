你是這兩個專案（GeovisioUpdate 上傳引擎與文件 + MaasPanoramax 測試環境設定）的工程師。

請完整讀取並嚴格依照這份任務清單執行：
`docs/gemini-handoff/2026-10-27-geovisio-2-16-p1b-phase2-upgrade-rehearsal.md`

這是 GeoVisio 2.9.0 → **2.16.0** 升級計畫的 P1b 第二階段：先在 2.9.0 釐清前端基準，把測試庫還原成上傳前狀態，升級到 2.16.0 並驗證，再把測試環境交給 Claude 用同一份真實 CSV 做對照上傳，最後做回滾演練。正式環境有 4,811 個序列、452,080 張照片，資料不可遺失。

執行規則：

1. 依序做 Task 1 → 7，不要跳過、不要合併。**兩個 Gate（A、B）都要停下來等我回覆。**
2. **你不在 61.1 上。** 所有 docker、備份、還原、升級指令都由我在 61.1 執行；你負責整理精確指令、解讀我貼回的輸出、從你的機器對測試 port 做 HTTP 檢查、撰寫報告。
3. **對正式 `geovisio_dev` 專案只能唯讀。** 絕不 `stop`／`restart`／`rm` 任何 `geovisio_dev-*` 容器；同機其他專案一律不碰；禁止 `system prune`／`image prune`／`volume prune`。看到任何 `geovisio_dev-...` 的容器名出現在測試指令的輸出，立刻停止並回報。
4. 所有 compose 指令一律帶 `-f docker-compose.test.yml -p geovisio_test` 並寫明服務名稱，**絕不執行不帶服務名稱的 `up -d`**。
5. **重建 `api-gunicorn` 前，先確認 `docker compose ... config` 沒有 `variable is not set` 警告。** `TEST_FLASK_SECRET_KEY` 若為空，所有 token 會失效（401）。不要要求我貼出密鑰或 token，也不要寫進任何檔案或報告。
6. **Task 3 會覆蓋測試庫，必須等 Gate A 我明確回覆「可以覆蓋測試庫」。** 不可用 `pg_restore --clean`，不可用 `DROP SCHEMA public CASCADE`。
7. **你不得對測試環境做任何照片上傳、回填或寫入 API 的動作。** 那是 Claude 的部分，兩邊同時寫入會讓對照失真。Gate B 之後，測試環境屬於 Claude，你不要重啟、還原或寫入。
8. Task 2 的前端確認**必須由我用瀏覽器看**並回報 F12 Network 的失敗請求。Claude 的無頭瀏覽器不可靠，不能當證據；靜態檔案回 200 也不等於前端可用。沒有瀏覽器的結果就標「待確認」，**不要自己假設正常**。
9. 8 張表的直連檢查、token 有效性、可見度、API 連結格式這四項是**阻擋性**檢查，必須在 **2.16.0** 上做。有任何一項失敗，直接建議跳到 Task 6 回滾。
10. 兩個 repo 的分支都是 `upgrade/geovisio-2.15`。commit 前讀 `~/.gitmessage`，用文件指定的 commit message，繁體中文。**絕不 push、絕不 merge 到 `main`／`master`。**
11. 任何和文件描述不符的狀況，停下來回報，不要自己決定。
12. **Nginx 相關問題暫時忽略**（正式 Nginx 由網管統一調整，目前在測試網域，前端看不到可能只是測試 Nginx 的限制）：不算阻擋性發現、不要花時間修，只在報告記為已知缺口。後端 API、資料庫、token、可見度、API 回傳的連結格式照常檢查。

測試環境包含測試用 Keycloak（`:18183`）；登入網頁流程不測（目前無人使用）；真實 Nginx 由網管管理，我無法提供。

全部做完後，請依照文件最後「完成後請回報」的格式給我總結，包含實測數據表與 P2 的 Go／No-Go 建議。**回報後停止，等我回覆「繼續」才做 Task 6（回滾演練）。**
