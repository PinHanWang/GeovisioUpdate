# 上傳 API 範例教學：跟著一組真實資料，走完每一支 API

> 這份教學用**一組真正的 360 影片**，把上傳 API 從頭到尾實際跑過一遍，並記錄每一支 API 的**請求**與**真實輸出**。你可以照著做，也可以拿自己的輸出來對照。
> 輸出是 2026-12-28 在 61.2 測試容器上取得的結果；太長的清單與日誌已經節錄，標示「略」。
> 想先搞懂觀念，請看 [上傳API操作手冊](上傳API操作手冊.md)（含錯誤碼與 31 支 API 速查）；服務還沒裝好，請看 [Docker部署手冊](Docker部署手冊.md)。

## 這份教學怎麼用

| 步驟 | 做什麼 | 會不會寫入 |
|---|---|---|
| 第 1 到 2 步 | 確認服務狀態、看有哪些資料 | 不會（只讀） |
| 第 3 步 | 360 前處理：把影片變成全景照片 | 只寫 `output/prepare/`，不會連線 GeoVisio |
| 第 4 步 | 查任務、取消與接續 | 不會 |
| 第 5 到 7 步 | 360 上傳與其他操作的**預演**、平面上傳、護欄 | 不會（預演不寫入） |
| 第 8 步 | **真正上傳**到正式環境，並逐張驗證 | **會**，請先取得負責人同意 |

## 範例資料

| 項目 | 內容 |
|---|---|
| 專案名稱 | `測試專案2` |
| 原始影片 | 3 個 `.insv`（`VID_20250527_094651_00_001.insv`、`_002`、`_003`）加 1 支 Studio 匯出的整段 `.mp4`（`20250527_094651_001_003.mp4`，約 57 GB，長 3621.7 秒） |
| 放在哪裡 | 61.2 的 `F:\geovisio_volume\video\測試專案2\` |
| 抽幀間隔 | 1 秒，共 2309 張 |
| 實際耗時 | 抽幀約 38 分鐘（容器內每張約 1 秒）、寫入中繼資料約 6 分鐘、上傳約 3 小時 |
| 這一組的任務 | 前處理 `job_20261228T024248Z_62abe213`、確認方向 `job_20261228T033150Z_2f3b2423`、上傳預演 `job_20261228T033905Z_edd85531` |
| 最後在正式環境的序列 | `7de08435-1661-4bd3-9b03-7332ad09a4d3`，標題 `__test_360_前處理測試二` |

## 怎麼呼叫

三種方式，選一種：

1. **Swagger（最簡單）**：瀏覽器開 `http://<主機>:<埠>/docs`，按右上角 **Authorize** 貼上金鑰，每一支 API 都有 **Try it out** 按鈕。
2. **curl**：`curl -s -H "X-API-Key: <金鑰>" "http://<主機>:<埠>/api/v1/ready"`。在 Windows 上，網址或內容有中文時，Git Bash 或 PowerShell 的 `curl` 容易把中文弄壞（會回 404，訊息是亂碼），請改用 Swagger 或 Python。
3. **Python**：

```python
import json, urllib.request
BASE = "http://192.168.61.2:8070/api/v1"
def call(method, path, body=None, key="<金鑰>"):
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    req = urllib.request.Request(BASE + path, data=data, method=method,
                                 headers={"X-API-Key": key, "Content-Type": "application/json; charset=utf-8"})
    with urllib.request.urlopen(req) as r:
        return r.status, json.loads(r.read())
```

下面每一節只寫「請求」與「輸出」。**所有請求都要帶 `X-API-Key` 標頭**（只有 `/health` 不用），為了版面簡潔，就不重複寫了。

**先記住四件事：**

1. **會寫入的請求，一律先回 `202` 與一個 `job_id`**，工作在背景進行。你再用 `GET /jobs/{job_id}` 查結果。
2. **`dry_run` 預設是 `true`**，也就是只預覽、不寫入。要真的做，必須自己改成 `false`。
3. **`Idempotency-Key` 標頭是「防止重複送出」**：同一個 key、同樣的內容再送一次，會回同一個 `job_id`，不會多建一個任務；同一個 key 但內容不同，會回 `409`。網路逾時、不確定有沒有送成功時，用同一個 key 重送就好。
4. **護欄**是系統內建的安全限制，用來擋下危險的請求（例如寫到錯的伺服器、一次傳太多張）。**請求無法放寬護欄**。**凍結**是前處理完成後，把照片與 `records.jsonl` 鎖定，之後不能再重做，避免已經上傳的資料被改掉。

## 目錄

