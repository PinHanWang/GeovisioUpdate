# GeoVisio 2.16.0 升級 P1b：隔離測試環境與升級演練（交付 Gemini 執行）

**專案：** MaasPanoramax（`D:\MyProject\MaasPanoramax`，部署設定）＋ GeovisioUpdate（上傳引擎，用於測試上傳）

**前置條件：** P0、P1 已完成，且 Peter 已回覆「繼續」。

**背景：** 正式機 `192.168.61.1` 有 4,811 個序列、452,080 張照片，**資料不可遺失**。前端實際上是 2025-07-01 的上游 website 3.1.7 加上 TMS patch，與 GeoVisio 2.16.0 的相容性從未驗證。Peter 決定先在**同一台機器上建隔離測試環境**，用正式資料的副本完整演練一次升級，再動正式機。

**這份文件的目標：**
1. 建一組和正式環境完全隔離的測試堆疊（獨立專案名稱、port、資料庫、照片目錄）。
2. 用正式資料庫的副本，先在 2.9.0 重現現況，再演練升級到 2.16.0，**實測遷移耗時、備份耗時、回滾耗時**。
3. 驗證前端 3.1.7（含 TMS patch）在 2.16.0 後端下能否正常運作。
4. 驗證**現行的 GeovisioUpdate（legacy 流程）能否上傳到 2.16.0**。若不行，P2 不能先做。
5. 讓 P3 的開發與整合測試有 2.16.0 可打，**不必碰正式機**。

## 全域限制

