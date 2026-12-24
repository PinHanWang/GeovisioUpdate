# Docker 部署手冊（上傳 API）

> 適用：上傳 API（`src/service`），映像檔 `geovisio-uploader:V2.20.0-dev（開發中，尚未打標籤；V2.19.0 是前處理 API 之前的建置）`。設計見 [上傳API服務設計](../plans/2026-12-23-上傳API服務設計.md)。
> 環境：Windows 11＋Docker Desktop（WSL2 後端，Linux 容器）。容器**不常駐**，需要上傳時才啟動。

## 1. 它是什麼

一個 FastAPI 服務，用 Swagger 網頁操作上傳，取代在命令列執行 `python -m src.main`。

- 平面上傳與回填（交工、標準兩種輸入）、360 上傳與後補、360 逐張驗證，360 影片前處理（影片轉照片，需要 `ffmpeg`），共 31 個端點。
- **所有寫入請求一律回傳 `202` 與 `job_id`**；`dry_run` 預設 `true`（只預覽，不寫入）。
- 檔案不經由 API 上傳：把檔案放進主機的 volume 資料夾，API 只收批次名稱或路徑。

## 2. 每台機器的部署清單

1. 安裝 Docker Desktop（WSL2 後端）。
2. 取得映像檔：建置機執行 `docker save -o geovisio-uploader-V2.20.0-dev.tar geovisio-uploader:V2.20.0-dev`（約 120 MB），搬到目標機器後 `docker load -i geovisio-uploader-V2.20.0-dev.tar`。
3. 建立主機 volume 資料夾（建議放在 F 槽，例如 `F:\geovisio_volume`）。
4. 複製 `docker-compose.yml` 與 `.env.example` 到同一個資料夾，把 `.env.example` 改名為 `.env`，填入：
   - `SERVICE_API_KEY`：自訂一組長的隨機字串。**未設定服務拒絕啟動。**
   - `HOST_VOLUME_DIR`：第 3 步的資料夾，**用正斜線**，例如 `F:/geovisio_volume`。
   - `TMS_GEOVISIO_URL`：`http://192.168.61.1:3000`（強制認證的 api-gunicorn，不是 5000）。
   - `DATABASE_URL`：`postgresql://…@192.168.61.1:5446/geovisio`（去重與回填需要）。
   - `ENABLE_AUTH=true` 與 `GEOVISIO_API_TOKEN`（正式機需要認證）。
5. 確認這台機器連得到 `192.168.61.1:3000` 與 `:5446`。
6. **（要做 360 影片前處理才需要）** 影片放在 `HOST_VOLUME_DIR/video/<專案>/`，或在 `.env` 設 `HOST_VIDEO_DIR` 指向別的固定磁碟（底下放專案資料夾）。**抽取式磁碟（相機記憶卡、部分外接碟）Docker 無法掛載**，掛進去是空的；先複製到固定磁碟。見第 3 節。
7. `docker compose up -d --wait`，再開 `http://localhost:8000/docs`，按 **Authorize** 輸入金鑰後呼叫 `GET /ready` 檢查（瀏覽器網址列無法帶金鑰標頭，所以不能直接開 `/ready`）。

> **`.env` 含正式環境機密，絕不放進映像檔、不提交到 git。** `.dockerignore` 已排除。

## 3. Volume 結構與放檔

啟動時服務會自動建立可寫的資料夾；`input/`、`images/` 由你放檔案。

```
HOST_VOLUME_DIR/
├── input/                    輸入檔（容器內唯讀）
│   ├── tms/                  交工 CSV（.csv）
│   ├── standard/             標準 JSONL（.jsonl、.json）
│   └── pano/                 360：records.jsonl、records_annotated.jsonl
├── video/                    360 前處理的原始影片與 .insv（容器內唯讀；每個專案一個子資料夾）
├── images/                   影像（容器內唯讀）
│   ├── tms/                  {KeyName}.jpg 放同一層
│   ├── standard/             {keyname}.jpg 放同一層
│   └── pano/<批次>/          360 全景 JPG
├── state/jobs/<任務ID>/      任務狀態、事件、日誌、處理結果
├── state/pano/               360 續傳狀態（位置固定，API 不能指定）
├── output/reports/
├── output/prepare/<專案>/    360 前處理的輸出（可寫；凍結後可直接當 360 上傳的批次）
└── logs/                     服務日誌、處理結果 CSV
```

