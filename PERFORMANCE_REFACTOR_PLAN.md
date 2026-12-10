# GeovisioUpdate — 整合性評估報告與重構計畫

> 狀態：已大部分完成（2026-10-22 核對）

## 實作狀態核對總表（2026-10-22）

| # / 方案 | 重構項目 | 狀態 | 對應程式位置（檔案與函式／類別名稱） |
|---|---|---|---|
| #1 | Semaphore 套用 `batch_config['max_concurrent']` | 已完成 | `src/api/image_uploader.py` — `ImageUploader.upload_sequence` |
| #2 | `_load_keyname_cache` 保留 `LRUCache` 不被覆蓋為 `set` | 已完成 | `src/optimization/duplicate_checker.py` — `DuplicateChecker._load_keyname_cache` |
| #3 | `wait_for_resources` 輪詢間隔改讀 `self.check_interval` | 已完成 | `src/optimization/resource_monitor.py` — `ResourceMonitor.wait_for_resources` |
| #4 | KeyName 與 MD5 改用 `ANY($1)` 批次預載取代逐筆查詢 | 已完成 | `src/optimization/duplicate_checker.py` — `DuplicateChecker.preload_keynames`、`preload_md5s`、`get_sequence_db_state` |
| #5 | 續傳搜尋快取 `get_all_collections(use_cache=True)` 並支援分頁（主流程改以 DB 反查優先） | 已完成 | `src/api/geovisio_api_client.py` — `GeoVisioAPIClient.get_all_collections`、`find_collection_by_sequence`；`src/optimization/duplicate_checker.py` — `DuplicateChecker.get_sequence_db_state` |
| #6 | `job_queue` 全表 `COUNT(*)` 查詢優化 | 部分完成 | `src/optimization/resource_monitor.py` — `ResourceMonitor.check_resources`（已加 5 秒 TTL 快取，`get_job_queue_count` 仍執行 `SELECT COUNT(*) FROM job_queue`，預計於 P3 改接 `/api/jobs/stats`） |
| #7 | 擴大 `asyncpg` 連線池並由 Pipeline 共用單一連線池 | 已完成 | `src/upload_pipeline.py` — `GeoVisioUploadPipeline.initialize`；`src/optimization/duplicate_checker.py` — `DuplicateChecker.initialize`；`src/optimization/resource_monitor.py` — `ResourceMonitor.initialize` |
| #8 | CSV 讀取與資料前處理改用 `asyncio.to_thread` 避免阻塞 Event Loop | 已完成 | `src/upload_pipeline.py` — `GeoVisioUploadPipeline.process_csv` |
| #9 | `save_reports` 內部 CSV 寫檔改用 `asyncio.to_thread` | 已完成 | `src/reporting/failure_tracker.py` — `FailureTracker.save_reports` |
| #10 | `calculate_distance_differences` 向量化座標轉換與歐式距離計算 | 已完成 | `src/preprocessing/gps_preprocessor.py` — `GPSDataPreprocessor.calculate_distance_differences` |
| #11 | `split_into_sequences` 改用向量化條件與 `cumsum()` 取代 `iterrows()` | 已完成 | `src/preprocessing/gps_preprocessor.py` — `GPSDataPreprocessor.split_into_sequences` |
| #12 | `TCPConnector.limit_per_host` 提高為 `max(MAX_CONCURRENT_UPLOADS * 2, 20)` | 已完成 | `src/upload_pipeline.py` — `GeoVisioUploadPipeline.initialize` |
| #13 | `tenacity` 限制僅對 `RETRYABLE_EXCEPTIONS` 重試並預綁定重試器 | 已完成 | `src/api/image_uploader.py` — `RETRYABLE_EXCEPTIONS`、`ImageUploader.__init__` (`self._upload_with_retry`) |
| #14 | 序列間與批次間延遲改為 Resource-Aware（Queue `safe` 時跳過等待） | 已完成 | `src/upload_pipeline.py` — `GeoVisioUploadPipeline._resource_aware_sleep`；`src/api/image_uploader.py` — `ImageUploader._sleep_between_batches` |
| #15 | `CSVEncodingConverter.convert_directory` 改用 `ThreadPoolExecutor` 平行化 | 已完成 | `src/preprocessing/csv_encoding_converter.py` — `CSVEncodingConverter.convert_directory` |
| #16 | URL 下載計算 MD5 加上 `tenacity` 重試機制 | 已完成 | `src/optimization/duplicate_checker.py` — `DuplicateChecker._download_and_hash`、`calculate_md5_from_url` |
| #17, #18 (方案 1–5) | 新增 `StandardImageRecord` (`ImageRecord` 別名)，縮減 `_upload_single_image_impl` 與 `safe_upload_image` 參數並修正 retry 回呼 | 已完成 | `src/models/schema.py` — `StandardImageRecord` (`ImageRecord`)、`StandardImageRecord.from_row`；`src/api/image_uploader.py` — `ImageUploader._upload_single_image_impl`、`safe_upload_image`、`_log_retry_attempt`、`_log_retry_exhausted`、`upload_sequence` |
| #19 | `ImageUploader.__init__` 5 個依賴參數封裝（原列次要候選） | 未完成 | `src/api/image_uploader.py` — `ImageUploader.__init__` |
| #20 | `GeoVisioAPIClient.create_collection` 選填參數精簡（原列次要候選） | 未完成 | `src/api/geovisio_api_client.py` — `GeoVisioAPIClient.create_collection`（為向下相容仍保留選填參數簽名） |
| #21 (方案 6) | `Settings` 9 個批次分級常數整合為 `BatchTier` 與 `BATCH_TIERS` | 已完成 | `src/config/settings.py` — `BatchTier`、`Settings.BATCH_TIERS`、`Settings.get_batch_config`、`Settings.print_config` |

