# 360 影片前處理模組 (`src/video/`)

## 用途

將 Insta360 X4 拍攝的 `.insv` 與 Insta360 Studio 匯出的全景 `.mp4`，前處理為可供後續 360 上傳流程使用的軌跡資料、全景影格 JPG 與抽幀清單。

## 輸入

- **Studio 匯出全景影片（`.mp4`）**：整段匯出、2:1 等距長方全景（預設 `7680×3840`、`29.97 fps = 30000/1001`、方向鎖定關閉）。
- **原始影片（`.insv`）**：提供內嵌 GPS、起始時間（`creation_time`）與陀螺儀／加速度資訊。
- **外部軌跡（`.gpx`，選用）**：僅供與內嵌 GPS 比對，不參與計算。

## 輸出

所有輸出檔一律寫入 `Settings.VIDEO_PREP_OUTPUT_DIR`（F 槽，例如 `F:\pano_prep`），不得寫進專案資料夾或 D 槽：

- `track.csv`：由 `.insv` 讀取並以時間去重後的內嵌 GPS 軌跡。
- `track_report.md`：軌跡品質檢查報告（時間單調性、空洞、跳點、多檔銜接、選用 GPX 比對、陀螺儀統計）。
- `start_time.json`：影片 `creation_time` 與第一筆內嵌 GPS UTC 之差值紀錄。
- `frames/pano_{序號:06d}.jpg` 與 `frames/manifest.csv`：抽幀產出的全景影像與含影格時間／起點來源的清單。
- `geo/geo.csv`、`geo/geo_report.md` 與 `geo/direction_check/`：位置內插與前進方位角計算結果、航向比對報告與高速影格方向驗證裁切／縮圖。
- `pano_out/{keyname}.jpg` 與 `pano_out/records.jsonl`：寫入 UTC EXIF／GPS／方位角／XMP `GPano` 並通過讀回驗證之全景複本與標準公定格式 JSONL。

## 使用範例

### Task 2（P1）：從 `.insv` 讀取內嵌 GPS 與遙測品質報告

執行前請以臨時環境變數設定 `VIDEO_PREP_OUTPUT_DIR` 指向 F 槽資料夾（不要修改 `.env`，輸出不得寫進 repo 或 D 槽）：

```powershell
$env:VIDEO_PREP_OUTPUT_DIR = "F:\pano_prep"
.\.venv\Scripts\python.exe -m src.video.telemetry `
  --insv "H:\DCIM\Camera01\VID_20250527_105015_00_005.insv" `
  --insv "H:\DCIM\Camera01\VID_20250527_105015_00_006.insv" `
  --gpx "H:\DCIM\Camera01\20250527_105015_005_006.gpx" `
  --out $env:VIDEO_PREP_OUTPUT_DIR
```

參數說明：
- `--insv`：一或多個 `.insv` 檔案路徑（依時間順序提供，支援重複 `--insv`）。
- `--gpx`：選用的外部 `.gpx` 檔案，僅供與內嵌 GPS 比對，不參與計算。
- `--out`：輸出資料夾（省略時採用 `Settings.VIDEO_PREP_OUTPUT_DIR`）。
- `--timeout`：單檔 `exiftool` 執行逾時秒數（預設 `900` 秒 = 15 分鐘）。

### Task 3（P2）：從全景 `.mp4` 抽幀

需先完成 Task 2 產出 `start_time.json`，抽幀前會強制檢查解析度、影格率（`30000/1001`）、總長度與起始 timecode，任一不符即中止報錯：

```powershell
$env:VIDEO_PREP_OUTPUT_DIR = "F:\pano_prep"
.\.venv\Scripts\python.exe -m src.video.extract `
  --mp4 "H:\DCIM\Camera01\20250527_105015_005_006(1).mp4" `
  --start-json "F:\pano_prep\start_time.json" `
  --out "F:\pano_prep\frames" `
  --count 60
```

