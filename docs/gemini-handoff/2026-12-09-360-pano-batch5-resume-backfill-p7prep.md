# 360 影像：第五批 辨識框冪等寫入、後補模式、預設隱藏、長時間執行保護、整段資料準備（交付 Gemini 實作）

**專案：** GeovisioUpdate（Python 3.10，全非同步）　**日期：** 2026-12-09　**分支：** `feature/360-pano-upload`（第四批已完成並審查通過後才開始）
**依據：** `docs/plans/360影像上傳與影片前處理規劃.md`（v2）、`docs/reports/360單張上傳實測報告.md`（**請先讀第三、七、八、九節**）。**規劃與本文件衝突時，停止並回報。**
**審查：** geovisioupdate 的 Claude 逐 Task 審查；通過才做下一個 Task。

## 本批的性質

目標是讓 `src/pano` 能安全地處理**整支 `005_006(1).mp4`（跳過靜止影格後約 1255 張）**：可中斷續傳、辨識框不重複、可事後補寫辨識框與方位角、新序列預設不公開、長時間執行有保護。

**本批只寫程式、單元測試與本機資料準備，不做任何真實上傳，不連線任何 GeoVisio 伺服器。** 真實上傳（P6c 與 P7）由 Peter 與 Claude 執行。

## 背景：P6 實測得到的事實（直接採用）

| 項目 | 事實 |
|---|---|
| 伺服器 | 正式機 GeoVisio 2.16.0；`https://www.maas.tw/api/...` **經公開網址不需登入即可讀取**，預設可見度 `anyone`，照片**未模糊** |
| 隱藏序列 | `PATCH /api/collections/{id}`，body `{"visible": "false"}`。**必須是字串 `"false"`，布林 `false` 回 400。** 隱藏後公開網址的序列、`sd`、`hd`、`thumb`、`tiled` 皆 404，帶 token 仍可讀取。`{"visible": "true"}` 可還原 |
| 方位角（P6c 實測，已定案） | 表單 `override_Exif.GPSInfo.GPSImgDirection` 的值**必須是分數字串**（例如 `1424/10`）並搭配 `override_Exif.GPSInfo.GPSImgDirectionRef=T`；整數、小數、缺少 Ref 都會讓伺服器把方向存成空字串、`view:azimuth` 變 0。用分數格式時，伺服器的方位角等於我們的值（取整），8 張相鄰影格（含轉彎）一致，後續上傳相鄰照片與逐張 `PATCH` 都不會改動既有照片。**上傳時就正確，不需要上傳後再設定。** 沒有覆寫時，相鄰多張序列的方位角由伺服器自行依軌跡計算，與我們最大差約 35° |
| 方位角的設計原則 | **Peter 的要求：方位角必須在上傳流程中就正確，不接受「整段上傳完再另外跑一輪修正」。** P6c 已找到做法：上傳表單改送分數格式覆寫（Task 3b）；`--mode heading` 只保留作為修復工具 |
| 辨識框 | 伺服器接受 GeoJSON Polygon（外環 5 點閉合）與整數像素座標；照片的 `GET /api/collections/{cid}/items/{iid}` 回應 `properties.annotations` 為辨識框清單，每筆含 `id`、`shape`、`semantics` |
| 刪除 | `DELETE /api/collections/{id}` 可用（Peter 手動執行） |
| 原始影格 | 沒有 EXIF／XMP 的原始影格加表單覆寫，會讓連線被中斷（本批不處理，上傳前檢查已擋） |

## 目前程式的缺口（本批要解決）

1. **辨識框重複：** `write_annotations_for_picture`（`src/pano/uploader.py`）對一張照片的所有辨識框逐一 `POST`。某張部分失敗後重跑（`PanoUploadRunner.run` 的「續傳補寫」路徑），會把這張的**全部**辨識框重寫，已成功的會重複。
2. **狀態檔遺失即無法補寫：** 圖片已上傳到伺服器，但狀態檔沒寫入（中斷、換電腦）時，重跑會重傳；伺服器回 409，程式只記為 `skipped_409`，**不會寫辨識框**。
3. **`--limit` 與 `max_pictures_per_run` 的語意：** 目前 `_slice_batches` 取 JSONL 的**前 N 筆**（含已上傳的）。整段要分批執行時，第二次執行會一直卡在前面已上傳的記錄，無法往後推進。
4. **沒有長時間執行保護：** 沒有逐張間隔、連續失敗中止、進度與預估時間；一次失敗潮（例如伺服器連線中斷）可能打爆正式機。
5. **新序列預設公開：** 目前建立序列後沒有隱藏，照片未模糊，經公開網址可見。
6. **辨識結果之後才會提供：** Peter 會先上傳整段照片，辨識結果日後才給，因此需要「照片已在伺服器上，事後補寫辨識框」的模式。

