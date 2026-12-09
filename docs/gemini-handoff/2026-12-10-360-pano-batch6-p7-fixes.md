# 360 影像：第六批 P7 實測發現的兩個修正（交付 Gemini 實作）

**專案：** GeovisioUpdate（Python 3.10，全非同步）　**日期：** 2026-12-10　**分支：** `feature/360-pano-upload`
**依據：** 第五批已完成並審查通過；P7 第 1 批真實上傳時發現的問題（見下）。**本批很小，只有兩個修正。**
**審查：** geovisioupdate 的 Claude 逐 Task 審查；通過才做下一個 Task。

## 本批的性質

**只寫程式與單元測試，不做任何真實上傳，不連線任何 GeoVisio 伺服器。** 修正完成並審查通過後，由 Claude 重新執行 P7。

## 發生了什麼（P7 第 1 批，2026-12-10 凌晨）

整段上傳第 1 批（100 張）**一張都沒有上傳**：第五批 Task 3 的「新序列先隱藏、GET 確認已隱藏」把已隱藏的序列誤判為「未隱藏」，依 fail-closed 設計中止該序列。輸出：

`[hide_failed] sequence_id=pano_005_006_20250527 | collection_id=55a63904-c6ec-41cc-a0ea-b83248cab7e6 | GET 確認序列未處於隱藏狀態 (geovisio:status='waiting-for-process')`

**真實伺服器（GeoVisio 2.16.0）對剛建立且已 `PATCH {"visible": "false"}` 的空序列，`GET /api/collections/{cid}`（帶 token）回應如下（節錄，已確認公開網址匿名 GET 為 404）：**

```json
{
  "id": "55a63904-c6ec-41cc-a0ea-b83248cab7e6",
  "title": "20250527_全景影像巡檢測試",
  "type": "Collection",
  "geovisio:status": "waiting-for-process",
  "geovisio:visibility": "owner-only",
  "stats:items": {"count": 0},
  "semantics": []
}
```

對照：永久公開的序列為 `"geovisio:visibility": "anyone"`；先前已隱藏的測試序列（U2）為 `"geovisio:visibility": "owner-only"`。**回應中沒有 `visible` 欄位，`geovisio:status` 描述的是處理狀態（例如 `waiting-for-process`、`ready`），不是可見度，不會是 `"hidden"`。**

目前程式（`src/pano/uploader.py` 約第 364～389 行的判斷）只認 `geovisio:status == "hidden"` 或 `visible` 為 `False`／`"false"`，因此誤判。

## 已定案的決定（直接採用，不要重新討論）

1. 判斷「已隱藏」的**唯一依據**是 `geovisio:visibility == \"owner-only\"`。`\"anyone\"`、`\"logged-only\"`（仍可能被登入使用者看到）、缺少、`None`、無法判斷的值一律視為「未隱藏」（fail-closed）。**不得再使用 `geovisio:status`（處理狀態）或 `visible` 欄位（真實伺服器的回應沒有這個欄位）當作判斷依據；若回應同時出現 `visible` 為 false 與 `geovisio:visibility` 為 `\"anyone\"` 這類矛盾，判為未隱藏。**
2. 隱藏失敗時**不得上傳該序列的任何照片**，這個行為不變。
3. 護欄、單次上限、受保護清單、註冊表等一概不動，不得放寬。

## 全域限制

