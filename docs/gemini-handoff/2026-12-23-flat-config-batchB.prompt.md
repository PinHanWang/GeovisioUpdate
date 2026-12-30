# 批次 flat-config-B：DuplicateChecker、GeoVisioAPIClient、ImageUploader 注入 AppConfig

**專案：** GeovisioUpdate（`D:\MyProject\GeovisioUpdate`）。
**計畫（先讀完，特別是「全域限制」「兩個共用模式」「替換規則」）：** `D:\MyProject\GeovisioUpdate\docs\plans\2026-12-23-階段2-平面路徑注入AppConfig實作計畫.md`。
**專案規則：** `D:\MyProject\GeovisioUpdate\CLAUDE.md`（先讀「開發規範」）。
**工作分支：** `refactor/flat-config`（調度者已建好並切換，不要再開或切換分支）。批次 A 已完成並審核，`ConfigHolder` 與 `AppConfig` 的五個方法已存在於 `src/config/app_config.py`。
**實作者啟動方式：** yolo（auto + 跳過授權）。風險控制：不碰資料庫與容器、不讀 `.env`、只改計畫列出的檔案、在功能分支內作業。
**本批範圍：** 只做計畫的「批次 B」：Task 3、Task 4、Task 5。**不要做 Task 6 以後。**

## 第 0 步（先做）

```powershell
Set-Location D:\MyProject\GeovisioUpdate
git branch --show-current
git status --short
git log --oneline -3
```

分支不是 `refactor/flat-config`、工作目錄不乾淨，或最近的 commit 不含 `refactor(config): 葉節點模組可注入 AppConfig`，就**停下來**，在報告寫明原因，不要動手。所有路徑用絕對路徑。每個終端機工作階段先設 `$env:PYTHONIOENCODING = "utf-8"`。測試一律用 `D:\MyProject\GeovisioUpdate\.venv\Scripts\python.exe -m pytest ...`。

## 只做這些事

依序三個 commit，每個 Task 一個，照計畫 Step 做完（含各 Task 的 `grep -n "Settings"` 檢查與追加測試）：

1. **Task 3：** `src/optimization/duplicate_checker.py`。第 39 行的模組層級 `IMAGE_BASE_PATH = Settings.IMAGE_BASE_PATH` **保留不動**（計畫列為例外）。
2. **Task 4：** `src/api/geovisio_api_client.py`。**這個類別被 `src/pano/` 三個檔案使用**：只能新增選用參數，不得改變既有參數順序、預設或行為。做完要額外跑 `python -m pytest tests -q -k pano`，必須 0 failed。
3. **Task 5：** `src/api/image_uploader.py`。建構時讀的 22 個值維持建構時讀一次（模式 2）。
4. 每個 Task 的對應關係，一律查 `D:\MyProject\GeovisioUpdate\src\config\app_config.py` 的 `SETTINGS_MAP`，不要憑印象猜欄位名。
5. 計畫的測試若因建構子簽名不同而無法照抄（計畫已註明），只調整**測試的引數**，不改建構子既有參數。遇到計畫沒涵蓋的情況，**停下來寫進報告**，不要自行設計。

## 明確不做

1. **不改** `src/main.py`、`src/pano/*`、`src/video/*`、`src/tools/*`、`src/config/settings.py`、`src/upload_pipeline.py`（下一批）、`src/preprocessing/*`、`src/reporting/*`，也不改本批沒列的檔案。
2. **不改任何既有測試。** 行為不變是本階段的核心：既有測試或黃金測試失敗，代表你改出了行為差異，要修的是程式不是測試。
3. **不更新黃金檔**（`UPDATE_GOLDEN` 禁用）。`tests/golden/` 不得有任何變動。
4. 新參數一律加在既有參數**最後**、預設 `None`。
5. 不新增套件、不改 `requirements.txt`、不改 `CLAUDE.md`。
6. 只 `git add` 計畫列出的檔案，不得 `git add -A` 或 `git add .`。
7. 不 push、不 merge、不刪分支、不連正式環境、不讀 `.env`、不啟動 Docker、不用 `commit --amend`／`rebase`／`reset`。
8. 暫存輸出放 `D:\MyProject\GeovisioUpdate\output\handoff\flat-config-B\`（已被 `.gitignore` 忽略）。檔案一律 LF；程式碼註解用繁體中文。

## 驗證（每個 commit 後都要通過）

| # | 指令 | 預期 |
|---|---|---|
| 1 | `python -m pytest tests/test_flat_golden.py tests/test_app_config.py -q` | `32 passed` |
| 2 | `python -m pytest tests/test_flat_config_leaf.py -q` | Task 3 後 `9 passed`；Task 4 後 `11 passed`；Task 5 後 `13 passed` |
| 3 | `python -m pytest tests -q` | 只有 4 個基準失敗（`test_semantics_scope_flags` 1 個、`test_standard_upload_and_backfill` 3 個），其餘全過 |
| 4 | `python -m pytest tests -q -k pano`（Task 4 後必跑） | 0 failed |
| 5 | `git diff --stat refactor/app-config -- tests/golden` | 空 |

出現其他失敗就停下來，報告列出失敗測試名稱與訊息。

## Commit 規範

三個 commit，訊息用計畫各 Task 指定的。格式 `<type>(<scope>): <繁體中文描述>`，首行 ≤ 50 字元。**不要加 `Co-Authored-By` 行。**

## 完成後請回報

把報告寫到 **`D:\MyProject\GeovisioUpdate\output\handoff\flat-config-B\report.md`**，依序寫：

1. 每個 commit 的 hash 與標題。
2. 改了哪些檔案、各增減幾行（`git diff --stat`）。
3. 每道驗證的指令與實際結果（數字）。
4. 三個檔案最後一次 `grep -n "Settings"` 的輸出（逐檔貼）。
5. Task 4 Step 1 記下的 `GeoVisioAPIClient(` 所有呼叫處與實際簽名。
6. 與計畫不同之處，或你停下來的原因（沒有就寫「無」）。

寫完報告後**停止**。不要執行 `hc send`，也不要做報告以外的事。
