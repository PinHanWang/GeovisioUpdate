# GeoVisio 2.16.0 升級 P4：文件同步與收尾（交付 Gemini 執行）

**專案：** GeovisioUpdate、MaasPanoramax（`D:\MyProject\MaasPanoramax`）

**前置條件：** P0～P3 已完成，且 Peter 已回覆「繼續」。

**背景：** 升級完成後，專案文件還停在 2.9.0 時代：`CLAUDE.md` 沒有 `models/`、`adapters/` 模組與新設定，`architecture_overview.md` 沒有標準化契約與回填引擎，`panoramax_capabilities.md` 第 7 節還寫內網是 2.9.0。這份文件只做文件同步，**不改任何程式碼**。

## 全域限制

- **只改文件（`.md`）與 `.env.example`，不改 `src/`、`tests/`、`config.toml`、compose 檔。** 發現程式碼有問題，記錄在報告，不要順手改。
- 兩個 repo 都在分支 `upgrade/geovisio-2.15`（`MaasPanoramax` 從 `master` 開出）。**絕不 push、絕不 merge 到 `main`（GeovisioUpdate），也絕不 push、絕不 merge 到 `master`（MaasPanoramax 的預設分支叫 `master`）。**
- 文件內容必須和**實際程式碼與實際環境**一致：寫之前先讀檔、先查（`grep`、`python -m src.config.settings`），**不要憑計畫書或印象寫**。
- 不得寫入 token、密碼、內網帳密。
- 回應、文件一律繁體中文，技術詞彙與識別字維持原文。
- Commit 前讀 `~/.gitmessage`；首行 ≤ 50 字元；一個 commit 一件事。

---

## Task 1：更新 `CLAUDE.md`

**檔案：** `CLAUDE.md`（GeovisioUpdate 根目錄）

1. 「模組結構」補上 `models/schema.py`、`adapters/`（`base_adapter.py`、`tms_csv_adapter.py`），並以 `Get-ChildItem src -Recurse` 的實際結果核對，不要漏也不要多寫。
2. 「資料流」更新：標準化 `SequenceBatch`、Adapter、UploadSet 模式（`USE_UPLOAD_SET_API`）、回填模式（`PIPELINE_MODE=backfill`）。
3. 「設定」補上新設定：`PIPELINE_MODE`、`INPUT_ADAPTER`、`USE_UPLOAD_SET_API`、`DEFAULT_VISIBILITY`、`RELATIVE_HEADING`、`USE_JOBS_STATS_API`，數值以 `python -m src.config.settings` 實際輸出為準。
4. 「常用指令」補上 `pytest -q`、回填模式的啟動方式（以 `README.md`／`main.py` 實際行為為準）。
5. 「目前開發狀態」：把「進行中」「已知問題」兩個 HTML 註解佔位符填成實際內容（可由 P0～P3 的報告整理；沒有的就寫「無」，不要編造）。
6. 「環境資訊」：GeoVisio 版本改為 2.16.0；備註 `:5000` 為 API、`:5001` 為前端。
7. 保留 GitNexus 區塊**原樣**，其中的統計數字不要手改。

**驗證：** 逐項 `grep`／實際輸出核對，`git diff` 只有 `CLAUDE.md`。

**Commit：** `docs: 同步 CLAUDE.md 至 2.16.0 與標準化架構`

## Task 2：更新架構與能力文件

**檔案：** `docs/architecture_overview.md`、`docs/panoramax_capabilities.md`、`docs/geovisio_2_15_upgrade_plan.md`

1. `docs/architecture_overview.md`：
   - 加入 `models/`、`adapters/`、回填引擎、UploadSet 流程，更新流程圖。
   - 計畫書與本文件提到的「`background-worker` 5 replicas」與正式機現況不符（實際沒有 worker 在跑，圖片由 `api-gunicorn` 單執行緒處理），文件要改成實際狀況。
   - `MaasPanoramax/docker-compose.yml` 檔頭註解的 port 說明（寫 gunicorn 5001、前端 3000）與實際 `ports:` 不符（實際 gunicorn `3000:5000`、website `5001:3000`），只記錄在報告，**不要改 compose 檔**。
   - 第 6 節「潛在問題」逐項標註：已修／已確認不存在／仍存在（依 P1 與 P3 的結果）。
   - 第 7 節 Git 狀態更新為實際情況。
