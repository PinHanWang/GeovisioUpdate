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

1. 判斷「已隱藏」的依據是 **`geovisio:visibility` 為 `"owner-only"`**（本批只認這個值為隱藏；`"anyone"` 與 `"logged-only"` 都**不算**隱藏，因為 `logged-only` 仍可能被登入使用者看到）。既有的其他正向訊號（`visible` 為 `False`／`"false"`）可保留，但任何**無法判斷**的情況一律視為「未隱藏」（fail-closed）。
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

## Task 1：以 `geovisio:visibility` 判斷序列是否已隱藏

1. 修改判斷函式：回應的 `geovisio:visibility == "owner-only"` 視為「已隱藏」；`"anyone"`、`"logged-only"`、缺少或無法判斷的值一律視為「未隱藏」。`geovisio:status` 不得再用來判斷可見度。
2. 輸出的失敗原因要包含實際讀到的 `geovisio:visibility` 值，方便除錯。
3. 其他行為不變：隱藏 PATCH 的 body 仍是字串 `{"visible": "false"}`；隱藏或確認失敗時不得上傳該序列任何照片，並在回報中保留序列 ID。

**完成條件：** 單元測試（全部 mock）涵蓋，**fixture 直接使用上面的真實回應 JSON**：
1. 真實的已隱藏回應（`geovisio:visibility = "owner-only"`、`geovisio:status = "waiting-for-process"`）→ 判為已隱藏、可上傳。
2. 公開序列（`"anyone"`）→ 判為未隱藏、中止。
3. `"logged-only"` → 判為未隱藏、中止。
4. 缺少 `geovisio:visibility` 欄位、值為 `None`、回應不是 JSON 物件 → 判為未隱藏、中止。
5. `geovisio:status = "hidden"` 但 `geovisio:visibility = "anyone"` → 判為未隱藏（不得被舊條件誤放行）。
6. 隱藏 PATCH 的 body 為字串 `"false"`（沿用既有測試）。

**停止條件：** 需要修改 `src/api/*`。

## Task 2：重用註冊表內已建立的序列，避免重跑留下空序列

**背景：** 隱藏確認失敗等原因讓某次執行建立了序列卻沒上傳任何照片時，狀態檔沒有該序列的記錄，下次重跑會再建立一個新序列，留下孤兒空序列。

1. `PanoUploadRunner` 在需要序列時，順序為：(1) 狀態檔內該 `sequence_id` 已有的序列（既有行為）；(2) **註冊表 `pano_collections.jsonl` 內該 `sequence_id` 最近一筆記錄**；(3) 都沒有才 `create_collection`。
2. 使用註冊表序列前必須通過下列全部檢查，任何一項不符就**不重用**（改為建立新序列並寫入註冊表，輸出原因）：
   1. 該序列 ID **不在受保護清單**。
   2. 自組 `GET /api/collections/{cid}`（帶 token）回應 200（404 代表已被刪除，不重用）。
   3. 回應的 `title` 與預期完整標題（`--title-prefix` ＋ JSONL 的 `sequence_title`）**完全一致**。
   4. 回應的 `geovisio:visibility` 為 `"owner-only"`（已隱藏），或 `hide_new_sequences` 為 `true` 時能成功再隱藏並通過 Task 1 的確認。
3. 重用時輸出 `status="reused"`（既有狀態值），並在 dry-run 摘要顯示「將重用註冊表序列 <前 8 碼>」。
4. **不得因為重用而放寬受保護清單、標題比對或隱藏檢查。**

**完成條件：** 單元測試（全部 mock）涵蓋：註冊表有記錄且全部檢查通過 → 重用、不呼叫 `create_collection`；序列已被刪除（404）→ 建立新序列並寫入註冊表；標題不符 → 不重用；序列在受保護清單 → 不重用且中止；序列未隱藏且 `hide_new_sequences=false` → 不重用；註冊表為空 → 建立新序列；狀態檔已有序列時優先使用狀態檔（既有行為不變）；重用後仍先隱藏確認再上傳。

**停止條件：** 需要修改 `src/api/*` 或放寬任何護欄。

## 範圍外（不要做）

1. 任何真實上傳、對伺服器的寫入或刪除。
2. 修改 `Settings`、`config.toml`、護欄預設值。
3. 修改其他 Task 已審查通過的行為。

## 回報格式

每個 Task 完成後依序回覆，然後停止，等待審查：commit hash、實測數據、`pytest -q` 最新結果、與本文件不符之處、`git status` 與 `git diff --stat`、你跑過的所有命令與「沒有發出任何網路請求」的聲明。
