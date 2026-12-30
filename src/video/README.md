# 360 影片前處理模組 (`src/video/`)

## 用途

> 這些模組也可以由上傳 API 呼叫（`POST /pano/prepare`，在 Swagger 操作，不必開命令列）：見 `docs/guides/上傳API操作手冊.md` 教學八。下面的命令列用法仍然有效。

將 Insta360 X4 拍攝的 `.insv` 與 Insta360 Studio 匯出的全景 `.mp4`，前處理為可供後續 360 上傳流程使用的軌跡資料、全景影格 JPG 與抽幀清單。

## 輸入

- **Studio 匯出全景影片（`.mp4`）**：整段匯出、2:1 等距長方全景（預設 `7680×3840`、`29.97 fps = 30000/1001`、方向鎖定關閉）。
- **原始影片（`.insv`）**：提供內嵌 GPS、起始時間（`creation_time`）與陀螺儀／加速度資訊。
- **外部軌跡（`.gpx`，選用）**：僅供與內嵌 GPS 比對，不參與計算。

## 輸出

所有輸出檔一律寫入 `Settings.VIDEO_PREP_OUTPUT_DIR`（F 槽，例如 `F:\pano_prep`），不得寫進專案資料夾或 D 槽：

- `track.csv`：由 `.insv` 讀取並以時間去重後的內嵌 GPS 軌跡。
- `track_report.md`：軌跡品質檢查報告（時間單調性、空洞、跳點、多檔銜接、選用 GPX 比對、陀螺儀統計）。
- `start_time.json`：影片 `creation_time` 與第一筆內嵌 GPS UTC 時間的差值紀錄。
- `frames/pano_{序號:06d}.jpg` 與 `frames/manifest.csv`：抽幀產出的全景影像與含影格時間／起點來源的清單。
- `geo/geo.csv`、`geo/geo_report.md` 與 `geo/direction_check/`：位置內插與前進方位角計算結果、航向比對報告與高速影格方向驗證裁切／縮圖。
- `pano_out/{keyname}.jpg` 與 `pano_out/records.jsonl`：寫入 UTC EXIF／GPS／方位角／XMP `GPano` 並通過讀回驗證的全景複本，以及標準格式 JSONL。

## 使用範例

### 從 `.insv` 讀取內嵌 GPS 與遙測品質報告（`telemetry.py`）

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

### 從全景 `.mp4` 抽幀（`extract.py`）

需先執行 `telemetry` 產出 `start_time.json`，抽幀前會強制檢查解析度、影格率（`30000/1001`）、總長度與起始 timecode，任一不符即中止報錯：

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
- `--start-json`：`telemetry` 產出的 `start_time.json`（使用其 `creation_time`，不做起點校正）。
- `--out`：輸出資料夾（省略時預設 `Settings.VIDEO_PREP_OUTPUT_DIR/frames`，不得位於 repo 內或 D 槽）。
- `--count`：抽取張數（預設 `60`，與 `--frame-numbers-file` 互斥）。
- `--frame-numbers-file`：指定新 `.mp4` 影格編號檔（每行一個整數，忽略空行與 `#` 註解；與 `--count` 互斥，超出總影格數中止報錯）。
- `--interval`：抽幀間隔秒數（預設採用 `Settings.VIDEO_PREP_EXTRACT_INTERVAL_SEC`）。
- `--expected-duration` / `--expected-timecode` / `--no-timecode-check`：選用覆蓋前置檢查條件，覆蓋紀錄會寫入 `manifest.csv`。
- `--per-frame-timeout`：單張 `ffmpeg` 抽取逾時上限（預設 `60` 秒）。
- `--seq-start`：選填起始序號（預設 `1`），供分段抽幀讓檔名 `pano_{seq:06d}.jpg` 與 `manifest.csv` 的 `seq` 連續不覆蓋。
- `--force`：忽略並清除既有完成紀錄，全部重抽。預設**會續跑**：輸出資料夾內已抽好、且與這次計畫相符的影格會略過，所以中斷後重跑同一指令只補剩下的。

續跑的運作方式：

1. 每張先寫成 `.partial_pano_xxxxxx.jpg`，抽成功才改名為 `pano_xxxxxx.jpg`。被強制中斷時不會留下寫到一半的影格；殘留的暫存檔在下次執行開頭就清掉。
2. 每張完成後在輸出資料夾追加一行 `.extract_done.jsonl`（檔名與簽名）。簽名包含影片身分（檔名、大小、修改時間）、偏移、起點與抽幀參數版本。**換了影片、間隔或起點，簽名就不符，該張會重抽**，不會把別的影格混進來。
3. 檔案不存在、大小為 0 或不是 JPEG 的影格，即使有紀錄也會重抽。
4. 分段抽幀（`--seq-start`）寫進同一個資料夾時，各段互不影響，各自續跑。
5. `manifest.csv` 仍在全部影格完成後才寫出；中斷時不會有（或沿用舊的）清單，續跑完成後才會是完整的。

### 位置內插、前進方位角與方向驗證素材（`geo_align.py`）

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

### 寫入 EXIF／XMP-GPano 與輸出標準 JSONL（`embed_metadata.py`）

用途：複製唯讀 `--frames` 原圖至 `--out` 並改名為 `{keyname}.jpg`（`YYYYMMDDHHMMSSMMM_NNNNNNNNN`，UTC 毫秒 + 9 位補零序號），以 `exiftool` argfile 批次寫入 UTC 時間、GPS、方位角（空值不寫）與 `XMP-GPano`（`ProjectionType=equirectangular`、`FullPanoWidthPixels`、`FullPanoHeightPixels`），寫入後全數讀回比對並確認未重壓縮，最後產出可由 `StandardSchemaAdapter` 直接驗證載入的標準格式 `records.jsonl`。