## Context

這是對 GeoVisio 批次上傳系統的持續評估，分兩輪進行：

- **第一輪**（已完成）：效能評估，找出 16 項效能相關問題，修復其中 3 個「設定寫了但沒生效」的明顯 bug（分支 `fix/upload-perf-bugs`，commit `e08a955`）。
- **第二輪**（規劃中）：減少變數和輸入參數的數量，目標是簡化函式簽名、減少 `Settings` class 裡零散的設定變數，降低參數傳錯順序的風險。

分支策略：另開新分支 `refactor/image-uploader-params`（已從 `main` 建立，與 `fix/upload-perf-bugs` 分開，各自獨立 PR，目前分支上尚無任何程式碼變更）。

## 整合性評估報告

### A. 效能 — 明顯行為錯誤（已修復，分支 `fix/upload-perf-bugs`）
1. `src/api/image_uploader.py:514` — semaphore 未套用 `batch_config['max_concurrent']` → 已修
2. `src/optimization/duplicate_checker.py:190` — LRUCache 被覆蓋成一般 set → 已修
3. `src/optimization/resource_monitor.py:164` — 輪詢間隔寫死 30 秒 → 已修

### B. 效能 — 資料庫 N+1 / 查詢效率（待處理）
4. `duplicate_checker.py` MD5、KeyName 檢查逐筆查詢，無 `IN`/`ANY` 批次查詢
5. `geovisio_api_client.py:320` 每次續傳判斷都 `get_all_collections()` 全量拉取＋寫本地 JSON
6. `resource_monitor.py` 每次呼叫都對 `job_queue` 全表 `COUNT(*)`
7. `duplicate_checker.py` 的 `asyncpg` pool `min=2/max=5`、`resource_monitor.py` 的 `min=1/max=3` 偏小

### C. 效能 — Event loop 阻塞（待處理）
8. `upload_pipeline.py:170` CSV 編碼轉換與資料前處理未包 `asyncio.to_thread`
9. `failure_checker.py` 的 `save_reports` 標記 `async def` 但內部無實際 `await`

### D. 效能 — 演算法可向量化（待處理）
10. `image_data_preprocessor.py` 的 `calculate_distance_differences` 用 `df.apply(axis=1)` 逐列轉座標
11. `image_data_preprocessor.py` 的 `split_into_sequences` 用 `df.iterrows()` 逐列處理

### E. 效能 — 設定與資源配置（待處理）
12. `TCPConnector(limit_per_host=10)` 與 `MAX_CONCURRENT_UPLOADS=10` 相同
13. tenacity 對所有未知例外都重試 3 次
14. `upload_pipeline.py` 大量固定 `sleep`（序列間 2s、批次間 5-15s、跨日 120s）
15. `csv_encoding_converter.py` 每次轉檔同步 `shutil.copy2` 備份，`convert_directory` 未平行化
16. MD5 下載失敗無重試，直接跳過但仍嘗試上傳

### F. 參數/變數精簡 — 函式參數過多（本輪計畫處理項目 17、18）
17. `ImageUploader.safe_upload_image`（`src/api/image_uploader.py:393`）— 10 個參數
18. `ImageUploader._upload_single_image_impl`（`src/api/image_uploader.py:269`）— 9 個參數，與 #17 幾乎是同一組值的重複組裝
    - `keyname, gps_time, gps_x, gps_y, speed, img_url, seq` 7 個參數屬於同一張影像記錄；`gps_x, gps_y, speed` 三個連續 float 全靠位置傳遞，容易傳錯順序
    - `session` 參數恆等於 `self.session`（`__init__` 第 207 行），是多餘的重複傳遞
    - 呼叫端 `upload_sequence`（第 537-541 行）每次手動從 DataFrame row 拆出 6 個欄位傳入
    - 三個 tenacity retry 回呼（`_log_retry_error` L242、`_log_retry_attempt` L439、`_log_retry_exhausted` L455）用 `retry_state.args[1]`/`args[2]` **猜測**參數位置，脆弱