## 已定案的決定（直接採用，不要重新討論）

1. 辨識框的**去重以伺服器為準**（寫入前查詢既有辨識框），狀態檔只是第一層快取。
2. 辨識框比對鍵：`(Polygon 外環座標四捨五入成整數的 tuple, detection_label 的值)`；bbox 陣列形式則用 `(minx, miny, maxx, maxy)` 取代外環座標。
3. 查詢失敗時**不得盲寫**（fail-closed）：記為該張辨識框未寫入並繼續。
4. 新序列**預設建立後立即隱藏**（`visible = "false"`），隱藏失敗就不上傳該序列（fail-closed）。公開由 Peter 之後明確執行。
5. 護欄（埠白名單、禁用埠、標題前綴、確認目標、並發上限）**不得放寬，也不得新增繞過旗標**；所有新模式都要經過同一組護欄。
6. `--limit` 與 `max_pictures_per_run` 的新語意為「**本次實際會處理（尚未完成）的張數上限**」，仍是單次最多新寫入張數，沒有放寬上限。
7. 起點不校正、heading 計算、keyname 規則、`isBlurred = true`、模型名稱等一律沿用，不得改動。

## 單次上限決定（Peter 已決定：選項 B，上限 100）

目前 `src/pano/guards.py` 的 `HARD_MAX_PICTURES_PER_RUN = 20` 是程式常數，`config.toml` 的 `max_pictures_per_run` 只能更小，不能更大。整段約 1255 張：

- **選項 A：維持 20。** 約需執行 63 次；本文件所有 `--limit 100` 範例與 dry-run 改用 20。
- **選項 B：Peter 明確同意提高為某個值（建議 100）。** 這是本批**唯一允許的護欄修改**：Task 4 內修改 `HARD_MAX_PICTURES_PER_RUN` 與 `config.toml` 預設，附單元測試（新上限被擋、上限內通過、`--limit` 超過上限被擋、dry-run 與非 dry-run 一致），其餘護欄一概不動。

**決定結果：選項 B。單次上限提高為 100**（Peter，2026-12-09）。這是本批**唯一允許的護欄修改**，其餘護欄（埠白名單、禁用埠、標題前綴、確認目標、並發上限）一概不動。

**允許修改的既有行（僅限這些，逐一列出於回報）：**
1. `src/pano/guards.py` 約第 29 行：`HARD_MAX_PICTURES_PER_RUN = 20` → `100`。
2. `src/config/settings.py` 約第 295 行：`PANO_MAX_PICTURES_PER_RUN` 的預設值 `20` → `100`（否則設定缺項時會退回 20）。**這是全域限制第 4 點「`settings.py` 只能新增行」的唯一例外。**
3. `config.toml` 約第 195 行：`max_pictures_per_run = 20` → `100`（同上，唯一允許改動的既有行）。
4. `src/pano/README.md`（約第 95 行寫「硬上限 20」）與 `src/pano/__main__.py` 內寫死或顯示上限的文字（約第 133、446 行附近，目前用 Settings 值；請核對輸出文字，不得留下「20」的寫死說明）。
5. 既有測試 `tests/test_pano_guards.py`（約第 93、123 行斷言預設 20；約第 205～211 行 `validate_picture_count(21)`、`limit=21` 被擋）：**允許把這些既有斷言的預期值改為 100／101**，並**逐一列出每個被修改的斷言與原因**；護欄測試被改動，審查者會特別檢查，不得因此削弱任何檢查。其他測試若因預設值變動需要調整，同樣逐一列出。
6. Task 0 要先列出**所有**寫死 20 的位置（含測試、文件、字串），Task 4 修改前以該清單為準。

**必須附測試（在原有 101 被擋、100 通過、`--limit 101` 被擋、dry-run 與非 dry-run 一致之外，補強以下）：**
1. `config.toml` 設定值大於硬上限（例如 500）時仍被截為 100。
2. 設定值小於 100（例如 50）時以 50 為準。
3. 整段 JSONL 共 1255 筆（全部待處理）且不帶 `--limit`：以「待處理張數」比對（1255 > 100）**會被擋，不是默默截取前 100 筆**。
4. `--limit` 為 0 或負數維持被擋。

## 全域限制

