# 軌 B1：回填引擎實跑驗證（需求 3：更新既有資料的照片欄位，交付 Gemini 執行）

**專案：** GeovisioUpdate（Python 3.10、全非同步 `asyncio + aiohttp + asyncpg`）

**背景：** 需求 3 是把交工案的辨識結果（車頭方位角、照片 semantics、物件框 annotations）回填到正式機**已上傳**的 452,080 張照片、4,811 個序列。回填引擎（`PIPELINE_MODE=backfill`、`ImageUploader.backfill_sequence`、智慧覆寫 Smart Upsert）已實作在分支 `upgrade/geovisio-2.15`，但**驗證只有 mock 單元測試，從沒對真實伺服器跑過**。這份文件要做兩件事：

1. 為回填模式補上 `--dry-run`。現在的回填**沒有 dry-run**，誤打到正式環境就會真的寫入。
2. 在隔離測試環境（2.9.0）用真實資料實跑回填，驗證正確性、冪等性、智慧覆寫，並量測吞吐量，推估 45 萬張照片需要多久。

回填只呼叫 API 與查資料庫，**不需要照片檔**，所以不必等新資料。

## 兩個部分，前置條件不同

| 部分 | 內容 | 前置條件 |
|---|---|---|
| **Part 1** | Task 1：程式修改（dry-run） | 現在就能做，純程式，不碰任何伺服器 |
| **Part 2** | Task 2 ~ 10：對測試環境實跑 | **P1b 第一階段已完成**（測試環境已回滾到 2.9.0）、**P1b 的 Gemini 已停止使用測試環境**，且 Peter 回覆「可以開始 Part 2」 |

> [!CAUTION]
> Part 2 與 P1b 共用同一個測試環境。P1b 的 Task 8 會把測試環境升到 2.16.0，兩邊同時操作會互相破壞。**Part 2 必須等 P1b 第一階段結束、測試環境回到 2.9.0 才能開始。**

## 全域限制

- **工作目錄與分支：** 用獨立的 git worktree，不要動主工作目錄。
  - 路徑：`D:\MyProject\GeovisioUpdate-b1`
  - 分支：`upgrade/geovisio-2.15-b1-backfill`（從 `upgrade/geovisio-2.15` 開出）
  - Python 直譯器沿用主目錄的虛擬環境：`D:\MyProject\GeovisioUpdate\.venv\Scripts\python.exe`，**在 worktree 目錄下執行**。
  - worktree 沒有 `.env`，這是刻意的：所有設定一律用 PowerShell 臨時環境變數，避免誤讀到指向正式環境的 `.env`。
- **絕不 push、絕不 merge 到 `main`。** 完成後的合併由 Peter 決定。
- **對正式環境（`:3000`／`:5000`／`:5001`／`:5446`）只能做唯讀 GET。** 回填的所有寫入只能打測試環境：API `http://192.168.61.1:13000`、資料庫 `:15446`。
- 設定集中在 `Settings`，其他模組用 `Settings.ATTR`，不得呼叫 `os.getenv()`。新增設定時：可調參數放 `config.toml` + `Settings`。
- 非同步用 `async/await + aiohttp`；重試用 `tenacity`。
- 改任何 symbol 前，有 GitNexus 就先跑 `impact`；沒有就 grep 全部呼叫端，列在 commit 說明。
- 驗證：`D:\MyProject\GeovisioUpdate\.venv\Scripts\python.exe -m pytest -q`。單元測試一律用 mock。
- 回應、注釋、commit 說明一律繁體中文。Commit 前讀 `~/.gitmessage`，首行 ≤ 50 字元，一個 commit 一件事。
- 不得貼出或寫進報告：`GEOVISIO_API_TOKEN` 值、`.env` 內容。
- 任何和文件描述不符的狀況，**停下來回報，不要自己決定。**

## 環境事實

