# src/tools/

獨立執行的工具程式，不整合到主上傳流程中。重複影像的兩個工具直接連 PostgreSQL；回填相關的兩個工具連線強制唯讀；360 驗證工具只用 GeoVisio API（只發 GET），不連資料庫。

`check_duplicates` 與 `delete_all_duplicates` 都用 `Settings.DATABASE_URL` 當 `--db-url` 的預設值（可用 `--db-url` 覆蓋，方便臨時對接不同資料庫）。

## 檔案

### `check_duplicates.py`

檢查資料庫內的重複影像（KeyName 重複、MD5 重複、KeyName 相同但 MD5 不同的異常情況），輸出 CSV 報告。

```bash
python -m src.tools.check_duplicates                                    # 完整檢查並產生報告
python -m src.tools.check_duplicates -f "20250829113426796_S9GLCPJ76.jpg"  # 查詢特定檔名
python -m src.tools.check_duplicates -o ./reports                       # 指定輸出目錄
```

輸出至 `output/duplicate_reports/`：`{timestamp}_keyname_duplicates.csv`、`{timestamp}_md5_duplicates.csv`、`{timestamp}_keyname_md5_mismatch.csv`。

> 注意：此檔案內有自己的 `DuplicateChecker` 類別，是直接下 SQL 查詢的獨立實作，跟 `src/optimization/duplicate_checker.py` 的 `DuplicateChecker`（上傳流程內的去重快取邏輯）是同名但不同的兩個類別，不要混淆。

### `delete_all_duplicates.py`

讀取 `check_duplicates.py` 產生的重複報告 CSV，刪除 CSV 中列出的所有 Collection（及其下所有影像）。**`--dry-run` 是刪除前務必先跑過一次的安全閥。**

```bash
python -m src.tools.delete_all_duplicates -i keyname_duplicates.csv --dry-run  # 預覽
python -m src.tools.delete_all_duplicates -i keyname_duplicates.csv            # 執行刪除（需輸入 YES 確認）
```

### `broken_marking_to_standard.py`

把破損標線辨識結果（匯出 JSON）轉成標準 JSONL，供回填辨識框使用。連線強制唯讀，資料庫位址必須用 `--database-url` 明確指定，**不會讀 `.env`**。欄位對應與參數見 `docs/reports/破損標線辨識框回填評估.md` 與根目錄 `README.md` 的「工具程式」。

```bash
python -m src.tools.broken_marking_to_standard --input <匯出檔>.json --output <輸出>.jsonl --database-url postgresql://gvs:密碼@主機:5446/geovisio
```

### `fill_missing_heading.py`

找出資料庫中 `heading` 為空的照片，用同序列相鄰照片的相機位置推算，輸出標準 JSONL 與備份清單（唯讀；算不出來的維持空值，不補 0）。寫入走回填模式，步驟見檔案開頭的說明。

```bash
python -m src.tools.fill_missing_heading --database-url postgresql://gvs:密碼@主機:5446/geovisio --output <輸出>.jsonl --backup <備份>.json
```

### `verify_pano_sequence.py`

360 上傳後，把伺服器上的序列與上傳用的標準 JSONL 逐張比對：張數、狀態、360 標記與尺寸、方位角、辨識框數、圖磚。**只發 GET，不寫任何資料，也不連資料庫。** 網址與 token 取自 `.env`。用法與判讀見 `docs/guides/360影像上傳操作手冊.md` 第四節 5。

```bash
python -m src.tools.verify_pano_sequence --collection-id <序列 ID> --jsonl <records.jsonl>
```
