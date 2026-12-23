# 批次 app-config-stage1：AppConfig 設定快照與平面上傳黃金測試

**專案：** GeovisioUpdate（`D:\MyProject\GeovisioUpdate`）。
**計畫（先讀完）：** `D:\MyProject\GeovisioUpdate\docs\plans\2026-12-23-階段1-AppConfig實作計畫.md`。計畫內每個 Task 的測試與程式碼已寫完且實跑驗證過，**照抄，不要自行設計**。
**專案規則：** `D:\MyProject\GeovisioUpdate\CLAUDE.md`（先讀「開發規範」）。
**設計背景（只供參考，不需實作其他階段）：** `D:\MyProject\GeovisioUpdate\docs\plans\2026-12-23-上傳API服務設計.md`。
**工作分支：** `refactor/app-config`（調度者已建好並切換，不要再開或切換分支）。
**預估工作量：** 4 個 Task、5 個新增檔案、約 3 個 commit。無既有程式碼修改。

## 第 0 步（先做）

```powershell
Set-Location D:\MyProject\GeovisioUpdate
git branch --show-current
git status --short
```

分支不是 `refactor/app-config`，或工作目錄不乾淨，就**停下來**，在報告寫明原因，不要動手。所有路徑用絕對路徑。

之後每個終端機工作階段先設：

```powershell
$env:PYTHONIOENCODING = "utf-8"
```

測試一律用 `D:\MyProject\GeovisioUpdate\.venv\Scripts\python.exe -m pytest ...`。

## 只做這些事

依序做計畫的 Task 1、Task 2、Task 3（各一個 commit），再做 Task 4 的 Step 1～3 與 Step 5。

- **Task 1：** Step 1 的分支建立**不要做**（已建好）。其餘 Step 2～9 全做。**Step 6（人工檢查 4 個黃金檔）要逐項核對計畫的表格**，把核對結果貼進報告；任何一項不符就停下來，不要繼續。
- **Task 2、Task 3：** 照計畫逐步做，每個 Step 的「預期」都要真的看到才往下。
- **Task 4：** 做 Step 1（完整測試）、Step 2（確認 `src` 只多一個檔案）、Step 3（改索引狀態）、Step 5（commit）。**Step 4（GitNexus）與 Step 6（回報）不做**，由調度者處理。
- Step 2 的比較基準用 `git diff docs/upload-api-design --stat -- src`。

## 明確不做

1. **不修改 `src/` 下任何既有檔案。** 只新增 `src/config/app_config.py`。
2. 不改 `src/config/settings.py`、不改既有測試、不改 `CLAUDE.md`。
3. 不新增套件、不改 `requirements.txt`。
4. 計畫的程式碼與現況不符（例如測試失敗、`Settings` 多了計畫沒列的屬性），**停下來寫進報告**，不要自行調整設計。唯一例外：`test_every_settings_attribute_is_mapped_or_explicitly_excluded` 失敗時，計畫 Task 2 Step 4 已說明處理方式，照做並在報告列出。
5. 只 `git add` 計畫列出的檔案，不得 `git add -A` 或 `git add .`。
6. 不 push、不 merge、不刪分支、不連正式環境、不讀 `.env`、不啟動 Docker。
7. 暫存輸出放 `D:\MyProject\GeovisioUpdate\output\handoff\app-config-stage1\`（已被 `.gitignore` 忽略）。
8. 檔案一律 LF 行尾；程式碼註解用繁體中文。
9. 不用 `git commit --amend`、`rebase`、`reset`。

## 驗證（每個 commit 後都要通過）

| # | 指令 | 預期 |
|---|---|---|
| 1 | `python -m pytest tests/test_flat_golden.py -q` | 5 passed（Task 1 之後） |
| 2 | `python -m pytest tests/test_app_config.py -q` | Task 2 後 11 passed；Task 3 後 19 passed |
| 3 | `python -m pytest tests -q` | 最終 `409 passed`、4 failed |
| 4 | `git diff docs/upload-api-design --stat -- src` | 只有 `src/config/app_config.py` |

那 4 個失敗是已知基準（本機 `.env` 造成）：`test_semantics_scope_flags` 1 個、`test_standard_upload_and_backfill` 3 個。出現其他失敗就停下來。

## Commit 規範

- 格式 `<type>(<scope>): <繁體中文描述>`，首行 ≤ 50 字元，用計畫各 Task 指定的訊息。
- **不要加 `Co-Authored-By` 行**（調度者審核時處理）。

## 完成後請回報

把報告寫到 **`D:\MyProject\GeovisioUpdate\output\handoff\app-config-stage1\report.md`**，依序寫：

1. 每個 commit 的 hash 與標題。
2. 新增的檔案與各幾行。
3. 每道驗證的指令與實際結果（數字）。
4. Task 1 Step 6 的黃金檔核對結果（4 個檔各一行）。
5. 與計畫不同之處，或你停下來的原因（沒有就寫「無」）。

寫完報告後**停止**。不要執行 `hc send`，也不要做報告以外的事。

**實作者啟動方式：** yolo（auto + 跳過授權）。風險控制：不碰資料庫與容器、不讀 `.env`、只新增檔案、在功能分支內作業。