| 項目 | 值 |
|---|---|
| 測試環境（Part 2 的目標） | API（gunicorn，強制上傳認證）`:13000`；ssl-api `:15000`；資料庫 `192.168.61.1:15446`（user `gvs`、密碼 `gvstestpwd`、db `geovisio`）；Keycloak `:18183`；Nginx 入口 `:15080` |
| 測試庫內容 | 正式庫的副本：pictures 452,080、sequences 4,811。**picture／collection 的 ID 與正式庫完全相同**（所以對正式 API 誤打會寫入真實資料） |
| 測試環境版本 | Part 2 開始時應為 **2.9.0**（用 `GET :13000/api/configuration` 確認） |
| 照片檔 | 測試環境的 `pic_data` 是空的。回填不需要照片檔 |
| 回填模式 | `PIPELINE_MODE=backfill`，從 PostgreSQL 查 `picture_id`、`collection_id`、影像寬高與既有 semantics／annotations（`get_sequence_db_state`） |
| 認證 | 測試 gunicorn 與正式一樣；`ENABLE_AUTH=true`，`GEOVISIO_API_TOKEN` 由 Peter 在自己的 PowerShell 視窗設定，**不要要求他貼給你** |

---

# Part 1：現在可做（純程式）

## Task 1：回填模式新增 `--dry-run`

**檔案：** `src/main.py`、`src/config/settings.py`、`config.toml`、`src/api/image_uploader.py`（`backfill_sequence`／`_apply_post_upload_attributes`）、`src/upload_pipeline.py`（視需要）、`tests/`

**問題：** 回填會直接對 API 寫入 heading、semantics、annotations，沒有預覽。對 45 萬張照片的正式資料，不能沒有 dry-run。

**需求：**
1. 新增 CLI 參數 `--dry-run` 與設定 `BACKFILL_DRY_RUN`（預設 `false`，格式比照 `config.toml` 的 `[features]`）。
2. dry-run 時：照常讀 CSV、轉成 `SequenceBatch`、查資料庫取得既有 semantics 與 annotations、計算 Smart Upsert 的差異；**但完全不發送任何會修改資料的 HTTP 請求**（PATCH、POST、DELETE 一律不送）。
3. dry-run 的輸出必須包含，每個序列與全部加總：
   - 比對到幾張、略過幾張（資料庫沒有該 KeyName）。
   - 預計新增／刪除的 semantics 數量、預計新增／刪除的 annotations 數量、預計 PATCH heading 的張數。
   - 「無需變更」的照片張數（用來驗證冪等性）。
4. dry-run 時在日誌第一行明確印出：`[DRY-RUN] 不會對 API 寫入任何資料`，以及目標 `TMS_GEOVISIO_URL` 與資料庫 host:port。
5. 實作位置要讓「忘了在某處檢查 dry-run 旗標」變得不可能：優先在發出寫入請求的最底層（API 客戶端的寫入方法或 `_apply_post_upload_attributes` 的單一出口）攔截，而不是在多個呼叫點各自判斷。

**驗證：**
- 單元測試：dry-run 時 mock 的 API 客戶端**沒有任何寫入方法被呼叫**；統計數字與實際跑一次的結果一致。
- 單元測試：`BACKFILL_DRY_RUN=false`（預設）時行為與修改前完全一致，**既有測試原樣通過**。
- `pytest -q` 全綠。

**Commit：** `feat(backfill): 回填模式新增 dry-run 預覽`

### 🚦 Part 1 完成後停止

回報 Task 1 的結果（commit hash、測試數量、dry-run 攔截點在哪裡及理由）。**等 Peter 回覆「可以開始 Part 2」才繼續。**

---

# Part 2：對測試環境實跑

## Task 2：前置確認（唯讀）