- 分支：`MaasPanoramax` 從 `master` 開 `upgrade/geovisio-2.15`；`GeovisioUpdate` 用 `upgrade/geovisio-2.15`。**絕不 push、絕不 merge 到 `main`（GeovisioUpdate）或 `master`（MaasPanoramax）。**
- **Gemini 不在 61.1 上**（P0 實測在 `192.168.61.4`）。凡是 docker、檔案複製、`D:\` 路徑的操作，都由 Peter 在 61.1 執行；你負責寫檔、整理精確指令、解讀 Peter 貼回的輸出，以及從你的機器對測試 port 做 HTTP 檢查。
- **對正式 `geovisio_dev` 專案只能做唯讀操作**（`SELECT`、`pg_dump`、`docker ps`、`docker inspect`）。**絕不 `stop`／`restart`／`rm` 任何 `geovisio_dev-*` 容器。**
- 同一台機器還跑著 road-inspection、label-studio、incident、geoserver、hawser 等專案，**一律不碰**。禁止 `docker system prune`、`docker image prune`、`docker volume prune`。
- 所有 compose 指令一律寫成 `docker compose -f docker-compose.test.yml -p geovisio_test <指令> <明確服務名稱>`，**絕不省略 `-f` 與 `-p`，絕不執行不帶服務名稱的 `up -d`**。
- 不要貼出或寫進報告：正式環境的任何密碼、金鑰、`.env` 內容。測試環境一律用測試專用的假密碼。
- 回應、注釋、commit 說明一律繁體中文。Commit 前讀 `~/.gitmessage`，首行 ≤ 50 字元。
- 任何和文件描述不符的狀況，**停下來回報，不要自己決定。**

## 隔離的關鍵風險（必讀）

正式環境的 compose 有幾個設定，**直接複製會讓測試環境和正式環境共用資料**：

| 風險 | 正式環境的寫法 | 測試環境必須 |
|---|---|---|
| 固定 volume 名稱 | `postgres_data: name: geovisio_postgres_data_v16_dev` | 改成 `geovisio_test_postgres_data`。**若沿用原名，測試的 PostgreSQL 會掛上正式資料庫的資料目錄，兩個 postgres 同時寫同一份資料，會毀掉正式資料。** |
| 照片目錄 | bind mount `/host_mnt/d/geovisio_dev/pic_data` | 改成 `/host_mnt/d/geovisio_test/pic_data`（空目錄）。不可掛正式照片目錄，哪怕唯讀 |
| 專案名稱 | 由資料夾名推得 `geovisio_dev` | 檔案頂層加 `name: geovisio_test`，指令也一律帶 `-p geovisio_test` |
| host port | 5000／3000／5001／5446／8183 | 測試用 15000／13000／15001／15446／18183，另加仿正式 Nginx 的 15080。**不得出現任何正式 port** |
| 資料庫密碼 | 正式密碼 | 測試專用假密碼 `gvstestpwd` |
| `FLASK_SECRET_KEY` | 正式值（明文在 compose） | 測試用 `${TEST_FLASK_SECRET_KEY}`，由 Peter 在 `D:\geovisio_test\.env` 填入，**值與正式相同**，這樣資料庫副本內既有的 API token 才驗得過。**Gemini 不得知道、不得寫入任何檔案或報告** |
| `build:` | 共用區塊有 `build:` | **測試檔不得有 `build:`**，以免映像缺失時自行建置舊原始碼 |
| GeovisioUpdate 的 `.env` | 指向正式 URL 與正式資料庫 | **不要修改 `.env`**。測試時用 PowerShell 臨時環境變數覆蓋，並先確認印出的設定（見 Task 6） |

**GeovisioUpdate 實際上傳的目標是正式的 `api-gunicorn`（host port 3000），不是 5000 的 ssl-api。** 正式的 `api-gunicorn` 設了 `API_FORCE_AUTH_ON_UPLOAD: True` 與 OIDC，所以上傳要帶 token。測試環境必須走同一條認證路徑，才能驗證「2.16.0 之後現有 token 是否仍有效」。因此：

- **測試環境包含測試用 Keycloak（`auth`，port 18183）**，`api-gunicorn` 保留 OAuth 與強制上傳認證。
- **測試環境刻意不包含：** `role-initializer`、`background-worker`。
- **登入網頁流程（瀏覽器 OIDC 跳轉）不測**：Peter 確認目前沒有人使用登入，未來才可能加入。報告要把它列為已知缺口，未來啟用登入時要另外測。
- 圖片處理沿用正式環境現況：由 `api-gunicorn` 單執行緒處理（`PICTURE_PROCESS_THREADS_LIMIT: 1`）。

## 已知事實

| 項目 | 值 |
|---|---|
| 運行中的 api 映像 | `sha256:bbe12de153cd786ba6ed36f6b161d99bcee71db23c8921d26a05cd5ee2ace826`（= `panoramax/api:latest`，約 16 個月前） |
| 資料庫映像 | `postgis/postgis:16-3.4`，正式庫 1,940 MB |
| 前端映像 | `tms-panoramax-website:geovisio-3.7.1`（建於 2026-10-12，由 repo 的 fork 建置；實際版本 3.1.7）。**測試環境直接重用此映像，不重新建置** |
| 前端 `VITE_API_URL` | 容器啟動時由 `docker-entrypoint.sh` 以 `sed` 替換，**不必重建映像**即可指向測試 API |
| 前端 base path | 建置時固定 `/Geovisio/`；正式 Nginx 以「砍掉前綴整段轉發」轉到容器根路徑。**測試也必須透過仿正式的 Nginx 存取**，直接打 `:15001/` 會因資源路徑帶 `/Geovisio/` 而壞掉 |
| 正式機 D 槽剩餘 | 約 2.05 TB |
| 正式 `job_queue` | 0 |
| GeovisioUpdate 上傳目標 | 正式的 `api-gunicorn`（host port 3000），帶 token；對應測試環境的 `:13000` |
| 正式 Nginx 設定 | 由網管管理，Peter 無法取得 location 區塊；測試用推測設定，真實 Nginx 只能在 P2 之後用正式網址驗證 |
| 登入 | 目前無人使用，未來可能加入 |

---

## 目標版本（2026-10-22 更新）

Docker Hub 上 `panoramax/api` 的最新正式版是 **2.16.0**（2026-10-01），`latest` 標籤現在指向它；2.15.1 發布於 2026-07-16。Peter 的需求是「更新到最新官方支援的版本」，所以**目標版本改為 2.16.0，2.15.1 作為備案**。

- 本文件與後續文件中出現的「2.15.1」，在演練時一律讀作「**目標版本**」，預設 2.16.0。
- 從 2.9.0 到 2.16.0 跨了 7 個次要版本（2.10 ~ 2.16），遷移與行為變更比原先評估的多，Task 7 的 breaking change 研究範圍擴大為 2.10 ~ 2.16.0。
- 遷移腳本是累積的，對 2.16.0 的演練結果同時涵蓋 2.15.1 的遷移路徑。若 2.16.0 演練出問題，再以回滾快照改試 2.15.1。
- 最終採用哪個版本，由 Peter 看演練報告後決定。
- 正式環境的 compose 現在用 `panoramax/api:${GEOVISIO_IMAGE_TAG:-latest}`。**`latest` 已經不是 2.9.0 了**，任何人在正式機重新 `pull` 或重建，都會拿到 2.16.0。升級前一律鎖定明確標籤。

---

## 執行順序調整（2026-10-22，因目前沒有尚未上傳的測試資料）

測試資料庫是正式庫的副本，已上傳過的序列會被去重跳過，所以 Task 6／Task 9 的上傳測試必須用**尚未上傳到正式環境的新序列**。Peter 預計 1～2 天後才有。為了不空等，順序調整如下：

**第一階段（現在，不需要新資料）：**
1. Task 7（快照、拉取 2.16.0、breaking change 研究）。
2. Task 8（升級演練並計時。這是 P2 維護視窗最重要的數字）。
3. Task 9 的「後端」與「前端基本檢查」（版本、筆數、直連查詢、地圖載入、搜尋）。**跳過所有需要上傳的項目。** 舊資料的縮圖與大圖會 404，屬預期。
4. Task 10（回滾到 2.9.0 並驗證）。**測試環境停在 2.9.0。**
5. 第一階段結束時**先回報中間結果**（遷移耗時、回滾耗時、驗證表、breaking change 表），讓 Peter 能先評估維護視窗，再繼續。

**第二階段（新資料到位後，需要 ≥ 2 個各 ≤ 20 張的全新小序列，並有對應 CSV）：**
1. Task 6（在 2.9.0 上傳 1 個序列，建立基準；有 2 個可用時用 2 個）。
2. 再次升級到 2.16.0（重跑 Task 8 的升級指令，不必重新計時）。
3. Task 9 補做：新序列的縮圖／大圖／semantics／heading 顯示、**另一個全新序列**用現行引擎上傳到 2.16.0、現有 token 是否仍有效。

Task 11 的最終報告在兩階段都完成後撰寫。

**上傳在哪裡執行：** 照片與 CSV 在 `192.168.61.2`（原本的上傳機器），由 Peter 在 61.2 執行；Gemini 提供指令並解讀輸出。覆蓋環境變數的方式與 Task 6 相同，且一律要先跑 `python -m src.config.settings` 做安全檢查。

**61.2 上跑的是哪一版程式？** 請 Peter 在 61.2 執行 `git branch --show-current` 與 `git log -1 --oneline` 並回報。Go／No-Go 要回答的是「**今天正式在用的上傳程式**，在伺服器升級後還能不能用」，所以 Task 9 的 legacy 迴歸測試要**至少用 61.2 現行的程式碼測一次**；`upgrade/geovisio-2.15` 分支的程式碼在時間允許時再各測一次，其餘留給 P3。若 61.2 的版本較舊，設定項目可能與本文件不同（例如 `DOCKER_CONTAINER_NAME`），以該機器 `python -m src.config.settings` 的輸出為準。

**不要用 API 刪除測試庫中的既有序列再重傳同一份資料。** 2.9.0 的刪除可能是非同步的，而測試環境沒有 worker，刪除可能一直停在待處理；一旦 port 打錯（`15000` 打成 `5000`）就會刪到正式資料。

---

## Task 1：建立 `test-env/`（Gemini 寫檔，不碰任何伺服器）

**檔案（`D:\MyProject\MaasPanoramax\test-env\`，全部新增）：**
- `docker-compose.test.yml`
- `nginx.test.conf`
- `.env.test.example`（只含 `VITE_TILES=`、`TEST_FLASK_SECRET_KEY=`、`GEOVISIO_TEST_IMAGE_TAG=` 三個空白變數，不放實際值）
- `README.md`（給 Peter 的操作說明，內容見下）

並在 `.gitignore` 加入 `test-env/.env`。

**`docker-compose.test.yml` 規格（以 `docker-compose.yml` 為藍本，但要逐條對照上面的風險表）：**
1. 頂層 `name: geovisio_test`。
2. 共用區塊 image 為 `panoramax/api:${GEOVISIO_TEST_IMAGE_TAG:-2.9.0-backup}`，**無 `build:`**。
3. 服務只有：`db-pg-geovisio`、`migrations`、`api`、`api-gunicorn`、`auth`、`website`、`nginx`。
4. `db-pg-geovisio`：`postgis/postgis:16-3.4`，`POSTGRES_USER: gvs`、`POSTGRES_DB: geovisio`、`POSTGRES_PASSWORD: gvstestpwd`，`15446:5432`，volume 名稱 `geovisio_test_postgres_data`。
5. `migrations`：`command: db-upgrade`，`restart: "no"`，`DB_URL` 用測試密碼。
6. `api`：`command: ssl-api`，`15000:5000`，`PICTURE_PROCESS_THREADS_LIMIT: 0`，`APPLICATION_ROOT: /GeovisioBackend`，記憶體上限 2G。
7. `api-gunicorn`：**這是 GeovisioUpdate 實際上傳的目標。** 沿用正式的 gunicorn 參數、`PICTURE_PROCESS_THREADS_LIMIT: 1`、`PICTURE_PROCESS_DERIVATES_STRATEGY: PREPROCESS`、`APPLICATION_ROOT: /GeovisioBackend`、`API_FORCE_AUTH_ON_UPLOAD: True`、`OAUTH_PROVIDER: oidc`、`OAUTH_CLIENT_ID`，`13000:5000`，對測試 `auth` 的 `depends_on`（healthy）與 `extra_hosts`；`OAUTH_OIDC_URL: http://192.168.61.1:18183/realms/geovisio`；`OAUTH_CLIENT_SECRET` 用測試假值；`FLASK_SECRET_KEY: ${TEST_FLASK_SECRET_KEY}`（只能是變數參照，**檔案內不得有實際值**）；記憶體上限 2G。
8. `website`：`image: tms-panoramax-website:geovisio-3.7.1`，**不要 `build:`**，`VITE_API_URL: http://192.168.61.1:15080/GeovisioBackend`，`VITE_TILES: ${VITE_TILES}`，host port 15001:3000（僅供排錯）。
9. `nginx`：`nginx:alpine`，`15080:80`，唯讀掛載 `nginx.test.conf`，加入與 website／api-gunicorn 相同的網路。
10. `pic_data` volume：bind 到 `/host_mnt/d/geovisio_test/pic_data`。
11. 網路與 volume 名稱不得與正式環境相同。
12. `auth`（測試用 Keycloak）：`quay.io/keycloak/keycloak:20.0.1`，`command: start-dev --import-realm`，`KC_HTTP_PORT: 18183`，`18183:18183`，`KEYCLOAK_ADMIN_PASSWORD` 與 `GEOVISIO_CLIENT_SECRET` 用測試假值，`GEOVISIO_BASE_URL`／`KEYCLOAK_FRONTEND_URL` 指向測試 port，唯讀掛載 `./keycloak-realm.json`（見 Task 2，由 Peter 從正式機複製過來），healthcheck 比照正式但 port 改 18183。**不得沿用 `8183`，也不得沿用正式的任何密碼。**

