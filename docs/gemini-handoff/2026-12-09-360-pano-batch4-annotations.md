# 360 影像：第四批 指定影格抽幀、跳過靜止影格、辨識結果轉換與寫入（交付 Gemini 實作）

**專案：** GeovisioUpdate（Python 3.10，全非同步）　**日期：** 2026-12-09　**分支：** `feature/360-pano-upload`（第三批 Task 0～3 已完成並審查通過後才開始）
**依據：** `docs/plans/360影像上傳與影片前處理規劃.md`（v2）第九節。**規劃與本文件衝突時，停止並回報。**
**審查：** geovisioupdate 的 Claude 逐 Task 審查；通過才做下一個 Task。

## 本批的性質

**本批只寫程式、跑本機轉換與單元測試，不做任何真實上傳，不連線任何 GeoVisio 伺服器。** 真實上傳與辨識框寫入驗證是 P6，由 Peter 與 Claude 執行。

## 背景與已驗證的事實（直接採用，與實測衝突就停止回報）

Peter 要把「已在其他地方跑完的辨識結果」寫入 360 照片。現有結果：`H:\DCIM\Camera01\output\detections.jsonl`（**唯讀**）。

| 項目 | 內容 |
|---|---|
| 筆數 | 376 筆偵測，57 個影格 |
| `frame_idx` | 0、300、600、…、16800（每 300 一格），是**舊裁剪版 mp4 的影格編號** |
| 欄位 | `frame_idx, tier, cls, conf, near_stitch, pano_cx_px, pano_cy_px, lon_deg, lat_deg, corners_px, segments_px, src_u_deg, src_v_deg` |
| **可用欄位** | `frame_idx`、`cls`、`conf`、`corners_px`（4 個角點 `[[x,y]×4]`，單位是 7680×3840 全景像素）。**不使用** `lon_deg`、`lat_deg`（球面角度，不是地理座標）、`tier`、`near_stitch`、`pano_cx_px`、`pano_cy_px`、`src_*`。`segments_px` 在範例中為空，遇到非空時先回報不要處理 |
| `cls` | 286 類交通標誌的全域 `class_id`；對照表 `D:\MyProject\TwoStageTrafficSignDetection\configs\traffic_sign_map.csv`（欄位 `class_id, zh_name, en_key, yolo_id, stage2, note, cls_order`；用 `utf-8-sig` 讀取）。376 筆全部查得到，例如 173＝指25-路名、122＝禁25-禁止停車 |
| **影格對應** | **新 mp4 影格編號 ＝ 18934 ＋ `frame_idx`**。新 mp4 是 `H:\DCIM\Camera01\20250527_105015_005_006(1).mp4`。已用 `frame_idx` 0、300、3000 比對新舊影格，PSNR 約 45 dB，確認同一畫面 |
| 影格時間 | 起點（`creation_time`，見 `F:\pano_prep\start_time.json`）＋ 影格編號 × 1001 / 30000 |
| 這 57 格的位置 | 約在影片 631～1199 秒，**不在**前 60 張內，所以抽幀要支援指定影格編號 |

