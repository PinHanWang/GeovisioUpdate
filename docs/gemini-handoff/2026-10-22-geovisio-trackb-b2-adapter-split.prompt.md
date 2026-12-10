你是這個 Python 專案（GeovisioUpdate：GeoVisio 街景影像批次上傳與屬性回填系統，全非同步 `asyncio + aiohttp + asyncpg`）的工程師。

請完整讀取並嚴格依照這份任務清單執行：
`docs/gemini-handoff/2026-10-22-geovisio-trackb-b2-adapter-split.md`

這是「需求 2：拆成統一上傳與交工額外邏輯」的收尾。Adapter 的結構已經建立，但文件開頭的事實表列出了尚未完成的缺口：管線沒有使用 `build_date_sequence_batches`、仍直接讀交工的 DataFrame 欄位；`StandardImageRecord.from_row` 認得交工欄位名稱；`StandardSchemaAdapter` 沒有實作。

執行規則：

1. 在獨立的 git worktree 工作：`D:\MyProject\GeovisioUpdate-b2`，分支 `upgrade/geovisio-2.15-b2-adapter`。Python 用 `D:\MyProject\GeovisioUpdate\.venv\Scripts\python.exe`，在 worktree 目錄下執行。
2. **這份工作不需要連任何伺服器。** 不得連線 `192.168.61.x` 的任何 API、資料庫或 Docker；單元測試一律用 mock；不要建立或修改 `.env`。
3. 依序做 Task 1 → 8，不要跳過、不要合併。
4. **有兩個 🚦 Gate 要停下來等我回覆：** Task 1 稽核完成後（等我回覆「可以開始重構」）、Task 5 設計提案完成後（等我回覆「設計確認」）。**Task 5 先不要寫程式，只提設計。**
5. **行為保持不變是硬性要求。** Task 2 先建立黃金測試，把現行輸出固定下來；Task 3、4 重構之後，黃金測試必須原樣通過、輸出逐筆相同。既有測試要原樣通過，不要為了讓測試過而改舊測試。
6. 稽核要分類：S 標準（保留）、T 交工專屬（移入 `TmsLegacyCsvAdapter`）、G 通用但命名帶交工色彩（保留）。`keyname` 是標準欄位名，可以保留，不要為了去掉「KeyName 字樣」而改名。
7. 每個 Task 開始前，先讀檔確認你要改的檔案「目前實際內容」，用函式／類別名稱搜尋定位，不要用行號。
8. 改任何 symbol 前，有 GitNexus 就先跑 `impact`，並把結果寫進 commit 說明；沒有就 grep 全部呼叫端並列出。impact 為 HIGH／CRITICAL 時，先回報再改。
9. `StandardSchemaAdapter` 不得沿用機車／汽車的交工分割閾值，不得引用任何交工欄位名稱。
10. 新測試沿用 `unittest.IsolatedAsyncioTestCase` 風格，不新增 `asyncio_mode` 或 pytest 設定檔。ruff 只確保你新增的程式碼不增加錯誤。
11. 每個 Task 完成後跑 `pytest -q`，用文件指定的 commit message 建立獨立 commit，commit 前先讀 `~/.gitmessage`。
12. 如果任何一步和文件描述不符，停下來回報差異，不要自己亂猜著改。不要額外加功能或做範圍以外的修改。
13. **絕不 push、絕不 merge 到 `main`。**

全部做完後，請依照文件最後「完成後請回報」的格式給我總結，特別是黃金測試在重構前後是否原樣通過、管線內是否還有交工欄位名稱的 grep 結果。
