# GeoVisio 2.15.1 升級 P1：舊 bug 迴歸確認與修正（交付 Gemini 修正）

**專案：** GeovisioUpdate（Python 3.10、全非同步 `asyncio + aiohttp + asyncpg`）

**前置條件：** P0 預檢已完成，且 Peter 已回覆「繼續」。

**背景：** `docs/architecture_overview.md` 第 6 節列出 6 項靜態閱讀時發現的問題。分支 `upgrade/geovisio-2.15` 已有「標準化資料契約 + Adapter + 回填引擎」的 3 個 commit，**多數問題已經被順手修掉**。我們已核對過現行程式碼，結果如下：

| # | 原問題 | 現況（已核對） | 這份文件的處理 |
|---|---|---|---|
| 1 | 轉 UTF-8 後用 cp950 讀取，中文亂碼 | `GPSDataPreprocessor._read_csv_auto_encoding` 已依序嘗試 `utf-8-sig`、`utf-8`、`cp950`、`big5`；pipeline 已不呼叫 `convert_csv_encoding` | Task 2 補迴歸測試 |
| 2 | `speed`、`url` 選填卻被當必填 | 舊 `ImageRecord.from_row` 已不存在，改為 `StandardImageRecord.from_row`（`src/models/schema.py`） | Task 2 補迴歸測試，**要實際驗證缺欄位不會丟例外** |
| 3 | 續傳搜尋只比對 `keywords`、沒處理分頁 | 已改 DB 反查為主；`find_collection_by_sequence` 保留為 fallback，比對 title + keywords。**但 `get_all_collections` 仍只打一次 `GET /api/collections`，沒有分頁** | **Task 1 修正** |
| 4 | `position` 用 DataFrame 全域 index | 已改 `seq=rank`（序列內 1..N） | Task 2 補迴歸測試 |
| 5 | `PERFORMANCE_REFACTOR_PLAN.md` 過時 | 檔案仍在根目錄，仍標「草稿，尚未實作」 | **Task 3 處理** |
| 6 | `job_queue` 全表 `COUNT(*)`、兩個 pool | 共用 pool 已完成；`COUNT(*)` 仍在 `src/optimization/resource_monitor.py` | **不在 P1 處理**，P3 改用 `/api/jobs/stats` |

## 全域限制

- 分支必須是 `upgrade/geovisio-2.15`。**絕不 push、絕不 merge 到 `main`。**
- 設定集中在 `Settings`，其他模組用 `Settings.ATTR`，不得呼叫 `os.getenv()`。
- 非同步用 `async/await + aiohttp`；`ClientSession` 由 `GeoVisioUploadPipeline` 建立並注入，子模組不得自建。
- 重試用 `tenacity`，不手寫 sleep-retry。
- 程式碼注釋、commit 說明用繁體中文。Commit 前讀 `~/.gitmessage`；首行 ≤ 50 字元；一個 commit 一件事。
- 驗證：`.venv\Scripts\python.exe -m pytest -q`，加上 `.venv\Scripts\python.exe -m ruff check <改動的檔案>`。
- 改任何 symbol 前，有 GitNexus 就先跑 `impact`；沒有就 grep 全部呼叫端，列在 commit 說明。
- 單元測試用 mock，**不得打正式機**。
- **這次不要額外加功能**，只處理這 3 個 Task。
- 修改前先讀檔確認目前實際內容，用函式名稱搜尋定位，不要用行號。

---

## Task 1：`get_all_collections` 補上分頁

**檔案：** `src/api/geovisio_api_client.py`

**問題：** `get_all_collections` 只呼叫一次 `GET /api/collections`，沒有跟隨回應中的 `links`（`rel="next"`）。Collection 數量多（正式機 P0 實測為 4,811 個序列、452,080 張照片）時，只會拿到第一頁，`find_collection_by_sequence` 因此可能找不到既有 Collection。目前它只在「無資料庫連線的 fallback」才會用到，風險有限，但仍要修好。

**修法（先診斷，再動手）：**

1. 先讀 `_request`、`get_all_collections`、`find_collection_by_sequence`，確認：
   - `_request` 能不能直接處理完整 URL，還是只收相對路徑。
   - `find_collection_by_sequence` 期待的回傳結構（是否讀 `data["collections"]`）。