1. **分支：** 在 `feature/360-pano-upload` 工作。**絕不 push、絕不 merge 到 `main`、不建 PR。**
2. **不得有任何真實上傳或寫入伺服器**，不得連線任何 GeoVisio 伺服器、不得碰資料庫、不得印出 `.env` 內容與 token、**不得執行 `python -m src.main`**（只能 `--help`）。`python -m src.pano` 只能加 `--dry-run`。任何指令若會發出網路請求，立刻停止並回報。
3. **不得修改：** `src/main.py`、`src/upload_pipeline.py`、`src/api/*`、`src/adapters/*`（`README.md` 除外）、`src/models/schema.py`、`src/preprocessing/*`、`src/optimization/*`。**不得修改 `GeoVisioAPIClient`**；需要它沒有的呼叫（例如讀取照片、序列 PATCH）時，在 `src/pano` 內用注入的 `ClientSession` 自己組請求。不得匯入或呼叫 `ImageUploader`。
4. **允許修改的既有檔案：** `src/pano/uploader.py`、`src/pano/__main__.py`、`src/pano/guards.py`、`src/pano/README.md`、`src/video/select_frames.py`（僅新增功能）、`src/video/extract.py`（僅新增 `--seq-start` 參數）、`src/video/embed_metadata.py`（僅新增 `--sequence-title` 參數）、`src/config/settings.py` 與 `config.toml`（**只能新增行**；唯一例外是兩組預設值：「單次上限決定」一節列出的 `PANO_MAX_PICTURES_PER_RUN`／`max_pictures_per_run`，以及 Task 3b 的 `PANO_SEND_HEADING_OVERRIDE`／`send_heading_override`）、`.env.example`、`src/video/README.md`。**允許新增：** `src/pano/` 下新檔案與對應測試檔。其餘不動。
5. 設定走 `Settings`：其他模組用 `Settings.ATTR`，**不得呼叫 `os.getenv()`**；浮點數用 `_env_float`。**不得新增第三方套件。**
6. 型別標注、繁體中文注釋與 commit 說明，commit 首行 ≤ 50 字元，一個 commit 一件事，讀 `~/.gitmessage`。**每個 Task 一個 commit。文件與程式檔一律用 LF 行尾；不得在檔案路徑字串中使用未跳脫的反斜線（請用原始字串或 `pathlib`）。**
7. 改既有 symbol 前先跑 GitNexus `impact`；commit 前跑 `detect_changes`。索引可能過期，同時用 grep 列出呼叫端。
8. 單元測試一律用 mock 與小型合成資料，**測試中不得讀 38 GB 的 mp4**，不得發出真實網路請求；測試要 monkeypatch 清掉 `Settings.IMAGE_BASE_PATH`。
9. **測試基準：** 開始前先跑 `pytest -q` 並貼出結果（含既有 4 個失敗的名稱）。你的修改不得讓通過數減少；若需要修改既有測試的預期值，逐一列出原因。
10. 每個 Task 結束前跑冒煙測試：`python -m src.main --help` 與 `python -m src.config.settings`。
11. 輸出只寫 `F:\pano_prep\` 下的新資料夾（本批用 `F:\pano_prep\full\`），**不得寫進 repo、D 槽，也不得修改 `F:\pano_prep\` 既有產物與 `H:\` 上的任何檔案**。
12. 回報要貼原始輸出與數字，不接受只寫「通過」，並列出你跑過的所有命令與「沒有發出任何網路請求」的聲明。遇到「停止條件」立刻停止，不要自己決定。

## Task 0：確認起點

1. 分支是 `feature/360-pano-upload`，`git status` 乾淨，列出 `git log --oneline -3`。
2. `pytest -q` 貼出通過與失敗數與既有失敗名稱。
3. `python -m src.main --help`、`python -m src.config.settings` 可執行。
4. 唯讀調查並回報（不修改任何檔案）：
   1. `GeoVisioAPIClient` 現有的讀取方法中，有沒有可直接取得單張照片 `properties.annotations` 與 `view:azimuth` 的（例如 `get_collection_items`）；沒有就確認 Task 1 要在 `src/pano` 內自組 `GET /api/collections/{cid}/items/{iid}`。
   2. `PanoUploadRunner.run` 目前如何處理「狀態檔已有但 `annotations_done=False`」與「伺服器回 409」兩種路徑（列行號）。
   3. `validate_picture_count`、`_slice_batches` 目前的語意與呼叫端。

**停止條件：** 分支不對、基準不符。

## Task 1：辨識框冪等寫入

1. 在 `src/pano/uploader.py` 新增：
   1. `async def fetch_item_state(collection_id, picture_id) -> ItemState`：`GET {base_url}/api/collections/{cid}/items/{iid}`（帶 Bearer token，不得記錄 token），回傳 `view:azimuth`、`geovisio:status`、既有辨識框清單（`id`、`shape`、`semantics`）。失敗（非 200、例外）時丟出明確例外，由呼叫端處理。
   2. 純函式 `annotation_key(shape, label_value)`：依「已定案的決定」第 2 點計算比對鍵，座標四捨五入成整數；伺服器回傳與我們送出的形狀要能算出相同的鍵。
2. 修改 `write_annotations_for_picture`：寫入前先 `fetch_item_state`，只寫伺服器上**不存在**的框；回傳值要能區分「新寫入」「已存在而略過」「失敗」。`fetch_item_state` 失敗時**不得寫入任何框**，全部記為失敗並繼續。
3. 狀態檔：`record_uploaded` 的 `annotations_done` 維持原意（全部框都已存在或已寫入才為 `True`）；**部分失敗不得標記 `True`**。
4. 彙總與輸出新增「已存在略過的辨識框數」。
5. **不得改變沒有 `annotations` 的行為，不得改變 Task 5（第四批）的其他行為。**

**完成條件：** 單元測試（全部 mock）涵蓋：全部是新框 → 全寫入；部分已存在 → 只寫缺的；全部已存在 → 不寫；查詢失敗 → 不寫且記失敗；`annotation_key` 對伺服器格式與本地格式算出相同鍵、座標浮點與整數差異不影響；寫到一半例外後重跑不重複（模擬「第 3 個框寫入後中斷、狀態檔未更新」）。

**停止條件：** 需要修改 `src/api/*` 或 `schema.py`。

## Task 2：後補模式 `--mode`

`python -m src.pano` 新增 `--mode`，值為 `upload`（預設，行為不變）、`annotate`、`heading`、`visibility`。所有模式都要走**同一組護欄**（埠白名單、禁用埠、`--confirm-target`、狀態檔資料夾、並發上限、單次張數上限），支援 `--dry-run`（dry-run 不連線，只依狀態檔與 JSONL 列出將處理的內容）。

1. **照片定位：** 依 JSONL 的 `keyname` 在狀態檔找 `(collection_id, picture_id)`。狀態檔找不到時，才用 `--collection-id <id>` 指定序列，在伺服器上以 `GET /api/collections/{cid}/items`（分頁走完）建立「`keyname` 語意 → picture id」對照（照片語意已含 `keyname`）；兩者都找不到的記錄記為「找不到」並繼續。**`annotate`／`heading` 模式不得上傳或重傳任何照片。**
2. **`annotate`：** 對每筆有 `annotations` 的記錄，等照片 `ready` 後呼叫 Task 1 的冪等寫入；輸出新寫入、已存在、失敗、找不到的張數。
3. **`heading`（修復工具，非主要流程；主要流程見 Task 3b）：** 對每筆有 `heading` 的記錄，先讀伺服器的 `view:azimuth`；與 `record.normalized_heading` 的**圓周差**大於 `heading_tolerance_deg` 才送 `PATCH /api/collections/{cid}/items/{iid}`，body `{"heading": <整數>}`（可用既有 `GeoVisioAPIClient.update_item_metadata(collection_id, item_id, heading=...)`，注意它會四捨五入並限制在 0～360）；輸出已修正、本來就相同、失敗、無 heading 的張數。
4. **`visibility`：** 必須帶 `--visible true` 或 `--visible false`；對 JSONL 內出現的每個 `sequence_id` 在狀態檔找序列 ID，送 `PATCH /api/collections/{cid}`，body `{"visible": "true"}` 或 `{"visible": "false"}`（**必須是字串**）。**`--visible true`（公開）必須同時帶 `--confirm-publish`，否則中止**；送出後再 `GET` 確認，並輸出結果。
5. **序列保護（所有非 `upload` 模式，必須在寫入任何東西之前完成，fail-closed）：**
   1. 對每個要處理的序列（不論是由狀態檔或 `--collection-id` 找到）先 `GET /api/collections/{cid}`，**標題必須與「預期完整標題」完全一致**，否則整批中止並列出不符的序列 ID。預期完整標題 ＝ `--title-prefix`（預設 `Settings.PANO_TITLE_PREFIX`）＋ 該序列在 JSONL 的標題（`sequence_title`，沒有時用 `StandardSchemaAdapter` 產生的 `batch.title`），也就是與上傳時 `create_collection` 用的標題相同（例如 `20250527_全景影像巡檢測試`）。**不接受「只以前綴開頭」**，避免前綴很寬鬆時（例如日期開頭）誤動別的序列。`--collection-id` 因此不能用來改別人的序列。
   2. 寫入每張照片前，確認該照片 `GET` 回應的 `keyname` 語意與 JSONL 記錄的 `keyname` 一致，否則略過並記錄。
   3. `visibility --visible true` 同樣只能對通過上述檢查的序列執行。
   4. **自組 GET 請求（用注入的 `session` 與驗證過的 `base_url`，token 用 `await api_client.get_token()`）；不得使用 `GeoVisioAPIClient.get_collection_by_id`**，因為它會把回應寫檔到 repo 內的 `output/`。
6. 這些模式處理的照片數也受單次張數上限約束（以實際要處理的張數計）；`--limit` 規則同 Task 4。
6. 在 `src/pano/README.md` 說明各模式的用途與範例。

**完成條件：** 單元測試（全部 mock）涵蓋：各模式的護欄都會被執行（埠、確認目標、上限）；`annotate`／`heading` 不呼叫任何上傳端點；狀態檔找不到時改用 `--collection-id` 與 `keyname` 語意對照；`heading` 已相同不送 PATCH；`visibility --visible true` 沒帶 `--confirm-publish` 會中止；`visible` 以字串送出；dry-run 不建立 `ClientSession`。對 `F:\pano_prep\p6b\records.jsonl` 與 `F:\pano_prep\upload_state` 實跑三種模式的 `--dry-run`，貼出完整輸出。

**停止條件：** 需要修改 `src/api/*`；dry-run 發出網路請求；需要放寬任何護欄。

## Task 2b：受保護序列與序列註冊表（fail-closed）

**背景：** 兩個已永久公開的序列（Peter 決定，不得被任何模式修改）：`a581d3fe-7656-4dd9-a6e7-7ce04d7d2b2d`（20 張序列，標題 `20250527_全景影像巡檢測試`）與 `f5b47c7f-93c8-47cc-b156-be79e661e10c`（P6b 辨識框序列，標題 `20250527_全景影像巡檢測試_辨識框`）。整段上傳（P7）的預期完整標題也是 `20250527_全景影像巡檢測試`，與 20 張序列**完全相同**，所以「比對標題」無法區分它們。這兩個序列都是由 `src.pano` 上傳的，因此它們的序列 ID 也**出現在狀態檔內**，「只接受狀態檔內出現過的序列」同樣擋不住。`keyname` 的碰撞風險較小（20 張序列的 `keyname` 為 `…025051003_000000037` 起，P6b 為 `…030056774_000000002` 等；整段資料跳過靜止影格後 `seq` 重新編號，同一時間的 `keyname` 序號不同），**不要把 `keyname` 當成防線**。

1. **受保護清單：** `config.toml` 的 `[pano]` 新增 `protected_collection_ids`（清單，預設含上述兩個序列 ID），`Settings` 新增 `PANO_PROTECTED_COLLECTION_IDS`；`_cfg_get` 讀不到時（`None`）**退回上述預設清單**，不得變成「不保護」。**任何模式**（`upload` 沿用狀態檔的序列、`annotate`、`heading`、`visibility`、序列結束驗證）只要要處理的序列 ID 在清單內，就**立即中止並報錯**，不得提供任何覆蓋旗標。`upload` 模式若 JSONL 的 `sequence_id` 在狀態檔對應到受保護序列，同樣中止，並提示改用新的 `sequence_id`。
2. **序列註冊表：** 在 `state_dir` 新增 `pano_collections.jsonl`。`upload` 模式 `create_collection` 成功後、上傳任何照片**之前**，立即追加一行 `{collection_id, sequence_id, title, created_at}`。`--collection-id` 備援路徑只接受「註冊表內出現過、且不在受保護清單」的序列 ID，否則中止。狀態檔內已找到的序列照常，但仍要通過受保護清單檢查。
3. **標題之外再比對序列 ID：** 後補模式除了比對完整預期標題，還要求「JSONL 的 `sequence_id` → 註冊表或狀態檔記錄的 `collection_id`」與實際要處理的序列 ID 一致，不一致就中止。
4. 護欄輸出要列出：受保護清單（只顯示前 8 碼）、本次處理的序列 ID、註冊表是否命中。
5. **不得放寬任何既有護欄。**

**完成條件：** 單元測試（全部 mock）涵蓋：每個模式遇到受保護序列都中止；`upload` 的 `sequence_id` 對應到受保護序列時中止；`_cfg_get` 為 `None` 時仍保護；`--collection-id` 指向註冊表以外的序列中止；指向受保護序列中止（即使標題與 `keyname` 都相符）；註冊表在上傳照片之前寫入（以呼叫順序斷言）；一般序列（不在清單、在註冊表內、標題與序列 ID 相符）可正常處理。

**停止條件：** 需要修改 `src/api/*`。

## Task 3：新序列預設隱藏

1. `config.toml` 的 `[pano]` 新增 `hide_new_sequences = true`，`Settings` 新增 `PANO_HIDE_NEW_SEQUENCES`（預設 `true`）。
2. `PanoUploadRunner` 在 `create_collection` 成功後、**上傳任何照片之前**，對新序列送 `PATCH /api/collections/{cid}`（body `{"visible": "false"}`），再 `GET` 該序列確認已隱藏。**隱藏或確認失敗時，不得上傳該序列的任何照片**，標記該序列失敗並保留序列 ID 在回報中（讓 Peter 能手動刪除）。沿用狀態檔裡既有 `collection_id` 的續傳序列不重送隱藏。
3. `hide_new_sequences = false` 時行為與目前完全相同。
4. 輸出摘要要顯示每個新序列的隱藏狀態。

**完成條件：** 單元測試涵蓋：預設會先隱藏再上傳（以呼叫順序斷言）；隱藏 PATCH 失敗 → 不上傳、序列標記失敗且回報序列 ID；`hide_new_sequences=false` 時不送 PATCH；續傳重用序列時不重送；`visible` 以字串送出。

**停止條件：** 需要修改 `src/api/*`。

## Task 3b：方位角覆寫改用分數格式（P6c 實測結論）

**背景：** 見「背景」表的方位角列與 `docs/reports/360單張上傳實測報告.md` 第十一節。重點：整數與小數格式會讓伺服器把方向存成空字串；**分數字串**（`<整數>/10`）加 `GPSImgDirectionRef=T` 可讓伺服器直接採用我們的方向。因此本 Task **取代**先前的「上傳後逐張 PATCH 並驗證」設計。

1. **`build_form_fields`**：`send_heading_override` 為 True 且記錄有 `heading` 時，`override_Exif.GPSInfo.GPSImgDirection` 的值改為分數字串 `f"{round(h * 10) % 3600}/10"`（`h` 為 `record.heading` 的浮點數，單位度；例如 141.3 → `1413/10`、359.96 → `0/10`、0 → `0/10`），`override_Exif.GPSInfo.GPSImgDirectionRef` 固定為 `T`。**不得再送整數或小數格式。** 沒有 `heading` 時不送這兩個欄位。
2. **預設改為送出（允許修改兩行既有預設與相關既有測試）：** `src/config/settings.py` 的 `PANO_SEND_HEADING_OVERRIDE` 預設 `false` → `true`；`config.toml` 的 `send_heading_override` `false` → `true`（P6a 時因整數格式造成方位角為 0 而關閉，現已改用分數格式）。這是除「單次上限」之外**唯一允許改動的既有預設值**。同步更新依賴舊預設與舊格式的既有測試斷言（`tests/test_pano_*`），**逐一列出每個被修改的斷言與原因**。
3. 上傳前中繼資料檢查不變（記錄有 `heading` 時，檔內 `GPSImgDirection` 必須存在）。
4. **序列結束唯讀驗證：** `config.toml` 的 `[pano]` 新增 `verify_heading_at_end = true`（`Settings`：`PANO_VERIFY_HEADING_AT_END`）與 `heading_tolerance_deg = 1.0`（`PANO_HEADING_TOLERANCE_DEG`，浮點，用 `_env_float`）。每個序列在「沒有未完成記錄」的最後一批結束時，對該序列在狀態檔內的**全部照片**用 Task 1 的 `fetch_item_state` 讀 `view:azimuth`，以**圓周差**（`d = abs(a - b) % 360; d = min(d, 360 - d)`）與 JSONL 的 `record.normalized_heading` 比對，`d > heading_tolerance_deg` 視為不一致；**只讀、只報告，不得 PATCH**，輸出不一致的張數與清單（`keyname`、伺服器值、我們的值），不影響結束碼。這是防止伺服器行為日後改變的安全網，需要修正時用 `--mode heading`。
5. `--mode heading`（Task 2）與本 Task 共用同一個圓周差比對函式。
6. `verify_heading_at_end = false` 時不查詢。

**完成條件：** 單元測試（全部 mock）涵蓋：分數格式（141.3 → `1413/10`、142.4 → `1424/10`、359.96 → `0/10`、0 → `0/10`、359.9 → `3599/10`）；`GPSImgDirectionRef` 固定為 `T`；`send_heading_override=False` 不送；預設值為 `True`；沒有 `heading` 不送；序列結束驗證用圓周差（359 與 0 視為一致、容差邊界 1.0）、只讀（不呼叫任何 PATCH）、不一致時只警示不影響結束碼、關閉開關時不查詢。

**停止條件：** 需要修改 `src/api/*`。

## Task 4：長時間執行保護與分批

1. **`--limit` 新語意（含 dry-run 路徑）：** 套用在「尚未完成的記錄」上：先排除狀態檔已完成（已上傳且辨識框完成）的記錄，再取前 N 筆；`max_pictures_per_run` 同理。因此用同一個 JSONL 重複執行 `--limit N`，每次都會往後推進。**`main()` 目前先以 `total_pictures`（含已完成的全部記錄）呼叫 `validate_picture_count`（`__main__.py` 約第 132、391、470 行），必須改成以「待處理張數」比對上限**；否則整段 JSONL 不帶 `--limit` 會被擋。並把 `src/pano/__main__.py` 說明文字中寫死的「20」改為讀取實際上限。**單次上限的數值依本文件「單次上限決定」一節，Gemini 不得自行改動 `HARD_MAX_PICTURES_PER_RUN`。**
2. **新設定**（`config.toml` 的 `[pano]` 新增、`Settings` 新增）：`inter_picture_delay_sec`（預設 0.0）、`pause_every_n`（預設 0，代表關閉）、`pause_sec`（預設 0.0）、`max_consecutive_failures`（預設 5）。
3. **逐張間隔與定期暫停：** 每張上傳完成後等待 `inter_picture_delay_sec`；每完成 `pause_every_n` 張暫停 `pause_sec`。
4. **連續失敗中止：** 連續 `max_consecutive_failures` 張上傳失敗（`failed`，不含 409 與狀態檔跳過）時，**立即停止整個執行**，不再處理後續照片，並在輸出中列出已停止的原因與尚未處理的張數；已完成的狀態已持久化，下次可續傳。回傳非零結束碼。
5. **進度：** 每 10 張輸出一行（已完成／總數、已用時間、平均每張秒數、預估剩餘時間）。 預估剩餘時間必須把辨識框查詢（Task 1）與序列結束驗證的 GET（Task 3b）等額外請求算進去，以實測平均每張耗時為準。
6. **中斷：** 收到 `KeyboardInterrupt`（Ctrl-C）時，等當前這張完成並寫入狀態後優雅結束，輸出摘要（含「因中斷而停止」）。
7. 並發仍受硬上限 2 約束；循序處理（並發 1）時間隔與連續失敗計數必須正確。

**完成條件：** 單元測試涵蓋：`--limit` 排除已完成記錄後往後推進；整段 JSONL 不帶 `--limit` 時以待處理張數比對上限（超過上限才被擋，且 dry-run 與非 dry-run 一致）；連續失敗達上限時停止且不再發出後續請求；成功會重置連續失敗計數；間隔與暫停被呼叫（mock `asyncio.sleep`）；Ctrl-C 後狀態已寫入且摘要正確；預設值（不設任何新設定）行為與目前一致。

**停止條件：** 需要放寬護欄；需要修改 `src/api/*`。

## Task 5：`select_frames` 支援必留影格，`extract` 支援起始序號

整段資料要包含「已有辨識結果的 57 格」。

1. `src/video/select_frames.py` 新增參數 `--mandatory-frames-file <路徑>`（每行一個新 mp4 影格編號，格式同 `--frame-numbers-file`）與設定 `[video_prep] mandatory_exclusion_sec`（預設 0.5，放 `config.toml`、`Settings` 新增）。
2. 行為：必留影格**一律保留**（不受 `min_move_m` 約束）；一般候選影格若與任一必留影格的時間差小於 `mandatory_exclusion_sec` 就丟棄；其餘照原有「距離上一張保留影格不足 `min_move_m` 就跳過」的規則，**距離以前一張實際保留的影格（含必留）計算**。輸出的影格編號檔依影格編號遞增排序，且不重複。
3. 報告（`select_report.md`）新增：必留張數、因靠近必留影格而丟棄的張數。
4. **`src/video/extract.py` 新增參數 `--seq-start <整數>`（預設 1）：** 輸出檔名 `pano_{seq:06d}.jpg` 與 `manifest.csv` 的 `seq` 從該值起算。目前每次執行都從 1 起算，分段抽幀會覆蓋同名檔；新參數讓分段時序號連續。不帶時行為與現在完全相同。
5. **`src/video/embed_metadata.py` 新增參數 `--sequence-title <字串>`：** 給定時，輸出的每筆 JSONL 記錄加上標準格式本來就有的選填欄位 `sequence_title`（`StandardSchemaAdapter` 會優先使用它當序列標題，見 `src/adapters/README.md`）；**不得新增任何其他欄位**。不給時輸出與現在完全相同。
6. **不帶新參數時，`select_frames`、`extract`、`embed_metadata` 的行為都與現在完全相同。**

**完成條件：** 單元測試涵蓋：`--sequence-title` 讓每筆記錄多出 `sequence_title` 且經 `StandardSchemaAdapter` 載入後序列標題等於該字串、不給時輸出逐筆相同；`--seq-start` 讓檔名與 `seq` 連續、預設值不變；必留影格在靜止期間仍保留；靠近必留影格的一般影格被丟棄；輸出排序且無重複；不帶新參數時輸出與舊版逐筆相同。

**停止條件：** 需要改變不帶新參數時的既有輸出。

## Task 6：整段資料本機準備（長時間作業，只在本機）

用 Task 1～5 與既有工具，對 `H:\DCIM\Camera01\20250527_105015_005_006(1).mp4` 產出整段資料到 `F:\pano_prep\full\`。**全程只讀 `H:\`、只寫 `F:\pano_prep\full\`，不連線。**

1. **必留影格檔：** 由 `H:\DCIM\Camera01\output\detections.jsonl` 的不重複 `frame_idx` 加上 18934，排序後寫成 `mandatory_frames.txt`（57 行）。
2. **選取：** `select_frames` 全片（不加 `--max-seconds`），帶 `--mandatory-frames-file`，輸出 `frame_numbers_full.txt` 與報告。回報：候選、保留、跳過、必留張數。
3. **抽幀：** 用 `extract.py` 的指定影格模式抽出全部保留影格。**這一步要讀 38 GB 的 mp4，耗時可能很長：先抽前 20 張計時，估算全部耗時並回報；單張超過 60 秒就停止並回報。** 長時間執行請用背景方式並每 5 分鐘輸出進度；分成每 200 張一段執行，用 Task 5 的 `--seq-start` 讓段與段之間的檔名與 `seq` 連續（每段的影格編號檔為 `frame_numbers_full.txt` 的對應區間），並在每段完成後核對沒有覆蓋或缺號。
4. 依序執行 `geo_align`、`embed_metadata`（序列 ID 用 `pano_005_006_20250527`，**`--sequence-title 全景影像巡檢測試`**；正式標題由上傳時的 `--title-prefix 20250527_` 與它組成 `20250527_全景影像巡檢測試`，這是 Peter 指定的標題格式「日期_全景影像巡檢測試」）、`convert_detections`（對 57 格寫辨識框，`--model-name YoloTraffic-test`），產出 `pano_out\`、`records.jsonl`、`records_annotated.jsonl`。
5. **全數檢查：** 對 `pano_out\` 內全部 JPG 做上傳前中繼資料檢查（可用 `src.pano` 內的 `preflight_check_images`，只讀），回報通過與拒絕張數；對 `records_annotated.jsonl` 用既有 `StandardSchemaAdapter().load_batches(Path)` 驗證（記錄數、序列數、辨識框總數、驗證錯誤；測試用 monkeypatch 清掉 `IMAGE_BASE_PATH`）。
6. **dry-run：** `python -m src.pano --input F:\pano_prep\full\records_annotated.jsonl --images F:\pano_prep\full\pano_out --dry-run --limit <單次上限>`，貼出完整輸出。
7. 回報：全部張數、`pano_out\` 總大小、`F:` 剩餘空間、各步驟耗時、heading 為空的張數、時間與位置是否單調。

**完成條件：** 以上產物齊全且檢查全數通過，回報內容完整。

**停止條件：** 抽幀速度估算超過 12 小時；任何檢查拒絕超過 1%；`F:` 剩餘空間不足 `pano_out\` 預估大小的 1.5 倍；輸出會寫到 repo 或 D 槽。

## 範圍外（不要做）

1. 任何真實上傳、對任何 GeoVisio 環境的寫入或刪除，包括刪除測試序列。
2. 解除或繞過任何護欄、修改護欄的預設值（`allowed_ports`、`blocked_ports`、`title_prefix`、`max_concurrent` 一律不動；**唯一例外：單次上限改為 100，見「單次上限決定」一節**）。
3. 辨識本身（跑 YOLO）、處理 `segments_px`、跨邊緣框拆分。
4. 修改平面上傳程式、adapter、API client、`schema.py`。
5. 新增第三方套件。

## 回報格式

每個 Task 完成後依序回覆，然後停止，等待審查：

1. commit hash 與說明。
2. 該 Task 的實測數據（見各 Task 完成條件）。
3. `pytest -q` 最新結果（既有 4 個失敗不變）。
4. 與本文件或規劃不符之處，以及沒有完成或沒有驗證的項目。
5. `git status` 與 `git diff --stat` 的輸出。
6. 你跑過的所有命令清單與「沒有發出任何網路請求」的聲明。
