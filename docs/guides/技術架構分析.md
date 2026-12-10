# GeovisioUpdate 技術架構分析

## 1. 專案定位

把街景影像（本機 JPG 檔加上 CSV 裡的 GPS 中繼資料）批次上傳到自架的 **GeoVisio / Panoramax**（開源街景平台），支援斷點續傳、去重和依伺服器負載自動調速。

| 項目 | 內容 |
|------|------|
| 語言 / 執行環境 | Python 3.10、`.venv`，全程 `asyncio` |
| HTTP | `aiohttp`（整個 pipeline 共用同一個 `ClientSession`） |
| DB | `asyncpg` 直接連 GeoVisio 的 PostgreSQL（用來去重、續傳判斷、看 Job Queue） |
| 資料處理 | `pandas` / `numpy`、`pyproj`（WGS84 → TWD97 EPSG:3826，算距離用） |
| 可靠性 | `tenacity` 指數退避、自訂例外 `RetryableUploadError` / `ImageAlreadyExistsError` |
| 設定 | `.env`（環境特定值）> `config.toml`（可調參數）> 程式內預設值，統一由 [`Settings`](file:///D:/MyProject/GeovisioUpdate/src/config/settings.py) 管理 |
| 監控 | Hawser（Docker Remote API 代理，port 2376）監看容器 CPU/記憶體 → Discord 告警 |
| 入口 | `python -m src.main` |

## 2. 部署拓撲

```mermaid
flowchart LR
    U["上傳腳本 192.168.61.2"] -->|"HTTP REST + Bearer JWT"| API["GeoVisio API :5001 (Gunicorn)"]
    U -->|"asyncpg :5432"| PG[("PostgreSQL geovisio")]
    U -->|"HTTP :2376"| HW["Hawser (Docker API proxy)"]
    U -->|"HTTPS"| DC["Discord Bot API"]
    API --> PG
    W["background-worker"] -->|"消化 job_queue"| PG
    HW -.監控.-> API
```

## 3. 模組分層

```mermaid
flowchart TD
    main["main.py"] --> pipe["upload_pipeline.py / GeoVisioUploadPipeline"]
    main --> dm["monitoring/docker_monitor.py / HawserDockerMonitor (背景 task)"]
    pipe --> pre["preprocessing/ (csv_encoding_converter, gps_preprocessor)"]
    pipe --> api["api/geovisio_api_client.py"]
    pipe --> up["api/image_uploader.py"]
    up --> dup["optimization/duplicate_checker.py"]
    up --> rm["optimization/resource_monitor.py"]
    up --> sbh["optimization/sequence_batch_handler.py"]
    up --> ft["reporting/failure_tracker.py"]
    pipe --> cfg["config/settings.py + config.toml + .env"]
    tools["tools/ check_duplicates, delete_all_duplicates (獨立 CLI, 直接操作 DB)"] --> cfg
```

| 層 | 主要元件 | 職責 |
|----|---------|------|
| 協調層 | [`GeoVisioUploadPipeline`](file:///D:/MyProject/GeovisioUpdate/src/upload_pipeline.py#L56) | 建立 Session、DI 注入子模組，跑 CSV → 日期 → 序列三層迴圈，產生報告、清理資源 |
| 前處理 | `convert_csv_encoding`、[`GPSDataPreprocessor`](file:///D:/MyProject/GeovisioUpdate/src/preprocessing/gps_preprocessor.py#L26) | 轉檔編碼；KeyName 去重，從 KeyName 解析出 GPSTime，算時間差/距離差，依閾值切出 `group_id` |
| API 層 | [`GeoVisioAPIClient`](file:///D:/MyProject/GeovisioUpdate/src/api/geovisio_api_client.py#L39) | `/api/collections` 的 CRUD、分頁拿 items、靠 keywords 比對找 Collection（續傳用） |
| 上傳層 | [`ImageUploader`](file:///D:/MyProject/GeovisioUpdate/src/api/image_uploader.py#L208) | 分批、用 Semaphore 控制並發、multipart POST `/api/collections/{id}/items`、tenacity 重試 |
| 優化層 | `DuplicateChecker` / `ResourceMonitor` / `SequenceBatchHandler` | KeyName + MD5 去重（LRU 快取，批次 `ANY($1)` 預載）；用 `COUNT(*) FROM job_queue` 決定 safe/warning/critical 並調速；依序列大小選批次策略 |
| 報告 | `FailureTracker` | 記錄上傳失敗，輸出 `logs/*_upload_failures.csv` |

子模組（failure_tracker、dedup、resource_monitor、seq_handler）都用 `get_xxx()` **惰性 singleton** 取得。

## 4. 主流程

```mermaid
sequenceDiagram
    participant P as Pipeline
    participant Pre as Preprocessor
    participant D as DuplicateChecker(DB)
    participant A as APIClient
    participant Up as ImageUploader
    participant R as ResourceMonitor(DB)

    P->>Pre: to_thread(convert_csv_encoding / data_preprocessing)
    Pre-->>P: DataFrame(KeyName, GPSTime, GPS_X/Y, group_id, speed, url...)
    loop 每個日期 (SPECIFIED_DATES / CUTOFF_DATE 過濾)
        loop 每個 group_id 序列
            P->>D: 第一張 KeyName 是否已在 pictures
            alt 已存在
                P->>A: find_collection_by_sequence (keywords 比對)
                P->>A: get_uploaded_keynames → 算出待傳的差集
            else 新序列
                P->>A: POST /api/collections
            end
            P->>Up: upload_sequence(pending_df, collection_id)
            loop 每批
                Up->>R: check_resources / wait_for_resources
                Up->>D: preload_keynames (批次 ANY 查詢)
                Up->>A: 並發 POST items (multipart：picture + override_lat/lon/time + position)
            end
            P->>R: _resource_aware_sleep (Queue 安全就跳過延遲)
        end
    end
    P->>P: print_final_summary / save_reports / cleanup
```

**重試策略**：5xx 和網路錯誤 → `RetryableUploadError` → tenacity 退避重試；409 或去重命中 → `ImageAlreadyExistsError`，算成功；其他 4xx 和程式錯誤 → 直接失敗，不重試。

## 5. 認證

GeoVisio 內部的 **HS256 JWT**（用 `FLASK_SECRET_KEY` 簽發，`sub` = `tokens` 表的 id），跟 Keycloak 無關。手動產生後放到 `.env` 的 `GEOVISIO_API_TOKEN`，設 `ENABLE_AUTH=true` 啟用。

## 6. 閱讀程式碼時注意到的潛在問題（尚未驗證）

> [!WARNING]
> 以下是靜態閱讀時的觀察，還沒實際執行驗證。

1. **編碼前後不一致**：[`convert_to_utf8`](file:///D:/MyProject/GeovisioUpdate/src/preprocessing/csv_encoding_converter.py#L78-L159) 會把 CSV 轉成 UTF-8 寫回原檔，但 [`preprocess`](file:///D:/MyProject/GeovisioUpdate/src/preprocessing/gps_preprocessor.py#L259-L263) 卻用 `encoding='cp950', errors='replace'` 讀。KeyName 是 ASCII 所以不受影響，但中文欄位或欄位名稱可能變成亂碼。
2. **選填欄位被當成必填讀取**：`preprocess` 把 `speed`、`url` 當選填欄位，但 [`ImageRecord.from_row`](file:///D:/MyProject/GeovisioUpdate/src/api/image_uploader.py#L193-L202) 直接用 `row['speed']`、`row['url']`。CSV 沒有這兩欄時會丟 KeyError，被當成「非預期錯誤」，整個序列的每一張都會失敗。
3. **續傳搜尋沒處理分頁**：[`find_collection_by_sequence`](file:///D:/MyProject/GeovisioUpdate/src/api/geovisio_api_client.py#L317-L364) 只打一次 `GET /api/collections`，沒跟 `next` link。Collection 一多就可能找不到既有的，結果另建新 Collection，造成重複上傳。
4. **`position` 用的是 DataFrame 原始 index**：`seq = int(index) + 1` 是整份 CSV 的列號，不是序列內的順序。續傳時位置還是一致，但數字不連續。
5. **`PERFORMANCE_REFACTOR_PLAN.md` 已過時**：檔案標註「草稿、尚未實作」，但 `ImageRecord`、`BatchTier`、批次 `ANY` 查詢、`asyncio.to_thread` 等項目在 `main` 都已經實作了。
6. `job_queue` 每次都跑全表 `COUNT(*)`（有 5 秒快取緩解）；兩個 asyncpg pool（dedup、resource）各自建立，沒有共用。

## 7. Git 狀態

- 目前分支：`main`。另有 `dev*`、`fix/upload-perf-bugs`、`refactor/upload-pipeline-improvements` 等分支
- Remote：`GitHub` 和 `TMSDI` 兩個
- 規範：不直接 push `main`；改任何 symbol 前要先跑 GitNexus impact 分析