1. **分支：** 在 `feature/360-pano-upload` 工作。**絕不 push、絕不 merge 到 `main`、不建 PR。**
2. **不得有任何真實上傳或寫入伺服器**，不得連線任何 GeoVisio 伺服器、不得碰資料庫、不得印出 `.env` 內容與 token、**不得執行 `python -m src.main`**（只能 `--help`）。`python -m src.pano` 只能加 `--dry-run`。任何指令若會發出網路請求，立刻停止並回報。
3. **不得修改：** `src/main.py`、`src/upload_pipeline.py`、`src/api/*`、`src/adapters/*`（`README.md` 除外）、`src/models/schema.py`、`src/preprocessing/*`、`src/optimization/*`。不得修改 `GeoVisioAPIClient`，不得匯入或呼叫 `ImageUploader`。
4. **允許修改：** `src/pano/uploader.py`、`src/pano/__main__.py`、`src/pano/README.md` 與對應測試檔。`Settings` 與 `config.toml` **不得修改**。
5. 不得新增第三方套件；其他模組用 `Settings.ATTR`，不得呼叫 `os.getenv()`。
6. 型別標注、繁體中文注釋與 commit 說明，commit 首行 ≤ 50 字元，一個 commit 一件事，讀 `~/.gitmessage`。**每個 Task 一個 commit。文件與程式檔一律用 LF 行尾；路徑字串用原始字串或 `pathlib`。**
7. 改既有 symbol 前先跑 GitNexus `impact`；commit 前跑 `detect_changes`。
8. 單元測試一律用 mock 與小型合成資料，不得發出真實網路請求；測試要 monkeypatch 清掉 `Settings.IMAGE_BASE_PATH`。
9. **測試基準：** 開始前先跑 `pytest -q` 並貼出結果（目前預期 326 通過、4 個既有失敗）。你的修改不得讓通過數減少；若需要修改既有測試的預期值，逐一列出原因。
10. 每個 Task 結束前跑冒煙測試：`python -m src.main --help` 與 `python -m src.config.settings`。
11. `F:\pano_prep\` 與 `H:\` 的既有產物一律唯讀，不得修改、移動、刪除。
12. 回報要貼原始輸出與數字，並列出你跑過的所有命令與「沒有發出任何網路請求」的聲明。遇到「停止條件」立刻停止，不要自己決定。

## Task 0：確認起點

1. 分支是 `feature/360-pano-upload`，`git status` 乾淨，列出 `git log --oneline -3`。
2. `pytest -q` 貼出通過與失敗數與既有失敗名稱。
3. `python -m src.main --help`、`python -m src.config.settings` 可執行。
4. 唯讀調查並回報：(a) 判斷「是否已隱藏」的函式名稱與行號、呼叫端；(b) `PanoUploadRunner` 在「狀態檔沒有該序列、但註冊表 `pano_collections.jsonl` 有該 `sequence_id` 的記錄」時目前如何處理（應該是直接建立新序列），列出行號；(c) 註冊表的讀取介面。

**停止條件：** 分支不對、基準不符。

## Task 1：以 `geovisio:visibility` 作為唯一依據判斷序列是否已隱藏

**根因：** `_is_collection_confirmed_hidden`（`uploader.py` 約第 360 行，唯一呼叫端約第 462 行）的判斷順序是 `visible` → `geovisio:status` → `geovisio:visibility`。真實回應沒有 `visible`，`geovisio:status = "waiting-for-process"` 是非空值，函式在 `status` 分支就直接回傳 False，根本沒走到後面已經寫好的 `owner-only` 判斷。

1. **移除 `geovisio:status` 與 `visible` 兩個分支**，只留 `geovisio:visibility == "owner-only"` 判斷已隱藏；其餘一律未隱藏。出現矛盾訊號（例如 `visible` 為 false 但 `geovisio:visibility` 為 `"anyone"`）判為未隱藏。
2. 輸出的失敗原因要包含實際讀到的 `geovisio:visibility` 值，方便除錯。
3. 其他行為不變：隱藏 PATCH 的 body 仍是字串 `{"visible": "false"}`（這是**送出**的格式，與判斷依據是兩回事）；隱藏或確認失敗時不得上傳該序列任何照片，並在回報中保留序列 ID。

**完成條件：** 單元測試（全部 mock），**fixture 直接使用上面的真實回應 JSON**：
1. 真實的已隱藏回應（`geovisio:visibility = "owner-only"`、`geovisio:status = "waiting-for-process"`、沒有 `visible`）→ 判為已隱藏、可上傳。
2. 公開序列（`"anyone"`）→ 未隱藏、中止。
3. `"logged-only"` → 未隱藏、中止。
4. 缺少 `geovisio:visibility`、值為 `None`、回應不是 JSON 物件 → 未隱藏、中止。
5. `geovisio:status = "hidden"` 但 `geovisio:visibility = "anyone"` → 未隱藏（不得被舊條件誤放行）。
6. `visible = false` 但 `geovisio:visibility = "anyone"`（矛盾）→ 未隱藏。
7. 隱藏 PATCH 的 body 為字串 `"false"`（沿用既有測試）。

**停止條件：** 需要修改 `src/api/*`。

## Task 2：重用註冊表內已建立的序列，避免重跑留下空序列（只重用、絕不改可見度）

**背景：** 隱藏確認失敗等原因讓某次執行建立了序列卻沒上傳任何照片時，狀態檔沒有該序列的記錄，下次重跑會再建立一個新序列，留下孤兒空序列。

**安全原則（審查者指出，高優先）：** (1) **重用路徑不得改變任何既有序列的可見度。** 若 Peter 已刻意把整段序列設為公開，之後續傳或補寫辨識框時，工具不得把它改回隱藏。(2) **不得靜默建出重複序列**：除了「序列已被刪除（404）」之外，任何無法安全重用的情況都要**中止並明確報告**，不得退回建立新序列。

1. `PanoUploadRunner` 在需要序列時，順序為：(1) 狀態檔內該 `sequence_id` 已有的序列（既有行為，不變）；(2) **註冊表內該 `sequence_id` 最近一筆記錄**（介面：`PanoCollectionRegistry.get_collection_id_for_sequence(sequence_id)`，`registry.py` 約第 118 行，另有 `get_all_collection_ids_for_sequence`、`get_entry`）；(3) 都沒有才 `create_collection`。
2. 使用註冊表序列前，自組 `GET /api/collections/{cid}`（帶 token），並依下表處理：

| 情況 | 處理 |
|---|---|
| 序列 ID 在受保護清單 | **中止**，報告原因 |
| HTTP 404（序列已被刪除） | 建立新序列並寫入註冊表（**唯一允許建立新序列的情況**） |
| HTTP 非 200 且非 404（401、403、5xx）、逾時、例外 | **中止並報告**，不建立新序列 |
| 回應 `title` 與預期完整標題（`--title-prefix` ＋ JSONL 的 `sequence_title`）不完全一致 | **中止並報告**（可能已被改名） |
| `geovisio:visibility` 不是 `"owner-only"`（`"anyone"`、`"logged-only"`、缺少或其他） | **不重用、也不建立新序列**，該序列中止並明確報告「註冊表序列已不是隱藏狀態，需 Peter 決定」；**不得 PATCH 任何可見度** |
| 狀態檔沒有該序列的記錄，且回應 `stats:items.count` 不等於 0 | **中止並報告**（序列內有來源不明的照片，重用會造成 `position` 衝突與混入） |
| 全部符合：未被保護、200、標題一致、`owner-only`、（狀態檔沒有記錄時）`count == 0` | **重用**，輸出 `status="reused"`（既有狀態值） |

3. 重用時**不送任何隱藏或公開的 PATCH**；也不需要再執行「建立後隱藏確認」，因為已確認為 `owner-only`。狀態檔已有該序列記錄的續傳情況（既有行為），沿用既有流程，同樣**不得改變可見度**。
4. dry-run 摘要要顯示註冊表序列的檢查結果：「將重用 <前 8 碼>」或「無法重用，原因：…」（dry-run 不連線，只能顯示「執行時會檢查」並列出註冊表內的記錄，不得發出請求）。
5. 中止並報告的序列要列入 `failed_sequences`，輸出序列 ID 與原因，結束碼非零。
6. **不得因為重用而放寬受保護清單、標題比對或隱藏檢查。**

**完成條件：** 單元測試（全部 mock）涵蓋：
1. 註冊表有記錄且全部檢查通過（200、標題一致、`owner-only`、`count == 0`、狀態檔無記錄）→ 重用、不呼叫 `create_collection`、**不送任何 PATCH**。
2. 序列已被刪除（404）→ 建立新序列並寫入註冊表。
3. 401、500、逾時 → 中止並報告、不建立新序列。
4. 標題不符 → 中止並報告。
5. 序列在受保護清單 → 中止。
6. 序列為 `"anyone"`（Peter 已公開）→ 中止並報告，**不重用、不建立新序列、不送任何 PATCH**（這是最重要的測試）；`"logged-only"` 同樣中止。
7. 狀態檔沒有記錄且 `count > 0` → 中止並報告；`count == 0` → 重用。
8. 註冊表為空 → 建立新序列（既有行為）。
9. 狀態檔已有序列時優先使用狀態檔，且不改變可見度（既有行為不變）。

**停止條件：** 需要修改 `src/api/*` 或放寬任何護欄。

## 範圍外（不要做）

1. 任何真實上傳、對伺服器的寫入或刪除。
2. 修改 `Settings`、`config.toml`、護欄預設值。
3. 修改其他 Task 已審查通過的行為。

## 回報格式

每個 Task 完成後依序回覆，然後停止，等待審查：commit hash、實測數據、`pytest -q` 最新結果、與本文件不符之處、`git status` 與 `git diff --stat`、你跑過的所有命令與「沒有發出任何網路請求」的聲明。