1. 確認測試環境版本：`GET http://192.168.61.1:13000/api/configuration`，`version` 必須是 **2.9.0**。不是就停止並回報（P1b 可能還在使用）。
2. 確認 worktree 與分支：`D:\MyProject\GeovisioUpdate-b1`、`upgrade/geovisio-2.15-b1-backfill`，`git status` 乾淨。
3. 請 Peter 提供**已經上傳到正式環境**的兩組交工 CSV（複製到 `D:\geovisio_b1_data\`，**只要 CSV，不需要照片**）：
   - **小序列（A）：** ≤ 30 張，且其中**至少一張照片有多個辨識框**（同一個 KeyName 出現在多列）。用於驗證正確性。
   - **中型序列（B）：** 500 ~ 1,000 張。用於量測吞吐量。
   - 每組說明是 `CAR` 還是 `MOTORCYCLE`。
4. 確認這兩組的 KeyName 確實存在於測試庫（唯讀 `SELECT`）：`SELECT count(*) FROM pictures WHERE ...`。對不上就回報。

## Task 3：正式環境「絆線」基準（唯讀 GET）

回填如果誤打到正式環境，會修改真實資料。為了能事後證明「沒有」，先建立基準：

1. 從序列 A 取 5 張照片的 `picture_id` 與 `collection_id`（查測試庫）。
2. 對**正式** ssl-api（`http://192.168.61.1:5000/api/collections/{cid}/items/{pid}`，唯讀 GET）取得這 5 張的 `properties.semantics`、`properties.annotations`、`view:azimuth`，存成 `D:\geovisio_b1_data\prod_tripwire_before.json`。
3. **這是整份驗證中唯一允許打正式環境的步驟，且只有 GET。**

## Task 4：對測試環境 dry-run

用 PowerShell 臨時環境變數設定（**不要建立或修改任何 `.env`**）：

```powershell
cd D:\MyProject\GeovisioUpdate-b1
$env:PIPELINE_MODE         = "backfill"
$env:TMS_GEOVISIO_URL      = "http://192.168.61.1:13000"
$env:DATABASE_URL          = "postgres://gvs:gvstestpwd@192.168.61.1:15446/geovisio"
$env:ENABLE_AUTH           = "true"
$env:GEOVISIO_API_TOKEN    = "<Peter 在自己的視窗設定，不要貼給 Gemini>"
$env:CSV_FOLDER_PATH       = "D:\geovisio_b1_data\small"     # 必須非空；清空或移除變數會讓 .env 的值被載入
$env:IMAGE_BASE_PATH       = "D:\geovisio_b1_data\small"     # 回填不用，但必須非空
$env:VEHICLE_TYPE          = "<CAR 或 MOTORCYCLE，依序列 A>"
$env:DOCKER_CONTAINER_NAME = "geovisio_test-api-gunicorn-1"  # 避免 Docker 監控去輪詢正式容器
```

**安全檢查（不通過不得往下）：** `D:\MyProject\GeovisioUpdate\.venv\Scripts\python.exe -m src.config.settings`

- API URL 必須剛好是 `http://192.168.61.1:13000`，資料庫 port 必須是 `:15446`。
- 只要看到 `:3000`、`:5000`、`:5001`、`:5446` 任何一個（冒號後完整數字相同才算，`:13000` 不算 `:3000`），**立刻停止並回報**。
- 若設定輸出會顯示 token，請 Peter 遮蔽後再貼。

接著執行 `--dry-run`，保存完整輸出。檢查：
- 日誌第一行有 `[DRY-RUN]` 與正確目標。
- 比對張數 = 序列 A 的照片數；略過 = 0。
- 預計新增的 semantics／annotations／heading 數量合理（與 CSV 內容對照，抽查至少 3 張）。
- **確認測試 API 沒有收到任何寫入請求**：比對測試庫 `job_queue` 筆數與抽查照片的 semantics 前後不變。

### 🚦 Gate：實際寫入前停止

把下列資訊列給 Peter，**等 Peter 明確回覆「目標正確，可以寫入」才執行 Task 5**：
- 目標 API URL、資料庫 host:port、`DOCKER_CONTAINER_NAME`。
- dry-run 的預計變更統計。
- Task 3 的絆線基準已存。

## Task 5：對序列 A 實際回填

保持 Task 4 的環境變數，去掉 dry-run 旗標，執行回填。記錄：結束狀態、成功／失敗／略過張數、耗時、日誌中的警告與錯誤。

## Task 6：驗證寫入結果（唯讀 GET，打測試環境）

對序列 A 抽查至少 5 張（務必包含「多個辨識框」那張）：

