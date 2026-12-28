# Docker 部署手冊（上傳 API）

> 這份手冊教你把「上傳 API 服務」裝起來並開始使用。不需要懂 Docker，照著做就可以。
> 適用版本：映像檔 `geovisio-uploader:V2.20.0-dev`（開發中，尚未打標籤）。
> 服務裝好之後怎麼操作，請看 [上傳API操作手冊](上傳API操作手冊.md)。

## 目錄

1. [這個服務是什麼](#1-這個服務是什麼)
2. [一個指令完成部署](#2-一個指令完成部署)
3. [設定檔 `.env` 怎麼改](#3-設定檔-env-怎麼改)
4. [資料夾怎麼放（volume）](#4-資料夾怎麼放volume)
5. [第一次使用的流程](#5-第一次使用的流程)
6. [中斷之後怎麼接續](#6-中斷之後怎麼接續)
7. [在測試機上部署（以 61.2 為例）](#7-在測試機上部署以-612-為例)
8. [出問題時怎麼辦](#8-出問題時怎麼辦)
9. [實測紀錄與已知限制](#9-實測紀錄與已知限制)

---

## 1. 這個服務是什麼

它是一個網頁服務，讓你在瀏覽器（Swagger 頁面）按幾下就能上傳街景照片，不必再開命令列執行 `python -m src.main`。

它能做的事：

1. 上傳與回填平面街景照片（交工 CSV、標準 JSONL 兩種格式）。
2. 上傳 360 全景照片，並事後補辨識框、修方位角、改公開或隱藏、逐張驗證。
3. 把 360 影片轉成可以上傳的全景照片（前處理，需要 `ffmpeg`，映像檔已經內建）。

使用時要先知道三件事：

1. **照片不透過網頁上傳**。你先把檔案放進主機上的一個資料夾，服務再從那裡讀取。
2. **所有「會寫入」的請求，一律先回 `202` 與一個 `job_id`**。真正的工作在背景進行，你再用 `job_id` 查進度。
3. **預設是「預演」（`dry_run: true`）**：只檢查、只列出計畫，不會寫入任何資料。要真的上傳，必須自己改成 `false`。

服務不需要一直開著，要上傳時才啟動，用完可以關掉。

## 2. 一個指令完成部署

所有跟容器有關的檔案都放在專案的 `docker/` 資料夾裡：`Dockerfile`、`docker-compose.yml`、部署腳本、`.env.example`，以及部署後產生的 `.env` 與 `data/`。這份文件只講怎麼用；腳本的細節看 [docker/README.md](../../docker/README.md)。

| 你的情況 | 怎麼做 |
|---|---|
| 這台機器已經有專案（用 git 下載過） | `cd docker` 之後執行 `./deploy.sh`（Windows PowerShell 用 `.\deploy.ps1`）。找不到映像檔時會自動建置，需要連外網，第一次約要幾分鐘 |
| 這台機器沒有專案，也不能連外網 | 在開發機執行 `bash docker/make-bundle.sh`，會產生 `dist/geovisio-uploader-bundle-<版本>.tar.gz`（約 280 MB）。複製到那台機器、解開，再執行 `./deploy.sh` |

`deploy.sh` 第一次執行會自動做這些事：

1. 載入或建置映像檔。
2. 建立資料夾。
3. 產生 `.env`，裡面有一組**隨機產生的金鑰**。
4. 啟動服務。
5. 自我檢查（健康、就緒、`ffmpeg`），最後印出網址。

之後可以重複執行，不會破壞已有的設定。

### 其他子指令

| 指令 | 作用 |
|---|---|
| `./deploy.sh status` | 看目前狀態與就緒檢查 |
| `./deploy.sh logs` | 看服務日誌（不含金鑰） |
| `./deploy.sh key` | 顯示服務金鑰 |
| `./deploy.sh rebuild` | 用目前的原始碼重新建置映像檔，並重建容器 |
| `./deploy.sh down` | 停止並移除容器（資料會保留） |
| `./deploy.sh purge` | 連同資料一起清除（會再問你確認） |

**更新程式碼之後要用 `rebuild`**。只執行一般的 `./deploy.sh` 不會重新建置映像檔，容器會一直是舊的程式碼。`rebuild` 只能在有專案的機器上用；用部署包的機器，請換成新的部署包。

### 部署好之後

1. 開瀏覽器，進入 `http://localhost:8000/docs`（埠號以 `.env` 的 `SERVICE_HOST_PORT` 為準，腳本結束時也會印出來）。
2. 按右上角的 **Authorize**，輸入金鑰（用 `./deploy.sh key` 查）。
3. 執行 `GET /ready`，確認 `ready` 是 `true`。瀏覽器網址列無法帶金鑰，所以不能直接開 `/ready` 的網址，一定要在 Swagger 裡按。

> **`.env` 裡有機密，不能放進映像檔，也不能提交到 git。** `.gitignore` 與 `docker/Dockerfile.dockerignore` 都已經排除它；Dockerfile 也只複製 `src/`、`config.toml`、`requirements.txt`。已實測，映像檔裡沒有 `.env`。

## 3. 設定檔 `.env` 怎麼改

`.env` 在 `docker/` 資料夾裡，是隱藏檔（`ls -a` 才看得到）。腳本**不會覆蓋**已經存在的 `.env`，所以可以放心自己改。

想先自己設定再部署：先執行 `cp .env.example .env`，填好 `SERVICE_API_KEY`（產生方式：`openssl rand -hex 24`），再執行 `./deploy.sh`。

常改的項目：

| 設定 | 說明 |
|---|---|
| `SERVICE_API_KEY` | 服務金鑰，請用一長串隨機字串。**沒有設定，服務會拒絕啟動** |
| `HOST_VOLUME_DIR` | 放資料的資料夾，路徑請用正斜線，例如 `F:/geovisio_volume`。沒設定就用 `docker/data` |
| `TMS_GEOVISIO_URL` | GeoVisio 的位址，正式環境是 `http://192.168.61.1:3000`（要認證的 api-gunicorn，不是 5000 埠） |
| `HOST_VIDEO_DIR` | 360 前處理要用的影片放在哪裡，必須是**固定磁碟**。沒設定就用資料資料夾裡的 `video/` |
| `SERVICE_HOST_PORT` | 網頁服務的埠號。預設 8000；被占用時，第一次部署會自動找一個空的 |
| `SERVICE_BIND_ADDRESS` | 預設只讓本機連線（`127.0.0.1`）。要開放給區網，必須明確設成 `0.0.0.0`，見[第 7 節](#7-在測試機上部署以-612-為例) |
| `DATABASE_URL`、`ENABLE_AUTH=true`、`GEOVISIO_API_TOKEN` | **預設不放**。第一次產生的 `.env` 沒有這三項，所以服務**沒有能力寫入正式環境**。要真的上傳或回填才加，加之前請先確認 |

## 4. 資料夾怎麼放（volume）

服務啟動時會自動建立它要寫入的資料夾。`input/`、`images/`、`video/` 是給你放檔案的，服務只會讀，不會改。

```
資料資料夾（HOST_VOLUME_DIR，預設是 docker/data）/
├── input/                    輸入檔（容器內唯讀）
│   ├── tms/                  交工 CSV（.csv）
│   ├── standard/             標準 JSONL（.jsonl、.json）
│   └── pano/                 360：records.jsonl、records_annotated.jsonl
├── images/                   照片（容器內唯讀）
│   ├── tms/                  {KeyName}.jpg，全部放在同一層
│   ├── standard/             {keyname}.jpg，全部放在同一層
│   └── pano/<批次>/          360 全景 JPG
├── video/                    360 前處理的原始影片（容器內唯讀，每個專案一個子資料夾）
├── state/jobs/<任務編號>/     任務的狀態、事件、日誌、處理結果
├── state/pano/               360 上傳的續傳狀態（位置固定，API 無法更改）
├── output/reports/           報告
├── output/prepare/<專案>/    360 前處理的輸出（凍結後可以直接當 360 上傳的批次）
└── logs/                     服務日誌、處理結果 CSV
```

放檔案的規則：

1. **每一批放一個子資料夾，輸入與照片用同一個名字**。例如 `input/standard/b1/` 與 `images/standard/b1/`，之後請求只要填 `"batch": "b1"`。
2. 也可以只放單一檔案，例如 `input/tms/b1.csv`。名稱帶不帶副檔名都行（`b2.csv` 和 `b2` 一樣）。
3. 照片放進來請用**搬移**，複製會占兩倍空間。

**影片不一定要放進資料資料夾。** 在 `docker/.env` 設 `HOST_VIDEO_DIR`，容器就會以唯讀方式掛載那個位置，不必複製幾十 GB。沒設定時，用資料資料夾裡的 `video/`。

> 為什麼影片資料夾叫 `video/`，不放在 `input/video/` 底下？因為 `input/` 本身是唯讀掛載，Docker 無法在唯讀的資料夾裡再建立掛載點，容器會啟動失敗。所以 `video/` 與 `input/` 並排。

## 5. 第一次使用的流程

1. 執行 `./deploy.sh`。第一次會自動建立 `.env` 與資料夾，之後只是重新啟動。
2. 開 `http://localhost:8000/docs`，右上角按 **Authorize** 輸入金鑰。
3. `POST /batches/validate` 預檢：確認副檔名正確、`keyname` 對得上照片、檔案沒有還在複製。
4. 送出上傳請求（`POST /standard/uploads`、`/tms/uploads` 或 `/pano/uploads`），**先用預設的 `dry_run: true`**。再用 `GET /jobs/{id}` 看結果裡的 `plan`：每個序列會新建、續傳還是略過，各有幾張。
5. 計畫沒問題，把同一個請求的 `dry_run` 改成 `false`，正式上傳。
6. 用 `GET /jobs/{id}` 看進度。想看細節，用 `.../events`（事件）與 `.../logs`（日誌）。
7. 用完執行 `./deploy.sh down`。狀態都存在資料夾裡，下次啟動後可以直接接續。

**360 的正式上傳還要多兩樣東西**：`confirm_target`（必須跟設定的網址一模一樣）與不是空白的 `title_prefix`。缺了會立刻回 `422 GUARD_REJECTED`，`details.guard` 會告訴你缺哪一項。**360 正式上傳會影響正式環境，執行前請先取得負責人同意。**

360 影片前處理的步驟，請看 [上傳API操作手冊](上傳API操作手冊.md) 的「教學八」。

## 6. 中斷之後怎麼接續

1. 上傳到一半停掉容器（`./deploy.sh down`、`docker compose stop`，或電腦關機），進行中和排隊中的任務會標成 `interrupted`（約 2 秒內完成）。
2. 重新啟動後，用 `POST /jobs/{id}/resume` 建立一個新任務接續。**已經上傳的不會重傳**：平面靠資料庫去重，360 靠狀態檔。
3. 任務資料夾不會自動清除。要整理時，直接在主機上刪掉 `state/jobs/` 底下某個任務的資料夾，服務最久 5 秒內就會發現。
4. `state/jobs/_index.json` 是任務列表的快取檔，讓服務重啟時不必讀完全部任務。**可以放心刪除**，下次啟動會重建（只是第一次會慢一點，任務累積到上千個時要數秒到十幾秒）。

## 7. 在測試機上部署（以 61.2 為例）

這一節是給「另外找一台機器（例如 `192.168.61.2`）部署一個測試用容器」的情況。**不會修改或停止那台機器上原有的程式、排程與容器**；只要容器名稱、專案名稱、埠與資料夾都和現有的分開就不會互相影響。

### 7.1 先看安全邊界

1. **第一次部署的 `.env` 不放 `DATABASE_URL` 與 `GEOVISIO_API_TOKEN`，也不設 `ENABLE_AUTH`。** 容器因此沒有能力寫入正式環境；預演、看圖、前處理、錯誤情境都可以測。
2. 金鑰要自己保管，**不要貼到對話或文件裡**。
3. 服務預設只讓本機連線。要從別台電腦連，優先用 SSH 通道（7.3）；沒辦法才開放區網（7.4）。
4. 前處理（`dry_run: false`）只會寫入 `output/prepare/`，不會連 GeoVisio；任何上傳與回填都不會被執行，除非你另外加上資料庫與 token。

### 7.2 事前確認

在要部署的機器上執行：

```bash
docker --version
docker compose version                               # 要有輸出（Compose v2）
docker ps -a --format '{{.Names}}\t{{.Ports}}'       # 看現有容器與占用的埠
```

| 檢查項目 | 需要的結果 |
|---|---|
| Docker Compose | v2。舊的 `docker-compose` 沒測過，請先確認 |
| 容器名稱 | 不能已經有叫 `geovisio-uploader` 的容器；有的話，在 `.env` 設 `SERVICE_CONTAINER_NAME` 換一個 |
| 埠 | 選一個沒被占用的；腳本第一次會自動找空的 |
| 剩餘空間 | 至少 15 GiB（前處理輸出約 6 GB；映像檔約 1.2 GB）。門檻可用 `SERVICE_PREPARE_MIN_FREE_GIB` 調整 |

然後照[第 2 節](#2-一個指令完成部署)部署。這台機器如果是 Windows，注意：

1. 使用 Docker Desktop（WSL2），路徑用正斜線，例如 `HOST_VOLUME_DIR=F:/geovisio_uploader_test`。
2. **影片所在的磁碟必須是 Windows 視為「固定」的磁碟**。抽取式磁碟（例如相機記憶卡 `H:`）掛進容器是空的。
3. Linux 主機上，容器會以你的使用者身分執行，`data/` 不需要另外改擁有者。如果看到 `Permission denied`，請把錯誤訊息貼出來，一起處理。

### 7.3 從別台電腦連：SSH 通道（建議）

在開發機執行（`<埠>` 是部署時印出的埠號）：

```bash
ssh -N -L <埠>:127.0.0.1:<埠> <使用者>@192.168.61.2
```

保持這個視窗開著，在開發機瀏覽器開 `http://127.0.0.1:<埠>/docs`，按 **Authorize** 輸入金鑰就可以用了。通道讓服務維持「只有本機看得到」，最安全。

### 7.4 沒辦法用 SSH 通道時：開放區網

目標機器如果是 Windows，通常沒有 SSH 伺服器，可以改成讓開發機直接連它的埠。**這樣區網裡任何人都連得到，只靠金鑰保護。請一定要限制來源 IP，測完立刻收回。**

在目標機器（`docker/` 資料夾）：

```powershell
Add-Content .env "SERVICE_BIND_ADDRESS=0.0.0.0"
.\deploy.ps1                                    # 會重建容器，並顯示一段警告
docker ps --format "{{.Names}}  {{.Ports}}"     # 應該看到 0.0.0.0:<埠>->8000/tcp
```

接著用**系統管理員**身分的 PowerShell，只允許開發機的 IP 連這個埠：

```powershell
New-NetFirewallRule -DisplayName "geovisio-uploader-test" -Direction Inbound -Protocol TCP -LocalPort <埠> -RemoteAddress <開發機 IP> -Action Allow
```

測完要收回，三件事一起做：

```powershell
Remove-NetFirewallRule -DisplayName "geovisio-uploader-test"
# 編輯 .env，刪掉 SERVICE_BIND_ADDRESS 那一行，再執行 .\deploy.ps1（回到只讓本機連線）
# 金鑰也建議換掉：刪掉 .env 再執行 .\deploy.ps1，會產生新的隨機金鑰
```

### 7.5 放測試資料

**平面預演**：放 20 到 50 張的小批次，不要放正式資料。

```
<資料資料夾>/input/standard/t1/records.jsonl
<資料資料夾>/images/standard/t1/<keyname>.jpg
```

**360 前處理**：每個專案一個子資料夾，放在 `video/` 底下。

```
<影片位置>/video/專案T/VID_xxx_00_001.insv     原始影片，依時間順序
<影片位置>/video/專案T/VID_xxx_00_002.insv
<影片位置>/video/專案T/xxx.mp4                 Studio 匯出的整段全景影片
```

1. **一支 `.mp4` 對應幾個 `.insv`，就全部放進同一個資料夾，並在請求裡依時間順序全部列出**。少列任何一個，影片長度對不上，前處理會在抽幀前停下。
2. 整段影片（約 1 小時、60 GB）也能跑，只是要等：容器內抽幀約每張 1 秒。第一次想先確認流程，可以用 1 到 2 分鐘的短片，或把 `interval_sec` 調大，張數會少很多。

### 7.6 測完收尾

1. 停止容器：`./deploy.sh down`（資料會保留）。
2. 想清得乾淨：`./deploy.sh purge`，再自己刪掉資料資料夾。
3. 如果開放過區網：收回防火牆規則、刪掉 `SERVICE_BIND_ADDRESS`、換掉金鑰。曾經放過 `GEOVISIO_API_TOKEN` 的，也一併換掉。

### 7.7 完成檢查清單

- [ ] 沒有容器名稱或埠的衝突。
- [ ] `./deploy.sh status` 顯示健康，`GET /ready` 是 `true`，`prepare_tools` 三項（`ffmpeg`、`ffprobe`、`exiftool`）都是 `true`。
- [ ] `.env` 裡**沒有** `DATABASE_URL`、`GEOVISIO_API_TOKEN`（第一次測試時）。
- [ ] Swagger 打得開，金鑰可以用。
- [ ] 測試用的小批次與短影片已放好（如果要測）。
- [ ] 測完收回了區網開放與防火牆規則。

## 8. 出問題時怎麼辦

| 現象 | 原因與處理 |
|---|---|
| 容器啟動後立刻結束 | 執行 `./deploy.sh logs` 看原因。最常見是 `SERVICE_API_KEY` 沒設定；手動建立 `.env` 時，也可能放錯位置（要和 `docker-compose.yml` 在同一個資料夾） |
| 說容器名稱已經被使用 | `.env` 的 `SERVICE_CONTAINER_NAME` 和現有容器衝突，換一個名字 |
| 8000 埠被占用 | 第一次部署會自動找空的埠。也可以在 `.env` 設 `SERVICE_HOST_PORT=其他埠`，再執行一次 |
| `GET /ready` 回 503 | 看 `checks` 哪一項是 `false`：`volume_mounted`（資料夾沒掛上，檢查 `HOST_VOLUME_DIR`）、`state_writable`（沒有寫入權限）、`exiftool`、`geovisio_url_set`（`.env` 缺 `TMS_GEOVISIO_URL`） |
| `401 UNAUTHORIZED` | 沒帶金鑰或金鑰不對 |
| `404 BATCH_NOT_FOUND` | 回應的 `details.available` 會列出現有的批次；確認檔案放在對的種類資料夾 |
| `409 AMBIGUOUS_NAME` | 同名同時有資料夾與檔案，改填完整檔名（例如 `dup.csv`） |
| `422 GUARD_REJECTED` | 360 護欄擋下，`details.guard` 指出是哪一項 |
| 預檢說 `FILES_CHANGING` | 檔案還在複製，等複製完再試 |
| 前處理時 `video/` 是空的 | 影片在抽取式磁碟（Docker 掛不進去），或沒放進 `HOST_VIDEO_DIR` |
| 看方向檢查圖，直接開網址顯示 401 | 正常。瀏覽器網址列帶不了金鑰，要在 Swagger 裡看 |
| 更新程式碼後，行為沒變 | 一般的 `./deploy.sh` 不會重新建置，改用 `./deploy.sh rebuild` |
| 想讓區網的同事使用 | 在 `.env` 加 `SERVICE_BIND_ADDRESS=0.0.0.0`，再執行 `./deploy.sh`（會顯示警告）。**開放後，區網內任何人都連得到，只靠金鑰保護**：請用防火牆限制來源 IP、金鑰要夠長，用完刪掉那一行再執行一次，就會改回來 |

## 9. 實測紀錄與已知限制

### 9.1 實測結果

以下是在 Windows 11 + Docker Desktop（WSL2，Linux 容器）上實際跑出來的數字。Linux 主機用同一套腳本，但**還沒有在真正的 Linux 主機上驗證**。

| 項目 | 結果 |
|---|---|
| 映像檔大小 | 約 1.2 GB（內含 `ffmpeg` 7.1）；`docker save` 後的壓縮檔約 280 MB |
| 容器內身分 | `uid=1000(app)`，不是 root；`exiftool 13.25`；時區 `Asia/Taipei` |
| 映像檔內容 | 沒有 `.env`、`data/`、`tests/`、`docs/` |
| 唯讀掛載 | `input/`、`images/`、`video/` 寫入會得到 `Read-only file system` |
| 可寫資料夾 | `state/`、`logs/`、`output/` 在 Windows 掛載的資料夾上都可以寫，主機端看得到 |
| 預檢速度 | Windows 掛載的資料夾，每次查詢檔案約 6 毫秒（原生磁碟約 0.13 毫秒）。已改成一次掃描整個資料夾，1000 張照片的預檢由 17.6 秒降到 3.4 秒 |
| 預演（1000 張） | 容器內端對端成功，只產生計畫，沒有任何寫入請求 |
| 中途停止 | `docker compose stop` 約 2 秒完成；任務標成 `interrupted`；重新啟動後 `resume` 正常 |
| 外洩掃描 | 資料夾裡的全部檔案、`/config` 回應、容器日誌都不含服務金鑰 |
| 影片掛載 | `HOST_VIDEO_DIR` 與預設的 `HOST_VOLUME_DIR/video` 都可以，唯讀 |
| 抽取式磁碟 | **無法掛載**（掛進去是空的）。視為固定的磁碟（`F:`、`E:`，即使是 USB 外接碟）可以 |

**360 整段影片實測（2026-12-28，3 個 `.insv` 加 1 支 `.mp4`，影片長約 1 小時，產生 2309 張）：**

| 步驟 | 耗時 |
|---|---|
| 讀取 `.insv` 的 GPS（約 61 GB） | 12 秒 |
| 抽幀 | 約 38 分鐘（容器內每張約 1 秒；在原生 Windows 上每張約 4.4 秒） |
| 寫入中繼資料並凍結 | 約 6 分鐘 |
| 輸出大小 | 約 5.7 GB |
| 正式上傳（每輪 100 張） | 每輪約 7.5 到 10 分鐘，每張約 4.5 秒；2309 張整批約 3 小時 |

單個 `ffmpeg` 在原生環境的記憶體尖峰約 2 GB；容器內的記憶體尖峰、以及讀取 `.insv` 時的記憶體用量，**尚未量測**。

### 9.2 已知限制

1. 第一版沒有 `speed_preset`（速度預設組合）；上傳速度用 `config.toml` 的值。
2. 掛載的資料夾讀取比原生磁碟慢；批次很大時，預檢仍需要時間。
3. 這個服務無法直接在 Windows 本機啟動（沒有 `/volume` 掛載點），是刻意設計的。開發測試請用 `create_app(check_mount=False)`。
4. Hawser／Discord 的容器監控不在這個 API 內，只有命令列的 `python -m src.main` 會啟動。
5. 前處理的影片必須放在固定磁碟上（見 9.1）。
6. Docker Desktop 預設分到主機一半的記憶體（32 GB 的機器是 16 GB），逐張抽幀已經足夠。
7. 還沒有在**另一台**全新的 Windows 機器上，完整地從頭部署一次。