**`nginx.test.conf` 規格：**
- `location /Geovisio/ { proxy_pass http://website:3000/; }`（結尾 `/` 砍掉前綴，**不得有 `sub_filter`**）。
- `location /api/ { proxy_pass http://api-gunicorn:5000/api/; }`（**保留 `/api/` 路徑，不可砍前綴**），同樣加 `client_max_body_size 100m`、`proxy_read_timeout 300s` 與標頭。**正式環境的實際行為（2026-10-22 唯讀查證公開網址）：** `https://www.maas.tw/GeovisioBackend/api` 回傳的連結（`xyz`、`xyz-style`、`item-preview` 等）是 `https://www.maas.tw/api/...`，**沒有 `/GeovisioBackend` 前綴**，而且 `https://www.maas.tw/api/map/10/856/445.mvt` 在網域根路徑回 200。所以外層 Nginx 在根路徑也有 `/api/` 的轉發，這點 `MaasPanoramax/README.md` 沒有記載。地圖元件與前端會直接照這些連結抓圖磚、縮圖與大圖。 沒有這個 location，地圖圖磚、縮圖與大圖都會 404（第一階段 Peter 在瀏覽器看到地圖與照片出不來，就是這個原因，不是 2.9.0 或 2.16.0 的問題）。
- `location /GeovisioBackend/ { proxy_pass http://api-gunicorn:5000/; }`，`client_max_body_size 100m`、`proxy_read_timeout 300s`。
- 兩個 location 都加 `proxy_set_header Host $http_host;`、`X-Forwarded-Proto $scheme;`、`X-Forwarded-For $remote_addr;`。
- 檔案開頭註明：**這是推測的設定**。正式 Nginx 由網管管理，Peter 無法取得，標頭與逾時可能和正式不同。**真實 Nginx 的行為只能在 P2 之後用正式網址驗證**；日後若網管提供，再回頭修正這份檔案。