參數說明：
- `--mp4`：Studio 匯出的全景 `.mp4` 檔案路徑。
- `--start-json`：Task 2 產出的 `start_time.json`（使用其 `creation_time`，不做起點校正）。
- `--out`：輸出資料夾（省略時預設 `Settings.VIDEO_PREP_OUTPUT_DIR/frames`，不得位於 repo 內或 D 槽）。
- `--count`：抽取張數（預設 `60`）。
- `--interval`：抽幀間隔秒數（預設採用 `Settings.VIDEO_PREP_EXTRACT_INTERVAL_SEC`）。
- `--expected-duration` / `--expected-timecode` / `--no-timecode-check`：選用覆蓋前置檢查條件，覆蓋紀錄會寫入 `manifest.csv`。
- `--per-frame-timeout`：單張 `ffmpeg` 抽取逾時上限（預設 `60` 秒）。

### P3：位置內插、前進方位角與方向驗證素材（`geo_align.py`）

用途：依 `manifest.csv` 的影格 UTC 時間，於 `track.csv` 相鄰點間線性內插經緯度、高度與速度（嚴禁外插），以 `±Settings.VIDEO_PREP_HEADING_WINDOW_SEC`（預設 ±3 秒）視窗計算車頭前進方位角並處理低速停車沿用（`Settings.VIDEO_PREP_HEADING_MIN_SPEED_KMH`），同時挑出速度最高 3 組相隔 3 秒的影格產出中央裁切與縮圖供目視方向驗證。

```powershell
.\.venv\Scripts\python.exe -m src.video.geo_align `
  --track "F:\pano_prep\track.csv" `
  --manifest "F:\pano_prep\frames\manifest.csv" `
  --out "F:\pano_prep\geo"
```

輸出檔：
- `geo.csv`：`filename, seq, utc_time, lat, lon, altitude_m, speed_kmh, heading_deg, heading_source`（`computed` 或 `held`）。
- `geo_report.md`：與 `track.csv` 原生航向之圓周差統計、大角度轉向清單、`held` 張數與方向驗證 6 張原圖索引。
- `direction_check/`：`pair{1..3}_{a,b}_front.jpg`（中央 1/4 寬、全高）與 `pair{1..3}_{a,b}_full.jpg`（1920×960）。

### P4：寫入 EXIF／XMP-GPano 與輸出標準 JSONL（`embed_metadata.py`）

用途：複製唯讀 `--frames` 原圖至 `--out` 並改名為 `{keyname}.jpg`（`YYYYMMDDHHMMSSMMM_NNNNNNNNN`，UTC 毫秒 + 9 位補零序號），以 `exiftool` argfile 批次寫入 UTC 時間、GPS、方位角（空值不寫）與 `XMP-GPano`（`ProjectionType=equirectangular`、`FullPanoWidthPixels`、`FullPanoHeightPixels`），寫入後全數讀回比對並確認未重壓縮，最後產出可由 `StandardSchemaAdapter` 直接驗證載入的公定格式 `records.jsonl`。

```powershell
.\.venv\Scripts\python.exe -m src.video.embed_metadata `
  --geo "F:\pano_prep\geo\geo.csv" `
  --frames "F:\pano_prep\frames" `
  --out "F:\pano_prep\pano_out"
```

參數與輸出說明：
- `--geo`：P3 產出的 `geo.csv`。
- `--frames`：唯讀原始抽幀資料夾（絕不修改原檔）。
- `--out`：輸出資料夾（重跑時清除舊輸出不累積，不得位於 repo 內或 D 槽）。
- `--sequence-id`：選用覆蓋預設 `sequence_id`（預設 `pano_{起始日期}_{insv 檔名時間}`）。
- 輸出檔：`{keyname}.jpg` 與 `records.jsonl`（欄位嚴格為 `keyname, capture_time, lon, lat, [heading], sequence_id, semantics`）。