- [這份教學怎麼用](#這份教學怎麼用)
- [範例資料](#範例資料)
- [怎麼呼叫](#怎麼呼叫)
- [第 1 步：確認服務狀態（5 支）](#第-1-步確認服務狀態5-支)
  - [`GET /health` 健康檢查（免金鑰）](#get-health-健康檢查免金鑰)
  - [`GET /ready` 就緒檢查](#get-ready-就緒檢查)
  - [`GET /config` 生效設定與護欄](#get-config-生效設定與護欄)
  - [`GET /mounts` 掛載點與資料夾結構](#get-mounts-掛載點與資料夾結構)
  - [`GET /geovisio/status` 連線狀態](#get-geovisiostatus-連線狀態)
- [第 2 步：看有哪些資料（4 支）](#第-2-步看有哪些資料4-支)
  - [`GET /files` 唯讀瀏覽（根）](#get-files-唯讀瀏覽根)
  - [`GET /files?path=video` 看有哪些影片專案](#get-filespathvideo-看有哪些影片專案)
  - [`GET /files?path=video/測試專案2` 看專案裡的檔案](#get-filespathvideo測試專案2-看專案裡的檔案)
  - [`GET /files` 被拒絕的路徑](#get-files-被拒絕的路徑)
  - [`GET /batches` 列出批次](#get-batches-列出批次)
  - [`GET /batches/{kind}/{name}` 單一批次詳情](#get-batcheskindname-單一批次詳情)
- [第 3 步：360 前處理（影片 → 全景照片，4 支）](#第-3-步360-前處理影片--全景照片4-支)
  - [`POST /pano/prepare` 開始前處理（預演，預設）](#post-panoprepare-開始前處理預演預設)
  - [真實的前處理任務（`job_20261228T024248Z_62abe213`）](#真實的前處理任務job_20261228t024248z_62abe213)
  - [`GET /pano/prepare/{project}/direction-check` 列出方向檢查圖](#get-panoprepareprojectdirection-check-列出方向檢查圖)
  - [`GET /pano/prepare/{project}/direction-check/{name}` 取得單張檢查圖](#get-panoprepareprojectdirection-checkname-取得單張檢查圖)
  - [`POST /pano/prepare/{job_id}/continue` 確認方向，繼續](#post-panopreparejob_idcontinue-確認方向繼續)
  - [`POST /pano/prepare/{job_id}/continue` 對已完成的任務再呼叫](#post-panopreparejob_idcontinue-對已完成的任務再呼叫)
  - [`POST /pano/prepare/{job_id}/continue` 沒有確認](#post-panopreparejob_idcontinue-沒有確認)
- [第 4 步：查任務（8 支）](#第-4-步查任務8-支)
  - [`GET /jobs` 任務列表（由新到舊）](#get-jobs-任務列表由新到舊)
  - [`GET /jobs/{job_id}` 任務詳情](#get-jobsjob_id-任務詳情)
  - [`GET /jobs/{job_id}/events` 進度事件](#get-jobsjob_idevents-進度事件)
  - [`GET /jobs/{job_id}/logs` 日誌尾端（純文字）](#get-jobsjob_idlogs-日誌尾端純文字)
  - [`GET /jobs/{job_id}/artifacts` 列出產出檔案](#get-jobsjob_idartifacts-列出產出檔案)
  - [`GET /jobs/{job_id}/artifacts/{name}` 下載單一產出檔案](#get-jobsjob_idartifactsname-下載單一產出檔案)
  - [`POST /jobs/{job_id}/cancel` 取消任務](#post-jobsjob_idcancel-取消任務)
  - [`POST /jobs/{job_id}/resume` 接續被中斷、失敗或取消的任務](#post-jobsjob_idresume-接續被中斷失敗或取消的任務)
  - [`POST /jobs/{job_id}/cancel` 對已結束的任務](#post-jobsjob_idcancel-對已結束的任務)
- [第 5 步：360 上傳（預演，6 支）](#第-5-步360-上傳預演6-支)
  - [`POST /batches/validate` 預檢](#post-batchesvalidate-預檢)
  - [`POST /pano/uploads` 360 上傳（預演）](#post-panouploads-360-上傳預演)
  - [`POST /pano/annotate` 補寫辨識框（預演）](#post-panoannotate-補寫辨識框預演)
  - [`POST /pano/heading` 修正方位角（預演）](#post-panoheading-修正方位角預演)
  - [`POST /pano/visibility` 設定序列可見度（預演）](#post-panovisibility-設定序列可見度預演)
  - [`POST /pano/verify` 逐張驗證（只發 GET）](#post-panoverify-逐張驗證只發-get)
  - [`GET /pano/collections` 本機登記的 360 序列](#get-panocollections-本機登記的-360-序列)
- [第 6 步：平面上傳（4 支）](#第-6-步平面上傳4-支)
  - [`POST /tms/uploads` 交工 CSV 上傳](#post-tmsuploads-交工-csv-上傳)
  - [`POST /tms/backfills` 交工：回填屬性](#post-tmsbackfills-交工回填屬性)
  - [`POST /standard/uploads` 標準 JSONL 上傳](#post-standarduploads-標準-jsonl-上傳)
  - [`POST /standard/backfills` 標準：回填屬性](#post-standardbackfills-標準回填屬性)
- [第 7 步：真正上傳會被護欄擋下（實際輸出）](#第-7-步真正上傳會被護欄擋下實際輸出)
  - [缺 `confirm_target`](#缺-confirm_target)
  - [缺 `title_prefix`](#缺-title_prefix)
  - [埠不在白名單](#埠不在白名單)
  - [超過單次上限](#超過單次上限)
  - [未知欄位（護欄不可由請求放寬）](#未知欄位護欄不可由請求放寬)
- [第 8 步：真正上傳到正式環境，並逐張驗證](#第-8-步真正上傳到正式環境並逐張驗證)
  - [8.1 先只上傳 5 張（`limit: 5`）](#81-先只上傳-5-張limit-5)
  - [8.2 驗證這 5 張（只發 GET，不寫入）](#82-驗證這-5-張只發-get不寫入)
  - [8.3 接續上傳其餘的照片：重送同一個請求](#83-接續上傳其餘的照片重送同一個請求)
  - [8.4 全部傳完後，再驗證一次](#84-全部傳完後再驗證一次)
  - [8.5 方位角有幾張不符，怎麼辦？](#85-方位角有幾張不符怎麼辦)
  - [8.6 要把這批序列刪掉怎麼辦？](#86-要把這批序列刪掉怎麼辦)
- [還想知道更多](#還想知道更多)


## 第 1 步：確認服務狀態（5 支）

### `GET /health` 健康檢查（免金鑰）

確認容器活著。部署腳本與監控用它。

**請求**

```http
GET /api/v1/health
```

**輸出**（HTTP 200）

```json
{
  "status": "ok"
}
```

### `GET /ready` 就緒檢查

確認可以工作：volume 掛載、狀態資料夾可寫、金鑰已設定、`exiftool`、GeoVisio 網址，以及前處理工具。`ready` 為 `false` 時看 `checks` 哪一項 `ok` 是 `false`。

**請求**

```http
GET /api/v1/ready
```

**輸出**（HTTP 200）

```json
{
  "ready": true,
  "checks": {
    "volume_mounted": {
      "ok": true,
      "detail": "/volume"
    },
    "state_writable": {
      "ok": true
    },
    "api_key_set": {
      "ok": true
    },
    "exiftool": {
      "ok": true,
      "detail": "exiftool"
    },
    "geovisio_url_set": {
      "ok": true
    }
  },
  "prepare_tools": {
    "ffmpeg": true,
    "ffprobe": true,
    "exiftool": true
  }
}
```

### `GET /config` 生效設定與護欄

看目前的設定（機密已遮蔽）與護欄。**護欄是固定的，沒有任何參數能放寬**。重點看 `guards`：允許的埠、單次張數上限、同時上傳數上限、受保護序列。

**請求**

```http
GET /api/v1/config
```

**輸出**（HTTP 200）

```json
{
  "app": {
    "environment": {
      "geovisio_url": "http://192.168.61.1:3000",
      "enable_auth": true,
      "api_token": "***",
      "csv_folder_path": null,
      "csv_file_path": null,
      "image_base_path": null,
      "database_url": "postgresql://***:***@192.168.61.1:5446/geovisio",
      "discord_bot_token": "",
      "discord_channel_id": null
    },
    "upload": {
      "pipeline_mode": "upload",
      "input_adapter": "tms_csv",
      "project_name": "DefaultProject",
      "vehicle_type": "CAR",
      "specified_dates": "",
      "cutoff_date": "",
      "default_image_width": 1920,
      "default_image_height": 1080,
      "max_concurrent_uploads": 10,
      "upload_timeout": 60,
      "item_ready_timeout": 60,
      "collection_reuse_time_margin": 600,
      "sequence_delay": 2,
      "batch_delay": 120,
      "default_visibility": "anyone",
      "relative_heading": 0.0,
      "upload_set_poll_min_seconds": 600,
      "upload_set_poll_seconds_per_photo": 2.0
    },
    "connection": {
      "max_pool_size": 20,
      "dns_cache_ttl": 300,
      "connect_timeout": 10,
      "read_timeout": 60,
      "keepalive_timeout": 30
    },
    "retry": {
      "attempts": 3,
      "min_wait": 1,
      "max_wait": 30
    },
    "batch": {
      "small_threshold": 500,
      "medium_threshold": 2000,
      "tiers": [
        {
          "name": "小型序列",
          "batch_size": 100,
          "batch_delay": 5,
          "max_concurrent": 5
        },
        {
          "name": "中型序列",
          "batch_size": 50,
          "batch_delay": 10,
          "max_concurrent": 3
        },
        {
          "name": "大型序列",
          "batch_size": 30,
          "batch_delay": 15,
          "max_concurrent": 2
        }
      ]
    },
    "monitor": {
      "job_queue_safe_threshold": 200,
      "job_queue_warning_threshold": 1000,
      "resource_check_interval": 60,
      "resource_queue_cache_ttl": 5,
      "docker_container_name": "geovisio_dev-api-1",
      "monitor_interval": 300,
      "monitor_mem_threshold_mb": 3072
    },
    "dedup": {
      "max_cache_size": 100000,
      "failure_behavior": "continue"
    },
    "features": {
      "enable_deduplication": true,
      "enable_md5_check": true,
      "enable_resource_monitor": true,
      "enable_semantics_upload": true,
      "enable_collection_semantics_upload": true,
      "enable_keyname_semantic": true,
      "enable_ai_percentage_semantic": true,
      "enable_annotations_upload": true,
      "enable_heading_calculation": true,
      "overwrite_existing_semantics": true,
      "overwrite_existing_annotations": true,
      "backfill_dry_run": false,
      "use_upload_set_api": false
    },
    "adapter": {
      "time_threshold": 300.0,
      "distance_threshold": 100.0,
      "project_name": "StandardUpload",
      "timezone": "Asia/Taipei",
      "auto_heading": true,
      "fallback_image_size": null
    },
    "pano": {
      "state_dir": "",
      "exiftool_path": "exiftool",
      "title_prefix": "__test_360_",
      "max_concurrent": 1,
      "max_pictures_per_run": 100,
      "allowed_ports": [
        3000
      ],
      "blocked_ports": [
        5000,
        5001,
        5446
      ],
      "send_gpano_overrides": false,
      "send_heading_override": true,
      "is_blurred": true,
      "write_annotations": true,
      "max_annotations_per_picture": 100,
      "hide_new_sequences": false,
      "protected_collection_ids": [
        "a581d3fe-7656-4dd9-a6e7-7ce04d7d2b2d",
        "f5b47c7f-93c8-47cc-b156-be79e661e10c"
      ],
      "inter_picture_delay_sec": 0.0,
      "pause_every_n": 0,
      "pause_sec": 0.0,
      "max_consecutive_failures": 5,
      "verify_heading_at_end": true,
      "heading_tolerance_deg": 1.0
    }
  },
  "service": {
    "volume_dir": "/volume",
    "write_concurrency": 1,
    "read_concurrency": 2,
    "stable_seconds": 3.0,
    "prepare_min_free_gib": 15.0,
    "bind_host": "0.0.0.0",
    "port": 8000,
    "host_volume_label": "F:/geovisio_volume"
  },
  "guards": {
    "allowed_ports": [
      3000
    ],
    "blocked_ports": [
      5000,
      5001,
      5446
    ],
    "protected_collection_ids": [
      "a581d3fe-7656-4dd9-a6e7-7ce04d7d2b2d",
      "f5b47c7f-93c8-47cc-b156-be79e661e10c"
    ],
    "max_pictures_per_run": 100,
    "hard_max_concurrent": 2,
    "pano_state_dir": "/volume/state/pano",
    "pano_state_dir_fixed_by_service": true
  }
}
```

`guards.allowed_ports` 只有 `[3000]`，`blocked_ports` 是 5000、5001、5446：就算請求寫了這些埠也會被擋下。`pano_state_dir_fixed_by_service` 為 `true`，表示續傳狀態資料夾由服務固定，請求無法指定。

### `GET /mounts` 掛載點與資料夾結構

確認 volume 有掛上，以及每個資料夾是否存在、服務能不能寫。**放檔案前先看這支**，確認放到對的位置。

**請求**

```http
GET /api/v1/mounts
```

**輸出**（HTTP 200）

```json
{
  "root": "/volume",
  "is_mount": true,
  "host_label": "F:/geovisio_volume",
  "structure": [
    {
      "path": "input/tms",
      "exists": true,
      "writable_by_service": false
    },
    {
      "path": "images/tms",
      "exists": true,
      "writable_by_service": false
    },
    {
      "path": "input/standard",
      "exists": true,
      "writable_by_service": false
    },
    "…（共 12 筆，其餘略）"
  ]
}
```

`input/`、`images/`、`video/` 是唯讀（服務不會改你的原始檔）；`state/`、`output/`、`logs/` 才是服務寫入的地方。`host_label` 是主機端的實際位置。

### `GET /geovisio/status` 連線狀態

只發 GET 確認 GeoVisio 連得到。沒有設定 token 與資料庫時，`auth`、`database` 會標示 `checked: false`。

**請求**

```http
GET /api/v1/geovisio/status
```

**輸出**（HTTP 200）

```json
{
  "geovisio": {
    "reachable": true,
    "status": 200
  },
  "auth": {
    "checked": true,
    "valid": true,
    "status": 200
  },
  "database": {
    "checked": true,
    "reachable": true
  }
}
```


## 第 2 步：看有哪些資料（4 支）

### `GET /files` 唯讀瀏覽（根）

不給 `path` 時回傳可以瀏覽的根。只能看 `input/`、`images/`、`video/`，`state/`、`logs/`、含 `..` 的路徑一律拒絕。

**請求**

```http
GET /api/v1/files
```

**輸出**（HTTP 200）

```json
{
  "path": "",
  "roots": [
    "input",
    "images",
    "video"
  ]
}
```

### `GET /files?path=video` 看有哪些影片專案

確認影片放對位置：每個專案一個子資料夾。

**請求**

```http
GET /api/v1/files?path=video
```

**輸出**（HTTP 200）

```json
{
  "path": "video",
  "entries": [
    {
      "name": "測試專案1",
      "type": "dir",
      "size": null,
      "modified": "2026-12-24T07:45:34+00:00"
    },
    {
      "name": "測試專案2",
      "type": "dir",
      "size": null,
      "modified": "2026-12-28T01:33:56+00:00"
    }
  ],
  "truncated": false
}
```

### `GET /files?path=video/測試專案2` 看專案裡的檔案

列出專案裡的 `.insv` 與 `.mp4` 與大小（位元組）。**多個 `.insv` 要全部放在同一層**。

**請求**

```http
GET /api/v1/files?path=video/測試專案2
```

**輸出**（HTTP 200）

```json
{
  "path": "video/測試專案2",
  "entries": [
    {
      "name": "20250527_094651_001_003.mp4",
      "type": "file",
      "size": 61184372925,
      "modified": "2026-12-24T10:16:22+00:00"
    },
    {
      "name": "VID_20250527_094651_00_001.insv",
      "type": "file",
      "size": 31148133711,
      "modified": "2025-05-27T02:16:52+00:00"
    },
    {
      "name": "VID_20250527_094651_00_002.insv",
      "type": "file",
      "size": 31405296978,
      "modified": "2025-05-27T02:46:51+00:00"
    },
    "…（共 4 筆，其餘略）"
  ],
  "truncated": false
}
```

### `GET /files` 被拒絕的路徑

要求看 `state/` 會被擋下，訊息列出所有允許的位置。

**請求**

```http
GET /api/v1/files?path=state
```

**輸出**（HTTP 403）

```json
{
  "code": "PATH_NOT_ALLOWED",
  "message": "只能瀏覽 input/、images/、video/ 之下的路徑: state",
  "details": {
    "allowed": [
      "input",
      "images",
      "video"
    ]
  }
}
```

### `GET /batches` 列出批次

列出 `input/` 與 `images/` 下有哪些批次（平面與 360 手動放的）。前處理產生的專案不在這裡，直接用專案名稱當 `batch`。

**請求**

```http
GET /api/v1/batches
```

**輸出**（HTTP 200）

```json
{
  "items": [
    {
      "kind": "pano",
      "name": "測試專案2",
      "has_input": true,
      "input_files": [
        "records.jsonl"
      ],
      "has_images": true,
      "image_count": 2309,
      "input_size_bytes": 619972,
      "modified": "2026-12-28T03:37:49+00:00"
    }
  ]
}
```

### `GET /batches/{kind}/{name}` 單一批次詳情

`kind` 是 `tms`、`standard`、`pano`。這裡的 `測試專案2` 還不是 `input/pano/` 下的批次，所以回 404；前處理凍結後才會被當成 `pano` 批次來源，見第 4 步。

**請求**

```http
GET /api/v1/batches/pano/測試專案2
```

**輸出**（HTTP 200）

```json
{
  "kind": "pano",
  "name": "測試專案2",
  "has_input": true,
  "input_files": [
    "records.jsonl"
  ],
  "has_images": true,
  "image_count": 2309,
  "input_size_bytes": 619972,
  "modified": "2026-12-28T03:37:49+00:00",
  "images_size_bytes": 5956413302
}
```


## 第 3 步：360 前處理（影片 → 全景照片，4 支）

前處理把 `.insv` 與 `.mp4` 變成可上傳的全景照片與 `records.jsonl`。流程：**開始 → 停在方向確認 → 你看圖確認 → 繼續並凍結**。輸出在 `output/prepare/<專案>/`，**完全不會連線 GeoVisio、不會上傳**。

### `POST /pano/prepare` 開始前處理（預演，預設）

預演只列出會做的步驟與前置檢查，不執行也不寫檔。**一個 `.mp4` 對應多個 `.insv` 時，`insv` 要依錄影時間順序全部列入**，漏列會讓長度對不上。

**請求**

```http
POST /api/v1/pano/prepare
Idempotency-Key: tutorial-prepare-001

{
  "project": "測試專案2",
  "insv": [
    "VID_20250527_094651_00_001.insv",
    "VID_20250527_094651_00_002.insv",
    "VID_20250527_094651_00_003.insv"
  ],
  "mp4": "20250527_094651_001_003.mp4",
  "sequence_id": "test-prepare-002",
  "sequence_title": "前處理測試二",
  "interval_sec": 1.0
}
```

**輸出**（HTTP 202）

```json
{
  "job_id": "job_20261228T073929Z_a5060d3b",
  "type": "pano_prepare",
  "status": "running",
  "dry_run": true,
  "resolved": {
    "kind": "video",
    "project": "測試專案2",
    "video_dir": "/volume/video/測試專案2",
    "insv": [
      "VID_20250527_094651_00_001.insv",
      "VID_20250527_094651_00_002.insv",
      "VID_20250527_094651_00_003.insv"
    ],
    "mp4": "20250527_094651_001_003.mp4",
    "gpx": null,
    "output_dir": "/volume/output/prepare/測試專案2",
    "host_output_dir": "F:/geovisio_volume\\output\\prepare\\測試專案2"
  },
  "status_url": "/api/v1/jobs/job_20261228T073929Z_a5060d3b"
}
```

預演回 `202` 與 `job_id`，任務結果的 `preflight` 會列出工具是否可用、輸入檔大小、剩餘空間、**是否已凍結**，以及請求與既有輸出是否相符。

任務完成後 `GET /jobs/{job_id}` 的 `result`（節錄）：

```json
{
  "status": "succeeded",
  "outcome": "dry_run",
  "will_stop_at_direction_check": false,
  "preflight": {
    "tools": {
      "ffmpeg": true,
      "ffprobe": true,
      "exiftool": true
    },
    "inputs": {
      "project": "測試專案2",
      "insv": [
        {
          "name": "VID_20250527_094651_00_001.insv",
          "size_bytes": 31148133711
        },
        {
          "name": "VID_20250527_094651_00_002.insv",
          "size_bytes": 31405296978
        },
        {
          "name": "VID_20250527_094651_00_003.insv",
          "size_bytes": 431410513
        }
      ],
      "mp4": {
        "name": "20250527_094651_001_003.mp4",
        "size_bytes": 61184372925
      },
      "gpx": null
    },
    "output_dir": "/volume/output/prepare/測試專案2",
    "frozen": true,
    "request": "match",
    "free_gib": 1480.4,
    "required_gib": 15.0,
    "enough_space": true
  }
}
```

這個專案已經跑完前處理並凍結，所以 `preflight.frozen` 是 `true`，`preflight.request` 是 `match`（和先前的請求一樣）。**專案已凍結時，真正執行（`dry_run: false`）會被回絕為 `409 PREPARE_OUTPUT_FROZEN`**，需要重做請改用新的專案名稱（本教學沒有實際送出這個請求，避免動到已凍結的資料）。同專案名稱換了影片或參數則回 `409 PREPARE_PARAMS_MISMATCH`。

### 真實的前處理任務（`job_20261228T024248Z_62abe213`）

這是用上面同一組參數、`dry_run: false` 真正執行的任務（約 38 分鐘）。`GET /jobs/{job_id}` 的輸出（節錄）：

```json
{
  "id": "job_20261228T024248Z_62abe213",
  "type": "pano_prepare",
  "status": "succeeded",
  "created_at": "2026-12-28T02:42:48+00:00",
  "started_at": "2026-12-28T02:42:48+00:00",
  "finished_at": "2026-12-28T03:20:59+00:00",
  "params": {
    "project": "測試專案2",
    "insv": [
      "VID_20250527_094651_00_001.insv",
      "VID_20250527_094651_00_002.insv",
      "VID_20250527_094651_00_003.insv"
    ],
    "mp4": "20250527_094651_001_003.mp4",
    "sequence_id": "test-prepare-002",
    "sequence_title": "前處理測試二",
    "interval_sec": 1.0,
    "dry_run": false,
    "direction_confirmed": false
  },
  "progress": {
    "total_sequences": 0,
    "done_sequences": 0,
    "failed_sequences": 0,
    "current_sequence": null,
    "total_pictures": 2309,
    "done_pictures": 2306
  },
  "result": {
    "project": "測試專案2",
    "output_dir": "/volume/output/prepare/測試專案2",
    "completed_steps": [
      "telemetry",
      "select_frames",
      "extract",
      "…（共 4 筆，其餘略）"
    ],
    "steps": [
      {
        "step": "telemetry",
        "status": "skipped"
      },
      {
        "step": "select_frames",
        "status": "skipped"
      },
      {
        "step": "extract",
        "status": "ok",
        "exit_code": 0,
        "seconds": 2288.8
      },
      "…（共 4 筆，其餘略）"
    ],
    "exit_code": 3,
    "tail": [
      "…（前面 14 行略）",
      "  方向驗證素材: 12 張 (/volume/output/prepare/測試專案2/geo/direction_check)",
      "  輸出: /volume/output/prepare/測試專案2/geo/geo.csv, /volume/output/prepare/測試專案2/geo/geo_report.md",
      "",
      "已停在方向確認閘門。請打開 /volume/output/prepare/測試專案2/geo/direction_check 的圖，確認『畫面中央是車頭』。",
      "確認無誤後，用同一組參數加上 --direction-confirmed 續跑。若方向不對，請重新匯出 Studio（關閉方向鎖定）。"
    ],
    "output_log": "/volume/state/jobs/job_20261228T024248Z_62abe213/artifacts/prepare_cli_output.log",
    "outcome": "awaiting_direction_confirmation",
    "direction_check": {
      "list": "/pano/prepare/測試專案2/direction-check",
      "file": "/pano/prepare/測試專案2/direction-check/{name}"
    },
    "next": "請打開方向檢查圖，確認『畫面中央是車頭』（前進時前方物體變大、向兩側擴張）。確認無誤後呼叫 POST /pano/prepare/{job_id}/continue；方向不對通常是 Studio 匯出時開了方向鎖定，要關閉後重新匯出，並改用新的專案名稱。"
  }
}
```

重點：

1. `status` 是 `succeeded`，但 `result.outcome` 是 **`awaiting_direction_confirmation`**：前處理停在方向確認，還沒完成。
2. `progress.total_pictures` 是 2309（要抽的張數）；跑的過程中 `done_pictures` 會一直增加，可以用來顯示進度。
3. `result.completed_steps` 列出已完成的步驟：`telemetry`（讀 GPS）、`select_frames`（挑影格）、`extract`（抽幀，影片轉照片就是這一步）、`geo_align`（算位置與方位角並產生檢查圖）。
4. 抽幀前會先檢查 `.mp4`：總長度要與 `.insv` 軌跡的時間跨度吻合，所以拿錯或截短的影片會在這裡被擋下。

### `GET /pano/prepare/{project}/direction-check` 列出方向檢查圖

前處理停在方向確認時，用這支列出檢查圖。共 12 張，分 3 組（`pair`），每組 `a`、`b` 兩個時間點，各有 `front`（車頭方向的正面圖）與 `full`（整張全景）。

**請求**

```http
GET /api/v1/pano/prepare/測試專案2/direction-check
```

**輸出**（HTTP 200）

```json
{
  "project": "測試專案2",
  "count": 12,
  "items": [
    {
      "name": "pair1_a_front.jpg",
      "pair": 1,
      "role": "a",
      "variant": "front",
      "size_bytes": 387822
    },
    {
      "name": "pair1_a_full.jpg",
      "pair": 1,
      "role": "a",
      "variant": "full",
      "size_bytes": 243838
    },
    {
      "name": "pair1_b_front.jpg",
      "pair": 1,
      "role": "b",
      "variant": "front",
      "size_bytes": 378892
    },
    "…（共 12 筆，其餘略）"
  ]
}
```

### `GET /pano/prepare/{project}/direction-check/{name}` 取得單張檢查圖

回傳 JPEG 圖片本身（`Content-Type: image/jpeg`）。**這支要在 Swagger 裡看**：瀏覽器直接開網址帶不了 `X-API-Key`；Swagger 的 Try it out 會直接顯示圖。

**請求**

```http
GET /api/v1/pano/prepare/測試專案2/direction-check/pair1_a_front.jpg
```

**輸出**（HTTP 200，`image/jpeg`，387,822 位元組，檔頭 `ffd8ff` 是 JPEG 的標記）

**怎麼判斷方向**：看 `front` 圖，**畫面中央應該是車頭前方**。前進時前方的物體會變大、向兩側擴張。如果中央是車尾或側面，表示 Studio 匯出時開了方向鎖定：不要繼續，關閉方向鎖定重新匯出，並改用新的專案名稱。

### `POST /pano/prepare/{job_id}/continue` 確認方向，繼續

**只有你看過圖、確認「畫面中央是車頭」之後才呼叫。** 沒有任何欄位能略過這一步，`direction_confirmed` 必須明確傳 `true`。它會建立新任務，做 `embed_metadata`（把 GPS、拍攝時間、方位角與全景標記寫進每張 JPG，並產出 `records.jsonl`），最後**凍結**（把每個檔案的 SHA-256 檢查碼記到 `SHA256SUMS.txt`，之後檔案被改過就看得出來；凍結後不能重做）。

**請求**

```http
POST /api/v1/pano/prepare/job_20261228T024248Z_62abe213/continue
Idempotency-Key: cont-001

{
  "direction_confirmed": true
}
```

**輸出**（HTTP 202，這次真實呼叫的回應）：

```json
{
  "job_id": "job_20261228T033150Z_2f3b2423",
  "type": "pano_prepare",
  "status": "running",
  "resumed_from": "job_20261228T024248Z_62abe213"
}
```

新任務 `job_20261228T033150Z_2f3b2423` 約 6 分鐘後完成，`GET /jobs/{job_id}` 的結果（節錄）：

```json
{
  "status": "succeeded",
  "result": {
    "project": "測試專案2",
    "output_dir": "/volume/output/prepare/測試專案2",
    "completed_steps": [
      "telemetry",
      "select_frames",
      "extract",
      "…（共 5 筆，其餘略）"
    ],
    "steps": [
      {
        "step": "telemetry",
        "status": "skipped"
      },
      {
        "step": "select_frames",
        "status": "skipped"
      },
      {
        "step": "extract",
        "status": "skipped"
      },
      "…（共 6 筆，其餘略）"
    ],
    "exit_code": 0,
    "tail": [
      "…（前面 7 行略）",
      "  中繼資料大小增幅: +3385 ~ +3385 bytes（確認未重新壓縮）",
      "  輸出資料夾總大小: 5,957,033,274 bytes (5681.07 MB)",
      "  JSONL: /volume/output/prepare/測試專案2/pano_out/records.jsonl",
      "完成。已凍結：/volume/output/prepare/測試專案2/SHA256SUMS.txt",
      "開始上傳後不得再重產 JSONL 或 JPG；需要重產請用新的 --sequence-id。"
    ],
    "outcome": "ok",
    "frozen": true,
    "pano_out": {
      "jpg_count": 2309,
      "records": "pano_out/records.jsonl"
    },
    "upload_batch": "測試專案2",
    "next": "可以用 POST /batches/validate 與 POST /pano/uploads，batch 填 測試專案2（先預演）。"
  }
}
```

重點：`outcome` 是 `ok`、**`frozen` 是 `true`**、`pano_out.jpg_count` 是 2309、`upload_batch` 告訴你上傳時 `batch` 要填什麼。**凍結後不能重做**：開始上傳後不得再重產 JSONL 或 JPG（序列內的順序會變，造成 409），需要重做就用新的專案名稱。

### `POST /pano/prepare/{job_id}/continue` 對已完成的任務再呼叫

對已經繼續過的任務再呼叫會被擋下。

**請求**

```http
POST /api/v1/pano/prepare/job_20261228T024248Z_62abe213/continue
Idempotency-Key: tutorial-cont-again

{
  "direction_confirmed": true
}
```

**輸出**（HTTP 409）

```json
{
  "code": "PREPARE_OUTPUT_FROZEN",
  "message": "專案 測試專案2 的前處理輸出已凍結（有 SHA256SUMS.txt），不能重做。開始上傳後不得重產 JSONL 或 JPG；需要重做請改用新的專案名稱",
  "details": {
    "project": "測試專案2"
  }
}
```

### `POST /pano/prepare/{job_id}/continue` 沒有確認

`direction_confirmed` 不是 `true` 一律拒絕，而且不建立任務。

**請求**

```http
POST /api/v1/pano/prepare/job_20261228T024248Z_62abe213/continue

{
  "direction_confirmed": false
}
```

**輸出**（HTTP 422）

```json
{
  "code": "GUARD_REJECTED",
  "message": "必須明確傳 direction_confirmed=true，表示你已看過方向檢查圖並確認畫面中央是車頭",
  "details": {
    "guard": "direction_confirmed"
  }
}
```


## 第 4 步：查任務（8 支）

每個寫入請求都會建立一個任務。任務有 `status`：`queued`（排隊中）、`running`、`succeeded`、`failed`、`cancelled`、`interrupted`（服務被停止時還在跑）。**`succeeded` 只表示任務跑完，不表示結果沒問題**：要看 `result`（例如驗證任務的 `result.passed`）。

### `GET /jobs` 任務列表（由新到舊）

可以用 `limit`（1 到 200）、`status`、`type`、`cursor` 篩選與分頁。`next_cursor` 不是 `null` 時，把它填進下一次的 `cursor` 取下一頁。

**請求**

```http
GET /api/v1/jobs?limit=3
```

**輸出**（HTTP 200）

```json
{
  "items": [
    {
      "id": "job_20261228T073929Z_a5060d3b",
      "type": "pano_prepare",
      "status": "succeeded",
      "params": {
        "project": "測試專案2",
        "insv": [
          "VID_20250527_094651_00_001.insv",
          "VID_20250527_094651_00_002.insv",
          "VID_20250527_094651_00_003.insv"
        ],
        "mp4": "20250527_094651_001_003.mp4",
        "sequence_id": "test-prepare-002",
        "sequence_title": "前處理測試二",
        "interval_sec": 1.0,
        "dry_run": true,
        "direction_confirmed": false
      },
      "resolved": {
        "kind": "video",
        "project": "測試專案2",
        "video_dir": "/volume/video/測試專案2",
        "insv": [
          "VID_20250527_094651_00_001.insv",
          "VID_20250527_094651_00_002.insv",
          "VID_20250527_094651_00_003.insv"
        ],
        "mp4": "20250527_094651_001_003.mp4",
        "gpx": null,
        "output_dir": "/volume/output/prepare/測試專案2",
        "host_output_dir": "F:/geovisio_volume\\output\\prepare\\測試專案2"
      },
      "created_at": "2026-12-28T07:39:29+00:00",
      "started_at": "2026-12-28T07:39:29+00:00",
      "finished_at": "2026-12-28T07:39:29+00:00",
      "progress": {
        "total_sequences": 0,
        "done_sequences": 0,
        "failed_sequences": 0,
        "current_sequence": null,
        "total_pictures": null,
        "done_pictures": null
      },
      "result": {
        "outcome": "dry_run",
        "dry_run": true,
        "project": "測試專案2",
        "will_stop_at_direction_check": false,
        "steps": [
          "[略過] telemetry（已完成；要重做請加 --force）",
          "[略過] select_frames（已完成；要重做請加 --force）",
          "[略過] extract（已完成；要重做請加 --force）",
          "…（共 6 筆，其餘略）"
        ],
        "preflight": {
          "tools": {
            "ffmpeg": true,
            "ffprobe": true,
            "exiftool": true
          },
          "inputs": {
            "project": "測試專案2",
            "insv": [
              {
                "name": "VID_20250527_094651_00_001.insv",
                "size_bytes": 31148133711
              },
              {
                "name": "VID_20250527_094651_00_002.insv",
                "size_bytes": 31405296978
              },
              {
                "name": "VID_20250527_094651_00_003.insv",
                "size_bytes": 431410513
              }
            ],
            "mp4": {
              "name": "20250527_094651_001_003.mp4",
              "size_bytes": 61184372925
            },
            "gpx": null
          },
          "output_dir": "/volume/output/prepare/測試專案2",
          "frozen": true,
          "request": "match",
          "free_gib": 1480.4,
          "required_gib": 15.0,
          "enough_space": true
        },
        "tail": [
          "…（前面 1 行略）",
          "[略過] select_frames（已完成；要重做請加 --force）",
          "[略過] extract（已完成；要重做請加 --force）",
          "[略過] geo_align（已完成；要重做請加 --force）",
          "[略過] embed_metadata（已完成；要重做請加 --force）",
          "[預覽] 凍結：記錄 pano_out 內 JSONL 與 JPG 的 SHA-256 → SHA256SUMS.txt"
        ],
        "output_log": "/volume/state/jobs/job_20261228T073929Z_a5060d3b/artifacts/prepare_cli_output.log"
      },
      "error": null,
      "resumed_from": null
    },
    {
      "id": "job_20261228T073828Z_75643b37",
      "type": "pano_verify",
      "status": "failed",
      "params": {
        "batch": "測試專案2",
        "collection_id": "11111111-2222-3333-4444-555555555555",
        "heading_tol": 1.0,
        "tile_sample": 20
      },
      "resolved": {
        "kind": "pano",
        "batch": "測試專案2",
        "input": "/volume/output/prepare/測試專案2/pano_out",
        "images": null
      },
      "created_at": "2026-12-28T07:38:28+00:00",
      "started_at": "2026-12-28T07:38:28+00:00",
      "finished_at": "2026-12-28T07:38:29+00:00",
      "progress": {
        "total_sequences": 0,
        "done_sequences": 0,
        "failed_sequences": 0,
        "current_sequence": null,
        "total_pictures": null,
        "done_pictures": null
      },
      "result": null,
      "error": {
        "code": "CLI_FAILED",
        "message": "子行程以結束碼 2 結束",
        "details": {
          "exit_code": 2,
          "tail": [
            "驗證目標：http://192.168.61.1:3000（序列 11111111-2222-3333-4444-555555555555）；JSONL 2309 筆",
            "查詢伺服器失敗: GET http://192.168.61.1:3000/api/collections/11111111-2222-3333-4444-555555555555 回應 HTTP 404"
          ]
        }
      },
      "resumed_from": null
    },
    {
      "id": "job_20261228T073824Z_0e49e877",
      "type": "pano_visibility",
      "status": "succeeded",
      "params": {
        "batch": "測試專案2",
        "dry_run": true,
        "visible": "false",
        "confirm_publish": false
      },
      "resolved": {
        "kind": "pano",
        "batch": "測試專案2",
        "input": "/volume/output/prepare/測試專案2/pano_out",
        "images": null
      },
      "created_at": "2026-12-28T07:38:24+00:00",
      "started_at": "2026-12-28T07:38:24+00:00",
      "finished_at": "2026-12-28T07:38:27+00:00",
      "progress": {
        "total_sequences": 0,
        "done_sequences": 0,
        "failed_sequences": 0,
        "current_sequence": null,
        "total_pictures": null,
        "done_pictures": null
      },
      "result": {
        "dry_run": true,
        "exit_code": 0,
        "tail": [
          "…（前面 24 行略）",
          "序列清單與寫入前完整標題保護目標（非 dry-run 須與伺服器標題完全相符）：",
          "  1. sequence_id=test-prepare-002 | 預期完整標題='__test_360_前處理測試二' | collection_id=7de08435-1661-4bd3-9b03-7332ad09a4d3 | 註冊表=命中",
          "--------------------------------------------------------------------------------",
          "預定執行動作：對上述 1 個序列送 PATCH /api/collections/{cid} body={'visible': 'false'} 並 GET 確認",
          "================================================================================"
        ],
        "output_log": "/volume/state/jobs/job_20261228T073824Z_0e49e877/artifacts/pano_cli_output.log"
      },
      "error": null,
      "resumed_from": null
    }
  ],
  "next_cursor": "job_20261228T073824Z_0e49e877"
}
```

### `GET /jobs/{job_id}` 任務詳情

看狀態、參數、解析出的路徑、進度與結果。這是**最常用**的一支，輪詢它直到 `status` 進入終止狀態。下面是 360 上傳預演任務。

**請求**

```http
GET /api/v1/jobs/job_20261228T033905Z_edd85531
```

**輸出**（HTTP 200）

```json
{
  "id": "job_20261228T033905Z_edd85531",
  "type": "pano_upload",
  "status": "succeeded",
  "params": {
    "batch": "測試專案2",
    "limit": 100,
    "concurrency": 1,
    "dry_run": true
  },
  "resolved": {
    "kind": "pano",
    "batch": "測試專案2",
    "input": "/volume/output/prepare/測試專案2/pano_out",
    "images": "/volume/output/prepare/測試專案2/pano_out"
  },
  "created_at": "2026-12-28T03:39:05+00:00",
  "started_at": "2026-12-28T03:39:05+00:00",
  "finished_at": "2026-12-28T03:39:10+00:00",
  "progress": {
    "total_sequences": 0,
    "done_sequences": 0,
    "failed_sequences": 0,
    "current_sequence": null,
    "total_pictures": null,
    "done_pictures": null
  },
  "result": {
    "dry_run": true,
    "exit_code": 0,
    "tail": [
      "…（前面 25 行略）",
      "  [97] keyname=20250527015128010_000000097 | 上傳前檢查: 通過 | 辨識框數量: 0 個",
      "  [98] keyname=20250527015129011_000000098 | 上傳前檢查: 通過 | 辨識框數量: 0 個",
      "  [99] keyname=20250527015130012_000000099 | 上傳前檢查: 通過 | 辨識框數量: 0 個",
      "  [100] keyname=20250527015131013_000000100 | 上傳前檢查: 通過 | 辨識框數量: 0 個",
      "================================================================================"
    ],
    "output_log": "/volume/state/jobs/job_20261228T033905Z_edd85531/artifacts/pano_cli_output.log"
  },
  "error": null,
  "resumed_from": null
}
```

`resolved` 顯示服務實際用到的資料夾（這裡 `input` 與 `images` 都指向前處理的 `pano_out`）；`params` 是你送的參數加預設值（`limit` 100、`concurrency` 1、`dry_run` true）。

### `GET /jobs/{job_id}/events` 進度事件

以序號輪詢：回傳序號大於 `after` 的事件。`has_more` 為 `true` 表示還有，用最後一筆的序號當下次的 `after`。適合做進度條。

**請求**

```http
GET /api/v1/jobs/job_20261228T024248Z_62abe213/events?limit=4
```

**輸出**（HTTP 200）

```json
{
  "job_id": "job_20261228T024248Z_62abe213",
  "events": [
    {
      "seq": 1,
      "ts": "2026-12-28T02:42:53+00:00",
      "kind": "pictures_progress",
      "data": {
        "done": 6,
        "total": 2309
      }
    },
    {
      "seq": 2,
      "ts": "2026-12-28T02:42:58+00:00",
      "kind": "pictures_progress",
      "data": {
        "done": 12,
        "total": 2309
      }
    },
    {
      "seq": 3,
      "ts": "2026-12-28T02:43:03+00:00",
      "kind": "pictures_progress",
      "data": {
        "done": 16,
        "total": 2309
      }
    },
    "…（共 4 筆，其餘略）"
  ],
  "last_seq": 4,
  "has_more": true
}
```

### `GET /jobs/{job_id}/logs` 日誌尾端（純文字）

取最後 `tail` 行（預設 200）。排查失敗時先看這支，或看任務的 `error.details.tail`。回傳 `text/plain`。

**請求**

```http
GET /api/v1/jobs/job_20261228T033905Z_edd85531/logs?tail=6
```

**輸出**（HTTP 200，`text/plain`）

```text

```

### `GET /jobs/{job_id}/artifacts` 列出產出檔案

任務產生的檔案（CLI 完整輸出、處理結果、失敗清單等）。

**請求**

```http
GET /api/v1/jobs/job_20261228T033150Z_2f3b2423/artifacts
```

**輸出**（HTTP 200）

```json
[
  {
    "name": "prepare_cli_output.log",
    "size": 725
  }
]
```

### `GET /jobs/{job_id}/artifacts/{name}` 下載單一產出檔案

只能下載該任務的產出，不能用 `..` 跳到別處。下面是前處理的完整輸出（只列最後 12 行）。

**請求**

```http
GET /api/v1/jobs/job_20261228T033150Z_2f3b2423/artifacts/prepare_cli_output.log
```

**輸出**（HTTP 200，`application/octet-stream`）

```text
[略過] telemetry（已完成；要重做請加 --force）
[略過] select_frames（已完成；要重做請加 --force）
[略過] extract（已完成；要重做請加 --force）
[略過] geo_align（已完成；要重做請加 --force）
[執行] embed_metadata
完成！共處理並驗證 2309 張，總耗時 358.46 秒
  sequence_id: test-prepare-002
  中繼資料大小增幅: +3385 ~ +3385 bytes（確認未重新壓縮）
  輸出資料夾總大小: 5,957,033,274 bytes (5681.07 MB)
  JSONL: /volume/output/prepare/測試專案2/pano_out/records.jsonl
完成。已凍結：/volume/output/prepare/測試專案2/SHA256SUMS.txt
開始上傳後不得再重產 JSONL 或 JPG；需要重產請用新的 --sequence-id。

```

### `POST /jobs/{job_id}/cancel` 取消任務

取消進行中的任務。任務會在安全的位置停下，狀態變成 `cancelled`。這裡用一個剛建立的上傳預演任務示範。對已經結束的任務取消會回 `409 JOB_STATE_CONFLICT`。

**請求**

```http
POST /api/v1/jobs/job_20261228T073931Z_1af970e5/cancel

{}
```

**輸出**（HTTP 200）

```json
{
  "id": "job_20261228T073931Z_1af970e5",
  "type": "pano_upload",
  "status": "running",
  "params": {
    "batch": "測試專案2",
    "limit": 100,
    "concurrency": 1,
    "dry_run": true
  },
  "resolved": {
    "kind": "pano",
    "batch": "測試專案2",
    "input": "/volume/output/prepare/測試專案2/pano_out",
    "images": "/volume/output/prepare/測試專案2/pano_out"
  },
  "created_at": "2026-12-28T07:39:31+00:00",
  "started_at": "2026-12-28T07:39:31+00:00",
  "finished_at": null,
  "progress": {
    "total_sequences": 0,
    "done_sequences": 0,
    "failed_sequences": 0,
    "current_sequence": null,
    "total_pictures": null,
    "done_pictures": null
  },
  "result": null,
  "error": null,
  "resumed_from": null
}
```

**注意：回應當下 `status` 仍是 `running`**，因為取消是「要求」，任務要停在安全的位置才會結束。請再用 `GET /jobs/{job_id}` 確認狀態變成 `cancelled`。

稍後查詢，狀態是 **`cancelled`**。

### `POST /jobs/{job_id}/resume` 接續被中斷、失敗或取消的任務

建立一個**新任務**接續（`resumed_from` 指向原任務），沿用原本的參數。只接受 `interrupted`、`failed`、`cancelled` 的任務，其他回 `409`。上傳類任務有狀態檔，接續會從已完成的地方繼續，不會重複上傳。

**請求**

```http
POST /api/v1/jobs/job_20261228T073931Z_1af970e5/resume
Idempotency-Key: tutorial-resume

{}
```

**輸出**（HTTP 202）

```json
{
  "job_id": "job_20261228T073931Z_1d98bfaa",
  "type": "pano_upload",
  "status": "running",
  "dry_run": true,
  "resolved": {
    "kind": "pano",
    "batch": "測試專案2",
    "input": "/volume/output/prepare/測試專案2/pano_out",
    "images": "/volume/output/prepare/測試專案2/pano_out"
  },
  "status_url": "/api/v1/jobs/job_20261228T073931Z_1d98bfaa"
}
```

### `POST /jobs/{job_id}/cancel` 對已結束的任務

任務已經結束，不能再取消。

**請求**

```http
POST /api/v1/jobs/job_20261228T033905Z_edd85531/cancel

{}
```

**輸出**（HTTP 409）

```json
{
  "code": "JOB_STATE_CONFLICT",
  "message": "任務 job_20261228T033905Z_edd85531 狀態為 succeeded，不能取消",
  "details": {}
}
```


## 第 5 步：360 上傳（預演，6 支）

前處理凍結後，`batch` 直接填專案名稱。**所有範例都是預演**（不連線、不需要 token、不寫入）。

### `POST /batches/validate` 預檢

同步回傳（不建立任務）：檢查檔案數、缺漏、格式。**上傳前一定先預檢**。`kind` 填 `pano`，`batch` 填專案名稱。

**請求**

```http
POST /api/v1/batches/validate

{
  "kind": "pano",
  "batch": "測試專案2"
}
```

**輸出**（HTTP 200）

```json
{
  "resolved": {
    "kind": "pano",
    "batch": "測試專案2",
    "input": "/volume/output/prepare/測試專案2/pano_out",
    "images": "/volume/output/prepare/測試專案2/pano_out"
  },
  "ok": true,
  "errors": [],
  "warnings": [],
  "input_files": [
    "records.jsonl"
  ],
  "record_count": 2309,
  "image_count": 2309,
  "missing_images": []
}
```

`ok: true` 表示沒有錯誤；`missing_images` 列出缺少的照片；`warnings` 是不影響上傳的提醒。

### `POST /pano/uploads` 360 上傳（預演）

預設預演。任務會逐筆列出『上傳前檢查』，並套用所有護欄。

**請求**

```http
POST /api/v1/pano/uploads
Idempotency-Key: tutorial-upload-dry

{
  "batch": "測試專案2"
}
```

**輸出**（HTTP 202）

```json
{
  "job_id": "job_20261228T073941Z_d13e28c8",
  "type": "pano_upload",
  "status": "running",
  "dry_run": true,
  "resolved": {
    "kind": "pano",
    "batch": "測試專案2",
    "input": "/volume/output/prepare/測試專案2/pano_out",
    "images": "/volume/output/prepare/測試專案2/pano_out"
  },
  "status_url": "/api/v1/jobs/job_20261228T073941Z_d13e28c8"
}
```

任務完成後的結果（節錄，列出最後 5 行）：

```json
{
  "status": "succeeded",
  "result": {
    "dry_run": true,
    "exit_code": 0,
    "tail": [
      "…（前面 25 行略）",
      "  [PASS]  續傳狀態檔資料夾 (PANO_STATE_DIR): 通過 (/volume/state/pano)",
      "  [PASS]  受保護序列與序列註冊表: 通過 | 受保護清單(前8碼)=['a581d3fe', 'f5b47c7f'] | 本次序列=test-prepare-002->7de08435-1661-4bd3-9b03-7332ad09a4d3 (註冊表命中)",
      "--------------------------------------------------------------------------------",
      "前 3 張預定上傳表單欄位、圖檔 2:1 尺寸檢查、上傳前中繼資料檢查與辨識框預覽（不含檔案內容與 token）：",
      "================================================================================"
    ]
  }
}
```

**預演的輸出裡有一段護欄檢查**，每一項標示 `[PASS]` 或 `[BLOCK]`：目標網址與埠、`--confirm-target` 確認、標題前綴、單次張數上限、同時上傳數上限、狀態資料夾、受保護序列。預演時 `[BLOCK]` 是正常的（例如還沒填 `confirm_target`）；**真正執行時任何一項 `[BLOCK]` 都會被擋下**。這份輸出是在第 8 步上傳完成**之後**重新預演的，所以「受保護序列與序列註冊表」那一行顯示「註冊表命中」：系統認得這個序列已經上傳過了。

### `POST /pano/annotate` 補寫辨識框（預演）

為**已上傳**的照片補寫辨識框，輸入是 `records_annotated.jsonl`。重複執行安全：已經寫過的會略過。這個專案沒有辨識結果，所以預演回報找不到檔案：這是正確的檢查。

**請求**

```http
POST /api/v1/pano/annotate
Idempotency-Key: tutorial-annotate

{
  "batch": "測試專案2"
}
```

**輸出**（HTTP 202）

```json
{
  "job_id": "job_20261228T073945Z_8ab6984f",
  "type": "pano_annotate",
  "status": "failed",
  "dry_run": true,
  "resolved": {
    "kind": "pano",
    "batch": "測試專案2",
    "input": "/volume/output/prepare/測試專案2/pano_out",
    "images": null
  },
  "status_url": "/api/v1/jobs/job_20261228T073945Z_8ab6984f"
}
```

任務結果：

```json
{
  "status": "failed",
  "error": {
    "code": "VALIDATION_ERROR",
    "message": "輸入資料夾內找不到 records_annotated.jsonl，請改用 input 指定單一檔案",
    "details": {
      "jsonl_files": [
        "records.jsonl"
      ]
    }
  }
}
```

### `POST /pano/heading` 修正方位角（預演）

修正**已上傳**照片的方位角，輸入是 `records.jsonl`。

**請求**

```http
POST /api/v1/pano/heading
Idempotency-Key: tutorial-heading

{
  "batch": "測試專案2"
}
```

**輸出**（HTTP 202）

```json
{
  "job_id": "job_20261228T073945Z_7db108b9",
  "type": "pano_heading",
  "status": "running",
  "dry_run": true,
  "resolved": {
    "kind": "pano",
    "batch": "測試專案2",
    "input": "/volume/output/prepare/測試專案2/pano_out",
    "images": null
  },
  "status_url": "/api/v1/jobs/job_20261228T073945Z_7db108b9"
}
```

任務完成，結果的 `result.dry_run` 為 `true`。預覽會列出每一張照片在 GeoVisio 上的 ID（`pid`）與預定修正成的目標方位角（只列前 10 張，其餘略）：

```text
  [5] keyname=20250527014658007_000000005 | cid=7de08435-1661-4bd3-9b03-7332ad09a4d3, pid=f3f2b0f0-3d72-4cb3-9d0c-0aa6e25d35a5 | 目標 heading=60 (原始=60.0, 容差=1.0°)
  [6] keyname=20250527014701010_000000006 | cid=7de08435-1661-4bd3-9b03-7332ad09a4d3, pid=72dddf3f-ee4a-4a54-b96e-d065bf3936e8 | 目標 heading=60 (原始=60.0, 容差=1.0°)
  [7] keyname=20250527014703012_000000007 | cid=7de08435-1661-4bd3-9b03-7332ad09a4d3, pid=bda03010-1b04-459a-bf57-887733877760 | 目標 heading=60 (原始=60.0, 容差=1.0°)
  [8] keyname=20250527014704013_000000008 | cid=7de08435-1661-4bd3-9b03-7332ad09a4d3, pid=2f46dcc9-838e-4fcc-b2af-cd8a78db289a | 目標 heading=60 (原始=60.0, 容差=1.0°)
  [9] keyname=20250527014705014_000000009 | cid=7de08435-1661-4bd3-9b03-7332ad09a4d3, pid=509be4f6-ce79-4414-9092-2bb7bbed28e9 | 目標 heading=60 (原始=60.0, 容差=1.0°)
  [10] keyname=20250527014706015_000000010 | cid=7de08435-1661-4bd3-9b03-7332ad09a4d3, pid=6d5799e5-1b8d-451d-ae64-f56672f31dd9 | 目標 heading=60 (原始=60.0, 容差=1.0°)
  ... 其餘 90 張略
================================================================================
```

### `POST /pano/visibility` 設定序列可見度（預演）

把序列設為公開或隱藏，`visible` 必填。**設為公開（`true`）真正執行時必須同時傳 `confirm_publish: true`**，因為公開後任何人都看得到，照片未經模糊處理。

**請求**

```http
POST /api/v1/pano/visibility
Idempotency-Key: tutorial-visibility

{
  "batch": "測試專案2",
  "visible": false
}
```

**輸出**（HTTP 202）

```json
{
  "job_id": "job_20261228T073949Z_56127dcf",
  "type": "pano_visibility",
  "status": "running",
  "dry_run": true,
  "resolved": {
    "kind": "pano",
    "batch": "測試專案2",
    "input": "/volume/output/prepare/測試專案2/pano_out",
    "images": null
  },
  "status_url": "/api/v1/jobs/job_20261228T073949Z_56127dcf"
}
```

預覽內容（最後幾行）：

```text
--------------------------------------------------------------------------------
序列清單與寫入前完整標題保護目標（非 dry-run 須與伺服器標題完全相符）：
  1. sequence_id=test-prepare-002 | 預期完整標題='__test_360_前處理測試二' | collection_id=7de08435-1661-4bd3-9b03-7332ad09a4d3 | 註冊表=命中
--------------------------------------------------------------------------------
預定執行動作：對上述 1 個序列送 PATCH /api/collections/{cid} body={'visible': 'false'} 並 GET 確認
================================================================================
```

### `POST /pano/verify` 逐張驗證（只發 GET）

把伺服器上某個序列的每一張照片與你的 `records.jsonl` 比對（方位角、辨識框、圖磚是否可讀）。**只發 GET，不寫入任何資料**，所以沒有 `dry_run`。`collection_id` 是伺服器上的序列 ID。這裡故意用一個不存在的序列 ID，示範錯誤輸出；實際驗證上傳結果的輸出，見第 8 步。

**請求**

```http
POST /api/v1/pano/verify
Idempotency-Key: tutorial-verify

{
  "batch": "測試專案2",
  "collection_id": "11111111-2222-3333-4444-555555555555"
}
```

**輸出**（HTTP 202）

```json
{
  "job_id": "job_20261228T073953Z_2c8acd37",
  "type": "pano_verify",
  "status": "running",
  "dry_run": true,
  "resolved": {
    "kind": "pano",
    "batch": "測試專案2",
    "input": "/volume/output/prepare/測試專案2/pano_out",
    "images": null
  },
  "status_url": "/api/v1/jobs/job_20261228T073953Z_2c8acd37"
}
```

任務結果：

```json
{
  "status": "failed",
  "error": {
    "code": "CLI_FAILED",
    "message": "子行程以結束碼 2 結束",
    "details": {
      "exit_code": 2,
      "tail": [
        "驗證目標：http://192.168.61.1:3000（序列 11111111-2222-3333-4444-555555555555）；JSONL 2309 筆",
        "查詢伺服器失敗: GET http://192.168.61.1:3000/api/collections/11111111-2222-3333-4444-555555555555 回應 HTTP 404"
      ]
    }
  }
}
```

上傳後實際使用時，驗證**完成但有項目未通過**，任務仍是 `succeeded`，但 `result.passed` 為 `false`、`result.outcome` 為 `verification_failed`，完整報告在 `result.report`。

### `GET /pano/collections` 本機登記的 360 序列

列出本機註冊表登記的序列，並標示哪些是**受保護**的永久公開序列（任何請求都不能修改它們）。**唯讀本機檔案，不連線。** 要用 `collection_id` 備援、驗證或設定可見度時，先在這裡查序列 ID。

**請求**

```http
GET /api/v1/pano/collections
```

**輸出**（HTTP 200）

```json
{
  "items": [
    {
      "collection_id": "7de08435-1661-4bd3-9b03-7332ad09a4d3",
      "sequence_id": "test-prepare-002",
      "title": "__test_360_前處理測試二",
      "created_at": "2026-12-28T03:53:37.399Z",
      "protected": false
    }
  ],
  "unreadable_lines": 0,
  "protected_ids": [
    "a581d3fe-7656-4dd9-a6e7-7ce04d7d2b2d",
    "f5b47c7f-93c8-47cc-b156-be79e661e10c"
  ]
}
```


## 第 6 步：平面上傳（4 支）

平面上傳（交工 CSV 與標準 JSONL）的用法與 360 相同：先放檔案、預檢、預演、確認計畫、才正式上傳。這個測試機沒有平面資料，所以下面用**不存在的批次**示範，輸出是真實的錯誤格式。

檔案放置：

```
input\tms\<批次>\*.csv  +  images\tms\<批次>\{KeyName}.jpg        交工案
input\standard\<批次>\records.jsonl  +  images\standard\<批次>\{keyname}.jpg   標準格式
```

### `POST /tms/uploads` 交工 CSV 上傳

預設預演：讀檔、依車種閾值切成序列、查資料庫去重、產生計畫（每個序列會新建、續傳或略過），**不送任何寫入請求**。可選 `vehicle_type`（`CAR` 或 `MOTORCYCLE`）、`specified_dates`、`cutoff_date`。

**請求**

```http
POST /api/v1/tms/uploads
Idempotency-Key: tutorial-tms-uploads

{
  "batch": "批次A"
}
```

**輸出**（HTTP 404）

```json
{
  "code": "BATCH_NOT_FOUND",
  "message": "找不到輸入: 批次A",
  "details": {
    "available": []
  }
}
```

### `POST /tms/backfills` 交工：回填屬性

只替**已上傳**的照片補屬性（語意標籤、辨識框、方位角），不上傳照片。智慧覆寫，重跑不會重複寫入。

**請求**

```http
POST /api/v1/tms/backfills
Idempotency-Key: tutorial-tms-backfills

{
  "batch": "批次A"
}
```

**輸出**（HTTP 404）

```json
{
  "code": "BATCH_NOT_FOUND",
  "message": "找不到輸入: 批次A",
  "details": {
    "available": []
  }
}
```

### `POST /standard/uploads` 標準 JSONL 上傳

標準格式的上傳，用法同交工，沒有 `vehicle_type`。

**請求**

```http
POST /api/v1/standard/uploads
Idempotency-Key: tutorial-standard-uploads

{
  "batch": "批次A"
}
```

**輸出**（HTTP 404）

```json
{
  "code": "BATCH_NOT_FOUND",
  "message": "找不到輸入: 批次A",
  "details": {
    "available": []
  }
}
```

### `POST /standard/backfills` 標準：回填屬性

標準格式的回填。

**請求**

```http
POST /api/v1/standard/backfills
Idempotency-Key: tutorial-standard-backfills

{
  "batch": "批次A"
}
```

**輸出**（HTTP 404）

```json
{
  "code": "BATCH_NOT_FOUND",
  "message": "找不到輸入: 批次A",
  "details": {
    "available": []
  }
}
```


## 第 7 步：真正上傳會被護欄擋下（實際輸出）

真正寫入正式庫（`dry_run: false`）必須同時滿足所有護欄。下面是**缺少條件時真實的拒絕輸出**，**這些請求都沒有建立任務**：

### 缺 `confirm_target`

沒有確認目標伺服器。

**請求**

```http
POST /api/v1/pano/uploads

{
  "batch": "測試專案2",
  "dry_run": false
}
```

**輸出**（HTTP 422）

```json
{
  "code": "GUARD_REJECTED",
  "message": "非 dry-run 執行必須明確指定 --confirm-target <URL> 以確認目標伺服器",
  "details": {
    "guard": "confirm_target"
  }
}
```

### 缺 `title_prefix`

標題前綴不可為空，用來讓這批序列容易辨認與清理。

**請求**

```http
POST /api/v1/pano/uploads

{
  "batch": "測試專案2",
  "dry_run": false,
  "confirm_target": "http://192.168.61.1:3000"
}
```

**輸出**（HTTP 422）

```json
{
  "code": "GUARD_REJECTED",
  "message": "非 dry-run 執行時序列標題前綴 (--title-prefix) 不可為空字串",
  "details": {
    "guard": "title_prefix"
  }
}
```

### 埠不在白名單

預設只允許 3000；5000、5001、5446 一律禁用。

**請求**

```http
POST /api/v1/pano/uploads

{
  "batch": "測試專案2",
  "dry_run": false,
  "confirm_target": "http://192.168.61.1:5000",
  "title_prefix": "全景_"
}
```

**輸出**（HTTP 422）

```json
{
  "code": "GUARD_REJECTED",
  "message": "--confirm-target 與目標 URL 不符：傳入 'http://192.168.61.1:5000'，預期 'http://192.168.61.1:3000'",
  "details": {
    "guard": "confirm_target"
  }
}
```

### 超過單次上限

單次最多 100 張。

**請求**

```http
POST /api/v1/pano/uploads

{
  "batch": "測試專案2",
  "dry_run": false,
  "confirm_target": "http://192.168.61.1:3000",
  "title_prefix": "全景_",
  "limit": 101
}
```

**輸出**（HTTP 422）

```json
{
  "code": "VALIDATION_ERROR",
  "message": "請求參數不合法",
  "details": {
    "errors": [
      {
        "field": "body.limit",
        "reason": "Input should be less than or equal to 100",
        "type": "less_than_equal"
      }
    ]
  }
}
```

### 未知欄位（護欄不可由請求放寬）

請求模型拒絕所有未定義的欄位，所以沒有任何參數能放寬護欄，也不能指定狀態資料夾。

**請求**

```http
POST /api/v1/pano/uploads

{
  "batch": "測試專案2",
  "state_dir": "/tmp/x"
}
```

**輸出**（HTTP 422）

```json
{
  "code": "VALIDATION_ERROR",
  "message": "請求參數不合法",
  "details": {
    "errors": [
      {
        "field": "body.state_dir",
        "reason": "Extra inputs are not permitted",
        "type": "extra_forbidden"
      }
    ]
  }
}
```


## 第 8 步：真正上傳到正式環境，並逐張驗證

這一步**會寫入正式環境**（`http://192.168.61.1:3000`）。要先做到：容器的 `.env` 有 `GEOVISIO_API_TOKEN` 與 `ENABLE_AUTH=true`（預設的部署沒有，所以預設沒有寫入的能力）、取得負責人同意、確認這批資料可以公開。

上傳的步驟是：**先上傳少量 → 驗證 → 沒問題再接續上傳全部 → 再驗證一次**。

### 8.1 先只上傳 5 張（`limit: 5`）

第一次真正上傳，用最小的量，萬一有問題，只要處理 5 張。`confirm_target` 必須和設定的網址一模一樣，`title_prefix` 不能是空白。

**請求**

```http
POST /api/v1/pano/uploads
Idempotency-Key: real-upload-limit5-001

{
  "batch": "測試專案2",
  "dry_run": false,
  "confirm_target": "http://192.168.61.1:3000",
  "title_prefix": "__test_360_",
  "limit": 5,
  "concurrency": 1
}
```

回 `202` 與 `job_id`（`job_20261228T035334Z_dcd94fae`），約 30 秒後，`GET /jobs/{job_id}` 的結果（節錄）：

```json
{
  "id": "job_20261228T035334Z_dcd94fae",
  "status": "succeeded",
  "params": {
    "batch": "測試專案2",
    "title_prefix": "__test_360_",
    "confirm_target": "http://192.168.61.1:3000",
    "limit": 5,
    "concurrency": 1,
    "dry_run": false
  },
  "result": {
    "dry_run": false,
    "exit_code": 0,
    "tail": [
      "上傳完成: 成功=5, 狀態檔跳過=0, HTTP 409 跳過=0, 失敗=0, 辨識框已寫入=0, 辨識框已存在略過=0",
      "序列隱藏狀態:",
      "  - [skipped_disabled] sequence_id=test-prepare-002 | collection_id=7de08435-1661-4bd3-9b03-7332ad09a4d3 | hide_new_sequences=False，維持預設可見度"
    ]
  }
}
```

日誌裡的摘要：

```text
上傳完成: 成功=5, 狀態檔跳過=0, HTTP 409 跳過=0, 失敗=0, 辨識框已寫入=0, 辨識框已存在略過=0
```

`成功=5` 表示 5 張都傳上去了。序列在 GeoVisio 的 ID，會登記在 `GET /pano/collections`（見下）。

`GET /pano/collections`（上傳完成之後）：

```json
{
  "items": [
    {
      "collection_id": "7de08435-1661-4bd3-9b03-7332ad09a4d3",
      "sequence_id": "test-prepare-002",
      "title": "__test_360_前處理測試二",
      "created_at": "2026-12-28T03:53:37.399Z",
      "protected": false
    }
  ],
  "unreadable_lines": 0,
  "protected_ids": [
    "a581d3fe-7656-4dd9-a6e7-7ce04d7d2b2d",
    "f5b47c7f-93c8-47cc-b156-be79e661e10c"
  ]
}
```

### 8.2 驗證這 5 張（只發 GET，不寫入）

**請求**

```http
POST /api/v1/pano/verify
Idempotency-Key: verify-real-001

{
  "batch": "測試專案2",
  "collection_id": "7de08435-1661-4bd3-9b03-7332ad09a4d3"
}
```

結果（`result.report`，節錄）：

```json
{
  "passed": false,
  "checks": {
    "count_matches": false,
    "no_duplicates": true,
    "all_ready": true,
    "all_360": true,
    "size_7680x3840": true,
    "heading_within_tol": true,
    "annotation_counts_match": true,
    "no_unmapped_items": true,
    "tiles_ok": true
  },
  "expected_count": 2309,
  "server_count": 5,
  "collection_stats_items": 5,
  "tiles_checked": 5,
  "samples": {
    "missing": [
      "20250527014701010_000000006",
      "20250527014703012_000000007",
      "20250527014704013_000000008",
      "…（共 10 筆，其餘略）"
    ],
    "extra": [],
    "duplicates": []
  },
  "problem_counts": {
    "missing": 2304,
    "extra": 0,
    "not_ready": 0,
    "not_360": 0,
    "wrong_size": 0,
    "heading_mismatch": 0,
    "annotation_mismatch": 0,
    "unmapped_items": 0,
    "bad_tiles": 0
  },
  "collection_id": "7de08435-1661-4bd3-9b03-7332ad09a4d3"
}
```

怎麼讀這份結果：

1. `passed` 是 `false`，因為 `count_matches` 是 `false`：伺服器只有 5 張，`records.jsonl` 有 2309 筆（`expected_count`）。**這只是因為我們還沒傳完。**
2. 其他檢查（`all_ready`、`all_360`、`size_7680x3840`、`heading_within_tol`、`tiles_ok` 等）全部是 `true`，代表**已經上傳的 5 張，內容都是對的**。
3. 任務的 `status` 是 `succeeded`：驗證有做完，不代表驗證通過。

### 8.3 接續上傳其餘的照片：重送同一個請求

驗證沒問題，就把 `limit` 改成 100，**重複送出同一個請求**。狀態檔記錄了已經傳完的照片，每次會接著傳下一批 100 張。**每一輪要用新的 `Idempotency-Key`**，否則會回到上一輪的任務。

**請求**（每一輪只有 `Idempotency-Key` 不一樣）

```http
POST /api/v1/pano/uploads
Idempotency-Key: real-upload-all-01

{
  "batch": "測試專案2",
  "dry_run": false,
  "confirm_target": "http://192.168.61.1:3000",
  "title_prefix": "__test_360_",
  "limit": 100,
  "concurrency": 1
}
```

實際的過程：

| 項目 | 數字 |
|---|---|
| 送出的請求次數 | 25 次：第一次 5 張，中間 23 次各 100 張，最後一次 4 張 |
| 每輪（100 張）耗時 | 約 7.5 到 10 分鐘（每張約 4.5 秒） |
| 累計 | 5 + 2300 + 4 = 2309 張 |
| 失敗、409 | 都是 0 |
| 整批耗時 | 約 3 小時 |

**中途被打斷也沒關係**：這次中間曾經因為開發機的程式被中斷，只要重送同一個請求，就會從狀態檔記錄的地方繼續，沒有重複上傳（日誌裡的「狀態檔跳過」剛好等於前面已經上傳的張數）。

最後一輪（只剩 4 張，`job_20261228T070332Z_715c8708`）的摘要：

```text
上傳完成: 成功=4, 狀態檔跳過=2305, HTTP 409 跳過=0, 失敗=0, 辨識框已寫入=0, 辨識框已存在略過=0
```

`狀態檔跳過=2305` 加上 `成功=4`，就是全部 2309 張。

### 8.4 全部傳完後，再驗證一次

**請求**

```http
POST /api/v1/pano/verify
Idempotency-Key: verify-real-002

{
  "batch": "測試專案2",
  "collection_id": "7de08435-1661-4bd3-9b03-7332ad09a4d3"
}
```

結果（`result.report`，節錄）：

```json
{
  "passed": false,
  "checks": {
    "count_matches": true,
    "no_duplicates": true,
    "all_ready": true,
    "all_360": true,
    "size_7680x3840": true,
    "heading_within_tol": false,
    "annotation_counts_match": true,
    "no_unmapped_items": true,
    "tiles_ok": true
  },
  "expected_count": 2309,
  "server_count": 2309,
  "collection_stats_items": 2309,
  "tiles_checked": 20,
  "samples": {
    "missing": [],
    "extra": [],
    "duplicates": [],
    "heading_mismatch": [
      "20250527022453013_000001422",
      "20250527022514001_000001443"
    ]
  },
  "problem_counts": {
    "missing": 0,
    "extra": 0,
    "not_ready": 0,
    "not_360": 0,
    "wrong_size": 0,
    "heading_mismatch": 2,
    "annotation_mismatch": 0,
    "unmapped_items": 0,
    "bad_tiles": 0
  },
  "collection_id": "7de08435-1661-4bd3-9b03-7332ad09a4d3"
}
```

怎麼讀：

1. `count_matches`、`no_duplicates`、`all_ready`、`all_360`、`size_7680x3840`、`tiles_ok` 等都是 `true`：2309 張一張不少、沒有重複、全部處理完成、都是 360、尺寸正確、圖磚可以讀取（抽查 20 張）。
2. **只有 `heading_within_tol`（方位角）是 `false`**：2309 張裡有 2 張的方位角，和 `records.jsonl` 差超過預設的 1.0 度（`samples.heading_mismatch` 列出是哪兩張）。

### 8.5 方位角有幾張不符，怎麼辦？

先弄清楚是「真的錯了」，還是「只是差一點點」：

1. 伺服器只儲存**整數度**的方位角，所以和 `records.jsonl` 的小數，本來就可能差到 1 度。
2. 這 2 張都在正北附近（伺服器上是 357 度與 359 度），這個位置的差一點點，容易超過門檻。
3. 把 `heading_tol` 放寬到 2.0 度再驗證一次（請求多帶 `"heading_tol": 2.0`）：其中 1 張通過了，**只剩 1 張差超過 2 度**。
4. 2309 張只有 1 張超過 2 度，對街景瀏覽幾乎看不出來，所以這次決定保持現狀。真的想修，可以用 `POST /pano/heading`（要 `confirm_target` 與 `title_prefix`），修完再驗證一次；但如果差異來自取整數，修了也不一定會變。

### 8.6 要把這批序列刪掉怎麼辦？

這個服務**沒有提供刪除功能**，是刻意的。要刪除，只能直接對 GeoVisio 送 `DELETE /api/collections/{id}`，而且要先核對序列 ID、標題與照片數，**不要只靠標題**（可能有好幾個同名的序列）。刪除之後，這個序列所有的連結都會變成 404。

## 還想知道更多

| 想知道 | 看哪裡 |
|---|---|
| 31 支 API 的速查表 | [上傳API操作手冊 第 16 節](上傳API操作手冊.md#16-附錄31-支-api-速查) |
| 所有錯誤碼的意思與處理方式 | [上傳API操作手冊 第 13 節](上傳API操作手冊.md#13-錯誤速查) |
| 第一次上正式環境前要檢查什麼 | [上傳API操作手冊 第 15 節](上傳API操作手冊.md#15-上線前檢查清單) |
| 平面照片（交工 CSV、標準 JSONL）怎麼上傳 | [上傳API操作手冊 教學一與教學二](上傳API操作手冊.md#3-教學一第一次上傳標準-jsonl) |
| 服務怎麼部署、`.env` 怎麼設定 | [Docker部署手冊](Docker部署手冊.md) |