**`README.md`** 要包含：目錄配置（`D:\geovisio_test\`）、所有指令範本（帶 `-f`、`-p`）、port 對照表、**拆除指令與其安全檢查**（見 Task 11）。

**驗證（Gemini 的機器上）：**
- 有 docker：`docker compose -f docker-compose.test.yml -p geovisio_test config`，並用 `config --volumes` 確認 volume 名稱都以 `geovisio_test` 開頭。
- 沒有 docker：用 Python `yaml` 解析並寫一段檢查，確認：沒有 `geovisio_dev`、`geovisio_postgres_data_v16_dev`、`build:`（`website` 也不得有），且 host port 只出現 15000／13000／15001／15446／18183／15080（用完整數字比對，`13000` 不算 `3000`、`18183` 不算 `8183`）。
- `git diff` 只有 `test-env/` 與 `.gitignore`。

**Commit（在 MaasPanoramax，分支 `upgrade/geovisio-2.15`）：** `build(test): 新增隔離測試環境設定`

### 🚦 Gate A：檔案寫好後停止

把 `docker-compose.test.yml` 逐條對照風險表的結果列給 Peter（volume 名稱、port、bind 路徑、有無 `build:`、有無 `geovisio_dev`）。**等 Peter 回覆「可以複製到 61.1」才進 Task 2。**

---

## Task 2：61.1 前置檢查與配置（Peter 執行）

```powershell
# 1. 測試 port 必須全部沒人佔用（輸出應為空）
Get-NetTCPConnection -LocalPort 15000,13000,15001,15446,18183,15080 -ErrorAction SilentlyContinue

# 2. 記憶體：可用實體記憶體建議 >= 8 GB
Get-CimInstance Win32_OperatingSystem | Select-Object @{n='FreeGB';e={[math]::Round($_.FreePhysicalMemory/1MB,1)}}

# 3. 建立目錄
New-Item -ItemType Directory -Force D:\geovisio_test\pic_data | Out-Null
New-Item -ItemType Directory -Force D:\geovisio_backup\test | Out-Null
```

接著把 `test-env\` 內的 `docker-compose.test.yml`、`nginx.test.conf` 複製到 `D:\geovisio_test\`，**並再複製** `D:\geovisio_dev\keycloak-realm.json` 到 `D:\geovisio_test\`（唯讀來源，不要改正式檔）。

建立 `D:\geovisio_test\.env`，內容三行，**都不要貼給 Gemini**：
```
VITE_TILES=<和正式 .env 相同的值>
TEST_FLASK_SECRET_KEY=<與正式 api-gunicorn 的 FLASK_SECRET_KEY 相同的值>
GEOVISIO_TEST_IMAGE_TAG=2.9.0-backup
```
`TEST_FLASK_SECRET_KEY` 必須與正式相同，資料庫副本內既有的 API token 才驗得過。

**已確認的答覆（Peter，2026-10-22）：**
1. GeovisioUpdate 的 `TMS_GEOVISIO_URL` 指向 `api-gunicorn`，測試環境對應 `:13000`。
2. 正式 Nginx 由網管管理，Peter 無法取得 location 區塊，測試用推測設定。
3. 登入網頁流程目前無人使用，未來才可能加入。

任何一項檢查不通過（port 被佔、記憶體不足）就**停下來回報**。

## Task 3：取得正式資料庫副本（正式機唯讀，Peter 執行）

> [!CAUTION]
> 這一步會讀正式資料庫，約 1.9 GB。`pg_dump` 使用一致性快照、不會鎖住寫入，但會增加磁碟與 CPU 負載。**請 Peter 選在使用者少的時段。**

### 🚦 Gate B：Peter 確認「現在是離峰、可以做」才執行

```powershell
# 鎖定舊映像（冪等，不影響運行中的容器）
docker tag bbe12de153cd panoramax/api:2.9.0-backup
docker image inspect panoramax/api:2.9.0-backup --format "{{.Id}}"    # 應為 sha256:bbe12de153cd786b...

# 取得資料庫副本，並計時
Measure-Command {
  docker exec geovisio_dev-db-pg-geovisio-1 pg_dump -U gvs -d geovisio -F c -f /tmp/for_test.dump
  docker cp geovisio_dev-db-pg-geovisio-1:/tmp/for_test.dump D:\geovisio_backup\test\for_test.dump
}
docker exec geovisio_dev-db-pg-geovisio-1 rm /tmp/for_test.dump
Get-Item D:\geovisio_backup\test\for_test.dump | Select-Object Length

# 記錄這一刻正式庫的筆數（用來和測試庫比對）
docker exec geovisio_dev-db-pg-geovisio-1 psql -U gvs -d geovisio -c "SELECT (SELECT count(*) FROM pictures) p, (SELECT count(*) FROM sequences) s, (SELECT count(*) FROM job_queue) q;"
```

記錄：dump 耗時、檔案大小、筆數。

## Task 4：還原到測試資料庫（Peter 執行，Gemini 解讀）

```powershell
cd D:\geovisio_test
# 只啟動測試資料庫
docker compose -f docker-compose.test.yml -p geovisio_test up -d --no-build db-pg-geovisio
docker compose -f docker-compose.test.yml -p geovisio_test ps db-pg-geovisio     # 等到 healthy

