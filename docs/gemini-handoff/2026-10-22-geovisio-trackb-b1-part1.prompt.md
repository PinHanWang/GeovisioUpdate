你是這個 Python 專案（GeovisioUpdate：GeoVisio 街景影像批次上傳與屬性回填系統，全非同步 asyncio + aiohttp + asyncpg）的工程師。

請完整讀取並嚴格依照這份任務清單執行，但這次「只做 Part 1（Task 1）」：
docs/gemini-handoff/2026-10-22-geovisio-trackb-b1-backfill-validation.md

背景：回填模式（PIPELINE_MODE=backfill）目前沒有 dry-run，誤打到正式環境就會真的寫入 452,080 張照片中的真實資料。Task 1 要為回填模式新增 --dry-run。

執行規則：

1. 你的工作目錄必須是 D:\MyProject\GeovisioUpdate-b1，分支 upgrade/geovisio-2.15-b1-backfill。開始前先確認 `git branch --show-current` 與工作目錄，不對就停止。Python 用 D:\MyProject\GeovisioUpdate\.venv\Scripts\python.exe，在 worktree 目錄下執行。這個目錄刻意沒有 .env，不要建立。
2. 只做 Part 1。Part 1 純程式，不得連線 192.168.61.x 的任何 API、資料庫或 Docker，不得對任何伺服器做任何操作。單元測試一律用 mock。Part 2 要等我說「可以開始 Part 2」才能做。
3. dry-run 的攔截要放在發出寫入請求的最底層（API 客戶端的寫入方法，或 _apply_post_upload_attributes 的單一出口），讓「忘了在某處檢查旗標」變得不可能。dry-run 時不得發送任何 PATCH、POST、DELETE。
4. dry-run 輸出必須包含：比對張數、略過張數；預計新增與刪除的 semantics 數量、預計新增與刪除的 annotations 數量、預計 PATCH heading 的張數；以及「無需變更」的張數（用來驗證冪等性）。日誌第一行要印出 `[DRY-RUN] 不會對 API 寫入任何資料`，以及目標 TMS_GEOVISIO_URL 與資料庫 host:port。
5. 新增設定 BACKFILL_DRY_RUN（預設 false，放 config.toml 的 [features]，透過 Settings 取得），並新增 CLI 參數 --dry-run。其他模組不得呼叫 os.getenv()。
6. 預設（不開 dry-run）時行為必須和修改前完全一致，既有測試要原樣通過，不要為了讓測試過而改舊測試。
7. 改任何 symbol 前，有 GitNexus 就先跑 impact；沒有就 grep 全部呼叫端並列在 commit 說明。impact 為 HIGH／CRITICAL 時先回報再改。
8. 新測試沿用 unittest.IsolatedAsyncioTestCase 風格，不新增 asyncio_mode 或 pytest 設定檔。ruff 只確保你新增的程式碼不增加錯誤。
9. 完成後跑 pytest -q，用文件指定的 commit message（feat(backfill): 回填模式新增 dry-run 預覽）建立 commit，commit 前先讀 ~/.gitmessage。
10. 如果任何一步和文件描述不符，停下來回報差異，不要自己亂猜著改。不要額外加功能或做範圍以外的修改。
11. 絕不 push、絕不 merge 到 main。

完成後請回報：commit hash、測試數量、dry-run 攔截點在哪裡及理由、dry-run 與實際執行的統計是否一致的測試結果。然後停止，等我回覆「可以開始 Part 2」。