2. 對 `http://192.168.61.1:5000/api/collections?limit=5` 打一次唯讀 GET（只讀，不寫入），記錄回應有沒有 `links`、`rel="next"` 長什麼樣、預設每頁幾筆。**以實際回應為準，不要照猜的寫。**
3. 修改 `get_all_collections`：
   - 依 `links` 的 `rel="next"` 逐頁取回，合併 `collections`。
   - 回傳結構維持和現在一致（呼叫端不用改）。
   - 加上最大頁數保護（避免無窮迴圈），超過時記錄 warning。
   - 保留 `use_cache` 行為。
   - 以 `id` 去重。
4. 若實際回應**沒有** `links`/分頁機制，不要硬寫分頁，停下來回報。

**驗證：** 新增單元測試，mock `_request` 回傳 3 頁資料，確認合併結果完整、去重正確、頁數保護有效、`use_cache=True` 第二次不再呼叫。`pytest` 全綠。

**Commit：** `fix(api): 續傳搜尋改為跟隨分頁連結`

---

## Task 2：補 3 項迴歸測試（先寫測試，失敗才修）

**檔案：** `tests/`（沿用 `tests/test_standard_upload_and_backfill.py` 的風格，或新增 `tests/test_legacy_regressions.py`）

這 3 個舊 bug 我們認為已修好，但沒有專屬的迴歸測試。**先寫測試，如果測試通過，就只提交測試；如果失敗，才做最小修正。**

1. **編碼：** 建一個 cp950 編碼、含中文 label（例如 `標線人行道`）的暫存 CSV，以及一個 UTF-8 的版本，呼叫 `GPSDataPreprocessor._read_csv_auto_encoding`，確認兩者讀出的中文都沒有亂碼（沒有 `�`）。
2. **選填欄位：** 準備缺少 `speed`、`url` 欄位的 DataFrame row，呼叫 `StandardImageRecord.from_row`（以及 `TmsLegacyCsvAdapter` 的轉換流程），確認不丟 `KeyError`，缺值為 `None` 或預設值。
3. **position：** 建立含 2 個序列（`group_id` 不同）的 DataFrame，且 DataFrame index 不從 0 開始、不連續，確認每個序列內的 `position` 都是 `1..N` 連續。

**驗證：** `pytest -q` 全綠。若有任何一項測試先失敗，在報告中明確寫出「哪一項、失敗訊息、你怎麼修」。

**Commit：** `test(pipeline): 補編碼、選填欄位與位置迴歸測試`
（若 Task 2 有修程式，改拆成 `fix(...)` 與 `test(...)` 兩個 commit。）

---

## Task 3：標註 `PERFORMANCE_REFACTOR_PLAN.md` 的實作狀態

**檔案：** `PERFORMANCE_REFACTOR_PLAN.md`（專案根目錄）

**問題：** 檔案開頭仍寫「狀態：草稿，尚未實作」，但其中大部分項目在程式碼中已經實作（`ImageRecord` 已演進為 `StandardImageRecord`、`BatchTier`、批次 `ANY` 查詢、`asyncio.to_thread` 等）。

**修法：**

1. 逐項讀文件內的重構項目，對照現行程式碼，判斷每一項「已完成／部分完成／未完成」。
2. 在檔案最上方，把「狀態：草稿，尚未實作」改為「狀態：已大部分完成（2026-10-22 核對）」，並新增一張對照表：項目、狀態、對應程式位置（檔案與函式名稱）。
3. **不要刪除檔案，不要實作任何「未完成」的項目。** 未完成的項目只列在表中。

**驗證：** 目視確認表格與程式碼一致；`git diff` 只有該 md 檔變更。

**Commit：** `docs: 標註效能重構計畫已完成項目`

---

## 完成後請回報

請給 Peter 一份總結，包含：

1. Task 1：實際 `GET /api/collections` 的回應結構（有沒有 `links`、預設每頁幾筆），以及最後的分頁實作方式。
2. Task 2：3 項迴歸測試各自的結果（通過／失敗），失敗的話說明怎麼修。
3. Task 3：重構計畫各項的完成狀態表。
4. `pytest -q` 的最終結果（幾個通過）。
5. 你改了哪些檔案、做了幾個 commit（列出 commit hash 與首行）。
6. 任何和文件描述不符、你停下來沒處理的地方。

**回報後停止，等 Peter 回覆「繼續」才能進入 P2。**