# 還原（計時）
docker cp D:\geovisio_backup\test\for_test.dump geovisio_test-db-pg-geovisio-1:/tmp/for_test.dump
Measure-Command {
  docker exec geovisio_test-db-pg-geovisio-1 pg_restore -U gvs -d geovisio --no-owner /tmp/for_test.dump
}
docker exec geovisio_test-db-pg-geovisio-1 psql -U gvs -d geovisio -c "SELECT (SELECT count(*) FROM pictures) p, (SELECT count(*) FROM sequences) s, (SELECT count(*) FROM job_queue) q;"
```

- `pg_restore` 在全新資料庫上可能印出少量 `already exists` 之類訊息（extension）。**把錯誤行數與內容貼給 Gemini 判讀**，不要自己用 `--exit-on-error` 重跑。
- 驗證：測試庫筆數必須等於 Task 3 記錄的正式庫筆數。不等就停下來回報。
- **容器名稱必須是 `geovisio_test-...`。** 若看到 `geovisio_dev-...`，立刻停止並回報。

## Task 5：以 2.9.0 起測試堆疊，建立基準

```powershell
cd D:\geovisio_test
docker compose -f docker-compose.test.yml -p geovisio_test up -d --no-build --no-deps migrations
# auth 必須先起來並 healthy（約 60 秒），api-gunicorn 才能啟動；--no-deps 不會自動處理依賴順序
docker compose -f docker-compose.test.yml -p geovisio_test up -d --no-build --no-deps auth
docker compose -f docker-compose.test.yml -p geovisio_test ps auth
docker compose -f docker-compose.test.yml -p geovisio_test up -d --no-build --no-deps api api-gunicorn website nginx
docker ps --filter "name=geovisio_test" --format "table {{.Names}}\t{{.Image}}\t{{.Status}}"
```

Gemini 從自己的機器驗證（唯讀）：

| 項目 | 方法 | 預期 |
|---|---|---|
| 版本 | `GET http://192.168.61.1:15000/api/configuration` | `version` = 2.9.0 |
| gunicorn 認證設定 | `GET http://192.168.61.1:13000/api/configuration` | 記錄 `auth` 區塊（預期與正式 gunicorn 一致：認證已啟用）。`version` = 2.9.0 |
| 筆數 | 與 Task 3 記錄比對 | 一致 |
| 前端入口 | `GET http://192.168.61.1:15080/Geovisio/` | 200，HTML 內資源路徑帶 `/Geovisio/` |
| 後端經 Nginx | `GET http://192.168.61.1:15080/GeovisioBackend/api` | 200 |
| 資源路徑 | 抓前端 HTML 內的 JS，確認可取得 | 200 |

**預期現象：** 還原的舊資料列對應的照片檔不存在（測試的 `pic_data` 是空的），所以舊照片的縮圖與大圖會 404。地圖點位（由資料庫產生的向量圖磚）仍會顯示。這是設計如此，不是 bug。

## Task 6：用 GeovisioUpdate 上傳 2 個小序列（2.9.0 基準，使用現行 legacy 流程）

目的：讓測試環境有真實照片可看，並取得 2.9.0 上現行引擎的基準行為。

> [!CAUTION]
> GeovisioUpdate 的 `.env` 指向正式環境。**不得修改 `.env`，不得在未確認的情況下執行。**

**步驟：**
1. （已由 Gemini 確認）`src/config/settings.py` 以 `load_dotenv()` 載入、不覆蓋已存在的環境變數；`get_csv_files()` 以 `CSV_FOLDER_PATH` 優先於 `CSV_FILE_PATH`。所以**覆蓋時一律設定非空值，不可移除變數**。原本的檢查：先讀 `src/config/settings.py`，確認 `.env` 載入方式（`load_dotenv` 是否 `override=False`），確認**已存在的環境變數會優先於 `.env`**。若不是，停下來回報，不要執行。
2. 請 Peter 挑選 2 個小序列（各 ≤ 20 張，有對應 CSV）。
   **必須是尚未上傳到正式環境的資料。** 測試資料庫是正式庫的副本，已上傳過的 KeyName 會被去重跳過，程式會判定「已完成」而什麼都不傳，測試就沒有意義。
   **資料格式（Peter 確認）：** 測試資料符合交工案 TMS CSV 上傳格式，並以 **MOTORCYCLE** 處理程序進行（序列分割閾值 300 秒／20 公尺）。
   **機車的 20 公尺距離閾值很小，只有 ≤ 20 張的資料也可能被切成多個序列。** 上傳前先用 `GPSDataPreprocessor`（或 dry-run）確認每個 CSV 分出幾個 `group_id`，並向 Peter 說明預期的序列數；上傳後的序列數必須與此一致。Task 9 的「中斷續傳產生重複序列」檢查，也以這個預期序列數為準。
   若手上沒有尚未上傳的資料：由 Gemini 提出合成方案（複製少量照片到暫存資料夾，改 KeyName 與檔案內容使 MD5 不同，避免被 KeyName 與 MD5 去重擋下），**先經 Peter 同意再做**。Task 9 的 legacy 迴歸測試同樣需要一組全新資料。
3. 在 PowerShell 設定臨時環境變數（只在當前視窗有效）：
   ```powershell
   $env:TMS_GEOVISIO_URL = "http://192.168.61.1:13000"      # api-gunicorn，與正式上傳目標同類
   $env:ENABLE_AUTH      = "true"
   $env:GEOVISIO_API_TOKEN = "<Peter 自行貼上現有 token；不要貼給 Gemini>"
   $env:DATABASE_URL     = "postgres://gvs:gvstestpwd@192.168.61.1:15446/geovisio"
   $env:CSV_FOLDER_PATH  = "<只放這 2 個小序列 CSV 的獨立暫存資料夾>"   # 必須非空。移除或清空變數會讓 python-dotenv 把 .env 的值載入進來
   $env:IMAGE_BASE_PATH  = "<測試照片根目錄>"                         # 同上，必須非空
   $env:DOCKER_CONTAINER_NAME = "geovisio_test-api-gunicorn-1"       # 避免 Docker 監控去輪詢正式的 geovisio_dev-api-1
   $env:VEHICLE_TYPE     = "MOTORCYCLE"                              # 測試資料依機車處理程序（序列分割閾值 300 秒／20 公尺），不依賴 .env 的值
   ```
