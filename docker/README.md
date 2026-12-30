# GeoVisio 上傳 API 部署（`docker/`）

這個資料夾放**所有容器相關的檔案**：`Dockerfile`、`docker-compose.yml`、部署腳本、`.env.example`，以及部署後產生的 `.env` 與 `data/`（都已被 `.gitignore` 排除）。專案根目錄不放任何容器檔案。

兩種用法，同一套腳本：

| 用法 | 做法 |
|---|---|
| 從 git 專案部署 | `cd docker && ./deploy.sh`（沒有映像檔時用 `Dockerfile` 建置，需要連外網，第一次約數分鐘） |
| 複製部署包到別台機器 | 在開發機執行 `docker/make-bundle.sh` 產生 `dist/geovisio-uploader-bundle-<版本>.tar.gz`，複製過去解開後 `./deploy.sh`（不需要原始碼、不需要外網） |


**三步完成：解開、執行、開 Swagger。** 這個資料夾自成一體，不需要專案原始碼、不需要連外網。

```bash
tar xzf geovisio-uploader-bundle-<版本>.tar.gz
cd geovisio-uploader-bundle-<版本>
./deploy.sh              # Windows：.\deploy.ps1
```

執行後它會告訴你網址與資料位置。金鑰用 `./deploy.sh key` 查看，填到 Swagger 右上角的 **Authorize**。

## 它自動做了什麼

1. 載入映像檔（`image/*.tar.gz`，約 1.2 GB，第一次需要一兩分鐘）。
2. 建立 `./data` 資料夾（`input`、`images`、`video`、`state`、`output`、`logs`）。
3. 建立 `.env`：**隨機金鑰**、不衝突的埠（預設 8000 起）、以你的使用者身分執行容器（`./data` 不需要 `chown`）。
4. 啟動容器並等到健康，然後自我檢查（健康、就緒、`ffmpeg`）。

可重複執行：已經建立的東西會沿用。

## `.env` 在哪裡

在**這個資料夾**（與 `deploy.sh` 同一層），檔名開頭是點，預設是隱藏檔（`ls -a`；Windows 檔案總管要開啟「顯示隱藏的項目」）。

1. 第一次執行 `./deploy.sh` 時自動產生；解開部署包時**還沒有**。
2. 想先自己改再部署：`cp .env.example .env`，填 `SERVICE_API_KEY`（`openssl rand -hex 24`）與其他設定，再執行 `./deploy.sh`。
3. 改完 `.env` 後再執行一次 `./deploy.sh` 才會套用；腳本不會覆蓋已經存在的 `.env`。

## 預設是安全的

第一次的 `.env` **沒有資料庫連線與 GeoVisio token**，容器沒有能力寫入正式環境：可以預演、看圖、做前處理、測試錯誤情境，但上傳與回填的真正寫入會被拒絕。要具備寫入能力，必須由你自己在 `.env` 加上 `DATABASE_URL`、`ENABLE_AUTH=true`、`GEOVISIO_API_TOKEN`，並先確認。

服務預設只讓本機連線（`127.0.0.1`）。從別台電腦，請用 SSH 通道連，不需要開放埠：

```bash
ssh -N -L 8000:127.0.0.1:8000 <使用者>@<這台機器的 IP>      # 埠以 .env 的 SERVICE_HOST_PORT 為準
```

沒辦法用 SSH 通道（例如那台機器是 Windows）時，才開放區網：在 `.env` 明確加 `SERVICE_BIND_ADDRESS=0.0.0.0`，再執行 `./deploy.sh`（會顯示警告）。**開放後，區網內任何人都連得到，只靠金鑰保護**，請用防火牆限制來源 IP，用完刪掉那一行再執行一次。完整步驟（含防火牆規則與收尾）見專案的 `docs/guides/Docker部署手冊.md` 第 7 節。

## 放檔案

| 要做的事 | 放哪裡 |
|---|---|
| 交工 CSV 上傳 | `data/input/tms/<批次>/` 與 `data/images/tms/<批次>/` |
| 標準 JSONL 上傳 | `data/input/standard/<批次>/` 與 `data/images/standard/<批次>/` |
| 360 上傳 | `data/input/pano/<批次>/` 與 `data/images/pano/<批次>/` |
| 360 影片前處理 | `data/video/<專案>/`（`.insv`、`.mp4`、選用 `.gpx`）；影片在別的磁碟時在 `.env` 設 `HOST_VIDEO_DIR` |

影片必須在**固定磁碟**上（相機記憶卡、隨身碟在 Windows 上掛不進容器）。操作說明見專案的 `docs/guides/上傳API操作手冊.md`（每一支 API 的真實輸出見 `docs/guides/上傳API範例教學.md`），或直接看 Swagger 頁面的說明。

## 指令

| 指令 | 作用 |
|---|---|
| `./deploy.sh` | 建立並啟動（預設） |
| `./deploy.sh rebuild` | 用目前的原始碼重新建置映像檔並重建容器。**`git pull` 之後要用這個**：映像檔已存在時一般的 `./deploy.sh` 不會重新建置（只能在專案內用，部署包請換新的部署包） |
| `./deploy.sh status` | 狀態與就緒檢查 |
| `./deploy.sh logs` | 最近 100 行日誌（不含金鑰） |
| `./deploy.sh key` | 顯示服務金鑰 |
| `./deploy.sh down` | 停止並移除容器（資料保留在 `./data`） |
| `./deploy.sh purge` | 刪除容器、映像檔與 `./data`（要輸入 `yes`） |

## 疑難排解

| 現象 | 處理 |
|---|---|
| 說找不到 docker／連不上 Docker | 安裝並啟動 Docker；Linux 的使用者要有權限（加入 `docker` 群組，或用 `sudo`） |
| 說已經有另一個同名容器 | 在 `.env` 加 `SERVICE_CONTAINER_NAME=其他名稱` 再執行 |
| 埠被占用 | 預設會自動往後找空的埠；也可以在 `.env` 改 `SERVICE_HOST_PORT` 後重新執行 |
| 就緒檢查未通過 | `./deploy.sh status` 看哪一項是 `false`；`./deploy.sh logs` 看日誌 |
| 前處理的 `video/` 是空的 | 影片在抽取式磁碟，或沒放進 `data/video/<專案>/` 或 `HOST_VIDEO_DIR` |
| Windows 說無法執行腳本 | `powershell -ExecutionPolicy Bypass -File .\deploy.ps1` |

## 升級

拿到新的部署包後，解開到新資料夾，把舊資料夾的 `data` 與 `.env` 複製過來，再執行 `./deploy.sh`。映像檔版本只看部署包裡的 `VERSION` 檔，`.env` 不用改。先對舊資料夾執行 `./deploy.sh down`（同一時間只能有一個容器用同一個名稱）。