既有產物（`F:\pano_prep\`，**唯讀，不得修改**）：`track.csv`、`start_time.json`、`frames\`（前 60 張）、`geo\`、`pano_out\`（前 60 張已寫 EXIF 與 XMP 的 JPG 與 `records.jsonl`）。

## 已定案的決定（直接採用，不要重新討論）

1. 辨識框用 GeoJSON Polygon，由 `corners_px` 的 4 個角點組成（外環首尾閉合，共 5 點）。
2. `label_key` 用 `detection_label`（與平面預設一致）；`label_value` 用對照表的 `zh_name`；`confidence` 用 `conf`。`model_name` 由命令列必填參數提供（Peter 之後指定，測試時用 `YoloTraffic-test`）。
3. **`class_id` 在對照表查不到時，整批中止並報錯**，不得略過或猜名稱。
4. 靜止影格要跳過（Peter 決定）：以「距離上一張**保留**影格移動不到 `min_move_m`」判斷，預設 **2.0 公尺**，放 `config.toml` 的 `[video_prep]`。第一張一律保留。跳過後保留影格的序號（`seq`）重新連續編號。
5. 起點不校正，heading 與位置計算沿用第二批，不得改動。
6. 360 的 JSONL 欄位與平面公定格式完全相同；辨識框放在 `annotations`，**不得新增其他欄位**。
7. 上傳仍只在第三批護欄下進行；本批不放寬任何護欄。

## 全域限制

1. **分支：** 在 `feature/360-pano-upload` 工作。**絕不 push、絕不 merge 到 `main`、不建 PR。**
2. **不得有任何真實上傳**，不得連線任何 GeoVisio 伺服器、不得碰資料庫、不得印出 `.env` 內容與 token、**不得執行 `python -m src.main`**（只能 `--help`）。`python -m src.pano` 只能加 `--dry-run`。任何指令若會發出網路請求，立刻停止並回報。
3. **不得修改：** `src/main.py`、`src/upload_pipeline.py`、`src/api/*`、`src/adapters/*`（`README.md` 除外）、`src/models/schema.py`、`src/preprocessing/*`、`src/optimization/*`。第一至第三批程式只能**新增**功能，不得改變既有預設行為（改動時需有測試證明舊行為不變）。
4. **允許修改的既有檔案：** `src/config/settings.py`、`config.toml`、`.env.example`、`src/video/extract.py`（僅新增 `--frame-numbers-file` 模式）、`src/pano/uploader.py` 與 `src/pano/__main__.py`（僅新增辨識框寫入）、`src/video/README.md`、`src/pano/README.md`。**允許新增：** `src/video/select_frames.py`、`src/video/convert_detections.py`、對應測試檔。其餘不動。
5. 設定走 `Settings`：其他模組用 `Settings.ATTR`，**不得呼叫 `os.getenv()`**；可調參數放 `config.toml`，浮點數用 `_env_float`。**不得新增第三方套件**（用標準函式庫與專案已有的相依）。
6. 型別標注、繁體中文注釋與 commit 說明，commit 首行 ≤ 50 字元，一個 commit 一件事，讀 `~/.gitmessage`。**每個 Task 一個 commit。**
7. 改既有 symbol 前先跑 GitNexus `impact`；commit 前跑 `detect_changes`。索引可能過期，同時用 grep 列出呼叫端。
8. 單元測試一律用 mock 與小型合成資料，**測試中不得讀 38 GB 的 mp4**，不得發出真實網路請求；測試要 monkeypatch 清掉 `Settings.IMAGE_BASE_PATH`。
9. **測試基準：** 開始前先跑 `pytest -q` 並貼出結果（含既有 4 個失敗的名稱）。你的修改不得讓通過數減少。
10. 每個 Task 結束前跑冒煙測試：`python -m src.main --help` 與 `python -m src.config.settings`。
11. 輸出只寫 `F:\pano_prep\` 下的新資料夾（本批用 `F:\pano_prep\ann_test\`），**不得寫進 repo、D 槽，也不得修改 `F:\pano_prep\` 既有產物與 `H:\` 上的任何檔案**。
12. 回報要貼原始輸出與數字，不接受只寫「通過」，並列出你跑過的所有命令與「沒有發出任何網路請求」的聲明。遇到「停止條件」立刻停止，不要自己決定。

## Task 0：確認起點

1. 分支是 `feature/360-pano-upload`，`git status` 乾淨，列出 `git log --oneline -3`。
2. `pytest -q` 貼出通過與失敗數。
3. `python -m src.main --help`、`python -m src.config.settings` 可執行。
4. 確認 `H:\DCIM\Camera01\output\detections.jsonl` 存在且為 376 行；`traffic_sign_map.csv` 可讀（貼出前 2 行）；`F:\pano_prep\start_time.json` 存在。
5. 唯讀調查並回報（不修改任何檔案）：
   1. 確認 `shape_px` 為 GeoJSON Polygon 時的驗證與轉換：`StandardAnnotation` 在 `src/models/schema.py` 第 130 行（`build_semantics()` 第 211 行、`to_api_payload(img_width, img_height)` 第 248 行，回傳 `Optional[dict]`；dict 型 `shape_px` 原樣回傳，約第 168～169 行）；Polygon 驗證在 `src/adapters/standard_adapter.py` 第 412～421 行（type 必須是 `Polygon`、`coordinates[0]` 為環、至少 4 點、首尾閉合；不要求整數）。請讀碼確認這些行號與規則仍成立，列出你實際看到的行號。
   2. `src/api/image_uploader.py` 的 `_apply_post_upload_attributes`（第 325 行）如何用 `StandardAnnotation.build_semantics()` 與 `to_api_payload(...)` 取得內容，再交給 `create_item_annotation`；列出 semantics 的實際 key 格式（已知為 `detection_label=<名稱>`、`detection_confidence[detection_label=<名稱>]=<最多 4 位小數>`、`detection_model[detection_label=<名稱>]=<模型名>`，請核對）。**只讀；Task 5 直接引用 `StandardAnnotation` 的這兩個方法，不得呼叫或匯入 `ImageUploader`。**

**停止條件：** 分支不對、基準不符、輸入檔缺失或行數不符。

## Task 1：`extract.py` 新增指定影格模式

1. 新增參數 `--frame-numbers-file <路徑>`：檔案每行一個新 mp4 的影格編號（整數），空行與 `#` 開頭的行忽略。與 `--count` 互斥。
2. 抽幀前的四項檢查（解析度、影格率、長度、timecode）**照舊執行**；任一影格編號超出影片總影格數（70363）就中止報錯。
3. 輸出 `pano_{序號:06d}.jpg` 與 `manifest.csv`，欄位與既有完全相同；`seq` 依檔案內順序從 1 連續編號；`frame_index` 為檔案內的影格編號；`utc_time` 用 `起點 + 影格編號 × 1001 / 30000`。
4. **不得改變不帶新參數時的既有行為。**

**完成條件：** 單元測試涵蓋：新模式與 `--count` 互斥、空行與註解、超出範圍中止、`seq` 連續、影格時間公式（`n=18934` 時偏移為 `18934 × 1001 / 30000` 秒）、舊模式輸出不變。

**停止條件：** 需要改變既有預設行為才能完成。

## Task 2：跳過靜止影格 `select_frames.py`

新增 `src/video/select_frames.py`，可用命令列執行：

`python -m src.video.select_frames --track F:\pano_prep\track.csv --start-json F:\pano_prep\start_time.json --interval-sec 1.0 --out F:\pano_prep\ann_test\frame_numbers_moving.txt [--max-seconds N]`

行為：

1. 以 `interval-sec` 為間隔，依第二批 `geo_align` 的內插方式取得各候選影格的位置（**引用第二批 `src/video/geo_align.py` 的公開函式，不得改動它**：`load_track_csv(track_path)`（第 152 行）與 `interpolate_track_at(track, track_ts, target_ts)`（第 220 行，回傳 `(lat, lon, altitude_m, speed_kmh, track_heading_deg)`，超出範圍丟 `OutOfTrackRangeError`，第 42 行）；`track_ts` 要自己由 `TrackSample.ts`（第 47 行的類別）組成浮點時間序列）。
2. 從第一張開始，只保留「與上一張保留影格的距離 ≥ `min_move_m`」的影格；第一張一律保留。距離用大圓距離（公尺）。
3. 輸出影格編號檔（可直接餵給 Task 1 的 `--frame-numbers-file`）與 `select_report.md`：候選張數、保留張數、跳過張數、跳過比例、保留影格的相鄰距離最小／中位／最大、連續跳過最長的秒數。
4. `min_move_m` 放 `config.toml` 的 `[video_prep]`（預設 2.0），並寫成 `Settings` 屬性。軌跡範圍外的候選影格中止並報錯，不得外插。

**完成條件：** 單元測試涵蓋：全程靜止只保留第一張、等速移動全保留、閾值邊界（剛好等於 `min_move_m` 保留）、軌跡範圍外中止。對真實 `track.csv` 實跑（候選為影片全長），回報：候選與保留與跳過張數、跳過比例、報告內容。**不要真的抽幀。**

**停止條件：** 找不到上述函式或簽名不符；需要修改 `geo_align`。

## Task 3：辨識結果轉換 `convert_detections.py`

新增 `src/video/convert_detections.py`，可用命令列執行：

`python -m src.video.convert_detections --detections H:\DCIM\Camera01\output\detections.jsonl --class-map D:\MyProject\TwoStageTrafficSignDetection\configs\traffic_sign_map.csv --manifest <manifest.csv> --frame-offset 18934 --records <records.jsonl> --model-name <字串> --out <records_annotated.jsonl>`

行為：

1. 把偵測的 `frame_idx + frame-offset` 對應到 `manifest.csv` 的 `frame_index`，再用 manifest 的 `filename` 對應 `records.jsonl` 的 `keyname`（`keyname` 的產生規則是 `src/video/embed_metadata.py` 的 `build_keyname(utc_iso, seq)`，第 93 行，**直接引用，不要自己重寫**）。
2. 每筆偵測轉成一個 annotation：`shape_px`（GeoJSON Polygon，外環為 `corners_px` 四點加閉合點；**座標四捨五入成整數像素**，與平面 bbox 路徑一致，四捨五入後仍要首尾閉合；驗證規則見 Task 0 調查 5.1。**伺服器是否接受 360 照片上的 Polygon、是否接受浮點座標尚未驗證，P6b 才驗證**，本批不處理）、`label_key=detection_label`、`label_value=zh_name`、`confidence=conf`、`model_name`。**不得新增其他欄位。**
3. **輸出 JSONL：** 欄位與順序與輸入的 `records.jsonl` 完全相同，只新增（或填入）`annotations`；沒有偵測的影格，`annotations` 省略。保留原有記錄與順序，不得刪除任何記錄。
4. **品質檢查，寫入 `convert_report.md`：** 偵測總數、成功對應數、因找不到影格而跳過的數量（列出影格編號）、各類別的數量（用名稱）、框座標超出 `[0,7680]×[0,3840]` 的數量、**寬度超過影像一半（疑似跨越左右邊緣）的框數量與清單**（只回報，這類框**不寫入**，不得自行拆分）、`segments_px` 非空的數量（只回報，不處理）、`class_id` 查不到時中止。
5. 四個角點的順序可能與座標順序不一致（非矩形的四邊形）；不要改成外接矩形，**保留四邊形多邊形**。

**完成條件：** 單元測試涵蓋：影格對應、類別名稱查詢、查不到類別時中止、多邊形閉合與座標、跨邊緣框不寫入且被回報、沒有偵測的影格不加 `annotations`、輸出欄位與順序不變。對 Task 4 的 57 格資料實跑，回報 `convert_report.md` 完整內容與輸出前 2 行。

**停止條件：** 對應不到的影格比例超過 10%；`corners_px` 缺失；需要修改 adapter 或 `schema.py`。

## Task 4：產生 57 格辨識測試資料集（本機，不上傳）

用 Task 1～3 與第二批工具，在 `F:\pano_prep\ann_test\` 產出：

1. 影格編號檔：由 `detections.jsonl` 的不重複 `frame_idx` 加上 18934，排序後寫成 `frame_numbers_ann.txt`（57 行）。
2. 用 Task 1 對實際 mp4 抽這 57 張（**需要讀 38 GB 的 mp4，這一步允許**，先計時；單張超過 60 秒就停止）。
3. 依序執行第二批的 `geo_align`、`embed_metadata`（序列 ID 用 `pano_ann_test_20250527`），產出 `pano_out\` 與 `records.jsonl`。
4. 執行 Task 3，產出 `records_annotated.jsonl`。
5. 用既有 `StandardSchemaAdapter().load_batches(Path)` 驗證 `records_annotated.jsonl`（測試用 monkeypatch 清掉 `IMAGE_BASE_PATH`，記錄數用 `sum(len(b.records) ...)`）：回報記錄數、序列數、annotations 總數、是否有驗證錯誤。
6. 抽 3 張（辨識數最多的 `frame_idx` 300、11400、12000 對應的影格），用 `ffmpeg` 把框畫在縮小圖上輸出到 `F:\pano_prep\ann_test\overlay\`（供審查者肉眼確認框位置正確）。**只畫在輸出圖上，不得修改 `pano_out` 內的 JPG。**

**完成條件：** 回報：抽幀耗時、57 張的 `manifest.csv` 前 3 行與後 3 行、`records_annotated.jsonl` 前 2 行、adapter 驗證結果、`overlay\` 檔案清單。

**停止條件：** 抽幀對應的影格與 `detections` 無法比對；adapter 驗證失敗；輸出會寫到 repo 或 D 槽。

## Task 5：`src/pano` 寫入辨識框

在第三批 `src/pano/uploader.py` 新增辨識框寫入（不改變沒有 annotations 時的既有行為）：

1. 新增設定 `[pano] write_annotations`（預設 `true`）與 `[pano] max_annotations_per_picture`（預設 100，超過就只寫前 100 個並記錄警告）。
2. 圖片上傳成功且 `wait_item_ready` 為 ready 後，對 `record.annotations` 逐一呼叫 `GeoVisioAPIClient.create_item_annotation(collection_id, picture_id, shape, semantics)`；`shape` 與 `semantics` **直接取自 `StandardAnnotation.to_api_payload(img_width, img_height)` 的回傳值**（`record.annotations` 內就是 `StandardAnnotation` 物件；先讀回傳結構再照用；回傳 `None` 的框記錄為失敗並繼續）。`img_width`、`img_height` 用圖檔實際尺寸（不是 1920×1080 預設值）。**只引用 `StandardAnnotation`，不得修改 `schema.py`，也不得修改 `GeoVisioAPIClient`。**
3. 單一辨識框寫入失敗不中止整張照片或整批，記錄失敗的 `keyname` 與框序號；彙總回報「辨識框未寫入」清單。
4. 續傳狀態檔新增欄位 `annotations_done`（布林），重跑時已完成的不重寫，避免重複辨識框。
5. dry-run 輸出增加：每張照片的辨識框數量，以及前 2 個辨識框的完整 `shape` 與 `semantics`。
6. 沒有 `annotations` 的記錄行為與第三批完全相同。

**完成條件：** 單元測試（全部 mock，不得有真實網路）涵蓋：寫入順序在 ready 之後、`shape` 與 `semantics` 格式、超過上限只寫前 N 個、單框失敗不中止、續傳不重寫、`write_annotations=false` 時不寫、沒有 annotations 時行為不變、日誌不含 token。對 Task 4 的資料實跑 dry-run（`--limit 3`）並貼出完整輸出。

**停止條件：** 需要修改 `src/api/*`；dry-run 發出網路請求。

## Task 6：`src/pano` 表單修正與上傳前檢查（依 P6a 實測，Task 5 完成後才做）

**背景：** 2026-12-09 對正式機的單張上傳實測（見 `docs/reports/360單張上傳實測報告.md`，請先讀）發現：表單的 `override_Exif.GPSInfo.GPSImgDirection` 會讓伺服器把方向存成空字串、`view:azimuth` 變 0；不送時，伺服器直接採用檔內 EXIF 方向，結果正確。只靠檔內 XMP `GPano` 就會被標示為 360；沒有任何 EXIF 與 XMP 的原始影格加表單覆寫會讓連線被中斷，且程式目前是先建立序列再上傳，失敗會留下空序列。

1. **新增方位角覆寫開關：** `config.toml` 的 `[pano]` 新增一行 `send_heading_override`，`Settings` 新增 `PANO_SEND_HEADING_OVERRIDE`，預設 **`false`**。`build_form_fields`（`src/pano/uploader.py` 第 83 行附近，目前簽名為 `(record, image_path, width, height, *, send_gpano_overrides, is_blurred)`）新增 keyword-only 參數 `send_heading_override`，**函式層預設 `True`**（維持舊行為，舊測試不必改）；為 `False` 時**不得**加入 `override_Exif.GPSInfo.GPSImgDirection` 與 `override_Exif.GPSInfo.GPSImgDirectionRef`。runner 呼叫時要**明確傳入** `Settings.PANO_SEND_HEADING_OVERRIDE`。
2. **GPano 覆寫預設改為 `false`：** 這是本批**唯一允許改動既有行**的例外：`settings.py` 的 `PANO_SEND_GPANO_OVERRIDES` 預設值與 `config.toml` 的 `send_gpano_overrides`，由 `true` 改為 `false`（開關保留）。並同步更新依賴舊預設的測試（`tests/test_pano_uploader.py` 與其他 `tests/test_pano_*`），貼出被修改的測試清單與原因。
3. **上傳前檢查：** 對每張待上傳的 JPG，用 `exiftool`（路徑取 `Settings.EXIFTOOL_PATH`，用 `-json -n` 一次讀多個標籤）讀取並檢查：GPS 緯度與經度、`DateTimeOriginal`、XMP `GPano:ProjectionType` 等於 `equirectangular`、`FullPanoWidthPixels` 與 `FullPanoHeightPixels` 與實際圖檔尺寸一致；若記錄有 `heading`，還要有 `GPSImgDirection`。**任何一項缺少就拒絕上傳該張**，以現有的 `UploadResult(status="failed", error=...)`（`uploader.py` 第 41～49 行）表示，**不新增狀態**，計入失敗但不中止整批。**因為 `PanoImageUploader` 是 async，不得在 async 路徑直接 `subprocess.run` 阻塞事件迴圈**，請用 `asyncio.to_thread(subprocess.run, ...)` 或 `asyncio.create_subprocess_exec`。檢查**不得修改任何檔案**。dry-run 也要做這個檢查並顯示每張的結果（它是本機子行程，不是網路請求）。
4. **檢查必須在建立序列之前完成：** runner 對一個序列的所有記錄先做上傳前檢查，只有通過的才會上傳；**若該序列沒有任何一張通過，不得呼叫 `create_collection`**，並把該序列標記失敗，避免留下空序列。
5. 不得改變 Task 5 的辨識框寫入行為，不得改變任何護欄，不得修改 `src/api/*`。
6. 更新 `src/pano/README.md`：把上述實測結論與兩個開關的意義寫清楚。

**完成條件：** 單元測試（mock `exiftool` 與網路）涵蓋：`send_heading_override` 為 `True`／`False` 的表單欄位、函式層預設仍為 `True`、`send_gpano_overrides` 預設為 `false`、缺少任一必要標籤時拒絕上傳、標籤齊全時放行、尺寸不一致時拒絕、**序列內全部檢查失敗時不呼叫 `create_collection`**、部分失敗時只上傳通過的、`exiftool` 呼叫不阻塞事件迴圈（以 `to_thread` 或 `create_subprocess_exec` 的 mock 斷言）。實跑 dry-run：

1. 對 `F:\pano_prep\pano_out` 的前 3 張：貼出完整輸出（檢查應全部通過）。
2. 對沒有中繼資料的原始影格：把 `F:\pano_prep\frames\pano_000004.jpg` 複製成對應 `keyname` 的 `.jpg`，放在 `F:\pano_prep\ann_test\raw_check\`，另建只含該筆記錄的 JSONL，實跑 dry-run，證明會被拒絕，並證明這種情況下不會呼叫 `create_collection`。

**停止條件：** 需要修改 `src/api/*` 或護欄；dry-run 發出網路請求。

## 範圍外（不要做）

1. 真實上傳（含對任何 GeoVisio 環境）、刪除任何伺服器資料。
2. 辨識本身（跑 YOLO）。
3. 處理 `segments_px`、跨邊緣框的拆分、`near_stitch` 與 `tier` 的寫入。
4. 整段抽幀（只做 Task 2 的選取報告，不抽幀）。
5. 修改平面上傳程式、adapter、API client、`schema.py`。
6. 解除或繞過任何護欄。
7. 新增第三方套件。

## 回報格式

每個 Task 完成後依序回覆，然後停止，等待審查：

1. commit hash 與說明。
2. 該 Task 的實測數據（見各 Task 完成條件）。
3. `pytest -q` 最新結果（既有 4 個失敗不變）。
4. 與本文件或規劃不符之處，以及沒有完成或沒有驗證的項目。
5. `git status` 與 `git diff --stat` 的輸出。
6. 你跑過的所有命令清單與「沒有發出任何網路請求」的聲明。