4. **安全檢查（不通過不得執行）：** `.venv\Scripts\python.exe -m src.config.settings`，輸出中的 API URL 必須是 `:13000`、資料庫必須是 `:15446`。**只要看到 `:3000`、`:5000`、`:5001`、`:5446` 任何一個（冒號後的完整數字相同才算，`:13000` 不算 `:3000`），立刻停止並回報。** 若設定輸出會顯示 token，請 Peter 遮蔽後再貼。
5. 確認 `USE_UPLOAD_SET_API` 尚不存在或為 `false`（現階段是 legacy 流程）。
6. 執行 `.venv\Scripts\python.exe -m src.main`。
7. 驗證：照片數、semantics、annotations、heading；從 `http://192.168.61.1:15080/Geovisio/` 能看到這 2 個序列且縮圖與大圖正常。
8. 記錄上傳耗時與 HTTP 請求次數（用於 P3 的效能比較）。
9. **中斷續傳基準實驗（2.9.0）：** 用另一個全新序列（若只有一組新資料，改用序列 A 的另一個 CSV 區段），上傳到一半手動中斷（Ctrl+C），再重跑一次。重跑後查詢測試庫：該序列的照片是否全在**同一個** Collection？是否另外產生了標題相同的新 Collection？記錄結果。這是 Task 9 同一實驗在升級後的對照基準。實驗前先用預處理確認這組資料預期會分成幾個序列（機車 20 公尺閾值）。

## Task 7：演練升級準備（Peter 執行，Gemini 研究）

1. **先建演練前快照（供回滾演練用）：**
   ```powershell
   docker exec geovisio_test-db-pg-geovisio-1 pg_dump -U gvs -d geovisio -F c -f /tmp/test_pre_2_15_1.dump
   docker cp geovisio_test-db-pg-geovisio-1:/tmp/test_pre_2_15_1.dump D:\geovisio_backup\test\test_pre_2_15_1.dump
   ```
2. **拉取目標版本映像並驗證**（2.16.0 與備案 2.15.1 都拉；對正式環境無影響）：
   ```powershell
   docker pull panoramax/api:2.16.0
   docker pull panoramax/api:2.15.1
   docker image inspect panoramax/api:2.16.0 --format "{{.Id}} {{.Created}} {{.RepoDigests}}"
   docker image inspect panoramax/api:2.15.1 --format "{{.Id}} {{.Created}} {{.RepoDigests}}"
   ```
   `RepoDigests` 必須有值、`Created` 是近期日期。否則停下來回報。
3. **Gemini 查閱 GeoVisio 2.10 ~ 2.16.0 的 release notes／CHANGELOG（官方 GitLab `panoramax/server/api`）**，逐版列出與本專案有關的變更：
   - 新增必填環境變數？
   - `FLASK_SECRET_KEY`／token 機制是否變動？
   - `POST /api/collections` 對 `keywords`、`description` 的處理。
   - migration 是否全為新增型？有無刪欄位、改型別、長時間鎖表？
   - `duplicate_checker.py` 直連的表（`pictures`、`sequences`、`sequences_pictures`、`pictures_semantics`、`annotations`、`annotations_semantics`、`sequences_semantics`、`job_queue`）有無改名或改欄位？
   - 官方對前端 website 與 API 版本相容性的說明。
   **若發現不可逆或預料外的 breaking change，停止並回報。** 這份結果會被 P2 沿用，不必重做。

## Task 8：執行升級演練並計時（Peter 執行，測試環境）

```powershell
cd D:\geovisio_test
# 1. 把測試堆疊的映像標籤改成 2.16.0（改 D:\geovisio_test\.env，加一行；不要改 compose）
#    GEOVISIO_TEST_IMAGE_TAG=2.16.0
docker compose -f docker-compose.test.yml -p geovisio_test config | Select-String "image:"     # api 相關必須全是目標版本（預設 2.16.0）

# 2. 只停測試的 api 與 gunicorn
docker compose -f docker-compose.test.yml -p geovisio_test stop api api-gunicorn

# 3. 執行遷移並計時 —— 這是整個演練最重要的數字
Measure-Command { docker compose -f docker-compose.test.yml -p geovisio_test up --no-build --no-deps migrations }
docker compose -f docker-compose.test.yml -p geovisio_test ps -a migrations          # Exit 0
docker compose -f docker-compose.test.yml -p geovisio_test logs migrations

# 4. 啟動
docker compose -f docker-compose.test.yml -p geovisio_test up -d --no-build --no-deps api api-gunicorn

# api-gunicorn 被重建後 IP 可能改變，而 Nginx 啟動時只解析一次上游位址，不重啟會回 502
docker compose -f docker-compose.test.yml -p geovisio_test restart nginx
```

**遷移失敗時：** 不要重試，保留日誌，直接進 Task 10 回滾演練並回報。遷移失敗本身就是有價值的演練結果。

## Task 9：2.16.0 驗證矩陣

**後端（Gemini 從自己的機器檢查）：**

