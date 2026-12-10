# 360 影像：第九批 正式機成為預設目標、新序列預設直接公開（交付 Gemini 實作）

**專案：** GeovisioUpdate（Python 3.10，全非同步）　**日期：** 2026-12-10　**分支：** `feature/360-pano-upload`
**審查：** geovisioupdate 的 Claude 審查；通過才算完成。**本批只改兩組預設值與對應測試、文件說明。**
**授權：** 兩項都屬於「護欄與預設值變更」，**Peter 已在 geovisioupdate 的 Claude 視窗親自確認（2026-12-10）**；沒有該確認就不得派發本批。

## 本批的性質

**只寫程式、測試與文件說明，不做任何真實上傳，不連線任何 GeoVisio 伺服器。**

## 背景與已定案的決定（直接採用，不要重新討論）

整段 `005_006(1).mp4` 1276 張已於 2026-12-10 上傳並通過驗證（見 `docs/reports/360單張上傳實測報告.md` 第十四節與 `docs/guides/360影像上傳操作手冊.md`）。測試環境（`:13000`）已不存在，正式機（`:3000`）才是日常上傳目標；P7 是由 Claude 在隔離副本放寬埠設定後執行，不適合日常使用。Peter 決定：

1. **正式機成為預設可上傳的目標：** `allowed_ports` 預設 `[13000]` → **`[3000]`**；`blocked_ports` 預設 `[3000, 5000, 5001, 5446]` → **`[5000, 5001, 5446]`**。
2. **新序列預設直接公開：** `hide_new_sequences` 預設 `true` → **`false`**（平面與 360 照片都沒有模糊過，360 照片上傳時直接公開可以，與平面上傳一致；Peter 2026-12-10 決定）。
3. 其餘護欄與設定**一概不動**：`--confirm-target` 必填且須完全相符、標題前綴不可為空、單次上限 100、並發上限 2、狀態檔資料夾規則、受保護清單（兩個已刪除序列的 ID **保留**）、序列註冊表、上傳前檢查、序列保護（標題比對）等。
4. 「白名單 fail-closed」性質不變：埠號必須**明確存在且在白名單內**，無埠號、埠號解析失敗、網址無法解析一律中止；黑名單仍是第二層，即使被誤加進白名單也擋。**不得因為把 3000 加進白名單而讓任何其他埠號被放行。**
5. `hide_new_sequences = false` 時的既有行為不變（新序列不送隱藏 PATCH、直接以帳號預設可見度建立）；`true` 時行為不變，仍可由設定檔或環境變數改回隱藏。

## 全域限制

1. **分支：** 在 `feature/360-pano-upload` 工作。**絕不 push、絕不 merge 到 `main`、不建 PR。**
2. **不得有任何真實上傳或寫入伺服器**，不得連線任何 GeoVisio 伺服器、不得碰資料庫、不得印出 `.env` 內容與 token、**不得執行 `python -m src.main`**（只能 `--help`）。`python -m src.pano` 只能加 `--dry-run`。任何指令若會發出網路請求，立刻停止並回報。
3. **不得修改：** `src/main.py`、`src/upload_pipeline.py`、`src/api/*`、`src/adapters/*`、`src/models/schema.py`、`src/preprocessing/*`、`src/optimization/*`。不得匯入或呼叫 `ImageUploader`。
4. **允許修改：** `src/pano/guards.py`、`src/pano/uploader.py`（僅限讀取預設值或顯示文字處，若必要）、`src/pano/__main__.py`（僅限說明文字與 dry-run 顯示）、`src/pano/README.md`、`src/config/settings.py` 與 `config.toml`（**只允許改下列三組既有預設值，其餘一律不動**：`allowed_ports`、`blocked_ports`、`hide_new_sequences`），以及對應測試檔。
5. 不得新增第三方套件。型別標注、繁體中文注釋與 commit 說明，commit 首行 ≤ 50 字元，讀 `~/.gitmessage`。檔案一律用 LF 行尾；路徑字串用原始字串或 `pathlib`。
6. 改既有 symbol 前先跑 GitNexus `impact`；commit 前跑 `detect_changes`。
7. **測試基準：** 開始前先跑 `pytest -q` 並貼出結果（目前預期 343 通過、4 個既有失敗）。你的修改不得讓通過數減少；因預設值改變而需要修改的既有測試，**逐一列出每個被修改的斷言與原因**，不得因此削弱任何檢查。
8. 每個 Task 結束前跑冒煙測試：`python -m src.main --help` 與 `python -m src.config.settings`。
9. `F:\pano_prep\` 與 `H:\` 的既有產物一律唯讀。
10. 回報要貼原始輸出與數字，並列出你跑過的所有命令與「沒有發出任何網路請求」的聲明。遇到「停止條件」立刻停止，不要自己決定。

## Task 0：確認起點與盤點

1. 分支是 `feature/360-pano-upload`，`git status` 乾淨，列出 `git log --oneline -3`。
2. `pytest -q` 貼出通過與失敗數與既有失敗名稱。
3. **唯讀盤點並回報（逐項列出檔案與行號）：** 所有出現下列預設值的位置：`allowed_ports`／`blocked_ports` 的內建備援清單（`guards.py`，`_cfg_get` 讀不到時的退回值）、`Settings` 屬性預設、`config.toml`、`.env.example`（若有）、`src/pano/README.md` 的說明與設定表、`__main__.py` 的說明文字或 dry-run 顯示、以及**所有斷言這些預設值的測試**（例如 `tests/test_pano_guards*.py`、`tests/test_pano_uploader*.py`、其他 `tests/test_pano_*`）。`hide_new_sequences` 同理。
4. 唯讀確認：`validate_target_url` 在白名單改為 `[3000]` 後，對下列網址的結果預期為何：`http://192.168.61.1:3000`（通過）、`http://192.168.61.1:13000`（中止）、`http://192.168.61.1:5000`（中止）、`http://192.168.61.1`（無埠號，中止）、`http://192.168.61.1:3000@x:5000`（偽裝，中止）。

