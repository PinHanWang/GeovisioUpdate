# Gemini 交接文件總覽（GeoVisio 升級專案）

> 最後更新：2026-12-09。這份是一頁式地圖，用來避免搞混。詳細內容看各階段的文件。

## 三個根本需求，對應哪些工作

| 你的需求 | 白話名稱 | 對應的工作 |
|---|---|---|
| 1. 升級到最新官方版（2.16.0），上傳邏輯翻新 | **升級主線** | P1b → P2 → P3 |
| 2. 拆成「統一上傳」與「交工額外邏輯」 | **拆分** | B2 |
| 3. 更新既有資料的照片欄位 | **回填** | B1 |

## 名稱對照

| 代號 | 白話 | 在哪裡做 | 碰什麼 |
|---|---|---|---|
| P0 | 預檢 | 已完成 | 唯讀 |
| P1 | 修舊 bug | 已完成 | 程式 |
| **P1b** | **測試環境升級演練** | 61.1 的隔離測試環境 | 測試環境 |
| **P2** | **正式機升級** | 61.1 的正式環境 | 正式環境，高風險 |
| **P3** | **上傳邏輯翻新（用 2.16.0 的新 API）** | 程式 | 測試環境 |
| P4 | 文件同步 | 文件 | 無 |
| **B2** | **拆分：統一上傳 vs 交工邏輯** | `GeovisioUpdate-b2` | 純程式，不連伺服器 |
| **B1** | **回填：既有照片補屬性** | `GeovisioUpdate-b1` | Part 1 純程式；Part 2 打測試環境 |

## 目前進度

| 工作 | 狀態 | 在等誰 |
|---|---|---|
| P1b 第一階段 | ✅ 完成：遷移 89 秒、回滾 24 秒、前端基本檢查通過 | — |
| P1b 第二階段 | 📄 **交接文件已備（2026-10-27）**：新資料已到位，Claude 已在 2.9.0 完成基準上傳（3,115 張、168 個序列）。待 Gemini／Peter 在主機執行：快照 → 還原 → 升級 2.16.0 → 驗證 → **交給 Claude 做同一份 CSV 的對照** → 回滾。文件：`2026-10-27-geovisio-2-16-p1b-phase2-upgrade-rehearsal.md` | **Peter**：回覆 Gate A（可以覆蓋測試庫）|
| P2 正式機升級＋上傳 | 📄 **交接文件已備（2026-10-27）**：P1b 演練無阻擋性問題；Peter 決定升級 2.16.0 並從開發電腦上傳新資料到正式環境。文件：`2026-10-27-geovisio-2-16-p2-prod-upgrade-and-upload.md`（引用 2026-10-22 的 P2 作為升級程序） | **Peter**：Gate 0（維護視窗等）；Gate B0（`PROJECT_NAME`、資料範圍、車種）|
| P3 上傳邏輯翻新 | 📄 **限縮版交接文件已備（2026-10-30）**：小實驗 A／B／C／D 全部完成（見 `docs/reports/UploadSet正式機實驗報告.md`）：請求數降約 75%、時間僅縮短 14%～38%、續傳可行、刪除序列會清磁碟檔。文件：`2026-10-30-geovisio-p3-uploadset-implementation.md`（取代 `2026-10-22-...-p3-...md`，後者已標註作廢）。範圍限縮：不做姿態角、回填直達路由、`/api/jobs/stats`、DuplicateChecker 擴充 | **Gemini**：依文件實作（分支 `feature/p3-uploadset`）；Task 6 需 **Peter** 明確同意 |
| B2 拆分 | ✅ 完成並**已合併進 `upgrade/geovisio-2.15`**（含啟動失敗的修正 `a7dbeeb`）| — |
| B1 回填 Part 1 | ✅ 完成（dry-run、照片上傳防護、限制僅回填模式），**已同步主線**，32 個測試通過 | — |
| B1 回填 Part 2 | ⏸ 未開始 | **你**：準備兩組已上傳過的 CSV（小：≤30 張含一張多辨識框；中型：500~1,000 張）並說明 CAR 或 MOTORCYCLE，再說「可以開始 Part 2」|
| 360 影像第一批（P0～P2） | 📄 **交接文件已備（2026-12-09）**：骨架與設定、insv 內嵌 GPS 讀取、從 Studio 匯出的 mp4 抽前 60 張；本批不上傳。依據 `docs/plans/360影像上傳與影片前處理規劃.md`。文件：`2026-12-09-360-pano-batch1-p0-p2.md` | **Gemini**：依文件實作（分支 `feature/360-pano-upload`）；完成後由 Claude 審查，通過才開第二批 |
| 360 影像第二批（P3～P4） | ✅ **完成並審查通過（2026-12-09，最後 commit `02bbe54`）**：做 GPS 內插與方位角、方向驗證素材、寫入 EXIF 與 XMP GPano、輸出標準 JSONL 與 360 範本；本批仍不上傳。文件：`2026-12-09-360-pano-batch2-p3-p4.md` | —（方向驗證 Claude 已看一組，Peter 可再看 `F:\pano_prep\geo\direction_check\`） |
| 360 影像第三批（P5） | ✅ **完成並審查通過（2026-12-09，最後 commit `cc4274e`）**：`src/pano/` 獨立 360 上傳程式與防呆護欄（禁用埠、標題前綴、張數上限、確認目標、dry-run 不連線）；**只寫程式與 mock 測試，不做真實上傳**。文件：`2026-12-09-360-pano-batch3-p5.md` | — |
| 360 影像第四批 | ✅ **Task 0～6 完成並審查通過（2026-12-09，最後 commit `da9c65b`）**：`extract.py` 指定影格模式、跳過靜止影格、辨識結果（detections.jsonl）轉標準 JSONL 的 annotations、產生 57 格測試資料集、`src/pano` 寫入辨識框；**仍不做真實上傳**。文件：`2026-12-09-360-pano-batch4-annotations.md` | —（P6b 辨識框寫入驗證由 **Peter 與 Claude** 執行，需 Peter 先同意） |
| 360 影像第五批 | ✅ **Task 0～6 完成並審查通過（2026-12-10，最後程式 commit `c25e3fc`）**：辨識框冪等寫入、後補模式 `--mode annotate/heading/visibility`、受保護序列與註冊表、新序列預設隱藏、長時間執行保護與單次上限 100、方位角分數格式覆寫與序列結束唯讀驗證、必留影格；整段資料已在本機準備好並凍結（1276 張，`F:\pano_prep\full\`，SHA-256 見 `F:\pano_prep\full_freeze\`）。文件：`2026-12-09-360-pano-batch5-resume-backfill-p7prep.md` | —（P7 整段真實上傳由 **Peter 與 road-inspection-app 的 Claude** 執行，需 Peter 授權與親自修改護欄） |
| 360 影像第六批 | ✅ **Task 0～2 完成並審查通過（2026-12-10，最後 commit `177e142`）**：P7 第 1 批發現的兩個修正：隱藏確認改以 `geovisio:visibility == "owner-only"` 判斷、重跑時重用註冊表內已建立的序列；仍不做真實上傳。文件：`2026-12-10-360-pano-batch6-p7-fixes.md` | —（整段上傳 P7 由 **Peter 與 road-inspection-app 的 Claude** 重新執行） |
| 360 影像第七批 | ✅ **完成並審查通過（2026-12-10，commit `ee63485`）**：P7 發現約 1% 照片以檔案物件串流送出必失敗（`WinError 64`），改為從記憶體 bytes 送出；只改 `_post_picture_once`；仍不做真實上傳。文件：`2026-12-10-360-pano-batch7-upload-body-from-memory.md` | —（補傳由 **road-inspection-app 的 Claude** 執行） |
| 360 影像第八批 | ✅ **完成並審查通過（2026-12-10，commit `f5aeff4`）**：P7 發現每種傳送方式約 1～2% 的照片會被連線中斷且失敗照片互不相同；連線層錯誤時重試在記憶體 bytes 與檔案串流之間輪流；只改 `_post_picture_once` 與重試迴圈；仍不做真實上傳。文件：`2026-12-10-360-pano-batch8-upload-method-fallback.md` | —（補傳由 **road-inspection-app 的 Claude** 執行） |
| 360 影像第九批 | ✅ **完成並審查通過（2026-12-10，commit `b070b2e`）**：Peter 親自確認後，`allowed_ports` 預設改 `[3000]`、`blocked_ports` 改 `[5000, 5001, 5446]`、`hide_new_sequences` 改 `false`；其餘護欄與受保護清單不動；測試 346 通過、4 個既有失敗不變。已併入 main（`760c497`），本機標籤 `V2.17.0`，未 push。文件：`2026-12-10-360-pano-batch9-production-defaults.md` | — |

## 執行順序（一條線）

```
升級主線：P1b 第二階段 ──► 決定 Go/No-Go ──► P2 正式機升級 ──► P3 翻新 ──► P4 文件
                 ▲
              新資料