| 項目 | 方法 | 預期 |
|---|---|---|
| 版本 | `GET :13000/api/configuration` | 目標版本（預設 2.16.0） |
| 筆數 | 測試庫 `pictures`、`sequences` | 與升級前一致（含 Task 6 新上傳的） |
| 搜尋 | `GET :15000/api/search?limit=1` | 正常 STAC |
| 集合分頁 | `GET :15000/api/collections?limit=5` 與 `rel=next` | 正常，格式與 2.9.0 比較有無變化 |
| Job 統計 | `GET :15000/api/jobs/stats` | 可回傳，記錄欄位名稱 |
| 規格 | 下載 `:15000/api/docs/specs.json` 存到 `docs/api-specs/geovisio-2.16.0-specs.json` | 供 P3 Task 1 使用 |
| 直連查詢 | 對 `duplicate_checker.py` 用到的每張表，在測試庫執行該模組的唯讀 SQL | 全部成功、欄位無缺 |
| API 連結格式 | `GET :15080/GeovisioBackend/api` 的 `xyz`、`xyz-style`、`item-preview` | 與升級前（2.9.0）的格式相同（`http://192.168.61.1:15080/api/...`，無前綴），且照連結實際抓一張圖磚回 200。**2.16.0 若改變連結格式，正式機的地圖會壞，這是阻擋性發現** |
| **可見度分布** | 測試庫：`SELECT visibility, count(*) FROM pictures GROUP BY 1`、`sequences` 同樣查；**不登入**（匿名）`GET /api/collections` 取得總數 | 既有照片與序列遷移後對匿名使用者仍可見，`sequences` 總數 4,811。若遷移把它們誤設成僅擁有者可見，沒登入的使用者將看不到任何資料，這是阻擋性發現 |
| **前端補充檢查（Peter 瀏覽器）** | 搜尋地名；直接用網址開某個序列；新資料上傳後，照片檢視器是否顯示、前進後退箭頭是否切換 | 都正常。第一階段的短流程已確認底圖、網格、縮放、點選軌跡、Console 與 Network 正常 |
| 容器 | `docker ps -a --filter "name=geovisio_test"` | 全部正常，沒有多出 worker |
| 日誌 | `api`、`api-gunicorn` 日誌 | 無持續性錯誤 |

> [!WARNING]
> 第一階段 Gemini 對 8 張表的唯讀 SQL 是在**已回滾的 2.9.0** 測試庫上跑的，**不能證明 2.16.0 的 schema 相容**。第二階段重新升級後，必須在 2.16.0 上重跑，並記錄 `pictures`、`sequences` 的欄位清單與新增欄位（`visibility`、`upload_set_id` 等）。

> [!WARNING]
> **靜態檔案回 200 不等於前端可用。** 第一階段 Gemini 只用 HTTP 檢查就回報「地圖載入正常」，但 Peter 用瀏覽器看到地圖與照片都出不來。前端驗證必須由人用瀏覽器看，並開 F12 的 Network 頁籤，記錄所有失敗的請求網址與狀態碼。

**前端（透過 `http://192.168.61.1:15080/Geovisio/`，需要人工目視；Gemini 沒有瀏覽器時，列成清單請 Peter 複查並回報，不要自己假設正常）：**
- 瀏覽器開發者工具 Console 無 JS 錯誤、Network 無 4xx/5xx（記錄所有失敗請求的網址與狀態）。
- 首頁地圖載入、縮放、底圖切換。
- 地圖點位可點，進入照片檢視。
- Task 6 上傳的 2 個序列：縮圖、大圖、序列播放、照片中繼資料面板（含 heading、semantics、annotations）。
- 搜尋功能。
- 直接以網址開啟某個序列、某張照片。
- **未涵蓋：** 登入網頁流程、使用者個人頁、上傳頁。Peter 已確認目前無人使用登入，未來才可能加入，報告列為已知缺口。

**現行引擎對 2.16.0 的相容性（最重要，決定 P2 能否先做）：**
- 重複 Task 6，用**同一份現行 legacy 引擎**再上傳 1 個 ≤ 20 張的新序列到 `:13000`（2.16.0，帶同一個 token、`ENABLE_AUTH=true`）。
- **現有 token 在 2.16.0 是否仍有效：** 上傳是否被 401 拒絕？同時記錄 2.16.0 是否有 `POST /api/users/me/tokens`（官方可直接產生 token，可取代容器內 `_generate_jwt_token()`）。**token 失效是阻擋性發現。**
- **靜態審查發現的三個風險**（61.2 現行版本推測是 `main` 的 `e72b865`，2026-08-24，Peter 說是「昨天改動之前」；hash 待 Peter 確認）。以下都要**實測**，不要只憑推論下結論：
  1. 舊版 `create_collection` 送 `title`、`description`、`license`、`keywords`、`extent`；2.16.0 公開規格的 `POST /api/collections` 只收 `title` 與 `id`。確認多餘欄位是**被忽略**還是**被拒絕（400）**。若被拒絕，今天的正式上傳程式在升級後完全無法使用，**P2 不可先做**。
  2. **舊版續傳比對可能在 2.9.0 就一直沒生效。** `main` 的 `find_collection_by_sequence` **只比對 `keywords`**（不是 title），但內網 2.9.0 的規格裡 `POST /api/collections` 只收 `title`，且整份規格沒有出現 `keywords` 這個字，所以 GET 回應很可能不含 `keywords`。（Gemini 的原始碼審查認為「一直是靠 title 比對成功」，與 `main` 的程式碼不符，以實測為準。）佐證：測試庫（正式庫副本）4,811 個序列中，有 776 個標題重複、多出 784 個序列（約 16%）。**這不是證據**：同一天不同車次可能產生相同的標題（標題只含專案名、日期、序列編號）。要用**對照實驗**判定，且 2.9.0 與目標版本各做一次：上傳到一半手動中斷，再重跑，檢查是否另建了新的 Collection（同一段路出現兩個序列）。這種情況上傳不會失敗，但會悄悄產生重複序列，比失敗更危險。若 2.9.0 基準就會重複，代表這是**既有的問題**，不是升級造成的；若只有目標版本才重複，才是升級造成的回歸。
  3. 舊版 `get_all_collections` 只打一次 `GET /api/collections`，預設只回 100 筆；正式環境有 4,811 個序列，所以這個限制在 2.9.0 就存在，不是升級造成的。只需記錄，並在報告中註明分支版本已由 P1 修正。
  - **靜態證據（已用 `docs/api-specs/` 的 2.9.0 與 2.16.0 規格比對）：** 沒有任何路徑或方法被移除；舊上傳程式用到的 `POST /api/collections`、`POST .../items`（multipart）、兩個 `GET`、`PATCH .../items/{id}`、`PATCH .../collections/{id}`，請求欄位都是舊版的**超集**（只新增選填的 `id`、`pitch`、`roll`、`yaw`、`visibility`）；兩版規格裡都完全沒有 `keywords`；`main` 完全沒有用到 annotations 與 semantics 端點。所以**契約層面推論相容**。Task 9 要驗證的是運行時行為：多餘的 JSON 欄位（`description`、`license`、`keywords`、`extent`）是否仍被靜默忽略、現有 token 是否有效、multipart 上傳是否正常。