**每一批一個子資料夾，輸入與影像同名**（例如 `input/standard/b1/` 與 `images/standard/b1/`），之後 API 只要填 `"batch": "b1"`。也可以只放單一檔案 `input/tms/b1.csv`。名稱可以帶副檔名（`b2.csv` 與 `b2` 一樣）。

影像放進 volume 要複製或搬移；**建議搬移**（複製佔雙倍空間）。

**影片（360 前處理）不必放進 volume**：在 `.env` 設 `HOST_VIDEO_DIR`，容器以**唯讀**掛載它（`/volume/video`），不複製幾十 GB。沒設定時用 `HOST_VOLUME_DIR/video`。

> **為什麼不是 `input/video`：** `input/` 本身是唯讀掛載，Docker 無法在唯讀的上層建立巢狀掛載點，容器會啟動失敗（`mkdirat ... read-only file system`）。所以 `video/` 與 `input/` 平行。

## 4. 使用流程

1. `docker compose up -d --wait`
2. 開 `http://localhost:8000/docs`，右上角 **Authorize** 輸入 `SERVICE_API_KEY`。
3. `POST /batches/validate` 預檢（副檔名、keyname 與影像是否對得上、檔案是否還在複製）。
4. `POST /standard/uploads`（或 `/tms/uploads`、`/pano/uploads`）：**先用預設的 `dry_run: true`**，看 `GET /jobs/{id}` 的 `result.plan`（每個序列會新建、續傳或略過、各幾張）。
5. 確認無誤後，同樣的請求改 `dry_run: false` 正式上傳。
6. 輪詢 `GET /jobs/{id}`（`progress`）、`GET /jobs/{id}/events`、`GET /jobs/{id}/logs`。
7. 用完 `docker compose down`。狀態都在 volume，下次啟動可直接 `POST /jobs/{id}/resume`。

360 正式上傳（`dry_run: false`）需要 `confirm_target`（須與設定的網址完全相同）與非空的 `title_prefix`，不通過會立刻回傳 `422 GUARD_REJECTED`，`details.guard` 指出哪一道護欄。**360 的正式上傳會影響正式環境，執行前須先取得負責人同意。**

360 影片前處理（`POST /pano/prepare`）的流程見 [上傳API操作手冊](上傳API操作手冊.md) 教學八：預演 → 開始（抽幀，整段約 1.5 小時）→ 看方向檢查圖 → 確認 → 凍結 → 用同一個專案名稱上傳。

## 5. 中斷與接續

- 上傳中途 `docker compose stop`（或電腦關機）：進行中與排隊的任務會標成 `interrupted`（約 2 秒內完成）。
- 重新啟動後 `POST /jobs/{id}/resume` 建立新任務接續，**已上傳的不會重傳**（平面靠資料庫去重；360 靠狀態檔）。
- 任務資料夾不會自動清除，需要時在主機端手動整理 `state/jobs/`：直接刪掉某個任務的資料夾即可，服務最久 5 秒內就會看到。
- `state/jobs/_index.json` 是任務列表的索引快取，讓重新啟動不必讀全部任務檔（任務累積到上千個時，沒有它的第一次啟動要數秒到十幾秒）。**可以安全刪除**，下次啟動會重建（只是第一次要讀全部）。

## 6. 疑難排解

| 現象 | 原因與處理 |
|---|---|
| 容器啟動後立刻結束 | `docker compose logs`：通常是 `SERVICE_API_KEY` 未設定，或 `HOST_VOLUME_DIR` 沒設（compose 會提示） |
| `GET /ready` 回 503 | 看 `checks` 哪一項是 `false`：`volume_mounted`（volume 沒掛上）、`state_writable`（寫入權限）、`exiftool`、`geovisio_url_set` |
| 回應 `401 UNAUTHORIZED` | 缺少或錯誤的 `X-API-Key` |
| `404 BATCH_NOT_FOUND` | 回應的 `details.available` 列出現有批次名稱；確認檔案放在對的種類資料夾 |
| `409 AMBIGUOUS_NAME` | 同名同時有資料夾與檔案；改填完整檔名（`dup.csv`）或路徑 |
| `422 GUARD_REJECTED` | 360 護欄擋下；`details.guard` 指出是哪一道，訊息說明缺什麼 |
| 預檢說 `FILES_CHANGING` | 檔案還在複製，等複製完再試 |
| 8000 埠被占用 | `.env` 設 `SERVICE_HOST_PORT=其他埠` |
| 想開放區網存取 | 預設只發布到 `127.0.0.1`；必須明確修改 `docker-compose.yml` 的 `ports`，並確認金鑰夠強 |

