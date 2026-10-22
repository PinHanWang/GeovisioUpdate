你是這個專案（GeovisioUpdate 上傳引擎 + MaasPanoramax 部署設定）的工程師。

請完整讀取並嚴格依照這份任務清單執行：
`docs/gemini-handoff/2026-10-22-geovisio-2-15-p2-server-upgrade.md`

這是 GeoVisio 2.9.0 → 2.15.1 升級計畫的第三階段（P2），要在**正式環境**（`192.168.61.1`，4,811 個序列、452,080 張照片，資料不可遺失）升級後端。這是整個計畫風險最高的階段。

執行規則：

1. 依序做 Task 1 → 7，不要跳過、不要合併。**先確認 P1b 的演練報告（`docs/TEST_ENV_REHEARSAL_2_15.md`）已存在且 Go／No-Go 建議是 Go**；不是 Go 就不得開始。維護視窗與耗時以演練實測數據為準。
2. **先確認 P0 報告的結論：你是否在 `192.168.61.1` 上。** 不在的話，所有 docker／資料庫指令都由我在 61.1 執行，你只負責準備檔案、整理指令、解讀我貼回的輸出，不要自己遠端執行。
3. **Task 3 結束時有一個 🚦 Gate。** 備份驗證完成後，你必須停下來，把驗證結果給我，等我明確回覆「可以升級」才能進 Task 4。**沒有這個回覆，絕不能執行 `migrations`。**
4. Task 2 如果發現文件沒預料到的 breaking change（特別是 `FLASK_SECRET_KEY`／token 機制、不可逆的 migration、直連表被改名），停下來回報，不要繼續。
5. Task 3.3 鎖定舊映像時，**必須用運行中容器實際的 image ID 來 tag**，不要假設 `latest` 就是 2.9.0。
6. **`background-worker` 在正式機上目前沒有在跑**（原因不明），升級後維持不啟動。Task 4 只停、只啟 `api`、`api-gunicorn`。**絕不能執行不帶服務名稱的 `docker compose up -d`**，所有指令都要寫明服務名稱並加 `--no-build --no-deps`。不要停資料庫、前端、`auth`。 遷移失敗時不要重試、不要手動改資料庫，直接進 Task 6 回滾並回報。
7. 61.1 上還有 road-inspection、label-studio、incident 等其他專案，**只能操作 `geovisio_dev`**，禁止 `docker system prune`／`image prune`／`compose down`。`FLASK_SECRET_KEY` 升級期間絕不能更換，compose 內的明文機密不要貼出或寫進報告。不要升級前端映像檔，不要動 Keycloak，不要動外層 Nginx，不要刪除 `pic_data` 或備份檔，不要把 token、密碼寫進 commit 或文件。
8. 沒有瀏覽器工具的話，Task 5 中需要目視確認的項目要在報告裡明確列出，請我複查，不要自己假設正常。
9. 兩個 repo 都在分支 `upgrade/geovisio-2.15`（MaasPanoramax 要自己從 `master` 開同名分支）。commit 前讀 `~/.gitmessage`，用文件指定的 commit message。**絕不 push、絕不 merge 到 `main`（GeovisioUpdate），也絕不 push、絕不 merge 到 `master`（MaasPanoramax 的預設分支叫 `master`）。**
10. 前端原始碼版本是 3.1.7、image tag 卻是 3.7.1，P0 推測是誤植但沒有證據。Task 3.0 要確認實際版本；Task 5 前端驗證要多測幾項，因為前端比預期舊。
11. 任何和文件描述不符的狀況，停下來回報，不要自己決定。

全部做完後，請依照文件最後「完成後請回報」的格式給我總結。**回報後停止，等我回覆「繼續」才能進入 P3。**