### G. 參數/變數精簡 — 次要候選（本輪不動，供後續參考）
19. `ImageUploader.__init__`（L187）5 個依賴物件參數 — 只有 1 處呼叫且皆用具名參數，效益低
20. `GeoVisioAPIClient.create_collection`（`geovisio_api_client.py:174`）5 個參數 — 呼叫端已用具名參數，效益低

### H. 參數/變數精簡 — Settings 變數數量（本輪計畫處理項目 21）
21. `Settings` class 共 51 個屬性，其中批次分級佔 11 個。逐一確認後：
    - `SEQUENCE_SMALL_THRESHOLD` / `SEQUENCE_MEDIUM_THRESHOLD` 在 `sequence_batch_handler.py:47-48` 有獨立用途（序列分類統計），**不能**併掉
    - `BATCH_SIZE/DELAY/CONCURRENT` × `SMALL/MEDIUM/LARGE` 這 9 個常數，經 grep 確認只有 `settings.py` 自己在用（`get_batch_config()` 和 `print_config()`），可以安全合併成 1 個結構化的 `BATCH_TIERS` 屬性，**不需要**更動 `config.toml`/`.env.example` 的環境變數名稱，風險低

## 規劃中的修復方案（尚未實作）

### 1. `src/api/image_uploader.py` — 新增 `ImageRecord` dataclass

放在檔案頂部 import 之後：
```python
from dataclasses import dataclass
from typing import Any

@dataclass(frozen=True)
class ImageRecord:
    keyname: str
    gps_time: Any
    gps_x: float
    gps_y: float
    speed: float
    img_url: str
    seq: int

    @classmethod
    def from_row(cls, row: "pd.Series", seq: int) -> "ImageRecord":
        return cls(
            keyname=row['KeyName'],
            gps_time=row['GPSTime'],
            gps_x=row['GPS_X'],
            gps_y=row['GPS_Y'],
            speed=row['speed'],
            img_url=row['url'],
            seq=seq,
        )
```

### 2. `_upload_single_image_impl`（L269）— 9 → 2 個參數

```python
async def _upload_single_image_impl(self, collection_id: str, record: ImageRecord) -> bool:
```
- 移除 `session` 參數，內部改用 `self.session`
- 函式體內所有影像欄位改讀 `record.keyname` / `record.gps_time` / `record.gps_x` / `record.gps_y` / `record.speed` / `record.img_url` / `record.seq`
- `dedup_checker.should_skip_upload(...)` 的 `session=session` 改成 `session=self.session`

### 3. `safe_upload_image`（L393）— 10 → 3 個參數

```python
async def safe_upload_image(self, semaphore: asyncio.Semaphore, collection_id: str, record: ImageRecord) -> bool:
```
- 移除 `session` 參數與展開的 6 個影像欄位參數
- 內部 `upload_with_retry(session, collection_id, keyname, gps_time, gps_x, gps_y, speed, img_url, seq)` 改成 `upload_with_retry(collection_id, record)`
- `except Exception` 區塊的 log 用 `record.keyname`

### 4. 三個 retry 回呼函式改讀具名屬性

`_upload_single_image_impl` 現在只剩 `(collection_id, record)` 兩個位置參數（`self` 已綁定不計入），所以 `retry_state.args[0]` = `collection_id`、`retry_state.args[1]` = `record`：
```python
if hasattr(retry_state, 'args') and len(retry_state.args) >= 2:
    collection_id, record = retry_state.args[0], retry_state.args[1]
    keyname = record.keyname
```
取代 `_log_retry_error`（L242）、`_log_retry_attempt`（L439）、`_log_retry_exhausted`（L455）內原本 `args[1]`/`args[2]` 的猜測寫法。

### 5. 呼叫端 `upload_sequence`（L530-542）

```python
for index, row in batch_df.iterrows():
    if pd.isna(row.get('KeyName')) or pd.isna(row.get('GPSTime')):
        total_failed += 1
        continue
    record = ImageRecord.from_row(row, int(index) + 1)
    task = self.safe_upload_image(semaphore, collection_id, record)
    tasks.append(task)
```

### 6. `src/config/settings.py` — 批次分級常數整合成 `BATCH_TIERS`