| 項目 | 驗證方式 | 預期 |
|---|---|---|
| heading | `GET :13000/api/collections/{cid}/items/{pid}` 的 `view:azimuth` | 與 CSV／計算值一致 |
| 照片 semantics | `properties.semantics` | 與 CSV 的 `speed`、`AIpercentage` 等對應，key／value 正確 |
| annotations 數量 | `properties.annotations` | 與 CSV 同一 KeyName 的列數一致 |
| annotations 座標 | 每個框的 `shape` | 由 `xc, yc, w, h` 正規化座標乘上資料庫的影像寬高轉成像素，與手算一致 |
| annotations 標籤 | 每個框的 semantics | label、信心度、模型名稱（若有）正確 |
| 序列 semantics | `GET .../collections/{cid}` | project、subproject、transport 等正確 |
| `job_queue` | 測試庫 | 沒有異常堆積 |

## Task 7：冪等性

不改任何資料，**原樣再跑一次回填**。預期：
- 沒有新增或刪除 semantics／annotations（Smart Upsert 判定「無需變更」）。
- 沒有重複的 annotation（框的數量不變）。
- 先跑 `--dry-run` 確認預計變更全為 0，再實際跑一次確認結果不變。

## Task 8：智慧覆寫

複製序列 A 的 CSV 到另一個資料夾，做兩處修改後回填：
1. 改一張照片的 `speed`（舊值 → 新值）。
2. 刪除某張多框照片的其中一列（少一個框）。

預期：
- 該照片的 `speed` semantics：舊值被刪、新值被加，**不是兩個值並存**。
- 被刪除的那個框：依 `overwrite_existing_annotations` 設定被清除，其餘框不受影響。
- 先 `--dry-run` 看預計變更，再實際跑。

## Task 9：失敗處理

1. 把 `GEOVISIO_API_TOKEN` 暫時設成一個明顯錯誤的值，對序列 A 的**複本資料夾**跑一次回填（只打測試環境）。預期：回報失敗張數與明確原因（401），**不得靜默成功、不得崩潰**。
2. 記錄失敗統計是否正確、有沒有被 `FailureTracker` 記錄、重跑能否補完。

## Task 10：吞吐量與全量推估

對序列 B 實際回填，記錄：
- 總張數、總耗時、**每秒張數**、HTTP 請求總數（每張平均幾個請求）、失敗數。
- 測試期間的 `job_queue`、`ResourceMonitor` 狀態、API 容器的 CPU／記憶體（請 Peter 用 `docker stats` 取樣）。
- 用不同並發設定（`config.toml` 的批次參數，例如 `max_concurrent`）各跑一次序列 B 的**複本**，找出吞吐量的拐點；不要同時對同一批照片重複回填造成混淆，改用 `--dry-run` 後的差異判斷。
- **全量推估：** 以實測每秒張數推估 452,080 張的總耗時，並說明假設（每張平均辨識框數可能與序列 B 不同）。
- 結論：以 2.9.0 的逐張多次請求流程，全量回填是否可接受？（預期之後在 2.16.0 用直達路由重測，這份數據是對照基準。）

## Task 11：絆線驗證與報告

1. 對**正式** ssl-api 再取同樣 5 張照片的資料（唯讀 GET），存成 `prod_tripwire_after.json`，與 before 逐欄比對。**必須完全一致。** 不一致代表寫入打到了正式環境，立即停止並回報 Peter。
2. 撰寫 `docs/TRACKB_BACKFILL_VALIDATION.md`（在 worktree 分支），內容：
   - Task 1 的 dry-run 設計。
   - Task 4 ~ 10 每項的結果（通過／失敗＋證據）。
   - 吞吐量表與全量推估。
   - 發現的問題（含嚴重度）與建議。
   - 絆線驗證結果。
3. **Commit：** `docs(backfill): 記錄回填引擎實跑驗證結果`

---

## 完成後請回報

1. Part 1：commit hash、測試數量、dry-run 的攔截點。
2. Part 2：Task 4 ~ 10 的結果表（每項通過／失敗）。
3. 吞吐量與 45 萬張全量推估，及其假設。
4. 絆線驗證結果（Task 11）。
5. 發現的問題清單，特別是：智慧覆寫是否正確、重跑是否冪等、失敗是否被誠實回報、2.9.0 認證／權限是否影響 PATCH。
6. 任何和文件描述不符、你停下來沒處理的地方。

**回報後停止。** 合併 `upgrade/geovisio-2.15-b1-backfill` 回 `upgrade/geovisio-2.15` 由 Peter 決定。