```powershell
.\.venv\Scripts\python.exe -m src.video.embed_metadata `
  --geo "F:\pano_prep\geo\geo.csv" `
  --frames "F:\pano_prep\frames" `
  --out "F:\pano_prep\pano_out"
```

參數與輸出說明：
- `--geo`：`geo_align` 產出的 `geo.csv`。
- `--frames`：唯讀原始抽幀資料夾（絕不修改原檔）。
- `--out`：輸出資料夾（重跑時清除舊輸出不累積，不得位於 repo 內或 D 槽）。
- `--sequence-id`：選用覆蓋預設 `sequence_id`（預設 `pano_{起始日期}_{insv 檔名時間}`）。
- `--sequence-title`：選用為每筆 JSONL 加上標準格式選填欄位 `sequence_title`（`StandardSchemaAdapter` 會優先採用；不給時省略）。
- 輸出檔：`{keyname}.jpg` 與 `records.jsonl`（欄位嚴格為 `keyname, capture_time, lon, lat, [heading], sequence_id, [sequence_title], semantics`）。

### 靜止影格過濾（`select_frames.py`）

用途：依 `track.csv` 與 `start_time.json` 計算候選影格位置（引用 `geo_align.py` 公開內插函式，嚴禁外插），以大圓距離跳過距離上一張保留影格不足 `Settings.VIDEO_PREP_MIN_MOVE_M`（預設 `2.0` 公尺）的靜止影格，並可選用 `--mandatory-frames-file` 指定必留影格（一律保留，靠近 `Settings.VIDEO_PREP_MANDATORY_EXCLUSION_SEC` 預設 `0.5` 秒內的一般候選影格予以丟棄），輸出依影格編號遞增且不重複的影格編號檔與 `select_report.md`。

```powershell
.\.venv\Scripts\python.exe -m src.video.select_frames `
  --track "F:\pano_prep\track.csv" `
  --start-json "F:\pano_prep\start_time.json" `
  --interval-sec 1.0 `
  --out "F:\pano_prep\ann_test\frame_numbers_moving.txt"
```

### 辨識結果轉換（`convert_detections.py`）

用途：將外部 360 偵測結果 `detections.jsonl` 經由 `traffic_sign_map.csv`（`utf-8-sig`）與 `manifest.csv`（以 `embed_metadata.build_keyname` 對應 `keyname`）轉換為閉合整數 GeoJSON Polygon `annotations`，寫入複製後的 `records_annotated.jsonl`（既有欄位與順序不變，無偵測影格省略 `annotations`），並產出 `convert_report.md`（跨邊緣寬度過半框不寫入僅回報、`class_id` 查不到或 `corners_px` 缺失中止）。

```powershell
.\.venv\Scripts\python.exe -m src.video.convert_detections `
  --detections "H:\DCIM\Camera01\output\detections.jsonl" `
  --class-map "D:\MyProject\TwoStageTrafficSignDetection\configs\traffic_sign_map.csv" `
  --manifest "F:\pano_prep\ann_test\frames\manifest.csv" `
  --frame-offset 18934 `
  --records "F:\pano_prep\ann_test\pano_out\records.jsonl" `
  --model-name "YoloTraffic-test" `
  --out "F:\pano_prep\ann_test\pano_out\records_annotated.jsonl"
```


## 一鍵前處理（`src/video/prepare.py`）

把上面六個模組依序串起來，只需給一次參數。它只負責「依序呼叫並接好輸入輸出」，不改變各模組的行為。Studio 匯出仍需手動。

```powershell
.\.venv\Scripts\python.exe -m src.video.prepare `
  --insv "<A.insv>" --insv "<B.insv>" --mp4 "<Studio 匯出的 mp4>" --out "F:\pano_prep\<專案名>" `
  --sequence-id "pano_<專案名>" --sequence-title "<標題>" [--gpx "<x.gpx>"] [--dry-run]
```

| 重點 | 說明 |
|---|---|
| 方向確認閘門 | `geo_align` 之後預設停下來（結束碼 3）。打開 `geo\direction_check\` 的圖，確認「畫面中央是車頭」。確認後加 `--direction-confirmed` 用同一組參數續跑。方向不對通常是 Studio 匯出時開了方向鎖定，要重匯出，不可繼續 |
| 可續跑 | 每步成功後在 `<out>\.prepare_done\` 留標記，重跑會跳過已完成的步驟（讀 insv 與抽幀都很耗時）。失敗的步驟不留標記，下次重做。`--force` 全部重做 |
| 事前檢查 | 輸出位置（不得在專案資料夾或 D 槽）、輸入檔是否存在、`ffmpeg`／`ffprobe`／`exiftool` 是否在 PATH，不合格就在開始前失敗 |
| 辨識結果（選用） | `--detections`、`--class-map`、`--frame-offset`、`--model-name` 必須四個一起給，會多執行 `convert_detections`。請用正式模型名稱 |
| 凍結 | 全部完成後把 `pano_out` 內 JSONL 與 JPG 的 SHA-256 寫入 `<out>\SHA256SUMS.txt`。開始上傳後不得再重產 |
| 紀錄 | `<out>\prepare_log.json` 記錄每步的指令、結束碼與耗時 |
| 結束碼 | 0 全部完成；1 某步驟失敗；2 參數或事前檢查失敗；3 停在方向確認閘門 |

選填參數：`--interval-sec`（預設 1.0）、`--min-move-m`、`--mandatory-frames-file`、`--seq-start`（分段抽幀時讓檔名序號連續）。

測試見 `tests/test_video_prepare.py`，其中有契約測試：組出的每個旗標都必須存在於對應模組的 `--help`，模組改參數時會先失敗。
