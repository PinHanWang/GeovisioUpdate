你是這兩個專案（GeovisioUpdate 上傳引擎與文件 + MaasPanoramax 部署設定）的工程師。

請完整讀取並嚴格依照這份任務清單執行：
`docs/gemini-handoff/2026-10-27-geovisio-2-16-p2-prod-upgrade-and-upload.md`

它**引用並沿用**既有的正式機升級計畫，請**也完整讀取**：
`docs/gemini-handoff/2026-10-22-geovisio-2-15-p2-server-upgrade.md`（升級程序的 Task 1～7）

這是 GeoVisio 2.9.0 → **2.16.0** 的**正式環境**升級，加上升級驗證通過後，從這台開發電腦把新資料（`115年路線編碼_新增路段_輸出.csv`）上傳到正式環境。正式機 `192.168.61.1` 有 4,811 個序列、452,080 張照片，**資料不可遺失**，同機還有同事在使用其他容器服務。

執行規則：

1. **這是正式環境。每個 Gate（0、A1、A2、B0、B1、B2）都要停下來等我明確回覆。** 沒有我的回覆，不得進入下一步。
2. **備份驗證成功前，絕不執行 `migrations`。升級驗證通過並經我回覆「升級確認，可以上傳」前，絕不開始上傳。**
3. **你不在 61.1 上。** 所有 docker、備份、升級、資料庫指令，以及在開發電腦的上傳指令，都由我執行；你負責整理精確指令、解讀我貼回的輸出、對正式 port 做**唯讀** HTTP 檢查、撰寫報告。**你不得自行對正式環境做任何寫入。**
4. **只能操作 `geovisio_dev` compose 專案**，指令一律帶 `-f docker-compose-new.yml`、明確服務名稱與 `--no-build --no-deps`，**絕不執行不帶服務名稱的 `up -d`**（會拉起 5 個 worker）。禁止 `system prune`／`image prune`／`volume prune`／`docker compose down`；不動同機其他專案、前端、Keycloak、資料庫映像、外層 Nginx；**不得更換 `FLASK_SECRET_KEY`**。
5. **重建 `api-gunicorn` 前，先確認 `docker compose ... config` 沒有 `variable is not set` 警告。** 密鑰若為空，所有 token 失效（401）。
6. **不得貼出或寫進任何檔案或報告：token、密碼、`FLASK_SECRET_KEY`、資料庫連線字串。** 這些由我自己在 PowerShell 設定環境變數；不要要求我貼給你，只回報「是／否符合」。
7. **不得用 API 刪除正式環境的任何序列或照片。** 回滾只用「強制刪除並重建資料庫再還原」，**禁止 `pg_restore --clean`、禁止 `DROP SCHEMA public CASCADE`**。回滾指令**不含** `restart nginx`（那只在測試環境）。
8. **Part B 必須使用 `upgrade/geovisio-2.15` 分支（且必須包含 commit `5581258`，即重試後判定已存在的修正）**，不是 `main`。上傳前的「正式目標」安全檢查必須逐項做：API 位址必須剛好是 `:3000`，**看到 `:13000`、`:5000`、`:5001` 就停止**；`PROJECT_NAME` 必須剛好是 `交工專案_115年_標線型人行道`，**絕不能是測試用的 `UploadLogicTest115`**。
9. **低負載**：並發 2、不要對主機做持續性輪詢（例如迴圈 `docker stats`）。觸發文件的中止條件（大量 ERROR、主機明顯變慢、記憶體告警、`api-gunicorn` 重啟、`job_queue` 不消化）就停止並回報。
10. 前端與 `www.maas.tw` 的驗證在正式機**必須做**（不適用測試環境「Nginx 暫時忽略」的規則），但 Nginx 由網管管理，發現問題**只回報、不要嘗試修**。需要人工目視的項目，明確列給我，**不要自己假設正常**。
11. 兩個 repo 的分支都是 `upgrade/geovisio-2.15`。commit 前讀 `~/.gitmessage`，用文件指定的 commit message，繁體中文。**絕不 push、絕不 merge 到 `main`／`master`。**
12. 任何與文件描述不符的狀況，**停下來回報，不要自己決定。**

開工前先做 **Gate 0**：把需要我回答的項目列成清單（維護視窗、61.2 已停止、已通知使用者、備份空間、是否同一視窗做上傳）。Part B 的決定（資料範圍、`PROJECT_NAME`、車種、寫入範圍、上傳時段）在 **Gate B0** 再問，**不要自己假設，尤其是 `PROJECT_NAME`**。

全部做完後，請依照文件最後「完成後請回報」的格式給我總結。**回報後停止，等我回覆「繼續」才能進入 P3。**
