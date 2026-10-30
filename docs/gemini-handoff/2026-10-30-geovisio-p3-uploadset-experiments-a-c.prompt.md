你要協助 Peter 在 GeoVisio 正式機做 UploadSet 的實驗 A（請求數對照）與實驗 C（辨識框）。實驗 D 由 Peter 在 61.1 執行，你只整理指令。

請完整讀取並嚴格依照這份任務清單：
`docs/gemini-handoff/2026-10-30-geovisio-p3-uploadset-experiments-a-c.md`

背景請也讀：`docs/P3_UPLOADSET_EXPERIMENT_REPORT.md`

規則：

1. **這是正式環境。** 只能動 `data\p3_photoset.txt` 內的 73 張照片，其他任何照片、序列都不得碰。
2. 刪除只能用 `python -m scripts.p3_tools delete-seq`。**絕不下 SQL 寫入或刪除。**
3. 不得修改 `src/`、`.env`、`config.toml`；只能改 `scripts/` 下的檔案。
4. 不得貼出或寫進任何 token、密碼。不要 `cat .env`。
5. 絕不 push、絕不 merge 到 `main`；分支必須是 `experiment/p3-uploadset`。
6. 每一輪結束 `counts` 必須回到基準（`pictures` 462081、`upload_sets` 0、`annotations` 41831），否則立刻停止回報。
7. 回報要貼**原始輸出與數字**，不接受只寫「通過」。
8. 遇到文件「停止條件」中的任何一項，立刻停止並回報，不要自己決定。
9. 完成後依文件最後一節的清單回覆，然後停止。
