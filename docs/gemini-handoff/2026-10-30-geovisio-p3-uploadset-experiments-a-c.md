# P3 UploadSet 實驗 A／C：請求數對照與辨識框（交付 Gemini 執行）

**專案：** GeovisioUpdate　**日期：** 2026-10-30　**風險：高**（對**正式機** `192.168.61.1:3000` 做限量寫入與刪除）

## 背景

P3 要把上傳改成 UploadSet 一階段上傳。Claude 已在正式機用 9 張照片驗證：序列與標題可控、`heading` 與現有結果一致、中斷續傳可行。細節看 `docs/P3_UPLOADSET_EXPERIMENT_REPORT.md`。

還沒驗證、這份文件要做的：

| 實驗 | 問題 | 通過條件 |
|---|---|---|
| **A** | UploadSet 比 legacy 少多少請求、快多少？ | **請求數降 50% 以上**（Peter 已同意此門檻）。時間僅供參考 |
| **C** | UploadSet 能帶辨識框嗎？格式和現有資料一樣嗎？ | 伺服器接受、`annotations` 表多 1 筆、格式與既有資料一致 |
| **D** | 刪除序列後，磁碟上的圖檔是否一併清除？ | 由 **Peter 在 61.1 執行**，Gemini 只整理指令 |

## 角色分工

| 誰 | 做什麼 |
|---|---|
| **Gemini** | 在開發機（`D:\MyProject\GeovisioUpdate`）執行腳本、貼回**原始輸出**、整理回報 |
| **Peter** | 實驗 D 在 61.1 執行；實驗中遇到停止條件時裁決 |
| **Claude** | Gemini 完成後，用獨立的唯讀查詢再對帳一次 |

## 全域限制（違反任何一條就停止並回報）

> [!CAUTION]
> 這是**正式環境**。出錯的是真實資料。

1. **只能動實驗照片組**：`data\p3_photoset.txt` 內的 **73 張**（序列 `2c36c11c-a32f-4201-b8e4-a54e15b340a6`，2026-07-21，序列編號 87）。其他任何照片、序列都不得碰。
2. **刪除只能用 `python -m scripts.p3_tools delete-seq <序列ID>`**（走 API，且有防呆：序列內有非實驗照片就拒絕）。**絕不下 SQL 寫入或刪除**（`DELETE`／`UPDATE`／`INSERT`／`DROP`／`TRUNCATE`／`pg_restore` 都不行）。資料庫只能用 `scripts/p3_tools.py` 的唯讀指令。
3. **不得**修改 `src/`、`.env`、`config.toml`。只能新增或修改 `scripts/` 下的檔案。
4. **不得**貼出或寫進任何 token、密碼、`FLASK_SECRET_KEY`。`GEOVISIO_API_TOKEN` 已在 `.env`，腳本會自己讀，**不要 `cat .env`**。
5. 分支必須是 `experiment/p3-uploadset`。**絕不 push、絕不 merge 到 `main`。**
6. 並發維持 1（腳本已是循序上傳）。**不要**同時跑兩個實驗腳本。
7. 61.1 同機有同事在用其他服務：**不要**持續輪詢 `docker stats`，不要對主機做額外負載。
8. 每一輪結束，`counts` 必須回到基準，否則**停止**：

| 表 | 基準 |
|---|---|
| `pictures` | **462081** |
| `upload_sets` | **0** |
| `annotations` | **41831** |
| `sequences` | 會增加（每次刪除留一筆軟刪除紀錄），不算異常 |

9. **回報要貼原始輸出與數字**，不接受只寫「通過」。過去 Gemini 曾只用 HTTP 狀態碼就回報「前端正常」，這次不接受。
10. 指令一律用 PowerShell。先執行：`$env:PYTHONIOENCODING = "utf-8"`；Python 用 `.venv\Scripts\python.exe`。

## 工具說明

> 測試狀況：`counts`、`find-seq`、`backup`、`verify`、`delete-seq` 的防呆、`set-photoset` 已用正式庫唯讀實測。`p3_count_legacy` 的請求攔截已實測，但完整還原流程只用 9 張跑過。**`run --backup`（73 張）與 `--count 73` 尚未實際寫入過**，第一輪出問題屬於預期內，照停止條件回報即可。