**停止條件：** 分支不對、基準不符。

## Task 1：修改預設值並補強測試

1. 依「已定案的決定」第 1、2 點修改**所有**內建備援清單、`Settings` 預設、`config.toml` 與文件（Task 0 盤點到的位置），確保**設定缺漏時退回的預設值也是新值**（fail-closed 的退回清單不得仍是舊值 `[13000]`）。
2. 修改被舊預設影響的既有測試，逐一列出每個斷言與原因。
3. 新增或補強測試（全部 mock，不得有真實網路）：
   1. `http://192.168.61.1:3000` 通過；`:13000`、`:5000`、`:5001`、`:5446`、`:80`、`:443` 中止；無埠號、`http://host:abc`、空字串、缺主機、`ftp://`、埠 99999 中止；偽裝網址（`http://h:3000@x:5000`、`http://h:5000@x:3000` 兩種方向）依**實際主機的埠號**判定。
   2. `_cfg_get` 回傳 `None`、空清單時，退回的預設仍是 `[3000]` 與 `[5000, 5001, 5446]`。
   3. `3000` 被誤放進 `blocked_ports` 時仍被擋（第二層仍有效）；`5000` 被誤放進 `allowed_ports` 時仍被擋。
   4. `--confirm-target` 缺少或不符仍中止；標題前綴為空仍中止；單次上限、並發上限、受保護清單、註冊表等既有護欄測試維持通過。
   5. `hide_new_sequences` 預設為 `false`：建立新序列時**不送**隱藏 PATCH、直接上傳；設為 `true` 時行為與現在完全相同（先隱藏、`geovisio:visibility == "owner-only"` 確認、失敗就不上傳）。
4. dry-run 摘要要顯示 `hide_new_sequences` 的目前值；當它為 `false` 時加一行明確提示「新序列建立後將直接公開」。
5. 更新 `src/pano/README.md` 的護欄說明與 `[pano]` 設定表，寫明新預設值與原因（正式機是日常目標、測試環境已不存在；360 與平面一致，直接公開）。

**完成條件：** 上述測試全部通過；`pytest -q` 通過數不減少、既有 4 個失敗不變；平面相關檔案零差異；`git diff --stat` 顯示 `Settings` 與 `config.toml` 只有三組既有預設值被改動。對 `F:\pano_prep\full\records_annotated.jsonl` 實跑 `--dry-run --limit 100 --title-prefix "20250527_"`（**不連線**），貼出完整輸出，證明：目標網址 `:3000` 的埠護欄為 `[PASS]`、`--confirm-target` 仍為 `[BLOCK]`（因為 dry-run 沒帶）、`hide_new_sequences` 顯示為 `False` 並有公開提示。

**停止條件：** 需要修改 `src/api/*`；需要改動三組預設值以外的 `Settings`／`config.toml` 既有行；需要放寬任何其他護欄。

## 範圍外（不要做）

1. 任何真實上傳、對伺服器的寫入或刪除。
2. 修改 `protected_collection_ids`（兩個已刪除序列的 ID 保留）。
3. 辨識結果相關變更（模型名稱、補寫其餘辨識框）。
4. 合併分支與建立標籤（由 Claude 與 Peter 另行執行）。

## 回報格式

完成後回報：commit hash、Task 0 的盤點清單、被修改的既有測試與原因、`pytest -q` 最新結果、與本文件不符之處、`git status` 與 `git diff --stat`、dry-run 完整輸出、你跑過的所有命令與「沒有發出任何網路請求」的聲明。