新增 dataclass 與整合後的屬性（放在現有 `SEQUENCE_SMALL_THRESHOLD`/`SEQUENCE_MEDIUM_THRESHOLD` 之後、取代原本 9 個 `BATCH_SIZE/DELAY/CONCURRENT_*` 常數）：
```python
from dataclasses import dataclass

@dataclass(frozen=True)
class BatchTier:
    name: str
    batch_size: int
    batch_delay: int
    max_concurrent: int

BATCH_TIERS: tuple = (
    BatchTier(
        "小型序列",
        _env_int("BATCH_SIZE_SMALL", "batch.small.size", 100),
        _env_int("BATCH_DELAY_SMALL", "batch.small.delay", 5),
        _env_int("CONCURRENT_SMALL", "batch.small.concurrent", 5),
    ),
    BatchTier(
        "中型序列",
        _env_int("BATCH_SIZE_MEDIUM", "batch.medium.size", 50),
        _env_int("BATCH_DELAY_MEDIUM", "batch.medium.delay", 10),
        _env_int("CONCURRENT_MEDIUM", "batch.medium.concurrent", 3),
    ),
    BatchTier(
        "大型序列",
        _env_int("BATCH_SIZE_LARGE", "batch.large.size", 30),
        _env_int("BATCH_DELAY_LARGE", "batch.large.delay", 15),
        _env_int("CONCURRENT_LARGE", "batch.large.concurrent", 2),
    ),
)
```
`get_batch_config()`（L284）改為：
```python
@classmethod
def get_batch_config(cls, size: int) -> dict:
    if size < cls.SEQUENCE_SMALL_THRESHOLD:
        tier, desc = cls.BATCH_TIERS[0], f"小型序列 (< {cls.SEQUENCE_SMALL_THRESHOLD} 張)"
    elif size < cls.SEQUENCE_MEDIUM_THRESHOLD:
        tier, desc = cls.BATCH_TIERS[1], f"中型序列 ({cls.SEQUENCE_SMALL_THRESHOLD}–{cls.SEQUENCE_MEDIUM_THRESHOLD} 張)"
    else:
        tier, desc = cls.BATCH_TIERS[2], f"大型序列 (> {cls.SEQUENCE_MEDIUM_THRESHOLD} 張)"
    return {
        "batch_size": tier.batch_size,
        "batch_delay": tier.batch_delay,
        "max_concurrent": tier.max_concurrent,
        "description": desc,
    }
```
`print_config()`（L335-337）改為迴圈：
```python
for tier in cls.BATCH_TIERS:
    print(f"{tier.name + '批次':<35}: {tier.batch_size} 張/批，並發 {tier.max_concurrent}")
```
env var 名稱（`BATCH_SIZE_SMALL` 等）與 `config.toml` 的 `[batch.small]` 等 key 完全不變，`.env.example`／README 不需更動。淨效果：`Settings` 類別層級屬性數從 51 降到 43（9 個扁平常數 → 1 個 `BATCH_TIERS`）。

## 影響範圍確認（gitnexus，已於規劃階段查過）

- `safe_upload_image`：風險 LOW，唯一呼叫者 `upload_sequence`
- `_upload_single_image_impl`：風險 LOW，僅被 `safe_upload_image` 透過 tenacity `retry()` 動態包裝呼叫
- `Settings.get_batch_config` / `print_config`：純內部重構，對外回傳的 dict 結構不變，`sequence_batch_handler.py` 等既有消費端不需修改

## 驗證方式（實作時執行）

- `python -m py_compile src/api/image_uploader.py src/config/settings.py`：語法檢查
- `PYTHONIOENCODING=utf-8 .venv/Scripts/python.exe -m src.config.settings`：確認 `BATCH_TIERS` 整合後 `print_config()` 輸出的批次資訊與整合前一致（100/5/5、50/10/3、30/15/2）
- 沿用上一輪手法，寫隔離驗證腳本（stub 掉未裝套件）驗證：
  - `ImageRecord.from_row()` 正確對應 6 個欄位 + seq
  - `safe_upload_image` / `_upload_single_image_impl` 簽名確實縮減，內部改用 `self.session`
  - retry 回呼函式在模擬 `retry_state.args = (collection_id, record)` 時能正確取出 `keyname`
  - `Settings.get_batch_config(50)` / `get_batch_config(1000)` / `get_batch_config(5000)` 回傳的 dict 與整合前數值一致（100/5/5、50/10/3、30/15/2）
- 修改後執行 `gitnexus_detect_changes()`，確認只有預期符號被觸及
- 若有現成整合測試或 `src/test_api.py` 可手動跑一次確認實際上傳流程未壞（需要實際 GeoVisio 環境，若無法連線則以程式碼審閱 + 隔離驗證為主）