| 指令 | 作用 |
|---|---|
| `python -m scripts.p3_tools counts` | 唯讀：四個表的筆數 |
| `python -m scripts.p3_tools find-seq` | 唯讀：實驗照片所在的序列 |
| `python -m scripts.p3_tools backup <序列ID>` | 唯讀：備份序列與附屬表到 `data\p3_backup_seq_<前8碼>.json` |
| `python -m scripts.p3_tools delete-seq <序列ID>` | API 刪除序列（有防呆） |
| `python -m scripts.p3_tools verify <備份檔>` | 唯讀：比對 `heading`、semantics、辨識框、可見度 |
| `python -m scripts.p3_uploadset_experiment run --count 73 --backup <備份檔>` | 建 UploadSet、上傳、complete、輪詢；語意從備份帶入 |
| `python -m scripts.p3_uploadset_experiment cleanup` | 刪除本實驗建立的 UploadSet（序列與照片一併移除） |
| `python -m scripts.p3_count_legacy` | 包裝 legacy 流程並統計 HTTP 請求數與時間；**同時是還原動作** |

## 共用流程（每一輪都照這個做）

| 步驟 | 指令／動作 | 預期 |
|---|---|---|
| R0 | `counts`、`find-seq` | 基準數字；找到 1 個序列、73 張 |
| R1 | `backup 2c36c11c-a32f-4201-b8e4-a54e15b340a6` | 備份檔 `data\p3_backup_seq_2c36c11c.json` 已存在 |
| R2 | `delete-seq 2c36c11c-a32f-4201-b8e4-a54e15b340a6`，等 10 秒，`counts` | `pictures` 減 73 |
| R3 | 該輪的實驗（見下） | — |
| R4 | `python -m scripts.p3_uploadset_experiment cleanup`，刪除 `data\p3_experiment_state.json`，等 10 秒，`counts` | `upload_sets` 為 0，`pictures` 回到 462081−73 |
| R5 | **還原**：見下方「還原指令」 | 73 張重新上傳，無失敗記錄 |
| R6 | `verify data\p3_backup_seq_2c36c11c.json`，`counts` | 全部 True／相同；`pictures` 回到 462081 |

**還原指令**（保留原序列編號 87，所以用完整 CSV 加日期限定，不要用子集 CSV）：

```powershell
$env:SPECIFIED_DATES = "2026-07-21"
.\.venv\Scripts\python.exe -u -m scripts.p3_count_legacy
Remove-Item Env:SPECIFIED_DATES
```

> 還原後新序列的 ID 會和原本不同，這是正常的（舊的留有軟刪除紀錄）。`verify` 靠檔名比對，不靠 ID。
> 若還原後 `sequence_id` semantics 不是 `87`，**停止並回報**，不要自己修。

## 實驗 A：請求數與時間對照

**做 2 輪**（第 1 輪可能受快取影響，兩輪都記錄）。每一輪：

1. R0、R1、R2。
2. **UploadSet 版**（R3）：
   ```powershell
   $t = Measure-Command { .\.venv\Scripts\python.exe -u -m scripts.p3_uploadset_experiment run --count 73 --backup data\p3_backup_seq_2c36c11c.json }
   "總秒數: $($t.TotalSeconds)"
   ```
   記錄腳本最後印出的 `請求次數`（含輪詢）。再做一次**不含輪詢**的合計（`GET upload_sets/{id}` 不算）。
3. 趁 UploadSet 還在，執行 `verify data\p3_backup_seq_2c36c11c.json`，記錄結果：UploadSet 版建出的序列與照片，語意是否和原資料相同（`keyname`、`speed`、5 項序列 semantics）。`heading` 預期相同。
4. R4（刪除 UploadSet）。
5. **legacy 版**＝R5 的還原指令。記錄 `p3_count_legacy` 印出的統計（每種請求的次數、合計、總時間）。
6. R6。

**回報表（每輪一列）：**