## 7. 2026-12-23 實測紀錄（Docker Desktop 29.9、Windows 11、WSL2）

| 項目 | 結果 |
|---|---|
| 映像檔 | 572 MB；`docker save` 後 tar 120 MB；`save` → 移除映像檔 → `load` → `up` 正常 |
| 容器內身分 | `uid=1000(app)`，非 root；`exiftool 13.25`；時區 `Asia/Taipei` |
| 映像檔內容 | 沒有 `.env`、`data/`、`tests/`、`docs/` |
| 巢狀唯讀掛載 | 可行。`input/`、`images/` 無法寫入（`Read-only file system`）；主機端會自動建出空資料夾 |
| 非 root 寫入 Windows 掛載資料夾 | 可行。`state/`、`logs/`、`output/` 都可寫，主機端看得到 |
| 啟動檢查 | `/volume` 是掛載點；`/ready` 全項通過 |
| 讀取速度 | Windows 掛載資料夾每次 `stat` 約 6 毫秒（原生磁碟約 0.13 毫秒）。已改用單次 `scandir`：1000 張影像預檢 17.6 秒 → 3.4 秒（含 3 秒穩定檢查）、批次列表 6.4 秒 → 0.08 秒 |
| 預演（1000 張） | 容器內端對端成功，產出計畫 `create`、1000 張、零寫入請求 |
| 中途停止 | `docker compose stop` 2 秒完成；任務寫成 `interrupted`；重啟後 `resume` 建立新任務；`cancel` 正常 |
| Linux 測試 | 容器內 192 個測試通過，含 Windows 上略過的符號連結與區分大小寫測試 |
| 機密外洩掃描 | volume 全部檔案、`/config` 回應、容器日誌都不含服務金鑰 |
| 另一台 Windows 機器完整跑一次 | **尚未做**（需要實機） |

### 2026-12-24 補充實測（360 前處理）

| 項目 | 結果 |
|---|---|
| 映像檔大小 | 加裝 `ffmpeg` 後 **572 MB → 1.2 GB**（`ffmpeg` 7.1.6） |
| 影片掛載 | `HOST_VIDEO_DIR` 與預設的 `HOST_VOLUME_DIR/video` 兩種都實測可行：唯讀（寫入回 `Read-only file system`）、`app` 身分、`output/prepare` 可寫 |
| **巢狀掛載在 `input/` 之下** | **失敗**（`/volume/input` 是唯讀掛載，引擎無法建立掛載點）。所以影片掛在 `/volume/video` |
| **抽取式磁碟** | **無法掛載**：Windows 視為抽取式的磁碟（例如 `H:`），掛進容器是空資料夾；視為固定的（例如 `F:`、`E:`，即使是 USB 外接碟）可以 |
| 單張抽幀（原生，7680×3840 HEVC、影片在 USB 外接碟） | 平均 4.36 秒（3.2～6.0 秒）；整段 1276 張約 93 分鐘 |
| 單個 `ffmpeg` 記憶體尖峰（原生） | 約 2.0 GB |
| **容器內的抽幀耗時與記憶體** | **尚未實測**（需要影片在固定磁碟上）；上線前請用短片量一次，並與上面的原生數字比較 |
| `telemetry`（讀 30 GB 以上的 `.insv`）的記憶體與耗時 | **尚未實測** |

## 8. 已知限制

1. 第一版不提供 `speed_preset`；上傳速度用 `config.toml` 的值。
2. 掛載資料夾上的影像讀取比原生磁碟慢；批次很大時，預檢仍需要時間。
3. 這個服務在 Windows 本機（沒有 `/volume` 掛載點）無法直接啟動，是刻意的；開發測試用 `create_app(check_mount=False)`。
4. Hawser／Discord 容器監控不在 API 內（只有 CLI 的 `python -m src.main` 會啟動）。
5. 360 前處理：影片必須在 Windows 視為「固定」的磁碟上（見第 7 節）；抽幀逐張約 4.4 秒（原生），整段約 1.5 小時，容器內的速度尚未實測。
6. 前處理的 Docker Desktop 資源：單個 `ffmpeg` 約 2 GB；預設分到主機記憶體的一半（32 GB 的機器是 16 GB）已足夠逐張抽幀，`telemetry` 的記憶體用量尚未實測。