2. `docs/panoramax_capabilities.md`：
   - 第 7.1 節：版本改為 2.16.0，註明升級日期。
   - 第 7.2、7.4 節標示「2.9.0」的地方，確認哪些在 2.16.0 已不適用（例如已有 `/api/pictures/{id}` 直達路由），逐段改或加註。
   - 第 6.2 節「續傳比對風險」標註現況（已改 DB 反查）。
3. `docs/geovisio_2_15_upgrade_plan.md`：
   - 檔案開頭加「狀態：已執行（日期）」。
   - 「待確認決策事項」改為「已確認決策」，填入實際決定。
   - Task 1 對照表修正過的地方，要和 `docs/api-specs/geovisio-2.16.0-endpoints.md` 一致。

**驗證：** 抽查至少 5 處敘述，用實際程式或環境核對；`git diff` 只有上述 3 個檔案。

**Commit：** `docs: 更新架構與能力文件至 2.16.0 現況`

## Task 3：更新使用說明與設定範本

**檔案：** `README.md`、`.env.example`、`src/*/README.md`（只改和這次變更有關的）

1. `README.md`：新增「2.16.0 UploadSet 模式」「回填模式」使用說明、版本需求（`/api/upload_sets` 在 2.9.0 已有精簡版，但 files 端點不支援 `semantics`／`annotations`；以 P3 Task 1 的規格對照表標明的版本為準，說明 `USE_UPLOAD_SET_API` 需要哪個版本以上）、`USE_UPLOAD_SET_API` 預設為 `false` 的說明與切換方式。
2. `.env.example`：補上這次新增、屬於「環境特定值」的設定（可調參數在 `config.toml`，不要重複放）。
3. 各模組 `README.md`（`src/api/README.md`、`src/optimization/README.md` 等）：補上新方法與新行為，已不存在的方法要移除（例如 P1 之後 `get_all_collections` 有分頁）。
4. 新增一節「Token 取得」：註明 2.16.0 可用 `POST /api/users/me/tokens` 產生 JWT（先以實際規格確認，**不要寫成已驗證如果你沒有驗證**），並保留原本容器內 `_generate_jwt_token()` 的三步驟作為備案。

**驗證：** README 範例指令實際可執行（`python -m src.config.settings`）；`git diff` 只有文件與 `.env.example`。

**Commit：** `docs: 補充 UploadSet、回填與設定使用說明`

## Task 4：前端專案文件（MaasPanoramax）

**檔案：** `D:\MyProject\MaasPanoramax\README.md`

1. 後端版本說明改為 2.16.0，註明前端維持不升級；**版本以 P2 Task 3.0 確認的結果為準**（P0 發現原始碼是 3.1.7、image tag 寫 3.7.1，兩者不一致），並把這個矛盾與結論寫進 README與「相容性已於 P2 驗證」（若 P2 驗證有項目需人工複查而尚未確認，如實寫「待確認」）。
2. 新增「升級紀錄」小節，指向 GeovisioUpdate 的 `docs/UPGRADE_LOG_2_15.md`。
3. 新增「未來升級前端」的注意事項：重新套用子路徑 `/Geovisio/` patch、白標化、router base 修正（沿用 README 第 4、5 節的說明，不要重寫）。
4. 確認 `docker-compose.yml` 內沒有殘留 `latest` 標籤；有的話**只記錄在報告，不要在這個 Task 修改**。

**Commit（在 MaasPanoramax）：** `docs: 記錄後端升級至 2.16.0`

## Task 5：清理與最終檢查

1. 確認 `GeovisioUpdate` 根目錄沒有殘留舊的交接文件（`GEMINI_HANDOFF.md` 已移除）。
2. `git status` 兩個 repo 都乾淨。
3. `git log --oneline main..HEAD`：列出 `upgrade/geovisio-2.15` 相對於 `main` 的全部 commit。
4. 執行 `.venv\Scripts\python.exe -m pytest -q` 最後確認全綠。
5. **不要 push，不要建立 PR，不要 merge。** 是否合併由 Peter 決定。

---

## 完成後請回報

請給 Peter 一份總結，包含：

1. 每個 Task 的 commit hash 與首行（兩個 repo 分開列）。
2. `git log --oneline main..HEAD`（GeovisioUpdate）完整清單。
3. 最終 `pytest -q` 結果。
4. 文件中你**無法驗證**而標註「待確認」的項目清單。
5. 發現但沒處理的程式碼問題或殘留（例如 compose 內的 `latest`）。
6. 任何和文件描述不符、你停下來沒處理的地方。

**回報後停止。** 是否合併到 `main`、是否把 `USE_UPLOAD_SET_API` 改為預設 `true`，由 Peter 決定。