| 輪 | UploadSet 請求（含輪詢） | UploadSet 請求（不含輪詢） | legacy 請求 | 降幅 | UploadSet 秒數 | legacy 秒數 | `verify` 全 True？ |
|---|---|---|---|---|---|---|---|

降幅＝（legacy 請求 − UploadSet 請求）÷ legacy 請求。**以「不含輪詢」和「含輪詢」兩個數字都回報，通過與否以「含輪詢」為準。**

## 實驗 C：UploadSet 帶辨識框

目的：確認 files 端點的 `annotations` 欄位能用，且格式與現有辨識框一致。

1. 先讀三處，**不要憑記憶寫**：
   - `docs/api-specs/geovisio-2.16.0-specs.json` 的 `GeoVisioAddToUploadSet.annotations`（欄位說明）。
   - `src/models/schema.py` 的 `StandardAnnotation.to_api_payload`（現行格式）。
   - 唯讀查詢既有辨識框的樣子（`annotations` 表任選 3 筆，用 `scripts/p3_tools.py` 同樣的唯讀連線方式；**只能 `SELECT`**）。
2. 在 `scripts/p3_uploadset_experiment.py` 的 `run` 加 `--with-annotation`：只對**第一張**照片多帶 1 個合成辨識框，其餘照片不帶。沿用 `to_api_payload` 的格式與 multipart 寫法。其他邏輯不要動。
3. 做 1 輪：R0、R1、R2，然後 `run --count 73 --backup ... --with-annotation`，**在 R4 之前**唯讀查詢：
   - 該照片的 `annotations` 筆數是否為 1。
   - 這筆的 `shape`、`semantics` 格式是否和步驟 1 的既有資料一致（貼出兩邊各一筆）。
   - UploadSet 的 `items_status` 是否沒有 `rejected`／`broken`。
4. R4、R5、R6。**`counts` 的 `annotations` 必須回到 41831。**

**回報：** 伺服器回應狀態、新增的那一筆 `annotations` 原始內容、既有資料的對照樣本、格式是否一致（逐欄說明）。

## 實驗 D：磁碟圖檔是否清除（Peter 在 61.1 執行）

Gemini **不在 61.1 上**，只整理精確指令、解讀 Peter 貼回的輸出。**純唯讀，不新增任何寫入。**

被刪除的 9 張舊照片（序列 `e8304342-bd00-48d2-b5dd-d4f2ef2f8be6`）的 ID 在 `data\p3_backup_seq_e8304342.json` 的 `pictures[].id`，它們在 2026-10-30 已經用 API 刪除。

1. 從該備份檔取出 9 個照片 ID。
2. 查 `api-gunicorn` 容器的圖檔儲存位置（先看環境變數或 compose 設定，**不要猜路徑**；GeoVisio 以照片 ID 分層存放）。
3. 在容器內唯讀搜尋這 9 個 ID（`find`／`ls`），回報**還存在幾個檔案**。
4. 另外取 1 個**仍存在**的照片 ID（例如目前 73 張之一）當對照，確認搜尋方法本身有效。

通過條件：9 個已刪除 ID 找不到檔案，且對照 ID 找得到。若已刪除的 ID 仍有檔案，**照實回報檔案數與路徑，不要自行刪除**。

## 停止條件（出現任何一項，立刻停止並回報，不要自己決定）

1. `counts` 回不到基準。
2. `delete-seq` 被防呆拒絕。
3. `verify` 有任何一項不是 True／相同。
4. 還原後 `sequence_id` 不是 87，或張數不是 73。
5. 任何指令出現 401／403／500 或 `Server disconnected` 連續 3 次（已知約 0.2% 會斷線，單次可重跑）。
6. 任何你不確定會不會寫到實驗照片組以外資料的指令。

## 完成後請回報

1. 實驗 A 的回報表（含兩輪原始輸出）與是否達到「降 50%」。
2. 實驗 C 的結果與格式對照。
3. 實驗 D 的結果（等 Peter 貼回後整理）。
4. 每一輪最終的 `counts` 原始輸出。
5. 你修改了哪些檔案（只應有 `scripts/p3_uploadset_experiment.py`），每個 commit 的 hash 與首行。
6. 任何和文件不符、你停下來沒處理的地方。

**回報後停止。**
