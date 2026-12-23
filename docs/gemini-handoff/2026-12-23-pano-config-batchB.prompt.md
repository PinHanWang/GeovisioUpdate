# 批次 pano-config-B：360 入口注入 AppConfig、移除 IMAGE_BASE_PATH 覆寫、注入驗證

**專案：** GeovisioUpdate（`D:\MyProject\GeovisioUpdate`）。
**計畫（先讀完，特別是「全域限制」與批次 B 的 Task 4、Task 5）：** `D:\MyProject\GeovisioUpdate\docs\plans\2026-12-23-階段3-360路徑注入AppConfig實作計畫.md`。
**專案規則：** `D:\MyProject\GeovisioUpdate\CLAUDE.md`（先讀「360 全景影像規範」）。
**工作分支：** `refactor/pano-config`（調度者已建好並切換，不要再開或切換分支）。批次 A 已完成並審核：`guards.py`、`backfill.py`、`uploader.py`、`verify_pano_sequence.py` 都已有選用的 `config` 參數，`tests/pano_golden_support.py` 與 `tests/golden/pano_upload.json` 已存在。
**實作者啟動方式：** yolo（auto + 跳過授權）。風險控制：不碰資料庫與容器、不讀 `.env`、不連任何網路（測試全 mock）、只改計畫列出的檔案、在功能分支內作業。
**這是 360 上傳路徑，風險高。** 護欄語意一個字都不能變。要變更任何護欄或預設值，**停下來問**。
**本批範圍：** 計畫的「批次 B」：Task 4、Task 5。這是階段 3 的最後一批。

## 第 0 步（先做）

```powershell
Set-Location D:\MyProject\GeovisioUpdate
git branch --show-current
git status --short
git log --oneline -4
```

分支不是 `refactor/pano-config`、工作目錄不乾淨，或 commit 不含 `refactor(pano): 360 上傳器可注入 AppConfig`，就**停下來**，在報告寫明原因，不要動手。所有路徑用絕對路徑。每個終端機工作階段先設 `$env:PYTHONIOENCODING = "utf-8"`。測試一律用 `D:\MyProject\GeovisioUpdate\.venv\Scripts\python.exe -m pytest ...`。

## 只做這些事

1. **Task 4：** `src/pano/__main__.py`，Step 1～4。
   - Step 1 的 `_load_batches_with_images_dir` 程式碼計畫已附，照抄；**保留原函式的回傳值與例外行為**，只移除對 `Settings.IMAGE_BASE_PATH` 的讀寫。
   - Step 2 的對照表逐項改；`main(argv=None, config=None)`；`config` 一路傳給 `_run_live_upload`、`_run_live_backfill`、`_load_batches_with_images_dir`、`guards` 與 `uploader` 的函式。
   - **`GeoVisioAPIClient` 只在注入設定時才傳 `config=`**（批次 A 的 `create_pano_api_client` 已處理；不要繞過它直接建構）。
   - 若既有測試因為 `StandardSchemaAdapter` 被 mock 且斷言呼叫引數（現在多了 `config=`）而失敗，只調整該斷言的預期，並在報告列出測試名稱與改動。
2. **Task 5：** Step 1～3。四個注入測試的程式碼計畫已附，照抄。第一個測試失敗代表某處仍讀 `Settings`：用 `grep -rn "Settings" src/pano` 找出補上，**不要改測試**。
3. 所有 `Settings.X` 的對應關係，一律查 `D:\MyProject\GeovisioUpdate\src\config\app_config.py` 的 `SETTINGS_MAP`。
4. 遇到計畫沒涵蓋的情況，**停下來寫進報告**，不要自行設計。

## 明確不做

1. **不改** `src/video/*`、`src/main.py`、`src/config/settings.py`、平面路徑已改完的檔案、批次 A 已改完的 `src/pano` 檔案（除非 `__main__.py` 的改動確實需要，需在報告說明）、`src/tools/check_duplicates.py`、`src/tools/delete_all_duplicates.py`。
2. **不改既有測試的意圖**，也不更新任何黃金檔（`tests/golden/` 下全部檔案不得有變動，`UPDATE_GOLDEN` 禁用）。
3. **360 不得匯入或呼叫 `ImageUploader`。**
4. 新參數一律加在既有參數**最後**、預設 `None`。
5. 不新增套件、不改 `requirements.txt`、不改 `CLAUDE.md`。
6. 只 `git add` 計畫列出的檔案，不得 `git add -A` 或 `git add .`。
7. 不 push、不 merge、不刪分支、不連正式環境、不讀 `.env`、不啟動 Docker、不用 `commit --amend`／`rebase`／`reset`。
8. 暫存輸出放 `D:\MyProject\GeovisioUpdate\output\handoff\pano-config-B\`（已被 `.gitignore` 忽略）。檔案一律 LF；程式碼註解用繁體中文。

## 驗證（每個 commit 後都要通過）

| # | 指令 | 預期 |
|---|---|---|
| 1 | `python -m pytest tests/test_pano_golden.py tests/test_pano_cli.py -q` | 全過 |
| 2 | `python -m pytest tests/test_pano_config_injection.py -q`（Task 5 後） | 全過（原有測試加上新增 4 個） |
| 3 | `python -m pytest tests -q` | Task 4 後：4 個基準失敗，443 通過；Task 5 後：4 個基準失敗，447 通過 |
| 4 | `python -m pytest tests -q -k "pano or verify"` | 0 failed |
| 5 | `git diff --stat c8ac9a1 -- tests/golden` | 只有 `pano_upload.json` 一個新增檔，且內容與批次 A 結束時相同 |

出現其他失敗就停下來，報告列出失敗測試名稱與訊息。

## Commit 規範

兩個 commit（Task 4、Task 5），訊息用計畫指定的。格式 `<type>(<scope>): <繁體中文描述>`，首行 ≤ 50 字元。**不要加 `Co-Authored-By` 行。**

## 完成後請回報

把報告寫到 **`D:\MyProject\GeovisioUpdate\output\handoff\pano-config-B\report.md`**，依序寫：

1. 每個 commit 的 hash 與標題。
2. 改了哪些檔案、各增減幾行（`git diff --stat`）。
3. 每道驗證的指令與實際結果（數字）。
4. `grep -n "Settings" src/pano/__main__.py` 的完整輸出，以及 Task 5 Step 2 第 4 項 `grep` 的完整輸出（逐行說明為何允許）。
5. `git diff --stat refactor/flat-config -- src` 的輸出。
6. 被調整斷言的既有測試（若有）。
7. 與計畫不同之處，或你停下來的原因（沒有就寫「無」）。

寫完報告後**停止**。不要執行 `hc send`，也不要做報告以外的事。
