# GeoVisio 2.9.0 → 2.15.1 升級 P0：預檢（唯讀，交付 Gemini 執行）

**專案：** GeovisioUpdate（Python 3.10、全非同步 `asyncio + aiohttp + asyncpg`，GeoVisio / Panoramax 批次影像上傳系統）

**背景：** 這次要把內網 GeoVisio 後端從 2.9.0 升級到 2.15.1，並讓上傳引擎適配新版。整個升級分成 P0 → P4 五份交接文件。這份 P0 **只做預檢**，目的是確認現實環境和計畫書寫的一致，再決定後面能不能照計畫走。

主計畫與背景資料（先讀）：
- `docs/geovisio_2_15_upgrade_plan.md`：伺服器 SOP 與引擎改造
- `docs/architecture_overview.md`：現況架構
- `docs/panoramax_capabilities.md`：**第 1~6 節是 2.15.1 公開規格，第 7 節才是內網 2.9.0 實測，不要混用**

## 全域限制

- **這份 P0 不得修改任何程式碼、設定檔、容器、資料庫資料，也不要 commit。** 唯一例外：在 `.venv` 安裝 `pytest`、`pytest-asyncio`、`ruff`。
- 分支必須是 `upgrade/geovisio-2.15`。**絕不 push、絕不 merge 到 `main`。**
- 資料庫只能執行唯讀 `SELECT`。
- 回應、報告一律繁體中文。
- 任何一項檢查結果和下面的「預期」不符，**停下來回報**，不要自行判斷後繼續。

## 環境事實（計畫書的假設，要被驗證）

| 項目 | 假設值 |
|---|---|
| 正式機 | `192.168.61.1`，目錄 `D:\geovisio_dev`，compose 檔 `docker-compose-new.yml` |
| GeoVisio API | `http://192.168.61.1:5000`，版本 2.9.0，認證預設關閉 |
| gunicorn | `:3000`（子路徑 `/GeovisioBackend`） |
| 前端 SPA | `:5001`，image `tms-panoramax-website:geovisio-3.7.1` |
| PostgreSQL | 容器 `geovisio_dev-db-pg-geovisio-1`，host port `5446`，db `geovisio`，user `gvs`，`postgis/postgis:16-3.4` |
| 上傳腳本機器 | `192.168.61.2` |
| 序列數量 | 約 3,128 個 |

---

## Task 1：判斷你現在在哪台機器

用 `hostname` 與 `Get-NetIPAddress -AddressFamily IPv4` 取得本機名稱與 IP，回報是否為 `192.168.61.1`。

**這個結果決定後面的分工：**
- **在 61.1 上**：後續 P2 的 docker 指令可以由你執行（仍受 Gate 約束）。
- **不在 61.1 上**：P2 的所有 docker 指令改由 Peter 在 61.1 執行，你只負責改檔案、驗證 HTTP。報告中要明說。

## Task 2：確認伺服器實際版本

```powershell
Invoke-RestMethod http://192.168.61.1:5000/api/configuration | ConvertTo-Json -Depth 5
Invoke-RestMethod http://192.168.61.1:5000/api/docs/specs.json | Select-Object -ExpandProperty info
(Invoke-WebRequest http://192.168.61.1:5001 -UseBasicParsing).Headers['Content-Type']
```

記錄 `version`。**預期為 2.9.0。** 不是 2.9.0 就停止回報。
`:5001` 預期回傳 `text/html`（前端 SPA）。

## Task 3：正式機盤點（只有 Task 1 確認在 61.1 才執行）

不在 61.1 的話，把下列指令整理成清單交給 Peter，並在報告標註「待 Peter 執行」。

```powershell
cd D:\geovisio_dev
docker ps --format "table {{.Names}}\t{{.Image}}\t{{.Status}}"
docker images | findstr /i "panoramax postgis tms-panoramax"
docker compose -f docker-compose-new.yml config > $env:TEMP\compose-resolved.yml
Get-PSDrive D | Select-Object Used, Free
docker exec geovisio_dev-db-pg-geovisio-1 psql -U gvs -d geovisio -c "SELECT pg_size_pretty(pg_database_size('geovisio'));"
docker exec geovisio_dev-db-pg-geovisio-1 psql -U gvs -d geovisio -c "SELECT (SELECT count(*) FROM pictures) AS pictures, (SELECT count(*) FROM sequences) AS sequences, (SELECT count(*) FROM job_queue) AS job_queue;"
```

另外：
1. 比對 `D:\geovisio_dev\docker-compose-new.yml` 與 `D:\MyProject\MaasPanoramax\docker-compose.yml` 的差異，**只列出差異，不要同步**。
2. 確認 `D:\geovisio_dev\pic_data` 的檔案數與總大小，作為升級前基準。
3. 確認 `panoramax/api:latest` 實際是哪個版本（`docker inspect` 看 image ID，並對照 Task 2 的版本）。

**預期：** 剩餘磁碟空間 ≥ 資料庫大小的 2 倍；`job_queue` 為 0 或很小。

## Task 4：確認前端實際版本

文件寫前端是 3.7.1，但 `D:\MyProject\MaasPanoramax\website-geovisio\package.json` 的 `version` 是 `3.1.7`，兩者不一致。

1. 在 `D:\MyProject\MaasPanoramax` 執行 `git status`、`git log --oneline -5`、`git branch -a`，回報是否有未提交的變更。
2. 在 `website-geovisio` 查 git tag 或 `CHANGELOG.md` 第一筆版本號。
3. 查 `docker-compose.yml` 中 `website` 的 image tag。

## Task 5：確認開發環境與基準測試

```powershell
cd D:\MyProject\GeovisioUpdate
git branch --show-current      # 必須是 upgrade/geovisio-2.15
git status --short             # 預期乾淨
.venv\Scripts\python.exe -m pip install pytest pytest-asyncio ruff
.venv\Scripts\python.exe -m pytest -q
.venv\Scripts\python.exe -m ruff check src tests
```

**注意：**
- `.venv` 目前沒有 pytest 與 ruff，要先安裝。
- 測試若有失敗，**只記錄，不要修**。分清楚是「缺套件／設定」還是「測試本身失敗」。
- `ruff check` 只記錄錯誤數量與類型，不要自動修正。
- 若 pytest 需要 `asyncio_mode` 設定才能跑，記錄所需設定，不要自己新增設定檔。

---

## 完成後請回報

請依下列格式，給 Peter 一份預檢報告：

| 項目 | 預期 | 實際 | 結果 |
|---|---|---|---|
| 執行機器 | 192.168.61.1 | ... | ✅/❌ |
| API 版本 | 2.9.0 | ... | ✅/❌ |
| 前端 tag | 3.7.1 | ... | ✅/❌ |
| 磁碟剩餘 | ≥ DB 大小 ×2 | ... | ✅/❌ |
| pictures / sequences 筆數 | 記錄基準 | ... | — |
| job_queue | ≈ 0 | ... | ✅/❌ |
| pytest | 全綠 | N passed / M failed | ✅/❌ |
| ruff | 記錄 | N 個錯誤 | — |
| 兩份 compose 差異 | 記錄 | ... | — |

另外必須明確回答：
1. 你在不在 61.1 上？P2 的 docker 指令由誰執行？
2. 前端實際 tag 是什麼？
3. 有哪些項目和計畫書假設不符？

**回報後停止，等 Peter 回覆「繼續」才可進入 P1。**
