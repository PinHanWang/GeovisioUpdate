# 批次 pano-config-A：360 黃金測試、護欄、回填、上傳器、驗證工具注入 AppConfig

**專案：** GeovisioUpdate（`D:\MyProject\GeovisioUpdate`）。
**計畫（先讀完，特別是「全域限制」「兩個共用模式」與批次 A 的 Task 1～3）：** `D:\MyProject\GeovisioUpdate\docs\plans\2026-12-23-階段3-360路徑注入AppConfig實作計畫.md`。
**專案規則：** `D:\MyProject\GeovisioUpdate\CLAUDE.md`（先讀「360 全景影像規範」與「開發規範」）。
**工作分支：** `refactor/pano-config`（調度者已建好並切換，不要再開或切換分支）。階段 1、2 已完成：`AppConfig`、`ConfigHolder` 已存在於 `src/config/app_config.py`，360 設定在 `pano` 群組。
**實作者啟動方式：** yolo（auto + 跳過授權）。風險控制：不碰資料庫與容器、不讀 `.env`、不連任何網路（測試全 mock）、只改計畫列出的檔案、在功能分支內作業。
**這是 360 上傳路徑，風險高。** 護欄語意一個字都不能變（埠白名單、黑名單、`--confirm-target`、標題前綴、張數與並發上限、受保護序列、磁碟機代號判斷）。要變更任何護欄或預設值，**停下來問**，不要自己決定。
**本批範圍：** 只做計畫的「批次 A」：Task 1、Task 2、Task 3。**不要做 Task 4 以後。**

## 第 0 步（先做）

```powershell
Set-Location D:\MyProject\GeovisioUpdate
git branch --show-current
git status --short
git log --oneline -4
```

分支不是 `refactor/pano-config`、工作目錄不乾淨，或 commit 不含 `docs(claude-md): 補 AppConfig 注入規範`，就**停下來**，在報告寫明原因，不要動手。所有路徑用絕對路徑。每個終端機工作階段先設 `$env:PYTHONIOENCODING = "utf-8"`。測試一律用 `D:\MyProject\GeovisioUpdate\.venv\Scripts\python.exe -m pytest ...`。

## 只做這些事

1. **Task 1：** Step 1～5。兩個檔案的程式碼計畫已附完整內容且實跑驗證過，照抄。Step 4 的黃金檔核對表逐項核對，結果貼進報告。
2. **Task 2：** Step 1～5。`guards.py` 的測試已附完整程式碼；函式簽名的調整照計畫文末「給實作者」那段。`backfill.py` 的 `VIDEO_PREP_EXPECTED_WIDTH/HEIGHT` 兩處**保留 `Settings`**（`AppConfig` 沒有這兩個欄位），列為例外。
3. **Task 3：** Step 1～3。建構子必填參數依 `tests/test_pano_uploader.py` 的 `setUp` 照抄。
4. 所有 `Settings.X` 的對應關係，一律查 `D:\MyProject\GeovisioUpdate\src\config\app_config.py` 的 `SETTINGS_MAP`，不要憑印象猜欄位名。
5. **`GeoVisioAPIClient` 只在注入設定時才傳 `config=`。** 既有測試斷言它被精確呼叫為 `(base_url, session, auth_config, dry_run)`，多傳一個 `config=None` 會失敗。
6. 遇到計畫沒涵蓋的情況（找不到函式、簽名不同、既有測試因 mock 失效而失敗），**停下來寫進報告**，不要自行設計。

## 明確不做

1. **不改** `src/pano/__main__.py`（批次 B）、`src/video/*`、`src/main.py`、`src/config/settings.py`、平面路徑已改完的檔案、`src/tools/check_duplicates.py`、`src/tools/delete_all_duplicates.py`。
2. **不改任何既有測試**，也不更新任何既有黃金檔。`tests/golden/` 只允許新增 `pano_upload.json`（Task 1 產生），之後不得再變。`UPDATE_GOLDEN` 只在 Task 1 Step 3 用一次。
3. **360 不得匯入或呼叫 `ImageUploader`。**
4. 新參數一律加在既有參數**最後**、預設 `None`。
5. 不新增套件、不改 `requirements.txt`、不改 `CLAUDE.md`。
6. 只 `git add` 計畫列出的檔案，不得 `git add -A` 或 `git add .`。
7. 不 push、不 merge、不刪分支、不連正式環境、不讀 `.env`、不啟動 Docker、不用 `commit --amend`／`rebase`／`reset`。
8. 暫存輸出放 `D:\MyProject\GeovisioUpdate\output\handoff\pano-config-A\`（已被 `.gitignore` 忽略）。檔案一律 LF；程式碼註解用繁體中文。

## 驗證（每個 commit 後都要通過）

| # | 指令 | 預期 |
|---|---|---|
| 1 | `python -m pytest tests/test_pano_golden.py -q` | Task 1 之後 `2 passed` |
| 2 | `python -m pytest tests/test_flat_golden.py tests/test_flat_config_injection.py tests/test_app_config.py -q` | 全過（平面路徑不受影響） |
| 3 | `python -m pytest tests -q` | 只有 4 個基準失敗（`test_semantics_scope_flags` 1 個、`test_standard_upload_and_backfill` 3 個），其餘全過 |
| 4 | `python -m pytest tests -q -k "pano or verify"` | 0 failed |
| 5 | `git diff --stat refactor/flat-config -- tests/golden` | 只有 `pano_upload.json` 一個新增檔 |

出現其他失敗就停下來，報告列出失敗測試名稱與訊息。

## Commit 規範

三個 commit（Task 1、2、3），訊息用計畫指定的。格式 `<type>(<scope>): <繁體中文描述>`，首行 ≤ 50 字元。**不要加 `Co-Authored-By` 行。**

## 完成後請回報

把報告寫到 **`D:\MyProject\GeovisioUpdate\output\handoff\pano-config-A\report.md`**，依序寫：

1. 每個 commit 的 hash 與標題。
2. 改了哪些檔案、各增減幾行（`git diff --stat`）。
3. 每道驗證的指令與實際結果（數字）。
4. Task 1 Step 4 黃金檔核對表的逐項結果。
5. `guards.py`、`backfill.py`、`uploader.py`、`verify_pano_sequence.py` 各自最後一次 `grep -n "Settings"` 的完整輸出，並說明每個剩餘行為何允許。
6. 與計畫不同之處，或你停下來的原因（沒有就寫「無」）。

寫完報告後**停止**。不要執行 `hc send`，也不要做報告以外的事。