拆分：B2 ──► 合併回 upgrade/geovisio-2.15 ──► （解除 P3 的等待）
回填：B1 Part 1 修補 ──► （等升級後用 2.16.0 直達路由再實跑，Part 2 可略過 2.9.0 基準）
```

## 分支與資料夾

| 資料夾 | 分支 | 用途 |
|---|---|---|
| `D:\MyProject\GeovisioUpdate` | `upgrade/geovisio-2.15` | 主目錄：文件、P1b、P2、P3 |
| `D:\MyProject\GeovisioUpdate-b1` | `upgrade/geovisio-2.15-b1-backfill` | B1，刻意沒有 `.env` |
| `D:\MyProject\GeovisioUpdate-b2` | `upgrade/geovisio-2.15-b2-adapter` | B2，刻意沒有 `.env` |
| `D:\MyProject\GeovisioUpdate` | `feature/360-pano-upload`（從 `main` 開出） | 360 影像前處理與上傳，第一至三批已完成，第一至六批已完成，P7 重新執行中 |

啟動 Gemini 前先 `cd` 到對應資料夾。

## 鐵則

- 絕不 push、絕不 merge 到 `main`（GeovisioUpdate）或 `master`（MaasPanoramax）。
- 對正式環境（`:3000`／`:5000`／`:5001`／`:5446`）只做唯讀。寫入只打測試環境（`:13000`／`:15000`／`:15446`）。
- 目標版本 2.16.0，備案 2.15.1。compose 映像標籤一律鎖定，不用 `latest`。
- 前端驗證必須由人用瀏覽器看，靜態檔案回 200 不等於可用。
- 回滾：強制刪除並重建資料庫再還原。禁止 `pg_restore --clean`。
- **每個 Task 結束前，除了 `pytest -q`，一定要跑冒煙測試：** `python -m src.main --help` 與 `python -m src.config.settings`。測試全綠不代表程式能啟動：B2 的 Task 6 曾在 `main.py` 留下 `keyword argument repeated: default` 的語法錯誤，程式根本啟動不了，但 25 個測試全過，因為沒有任何測試載入 `main.py`。合併 B1 後才被它的 CLI 測試抓到。
