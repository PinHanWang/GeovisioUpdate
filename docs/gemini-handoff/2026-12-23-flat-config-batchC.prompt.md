# 批次 flat-config-C：上傳管線注入 AppConfig、注入驗證測試、階段驗收

**專案：** GeovisioUpdate（`D:\MyProject\GeovisioUpdate`）。
**計畫（先讀完，特別是「全域限制」「兩個共用模式」「替換規則」與批次 C 的 Task 6、Task 7）：** `D:\MyProject\GeovisioUpdate\docs\plans\2026-12-23-階段2-平面路徑注入AppConfig實作計畫.md`。
**專案規則：** `D:\MyProject\GeovisioUpdate\CLAUDE.md`（先讀「開發規範」）。
**工作分支：** `refactor/flat-config`（調度者已建好並切換，不要再開或切換分支）。批次 A、B 已完成並審核：所有被管線使用的模組都已有選用的 `config` 參數，`get_duplicate_checker(config)`、`get_resource_monitor(config)`、`get_sequence_batch_handler(config)`、`get_upload_adapter(adapter_name, config)` 皆已存在。
**實作者啟動方式：** yolo（auto + 跳過授權）。風險控制：不碰資料庫與容器、不讀 `.env`、只改計畫列出的檔案、在功能分支內作業。
**本批範圍：** 計畫的「批次 C」：Task 6 與 Task 7。這是階段 2 的最後一批。

## 第 0 步（先做）

```powershell
Set-Location D:\MyProject\GeovisioUpdate
git branch --show-current
git status --short
git log --oneline -6
```

分支不是 `refactor/flat-config`、工作目錄不乾淨，或最近的 commit 不含 `refactor(config): ImageUploader 可注入 AppConfig`，就**停下來**，在報告寫明原因，不要動手。所有路徑用絕對路徑。每個終端機工作階段先設 `$env:PYTHONIOENCODING = "utf-8"`。測試一律用 `D:\MyProject\GeovisioUpdate\.venv\Scripts\python.exe -m pytest ...`。

## 只做這些事

1. **Task 6：** `src/upload_pipeline.py`，Step 1～4。
   - 計畫列了三個「必須照寫」的程式碼段（`validate_env`、`initialize_modules` 的往下傳遞、`__init__`），照抄。
   - 其餘約 30 處 `Settings.X` 照替換規則改，對應一律查 `D:\MyProject\GeovisioUpdate\src\config\app_config.py` 的 `SETTINGS_MAP`。
   - 方法呼叫的改法：`Settings.validate()` → `self.config.validate()`、`Settings.get_auth_config()` → `self.config.get_auth_config()`、`Settings.get_specified_dates()` → `self.config.get_specified_dates()`、`Settings.get_csv_files(...)` → `self.config.get_csv_files(...)`。
   - 改完 `grep -n "Settings" src/upload_pipeline.py`，只能剩 `import` 行、`Settings.print_config()` 那一行、docstring／註解。
2. **Task 7：** Step 1～5。
   - Step 1 改 `tests/golden_support.py` 的 `run_flat_scenario`（新增 `config_overrides` 參數）。**既有四個情境的行為不得改變。**
   - Step 2 新增 `tests/test_flat_config_injection.py`，預期 `3 passed`。
   - Step 4 的階段驗收四項全做，輸出貼進報告。
   - Step 5 更新 `docs/README.md` 並提交。
3. Task 7 Step 3 若第一或第二個測試失敗，代表管線或下游還有地方在讀 `Settings`：用 `grep -rn "Settings" src/upload_pipeline.py src/api/image_uploader.py src/models/schema.py` 找出漏改處補上。**不要改測試。**
4. 遇到計畫沒涵蓋的情況，**停下來寫進報告**，不要自行設計。

## 明確不做

1. **不改** `src/main.py`（CLI 故意維持改寫 `Settings`）、`src/pano/*`、`src/video/*`、`src/tools/*`、`src/config/settings.py`、`src/preprocessing/*`、`src/reporting/*`，也不改本批沒列的檔案。
2. **不改任何既有測試。** 既有測試或黃金測試失敗，代表你改出了行為差異，要修的是程式不是測試。
3. **不更新黃金檔**（`UPDATE_GOLDEN` 禁用）。`tests/golden/` 不得有任何變動。
4. 新參數一律加在既有參數**最後**、預設 `None`。
5. 不新增套件、不改 `requirements.txt`、不改 `CLAUDE.md`（`CLAUDE.md` 的提案由調度者向使用者提出）。
6. 只 `git add` 計畫列出的檔案，不得 `git add -A` 或 `git add .`。
7. 不 push、不 merge、不刪分支、不連正式環境、不讀 `.env`、不啟動 Docker、不用 `commit --amend`／`rebase`／`reset`。
8. 暫存輸出放 `D:\MyProject\GeovisioUpdate\output\handoff\flat-config-C\`（已被 `.gitignore` 忽略）。檔案一律 LF；程式碼註解用繁體中文。

## 驗證（每個 commit 後都要通過）

| # | 指令 | 預期 |
|---|---|---|
| 1 | `python -m pytest tests/test_flat_golden.py tests/test_app_config.py -q` | `32 passed` |
| 2 | `python -m pytest tests/test_flat_config_leaf.py -q` | `13 passed` |
| 3 | `python -m pytest tests/test_flat_config_injection.py -q`（Task 7 後） | `3 passed` |
| 4 | `python -m pytest tests -q` | Task 6 後：4 個基準失敗，430 通過；Task 7 後：4 個基準失敗，433 通過 |
| 5 | `python -m pytest tests -q -k pano` | 0 failed |
| 6 | `git diff --stat refactor/app-config -- tests/golden` | 空 |

出現其他失敗就停下來，報告列出失敗測試名稱與訊息。

## Commit 規範

兩個 commit（Task 6、Task 7），訊息用計畫指定的。格式 `<type>(<scope>): <繁體中文描述>`，首行 ≤ 50 字元。**不要加 `Co-Authored-By` 行。**

## 完成後請回報

把報告寫到 **`D:\MyProject\GeovisioUpdate\output\handoff\flat-config-C\report.md`**，依序寫：

1. 每個 commit 的 hash 與標題。
2. 改了哪些檔案、各增減幾行（`git diff --stat`）。
3. 每道驗證的指令與實際結果（數字）。
4. `grep -n "Settings" src/upload_pipeline.py` 的完整輸出，以及 Task 7 Step 4 第 3 項 `grep` 的完整輸出（逐行列出剩下的每一行並說明為何允許）。
5. `git diff --stat refactor/app-config -- src` 的輸出（確認只有計畫範圍內的檔案）。
6. 與計畫不同之處，或你停下來的原因（沒有就寫「無」）。

寫完報告後**停止**。不要執行 `hc send`，也不要做報告以外的事。