- 記錄：是否成功、HTTP 錯誤、`keywords` 被忽略的影響、semantics／annotations 是否正確寫入、heading 是否正確。
- **若 legacy 上傳在 2.16.0 失敗或結果錯誤：這是阻擋性發現。** 在報告最上方明確標示「P2 不可先做，必須先完成 P3」。

## Task 10：回滾演練並計時（Peter 執行，測試環境）

```powershell
cd D:\geovisio_test
docker compose -f docker-compose.test.yml -p geovisio_test stop api api-gunicorn

# ⚠️ 不可用 pg_restore --clean（新版新增的外鍵約束會擋住 DROP，資料被二次追加，pictures 翻倍）；
# 也不可用 DROP SCHEMA public CASCADE（PostGIS 函式相依，會 cache lookup failed）。
# 第一階段演練實測可行的方式：強制刪除並重建資料庫，再還原（約 24 秒）。
docker exec geovisio_test-db-pg-geovisio-1 psql -U gvs -d postgres -c "DROP DATABASE IF EXISTS geovisio WITH (FORCE);"
docker exec geovisio_test-db-pg-geovisio-1 psql -U gvs -d postgres -c "CREATE DATABASE geovisio OWNER gvs;"
@'
CREATE EXTENSION IF NOT EXISTS postgis;
CREATE EXTENSION IF NOT EXISTS "uuid-ossp";
'@ | docker exec -i geovisio_test-db-pg-geovisio-1 psql -U gvs -d geovisio
Measure-Command {
  docker exec geovisio_test-db-pg-geovisio-1 pg_restore -U gvs -d geovisio --no-owner /tmp/test_pre_2_15_1.dump
}
# 若容器內 /tmp 的 dump 已不存在，先用 docker cp 從 D:\geovisio_backup\test\ 複製回去

# 把 D:\geovisio_test\.env 的 GEOVISIO_TEST_IMAGE_TAG 改回 2.9.0-backup
docker compose -f docker-compose.test.yml -p geovisio_test up -d --no-build --no-deps api api-gunicorn

# api-gunicorn 被重建後 IP 可能改變，而 Nginx 啟動時只解析一次上游位址，不重啟會回 502
docker compose -f docker-compose.test.yml -p geovisio_test restart nginx
```

重跑 Task 5 的驗證表：版本回到 2.9.0、筆數與 Task 7 快照一致、前端可用。記錄回滾總耗時。**這驗證了正式機回滾程序真的可行。**

## Task 11：報告與收尾

**檔案：** `D:\MyProject\GeovisioUpdate\docs\TEST_ENV_REHEARSAL_2_15.md`（新增）

內容必須包含：
1. **實測數據表**：dump 耗時與大小、restore 耗時、**遷移耗時**、回滾耗時、各階段筆數。
2. **P2 維護視窗建議**：依實測數據估算（備份 + 遷移 + 驗證 + 緩衝），並說明估算依據。
3. Task 7 的 breaking change 表。
4. Task 9 的完整驗證結果（後端、前端、legacy 引擎相容性）；需人工目視而尚未確認的項目要標「待確認」。
5. 前端 3.1.7 與 2.16.0 的相容性結論（相容／有問題／部分有問題＋具體現象）。
6. 測試環境未涵蓋的範圍：登入網頁流程（目前無人使用，未來才可能加入）、上傳頁、`background-worker`、真實 Nginx 設定差異（網管管理，無法取得，只能在 P2 後用正式網址驗證）。
7. **P2 的 Go／No-Go 建議與理由。**

**Commit（在 GeovisioUpdate）：** `docs(upgrade): 記錄隔離測試環境升級演練結果`

**測試環境保留不拆除。** P3 的整合測試會用到它（升級到 2.16.0 的狀態）。拆除由 Peter 另行決定，指令如下，**Gemini 不得代為執行**：
```powershell
cd D:\geovisio_test
docker compose -f docker-compose.test.yml -p geovisio_test config --volumes      # 必須全部以 geovisio_test 開頭，否則不得繼續
docker compose -f docker-compose.test.yml -p geovisio_test down -v
```

---

## 完成後請回報

請給 Peter 一份總結，包含：

1. Gate A 的對照表（隔離檢查）。
2. Task 11 報告中的實測數據表與 Go／No-Go 建議。
3. 兩個 repo 的 commit hash 與首行。
4. **阻擋性發現**（若有）：遷移失敗、legacy 上傳在 2.16.0 失敗、前端嚴重不相容。
5. 需要 Peter 人工目視確認的項目清單。
6. 任何和文件描述不符、你停下來沒處理的地方。

**回報後停止，等 Peter 回覆「繼續」才能進入 P2（正式機升級）或 P3（引擎適配，可先對測試環境進行）。**
