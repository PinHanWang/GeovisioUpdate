"""Swagger（OpenAPI）說明文字。

所有 API 的說明集中在這裡，在產生 OpenAPI 規格時套用（見 `apply_docs`），不放在各路由的裝飾器內：
文字集中才好審稿與維持用語一致，也不會影響路由本身的行為。
`tests/test_service_api_docs.py` 會強制「每支 API 都要有摘要、說明、參數說明與錯誤回應」。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Optional

API_PREFIX = "/api/v1"

APP_DESCRIPTION = """
把 GeoVisio 街景影像的上傳做成後端 API：用 Swagger 網頁操作，取代在命令列執行 `python -m src.main`。

## 快速開始

1. 右上角按 **Authorize**，輸入 `X-API-Key`（服務金鑰，來自環境變數 `SERVICE_API_KEY`）。
2. 把輸入檔與影像放進主機上掛載的 volume 資料夾（API 不收檔案，只收批次名稱或路徑）。
3. `POST /batches/validate` 預檢：確認輸入檔可讀、影像齊全。
4. 呼叫上傳端點（例如 `POST /standard/uploads`）：**預設是預演**，只產生計畫、不寫入任何資料。
5. 用 `GET /jobs/{job_id}` 查看計畫與結果；確認無誤後，同一個請求改成 `"dry_run": false` 才正式上傳。
6. 中斷或失敗時，用 `POST /jobs/{job_id}/resume` 接續，已上傳的不會重傳。

## 共通約定

| 項目 | 說明 |
|---|---|
| 路徑前綴 | 所有端點都在 `/api/v1` 之下。 |
| 認證 | 除了 `GET /health`、`/docs`、`/openapi.json`，都要帶 `X-API-Key`。這把金鑰與 GeoVisio 的 token 無關。 |
| 建立任務的請求 | 上傳、回填、360 變更與驗證，一律回傳 `202 Accepted` 與 `job_id`（含預演）。真正的結果要查 `GET /jobs/{job_id}`。 |
| `dry_run` | 預設為 `true`（只預覽）。要真正寫入必須明確傳 `false`。 |
| 未知欄位 | 所有請求都拒絕未知欄位（回傳 `422`），所以沒有任何參數能放寬護欄。 |
| `Idempotency-Key` | 選用的請求標頭。同一個 key 重複送出相同內容只會建立一個任務；內容不同回傳 `409`，避免連按兩次造成重複提交。 |

## 錯誤格式

所有錯誤都回傳 `{"code": "...", "message": "...", "details": {...}}`，請依 `code` 判斷，不要依 `message` 的文字。

| `code` | HTTP | 意思 |
|---|---|---|
| `UNAUTHORIZED` | 401 | 缺少或錯誤的 `X-API-Key`。 |
| `VALIDATION_ERROR` | 422 | 請求參數不合法；`details.errors` 列出欄位與原因（不會原樣回傳你輸入的值）。 |
| `GUARD_REJECTED` | 422 | 360 護欄擋下；`details.guard` 指出是哪一道。這類請求不會建立任務。 |
| `PATH_NOT_ALLOWED` | 403 | 路徑含 `..`、不在 `input/` 或 `images/` 之下，或符號連結指向 volume 外。 |
| `BATCH_NOT_FOUND` | 404 | 找不到批次；`details.available` 列出現有的批次名稱。 |
| `JOB_NOT_FOUND` | 404 | 找不到任務或產出檔案。 |
| `AMBIGUOUS_NAME` | 409 | 名稱對應到多個項目（例如同名的資料夾與檔案）；`details.candidates` 列出候選。 |
| `JOB_STATE_CONFLICT` | 409 | 任務目前的狀態不允許這個操作（例如取消已結束的任務）。 |
| `IDEMPOTENCY_CONFLICT` | 409 | 這個 `Idempotency-Key` 已用於內容不同的請求。 |
| `SERVICE_STOPPING` | 503 | 服務正在關閉，不接受新任務；請等服務重新啟動後再送。 |
| `PREPARE_OUTPUT_FROZEN` | 409 | 專案的前處理輸出已凍結（有 `SHA256SUMS.txt`），不能重做；需要重做請改用新的專案名稱。 |
| `PREPARE_PARAMS_MISMATCH` | 409 | 輸出資料夾是用不同的輸入檔或參數產生的，續跑會混用舊資料；請改用新的專案名稱。 |
| `PREPARE_NOT_FROZEN` | 409 | 前處理輸出還沒完成（沒有 `SHA256SUMS.txt`），不能當作 360 上傳的來源。 |
| `PREPARE_TOOLS_MISSING` | 503 | 找不到前處理需要的 `ffmpeg`、`ffprobe` 或 `exiftool`；`details.missing` 列出缺少的。 |
| `INSUFFICIENT_DISK_SPACE` | 507 | 輸出位置的剩餘空間不足；`details` 有剩餘與需要的 GiB。 |
| `WRONG_FILE_TYPE` | — | 預檢時出現在 `errors` 內：批次資料夾放了不屬於這個種類的檔案。 |
| `ALL_SEQUENCES_FAILED` | — | 出現在失敗任務的 `error`：所有序列都失敗。 |
| `CLI_FAILED` | — | 出現在失敗任務的 `error`：360 子行程異常結束；`details.tail` 是最後幾行輸出。 |

## 批次與路徑

volume 內的結構固定：`input/<種類>/` 放輸入檔、`images/<種類>/` 放影像，種類只有三種：

| 種類 | 輸入檔 | 對應端點 |
|---|---|---|
| `tms`（交工） | `.csv` | `/tms/...` |
| `standard`（標準平面） | `.jsonl`、`.json` | `/standard/...` |
| `pano`（360） | `.jsonl`、`.json` | `/pano/...` |

最簡單的用法是輸入與影像放同名子資料夾（例如 `input/standard/批次A/` 與 `images/standard/批次A/`），請求只填 `"batch": "批次A"`。
`batch`、`input`、`images` 都可以填**名稱**（不含 `/` 或 `\\`，依種類到對應資料夾找）或**路徑**（相對於 volume 根目錄，例如 `input/standard/批次A`，或從種類資料夾起算，例如 `批次A/子資料夾`）。

**360 前處理**另有兩個位置：原始影片放在 `video/<專案>/`（`.insv`、`.mp4`、選用 `.gpx`，唯讀），前處理的輸出在 `output/prepare/<專案>/`。
輸出**凍結**（有 `SHA256SUMS.txt`）之後，`pano` 種類的 `batch` 可以直接填同一個專案名稱，不必搬檔案；沒凍結的不會被列出，也不能上傳。
影片若在抽取式磁碟（例如相機記憶卡）上，Docker 無法掛載，請先複製到固定磁碟。

## 任務

任務狀態：`queued`（排隊）→ `running`（執行中）→ `succeeded`｜`failed`｜`cancelled`｜`interrupted`。

- 會寫入的任務（`dry_run: false`）同時只跑一個，其餘依序排隊；預演與驗證可以並行。
- 360 前處理（`dry_run: false`）有自己的鎖，同時只跑一個，**不與上傳互相排隊**；它會停在方向確認，要用 `continue` 繼續。
- 服務關閉或重啟時，進行中與排隊的任務會標成 `interrupted`，用 `resume` 接續。
- 平面上傳與回填的 `result.outcome`：`ok`（全部成功）、`partial`（部分序列失敗，任務仍是 `succeeded`；排除原因後重新送出同一個上傳請求即可補齊，已上傳的不會重傳）、`failed`（全部序列失敗，任務為 `failed`）。
""".strip()

TAGS: list[dict[str, str]] = [
    {"name": "服務與設定", "description": "確認服務是否正常、目前用了哪些設定、volume 是否掛好、能否連到 GeoVisio。全部唯讀。"},
    {"name": "批次與檔案", "description": "在上傳前檢查 volume 內的批次：列出、預檢、瀏覽資料夾。全部唯讀，不會寫入任何資料。"},
    {"name": "平面：交工", "description": "交工 CSV 的上傳與屬性回填。與標準格式的欄位不同，沒有 `adapter` 參數。"},
    {"name": "平面：標準", "description": "標準 JSONL 的上傳與屬性回填。序列、屬性與辨識框都寫在檔案內。"},
    {"name": "360 全景", "description": "360 全景影像的上傳、補寫辨識框、修正方位角、設定可見度與逐張驗證。非預演的請求會先通過護欄檢查。"},
    {"name": "360 前處理", "description": "把 Insta360 的原始影片轉成可上傳的全景照片：抽幀、算位置與方位角、停在方向確認、寫入中繼資料並凍結。需要 `ffmpeg`；輸出在 `output/prepare/<專案>/`，凍結後可用同一個專案名稱做 360 上傳。方向確認一定由人判斷，沒有任何參數能略過。"},
    {"name": "任務", "description": "查詢任務的進度、事件、日誌與產出檔案，並可取消或接續任務。"},
]

# ---------------------------------------------------------------- 錯誤回應

# 代號 → (HTTP 狀態, 情境說明, 範例訊息, 範例 details)
ERRORS: dict[str, tuple[int, str, str, dict[str, Any]]] = {
    "UNAUTHORIZED": (401, "缺少或錯誤的 `X-API-Key`", "缺少或錯誤的 X-API-Key", {}),
    "VALIDATION_ERROR": (
        422, "請求參數不合法", "請求參數不合法",
        {"errors": [{"field": "body.limit", "reason": "Input should be less than or equal to 100", "type": "less_than_equal"}]},
    ),
    "GUARD_REJECTED": (
        422, "360 護欄擋下（`details.guard` 指出是哪一道）；不會建立任務",
        "--confirm-target 與目標 URL 不符", {"guard": "confirm_target"},
    ),
    "PATH_NOT_ALLOWED": (403, "路徑不被允許（含 `..`、不在 `input/` 或 `images/` 之下，或符號連結指向 volume 外）", "路徑不可含 '..': ../x", {}),
    "BATCH_NOT_FOUND": (404, "找不到批次", "找不到輸入: 批次Z", {"available": ["批次A", "批次B"]}),
    "JOB_NOT_FOUND": (404, "找不到任務或產出檔案", "找不到任務: job_20261224T010000Z_ab12cd34", {}),
    "AMBIGUOUS_NAME": (
        409, "名稱對應到多個項目，請改用完整檔名或路徑", "輸入名稱 dup 對應到多個項目，請改用路徑指定",
        {"candidates": ["dup", "dup.csv"]},
    ),
    "JOB_STATE_CONFLICT": (409, "任務目前的狀態不允許這個操作", "任務 job_… 狀態為 succeeded，不能取消", {}),
    "IDEMPOTENCY_CONFLICT": (
        409, "這個 `Idempotency-Key` 已用於內容不同的請求",
        "這個 Idempotency-Key 已用於內容不同的請求；請換一個新的 key", {"existing_job_id": "job_20261224T010000Z_ab12cd34"},
    ),
    "SERVICE_STOPPING": (503, "服務正在關閉，不接受新任務", "服務正在關閉，不接受新任務", {}),
    "PREPARE_OUTPUT_FROZEN": (
        409, "專案的前處理輸出已凍結，不能重做；需要重做請改用新的專案名稱",
        "專案 專案A 的前處理輸出已凍結（有 SHA256SUMS.txt），不能重做。開始上傳後不得重產 JSONL 或 JPG；需要重做請改用新的專案名稱",
        {"project": "專案A"},
    ),
    "PREPARE_PARAMS_MISMATCH": (
        409, "輸出資料夾是用不同的輸入檔或參數產生的，續跑會混用舊資料；請改用新的專案名稱",
        "專案 專案A 的輸出資料夾是用不同的輸入檔或參數產生的。前處理的完成標記不記錄參數，直接續跑會混用舊資料；請改用新的專案名稱",
        {"project": "專案A"},
    ),
    "PREPARE_NOT_FROZEN": (
        409, "前處理輸出尚未凍結（沒有 `SHA256SUMS.txt`），不能當作 360 上傳的來源",
        "前處理專案 專案A 尚未完成（沒有 SHA256SUMS.txt），不能當作上傳來源。請先完成前處理（包含確認方向）",
        {"project": "專案A"},
    ),
    "PREPARE_TOOLS_MISSING": (
        503, "找不到前處理需要的工具（`ffmpeg`、`ffprobe`、`exiftool`）",
        "找不到前處理需要的工具: ffmpeg、ffprobe", {"missing": ["ffmpeg", "ffprobe"]},
    ),
    "INSUFFICIENT_DISK_SPACE": (
        507, "輸出位置的剩餘空間不足",
        "輸出位置剩餘 8.2 GiB，低於需要的 15.0 GiB（前處理輸出約 7 GB）", {"free_gib": 8.2, "required_gib": 15.0},
    ),
}


def error_responses(*codes: str) -> dict[str, dict[str, Any]]:
    """把錯誤碼整理成 OpenAPI 的 responses；同一個 HTTP 狀態的多個代號合併成多個範例。"""
    merged: dict[str, dict[str, Any]] = {}
    for code in codes:
        status, situation, message, details = ERRORS[code]
        entry = merged.setdefault(
            str(status),
            {"description": "", "content": {"application/json": {"schema": {"$ref": "#/components/schemas/ErrorOut"}, "examples": {}}}},
        )
        entry["description"] = (entry["description"] + "；" if entry["description"] else "") + f"`{code}`：{situation}"
        entry["content"]["application/json"]["examples"][code] = {
            "summary": code,
            "value": {"code": code, "message": message, "details": details},
        }
    return merged


@dataclass
class EndpointDoc:
    summary: str
    description: str
    errors: tuple[str, ...] = ()
    ok_description: str = "成功"
    ok_example: Any = None  # 200／202 的 JSON 範例（回傳 dict 的端點需要；有回應模型的端點會自動有結構）
    params: dict[str, str] = field(default_factory=dict)  # 參數名稱 → 說明（路徑、查詢、標頭）
    body_examples: dict[str, dict[str, Any]] = field(default_factory=dict)  # 名稱 → {"summary", "value"}
    extra_responses: dict[str, dict[str, Any]] = field(default_factory=dict)


JOB_ID = "任務 ID，格式 `job_<時間>_<8 碼>`。建立任務時會回傳；也可從 `GET /jobs` 查到。"
PROJECT_HELP = "前處理的專案名稱（`output/prepare/<專案>/` 的資料夾名）。"
IDEMPOTENCY = "選用。同一個 key 重複送出相同內容，只會建立一個任務並回傳同一個 `job_id`；內容不同回傳 `409`。建議每次「人為點擊送出」帶一個新的 key。"
KIND = "批次種類：`tms`（交工 CSV）、`standard`（標準 JSONL）、`pano`（360 全景）。"

ACCEPTED = {
    "job_id": "job_20261224T010000Z_ab12cd34",
    "type": "standard_upload",
    "status": "queued",
    "dry_run": True,
    "resolved": {"kind": "standard", "batch": "批次A", "input": "/volume/input/standard/批次A", "images": "/volume/images/standard/批次A"},
    "status_url": "/api/v1/jobs/job_20261224T010000Z_ab12cd34",
}

# ---------------------------------------------------------------- 各端點
# 鍵：(HTTP 方法, 不含前綴的路徑)
ENDPOINTS: dict[tuple[str, str], EndpointDoc] = {
    # ---------------- A. 服務與設定
    ("get", "/health"): EndpointDoc(
        summary="健康檢查（免金鑰）",
        description=(
            "確認服務行程還活著，**不需要金鑰**。Docker 的 `healthcheck` 用的就是這個端點。\n\n"
            "回傳 `200` 只代表行程在跑，**不代表可以上傳**；要確認 volume、寫入權限與 `exiftool` 是否就緒，請用 `GET /ready`。"
        ),
        ok_description="服務運作中",
        ok_example={"status": "ok"},
    ),
    ("get", "/ready"): EndpointDoc(
        summary="就緒檢查",
        description=(
            "檢查服務是否具備上傳的條件。**全部通過回傳 `200`；任何一項不通過回傳 `503`**，`checks` 裡可看到是哪一項。\n\n"
            "| 檢查項目 | 意思 |\n|---|---|\n"
            "| `volume_mounted` | `/volume` 是掛載點。不是掛載點，狀態會寫進容器暫存層，容器移除後遺失。 |\n"
            "| `state_writable` | `state/` 資料夾可以寫入（任務資料存在這裡）。 |\n"
            "| `api_key_set` | 服務金鑰已設定。 |\n"
            "| `exiftool` | 360 上傳前檢查影像中繼資料需要 `exiftool`。 |\n"
            "| `geovisio_url_set` | 已設定 GeoVisio 網址。 |\n\n"
            "回應裡的 `prepare_tools` 是 360 前處理需要的工具（`ffmpeg`、`ffprobe`、`exiftool`）是否可用，"
            "**只供參考，不影響 `ready`**：平面與 360 上傳不需要它們。\n\n"
            "啟動後第一件事建議先呼叫這個端點。"
        ),
        errors=("UNAUTHORIZED",),
        ok_description="全部檢查通過",
        ok_example={"ready": True, "checks": {
            "volume_mounted": {"ok": True, "detail": "/volume"}, "state_writable": {"ok": True}, "api_key_set": {"ok": True},
            "exiftool": {"ok": True, "detail": "exiftool"}, "geovisio_url_set": {"ok": True}},
            "prepare_tools": {"ffmpeg": True, "ffprobe": True, "exiftool": True}},
        extra_responses={"503": {
            "description": "有檢查項目沒通過；`checks` 內 `ok` 為 `false` 的就是問題所在。",
            "content": {"application/json": {"example": {"ready": False, "checks": {
                "volume_mounted": {"ok": False, "detail": "/volume"}, "state_writable": {"ok": True}, "api_key_set": {"ok": True},
                "exiftool": {"ok": True, "detail": "exiftool"}, "geovisio_url_set": {"ok": True}},
                "prepare_tools": {"ffmpeg": True, "ffprobe": True, "exiftool": True}}}},
        }},
    ),
    ("get", "/config"): EndpointDoc(
        summary="生效設定（已遮蔽機密）與護欄狀態",
        description=(
            "回傳服務**實際在用**的設定，用來確認容器是否連到對的 GeoVisio 與資料庫。\n\n"
            "- `app`：上傳相關設定（網址、並行數、重試、功能開關、360 設定）。\n"
            "- `service`：服務本身的設定（volume 位置、並行上限）。\n"
            "- `guards`：360 護欄目前的值（允許與禁用的埠、受保護的序列、單次張數上限、狀態資料夾位置）。\n\n"
            "**機密一律遮蔽**：token 顯示為 `***`，網址內的帳號密碼以 `***` 取代，服務金鑰完全不會出現。"
        ),
        errors=("UNAUTHORIZED",),
        ok_description="目前的設定",
        ok_example={
            "app": {"environment": {"geovisio_url": "http://192.168.61.1:3000", "api_token": "***",
                                    "database_url": "postgresql://***:***@192.168.61.1:5446/geovisio"}, "retry": {"attempts": 3}},
            "service": {"volume_dir": "/volume", "write_concurrency": 1, "read_concurrency": 2},
            "guards": {"allowed_ports": [3000], "blocked_ports": [5000, 5001, 5446], "max_pictures_per_run": 100,
                       "hard_max_concurrent": 2, "pano_state_dir": "/volume/state/pano", "pano_state_dir_fixed_by_service": True},
        },
    ),
    ("get", "/mounts"): EndpointDoc(
        summary="掛載點與期望的資料夾結構",
        description=(
            "顯示 volume 是否掛好，以及期望的資料夾結構目前存在哪些。\n\n"
            "- `is_mount`：`/volume` 是否為掛載點。\n"
            "- `host_label`：主機端 volume 的位置（由部署時設定，容器內無法自己得知），讓你核對是不是掛到預期的資料夾。\n"
            "- `structure`：每個資料夾是否存在、服務是否可以寫入。`input/`、`images/` 不存在表示你還沒放檔案；`state/`、`output/`、`logs/` 由服務啟動時自動建立。"
        ),
        errors=("UNAUTHORIZED",),
        ok_description="掛載與資料夾結構",
        ok_example={"root": "/volume", "is_mount": True, "host_label": "F:/geovisio_volume", "structure": [
            {"path": "input/standard", "exists": True, "writable_by_service": False},
            {"path": "state/jobs", "exists": True, "writable_by_service": True}]},
    ),
    ("get", "/geovisio/status"): EndpointDoc(
        summary="GeoVisio、認證與資料庫的連線狀態",
        description=(
            "從服務所在的機器實際連連看：GeoVisio 是否連得到、token 是否有效、資料庫是否連得到。**只發 GET 與 `SELECT 1`，不會寫入任何資料。**\n\n"
            "上傳失敗而你懷疑是網路或認證問題時，先看這裡。錯誤只回例外型別（例如 `ClientConnectorError`），不會回含網址或帳密的訊息。\n\n"
            "沒有設定認證或資料庫時，對應欄位的 `checked` 為 `false`，表示沒有檢查。"
        ),
        errors=("UNAUTHORIZED",),
        ok_description="各項連線狀態",
        ok_example={"geovisio": {"reachable": True, "status": 200}, "auth": {"checked": True, "valid": True, "status": 200},
                    "database": {"checked": True, "reachable": True}},
    ),
    # ---------------- B. 批次與檔案
    ("get", "/batches"): EndpointDoc(
        summary="列出批次",
        description=(
            "列出 volume 內的批次：名稱、有沒有輸入檔、影像張數、輸入檔大小、最後修改時間。\n\n"
            "輸入或影像任一邊有該名稱就會列出：`has_input` 為 `false` 表示只有影像沒有輸入檔，`has_images` 為 `false` 表示反過來。"
            "同名衝突等問題會在該筆標示 `error`，不會讓整份列表失敗。\n\n"
            "為了速度，列表**不逐張量測影像大小**；要看影像總大小請用 `GET /batches/{kind}/{name}`。"
        ),
        errors=("UNAUTHORIZED", "VALIDATION_ERROR"),
        ok_description="批次列表",
        ok_example={"items": [{"kind": "standard", "name": "批次A", "has_input": True, "input_files": ["records.jsonl"],
                               "has_images": True, "image_count": 1200, "input_size_bytes": 482113,
                               "modified": "2026-12-24T01:00:00+00:00"}]},
        params={"kind": "只列出這個種類；不填則列出三種。"},
    ),
    ("get", "/batches/{kind}/{name}"): EndpointDoc(
        summary="單一批次詳情",
        description=(
            "回傳單一批次的詳細資訊，欄位與列表相同，另外多一個 `images_size_bytes`（影像總大小，需要逐張量測，批次很大時較慢）。\n\n"
            "輸入與影像都找不到該名稱時回傳 `404`，並在 `details.available` 列出這個種類現有的批次名稱。"
        ),
        errors=("UNAUTHORIZED", "BATCH_NOT_FOUND", "AMBIGUOUS_NAME", "PATH_NOT_ALLOWED"),
        ok_description="批次詳情",
        ok_example={"kind": "standard", "name": "批次A", "has_input": True, "input_files": ["records.jsonl"], "has_images": True,
                    "image_count": 1200, "input_size_bytes": 482113, "images_size_bytes": 905281234,
                    "modified": "2026-12-24T01:00:00+00:00"},
        params={"kind": KIND, "name": "批次名稱（資料夾名稱，或不含副檔名的檔名）。"},
    ),
    ("post", "/batches/validate"): EndpointDoc(
        summary="預檢（同步回傳，不上傳）",
        description=(
            "上傳前先檢查批次是否齊全。**只讀取，不寫入、不上傳**，結果直接回傳（不建立任務）。\n\n"
            "檢查項目：\n\n"
            "1. 輸入檔的副檔名與種類相符（`tms` 只收 `.csv`；`standard`、`pano` 只收 `.jsonl`、`.json`）；放錯的檔案會以 `WRONG_FILE_TYPE` 指出檔名。\n"
            "2. 輸入檔可以解析，並取出每筆資料的 `keyname`（交工 CSV 是 `KeyName` 欄位）。\n"
            "3. 每個 `keyname` 都有對應的影像 `{keyname}.jpg`；缺的列在 `missing_images`。\n"
            "4. 影像資料夾內有沒有子資料夾（不會遞迴讀取，會給警告）。\n"
            "5. 檔案大小在幾秒內沒有變動，避免檔案還在複製就開始上傳（`FILES_CHANGING`）。\n\n"
            "`ok` 為 `true` 才建議往下上傳。`resolved` 顯示實際解析到哪個資料夾，請確認是你要的。\n\n"
            "回填與 360 補寫不需要影像，可以把 `need_images` 設為 `false`。"
        ),
        errors=("UNAUTHORIZED", "VALIDATION_ERROR", "BATCH_NOT_FOUND", "AMBIGUOUS_NAME", "PATH_NOT_ALLOWED"),
        ok_description="預檢結果（有問題時 `ok` 為 `false`，仍回傳 `200`）",
        ok_example={
            "resolved": {"kind": "standard", "batch": "批次A", "input": "/volume/input/standard/批次A", "images": "/volume/images/standard/批次A"},
            "ok": False, "record_count": 1200, "image_count": 1198, "input_files": ["records.jsonl"],
            "missing_images": ["20261022023000000_000000007", "20261022023000000_000000008"],
            "errors": [{"code": "VALIDATION_ERROR", "message": "2 筆資料找不到對應影像（{keyname}.jpg）", "count": 2,
                        "examples": ["20261022023000000_000000007", "20261022023000000_000000008"]}],
            "warnings": [],
        },
        body_examples={
            "只給批次名稱": {"summary": "最常見的用法", "value": {"kind": "standard", "batch": "批次A"}},
            "回填不需要影像": {"summary": "回填或 360 補寫", "value": {"kind": "tms", "batch": "批次A", "need_images": False}},
            "分開指定": {"summary": "輸入與影像資料夾名稱不同", "value": {"kind": "standard", "input": "資料檔A", "images": "照片A"}},
        },
    ),
    ("get", "/files"): EndpointDoc(
        summary="唯讀瀏覽 input/、images/、video/",
        description=(
            "列出 `input/`、`images/` 或 `video/` 之下某個資料夾的內容（不遞迴），用來確認檔案有沒有放對位置。"
            "`video/` 放 360 前處理的原始影片，每個專案一個子資料夾。\n\n"
            "- 不給 `path`：回傳可以瀏覽的根（`input`、`images`、`video`）。\n"
            "- 只能瀏覽這三個位置。`state/`、`output/`、`logs/`、含 `..` 的路徑，或符號連結指向 volume 外的路徑，一律拒絕（`403 PATH_NOT_ALLOWED`，`details.allowed` 列出可瀏覽的位置）。\n"
            "- 最多列出 1000 筆，超過時 `truncated` 為 `true`。"
        ),
        errors=("UNAUTHORIZED", "PATH_NOT_ALLOWED", "BATCH_NOT_FOUND", "VALIDATION_ERROR"),
        ok_description="資料夾內容",
        ok_example={"path": "input/standard/批次A", "truncated": False, "entries": [
            {"name": "records.jsonl", "type": "file", "size": 482113, "modified": "2026-12-24T01:00:00+00:00"}]},
        params={"path": "相對於 volume 根目錄的路徑，例如 `input/tms`、`images/standard/批次A` 或 `video/專案A`。空白則列出可瀏覽的根。"},
    ),
    # ---------------- C. 平面
    ("post", "/tms/uploads"): EndpointDoc(
        summary="交工 CSV 上傳",
        description=(
            "上傳交工案的照片與屬性。輸入是 `input/tms/` 下的 CSV，影像是 `images/tms/` 下同一層的 `{KeyName}.jpg`。\n\n"
            "**預設是預演**（`dry_run: true`）：讀檔、依車種閾值切成序列、查資料庫去重，產生計畫，但**不送出任何寫入請求**。"
            "任務完成後查 `GET /jobs/{job_id}`：`result.plan` 列出每個序列會新建（`create`）、續傳（`resume`）或略過（`skip`），各有幾張。\n\n"
            "確認計畫無誤後，同一個請求改成 `\"dry_run\": false` 才會正式上傳。\n\n"
            "- `vehicle_type` 決定切序列的閾值：`CAR` 為 500 秒／200 公尺，`MOTORCYCLE` 為 300 秒／20 公尺。不填時用設定檔的車種。\n"
            "- `specified_dates` 只處理指定的日期；`cutoff_date` 略過比它更早的日期（兩者都給時以 `specified_dates` 為準）。**兩者都沒給就不篩日期**，不會沿用容器環境變數裡的舊值；實際生效的值在 `result.effective`。\n"
            "- 沒連到資料庫時預演查不到已上傳的照片，會在 `result.warnings` 出現 `DEDUP_NOT_CHECKED`，此時計畫不可信。\n"
            "- 結果 `result.outcome`：`ok`、`partial`（部分序列失敗，任務仍是 `succeeded`；排除原因後重新送出同一個請求即可補齊）、`failed`（全部失敗，任務為 `failed`）。"
        ),
        errors=("UNAUTHORIZED", "VALIDATION_ERROR", "BATCH_NOT_FOUND", "AMBIGUOUS_NAME", "PATH_NOT_ALLOWED", "IDEMPOTENCY_CONFLICT", "SERVICE_STOPPING"),
        ok_description="已建立任務（預演也一樣回 202）",
        ok_example={**ACCEPTED, "type": "tms_upload", "resolved": {"kind": "tms", "batch": "批次A", "input": "/volume/input/tms/批次A", "images": "/volume/images/tms/批次A"}},
        params={"Idempotency-Key": IDEMPOTENCY},
        body_examples={
            "預演": {"summary": "預設：只產生計畫", "value": {"batch": "批次A"}},
            "正式上傳": {"summary": "確認計畫無誤後", "value": {"batch": "批次A", "dry_run": False}},
            "機車並限定日期": {"summary": "指定車種與日期", "value": {
                "batch": "批次A", "vehicle_type": "MOTORCYCLE", "specified_dates": ["2026-10-22"], "dry_run": False}},
        },
    ),
    ("post", "/tms/backfills"): EndpointDoc(
        summary="交工：為已上傳的照片回填屬性",
        description=(
            "照片已經在 GeoVisio 時，補寫或更新它們的屬性：語意標籤、辨識框、方位角、`keyname`。**不上傳照片**，所以不需要影像資料夾。\n\n"
            "會依資料庫比對出已上傳的照片，只更新有差異的屬性；重跑不會重複寫入。**需要連到資料庫**。\n\n"
            "預設是預演（`dry_run: true`）：只計算並回報預計的變更數量（新增、刪除、更新各幾筆），不送出修改請求。\n\n"
            "`features` 可以覆寫要回填哪些屬性，只接受白名單內的布林；沒填的維持設定檔的值。"
        ),
        errors=("UNAUTHORIZED", "VALIDATION_ERROR", "BATCH_NOT_FOUND", "AMBIGUOUS_NAME", "PATH_NOT_ALLOWED", "IDEMPOTENCY_CONFLICT", "SERVICE_STOPPING"),
        ok_description="已建立任務",
        ok_example={**ACCEPTED, "type": "tms_backfill", "resolved": {"kind": "tms", "batch": "批次A", "input": "/volume/input/tms/批次A", "images": None}},
        params={"Idempotency-Key": IDEMPOTENCY},
        body_examples={
            "預演": {"summary": "預設：只預覽變更數量", "value": {"batch": "批次A"}},
            "只回填辨識框": {"summary": "真正寫入，且只更新辨識框", "value": {
                "batch": "批次A", "dry_run": False,
                "features": {"enable_semantics_upload": False, "enable_annotations_upload": True, "enable_heading_calculation": False}}},
        },
    ),
    ("post", "/standard/uploads"): EndpointDoc(
        summary="標準 JSONL 上傳",
        description=(
            "上傳標準格式的照片與屬性。輸入是 `input/standard/` 下的 `.jsonl`／`.json`，影像是 `images/standard/` 下同一層的 `{keyname}.jpg`。\n\n"
            "標準格式把序列、屬性與辨識框都寫在檔案內，所以**沒有 `vehicle_type`**。\n\n"
            "**預設是預演**（`dry_run: true`），只產生計畫、不寫入；確認後改成 `\"dry_run\": false` 才正式上傳。計畫與結果的讀法同 `POST /tms/uploads`。\n\n"
            "`use_upload_set` 使用 UploadSet API，請求數較少、速度較快，預設關閉。"
        ),
        errors=("UNAUTHORIZED", "VALIDATION_ERROR", "BATCH_NOT_FOUND", "AMBIGUOUS_NAME", "PATH_NOT_ALLOWED", "IDEMPOTENCY_CONFLICT", "SERVICE_STOPPING"),
        ok_description="已建立任務（預演也一樣回 202）",
        ok_example=ACCEPTED,
        params={"Idempotency-Key": IDEMPOTENCY},
        body_examples={
            "預演": {"summary": "預設：只產生計畫", "value": {"batch": "批次A"}},
            "正式上傳": {"summary": "確認計畫無誤後", "value": {"batch": "批次A", "dry_run": False}},
            "分開指定資料夾": {"summary": "輸入與影像資料夾名稱不同", "value": {"input": "資料檔A", "images": "照片A", "dry_run": False}},
        },
    ),
    ("post", "/standard/backfills"): EndpointDoc(
        summary="標準：為已上傳的照片回填屬性",
        description=(
            "照片已經在 GeoVisio 時，補寫或更新屬性（語意標籤、辨識框、方位角）。**不上傳照片**，不需要影像資料夾；需要連到資料庫。\n\n"
            "預設是預演，只回報預計的變更數量。用法與 `POST /tms/backfills` 相同。"
        ),
        errors=("UNAUTHORIZED", "VALIDATION_ERROR", "BATCH_NOT_FOUND", "AMBIGUOUS_NAME", "PATH_NOT_ALLOWED", "IDEMPOTENCY_CONFLICT", "SERVICE_STOPPING"),
        ok_description="已建立任務",
        ok_example={**ACCEPTED, "type": "standard_backfill", "resolved": {"kind": "standard", "batch": "批次A", "input": "/volume/input/standard/批次A", "images": None}},
        params={"Idempotency-Key": IDEMPOTENCY},
        body_examples={
            "預演": {"summary": "預設：只預覽變更數量", "value": {"batch": "批次A"}},
            "真正回填": {"summary": "確認後寫入", "value": {"batch": "批次A", "dry_run": False}},
        },
    ),
    # ---------------- D. 360
    ("post", "/pano/uploads"): EndpointDoc(
        summary="360 全景上傳",
        description=(
            "上傳 360 全景影像。輸入是 `input/pano/<批次>/` 下的 `records.jsonl`，影像是 `images/pano/<批次>/` 下的 JPG（兩邊的子資料夾同名，請求填 `batch` 即可）。\n\n"
            "**預設是預演**：只檢查與列出計畫，**不連線、不需要 token、不寫入**。\n\n"
            "**正式上傳（`dry_run: false`）必須同時給：**\n\n"
            "1. `confirm_target`：與設定的 GeoVisio 網址完全相同（例如 `http://192.168.61.1:3000`）。\n"
            "2. `title_prefix`：非空的序列標題前綴。\n\n"
            "另外目標網址的埠必須在白名單內（預設只有 `3000`）。任何一項不通過，**立刻回傳 `422 GUARD_REJECTED`，`details.guard` 指出是哪一道護欄，而且不會建立任務**。"
            "護欄無法由請求放寬：沒有任何欄位可以改埠、狀態資料夾或受保護序列。\n\n"
            "- `limit`：本次最多處理幾張（1 到 100）。\n"
            "- `concurrency`：並行數，只能是 1 或 2。\n"
            "- 續傳狀態存在服務固定的資料夾，**重跑同一個請求就會接續**，已上傳的不會重傳。\n\n"
            "**360 的正式上傳會影響正式環境，執行前請先取得負責人同意。**"
        ),
        errors=("UNAUTHORIZED", "VALIDATION_ERROR", "GUARD_REJECTED", "BATCH_NOT_FOUND", "AMBIGUOUS_NAME", "PATH_NOT_ALLOWED", "IDEMPOTENCY_CONFLICT", "SERVICE_STOPPING"),
        ok_description="已建立任務",
        ok_example={**ACCEPTED, "type": "pano_upload", "resolved": {"kind": "pano", "batch": "p1", "input": "/volume/input/pano/p1", "images": "/volume/images/pano/p1"}},
        params={"Idempotency-Key": IDEMPOTENCY},
        body_examples={
            "預演": {"summary": "預設：不連線、只檢查", "value": {"batch": "p1"}},
            "正式上傳": {"summary": "需要 confirm_target 與 title_prefix", "value": {
                "batch": "p1", "dry_run": False, "confirm_target": "http://192.168.61.1:3000", "title_prefix": "全景_", "limit": 100, "concurrency": 1}},
        },
    ),
    ("post", "/pano/annotate"): EndpointDoc(
        summary="360：補寫辨識框",
        description=(
            "為已上傳的 360 影像補寫辨識框。輸入是 `records_annotated.jsonl`（資料夾內有這個檔名就會自動選用，也可以用 `input` 指定單一檔案）。**不需要影像**。\n\n"
            "做法是重複執行安全的：已經寫過的辨識框會略過，不會重複寫入。\n\n"
            "預設是預演。真正執行（`dry_run: false`）需要 `confirm_target` 與非空的 `title_prefix`，規則同 `POST /pano/uploads`。\n\n"
            "`collection_id` 是備援：當本機狀態檔找不到照片或序列時，才用它指定目標序列；**受保護的永久公開序列一律拒絕**。"
        ),
        errors=("UNAUTHORIZED", "VALIDATION_ERROR", "GUARD_REJECTED", "BATCH_NOT_FOUND", "AMBIGUOUS_NAME", "PATH_NOT_ALLOWED", "IDEMPOTENCY_CONFLICT", "SERVICE_STOPPING"),
        ok_description="已建立任務",
        ok_example={**ACCEPTED, "type": "pano_annotate", "resolved": {"kind": "pano", "batch": "p1", "input": "/volume/input/pano/p1", "images": None}},
        params={"Idempotency-Key": IDEMPOTENCY},
        body_examples={
            "預演": {"summary": "預設", "value": {"batch": "p1"}},
            "真正補寫": {"summary": "需要 confirm_target 與 title_prefix", "value": {
                "batch": "p1", "dry_run": False, "confirm_target": "http://192.168.61.1:3000", "title_prefix": "全景_"}},
        },
    ),
    ("post", "/pano/heading"): EndpointDoc(
        summary="360：修正方位角",
        description=(
            "修正已上傳的 360 影像的方位角。輸入是 `records.jsonl`。**不需要影像**。\n\n"
            "預設是預演。真正執行（`dry_run: false`）需要 `confirm_target` 與非空的 `title_prefix`，規則與 `collection_id` 備援同 `POST /pano/annotate`。"
        ),
        errors=("UNAUTHORIZED", "VALIDATION_ERROR", "GUARD_REJECTED", "BATCH_NOT_FOUND", "AMBIGUOUS_NAME", "PATH_NOT_ALLOWED", "IDEMPOTENCY_CONFLICT", "SERVICE_STOPPING"),
        ok_description="已建立任務",
        ok_example={**ACCEPTED, "type": "pano_heading", "resolved": {"kind": "pano", "batch": "p1", "input": "/volume/input/pano/p1", "images": None}},
        params={"Idempotency-Key": IDEMPOTENCY},
        body_examples={
            "預演": {"summary": "預設", "value": {"batch": "p1"}},
            "真正修正": {"summary": "需要 confirm_target 與 title_prefix", "value": {
                "batch": "p1", "dry_run": False, "confirm_target": "http://192.168.61.1:3000", "title_prefix": "全景_"}},
        },
    ),
    ("post", "/pano/visibility"): EndpointDoc(
        summary="360：設定序列可見度",
        description=(
            "把 360 序列設為公開或隱藏。`visible` 為必填。\n\n"
            "- `visible: false`（隱藏）：照一般規則。\n"
            "- `visible: true`（**公開**）：真正執行（`dry_run: false`）時必須同時傳 `confirm_publish: true`，否則回傳 `422 GUARD_REJECTED`（`details.guard` 為 `confirm_publish`）。公開後任何人都看得到，**照片未經模糊處理**，請先確認。\n\n"
            "預設是預演。真正執行（`dry_run: false`）還需要 `confirm_target` 與非空的 `title_prefix`。受保護的永久公開序列一律拒絕變更。"
        ),
        errors=("UNAUTHORIZED", "VALIDATION_ERROR", "GUARD_REJECTED", "BATCH_NOT_FOUND", "AMBIGUOUS_NAME", "PATH_NOT_ALLOWED", "IDEMPOTENCY_CONFLICT", "SERVICE_STOPPING"),
        ok_description="已建立任務",
        ok_example={**ACCEPTED, "type": "pano_visibility", "resolved": {"kind": "pano", "batch": "p1", "input": "/volume/input/pano/p1", "images": None}},
        params={"Idempotency-Key": IDEMPOTENCY},
        body_examples={
            "預演公開": {"summary": "預設：只預覽", "value": {"batch": "p1", "visible": True}},
            "隱藏": {"summary": "真正執行：設為隱藏", "value": {
                "batch": "p1", "visible": False, "dry_run": False, "confirm_target": "http://192.168.61.1:3000", "title_prefix": "全景_"}},
            "公開": {"summary": "真正執行：設為公開（需 confirm_publish）", "value": {
                "batch": "p1", "visible": True, "confirm_publish": True, "dry_run": False,
                "confirm_target": "http://192.168.61.1:3000", "title_prefix": "全景_"}},
        },
    ),
    ("post", "/pano/verify"): EndpointDoc(
        summary="360：逐張驗證伺服器上的序列",
        description=(
            "把伺服器上某個序列的每一張照片，與你的 `records.jsonl` 逐張比對（方位角、辨識框，以及圖磚是否可讀；圖磚指網頁縮放瀏覽用的小圖塊）。**只發 GET，不寫入任何資料**，所以沒有 `dry_run`，也不需要 `confirm_target`。\n\n"
            "`collection_id` 為必填，是伺服器上的序列 ID（UUID）。\n\n"
            "驗證**完成但有項目未通過**時，任務仍是 `succeeded`，`result.passed` 為 `false`、`result.outcome` 為 `verification_failed`，完整報告在 `result.report`；"
            "只有驗證工具本身異常結束，任務才會是 `failed`（`CLI_FAILED`）。\n\n"
            "驗證任務可以與其他任務並行。"
        ),
        errors=("UNAUTHORIZED", "VALIDATION_ERROR", "BATCH_NOT_FOUND", "AMBIGUOUS_NAME", "PATH_NOT_ALLOWED", "IDEMPOTENCY_CONFLICT", "SERVICE_STOPPING"),
        ok_description="已建立任務",
        ok_example={**ACCEPTED, "type": "pano_verify", "dry_run": True, "resolved": {"kind": "pano", "batch": "p1", "input": "/volume/input/pano/p1", "images": None}},
        params={"Idempotency-Key": IDEMPOTENCY},
        body_examples={
            "預設": {"summary": "驗證整個序列", "value": {"batch": "p1", "collection_id": "11111111-2222-3333-4444-555555555555"}},
            "調整容許值": {"summary": "方位角容許 0.5 度、抽查 50 張圖磚", "value": {
                "batch": "p1", "collection_id": "11111111-2222-3333-4444-555555555555", "heading_tol": 0.5, "tile_sample": 50}},
        },
    ),
    ("get", "/pano/collections"): EndpointDoc(
        summary="本機登記的 360 序列",
        description=(
            "列出本機註冊表（狀態資料夾內的 `pano_collections.jsonl`）登記的 360 序列，並標示哪些是**受保護**的永久公開序列。**唯讀本機檔案，不連線。**\n\n"
            "用途：要用 `collection_id` 備援、驗證或設定可見度時，先在這裡查序列 ID。`unreadable_lines` 是無法解析的行數，不為 0 時請檢查註冊表檔案。"
        ),
        errors=("UNAUTHORIZED",),
        ok_description="登記的序列",
        ok_example={"items": [{"collection_id": "11111111-2222-3333-4444-555555555555", "sequence_id": "pano_20260101_080000",
                               "title": "全景_ [2026-01-01] Sequence: pano_20260101_080000", "created_at": "2026-12-24T01:00:00+00:00", "protected": False}],
                    "unreadable_lines": 0, "protected_ids": ["a581d3fe-7656-4dd9-a6e7-7ce04d7d2b2d", "f5b47c7f-93c8-47cc-b156-be79e661e10c"]},
    ),
    # ---------------- D2. 360 前處理
    ("post", "/pano/prepare"): EndpointDoc(
        summary="開始 360 前處理",
        description=(
            "把 Insta360 的原始影片轉成可上傳的全景照片。原始檔放在 `video/<專案>/`（只收**檔名**，不收路徑），"
            "輸出固定寫到 `output/prepare/<專案>/`，請求不能指定輸出位置。\n\n"
            "**預設是預演**：只列出將執行的步驟與前置檢查結果（工具是否可用、輸入檔大小、剩餘空間、是否已凍結、輸入與參數是否與先前相同），"
            "**不執行也不寫檔**。預覽和真正執行一樣停在方向確認為止，所以只會列出前四步（`result.will_stop_at_direction_check` 為 `true`）。\n\n"
            "**真正開始（`dry_run: false`）會依序做：**\n\n"
            "1. `telemetry`：讀 `.insv` 內嵌的 GPS。\n"
            "2. `select_frames`：依軌跡挑出要抽的影格（略過靜止的）。\n"
            "3. `extract`：用 `ffmpeg` 從 `.mp4` 逐張抽出全景 JPG（**影片轉照片就是這一步**）；可中斷續跑，進度在 `progress` 的 `done_pictures` 與 `total_pictures`。"
            "抽幀前先檢查 `.mp4`：解析度、影格率，以及**總長度要與 `.insv` 軌跡的時間跨度吻合**（容許 max(30 秒, 1%)），"
            "拿錯或截短的影片會在這裡被擋下（`CLI_FAILED`，`details.tail` 寫明實測與預期）。"
            "選用的 `expected_duration_sec`、`duration_tolerance_sec`、`expected_timecode` 可以自己指定預期值；不給就用軌跡推算，且不檢查 timecode。\n"
            "4. `geo_align`：算每張的位置與方位角，並產生方向檢查圖。\n\n"
            "**然後停在方向確認**：任務結果 `outcome` 為 `awaiting_direction_confirmation`（任務狀態仍是 `succeeded`）。"
            "用 `GET /pano/prepare/{project}/direction-check` 列出檢查圖、逐張看，確認『畫面中央是車頭』（前進時前方物體變大、向兩側擴張），"
            "再呼叫 `POST /pano/prepare/{job_id}/continue`。**沒有任何參數能略過這一步。**\n\n"
            "**安全檢查（不通過會立刻回傳錯誤，不建立任務）：**\n\n"
            "- 專案已凍結：`409 PREPARE_OUTPUT_FROZEN`。開始上傳後不得重產資料，需要重做請改用新的專案名稱。\n"
            "- 同一個專案名稱換了影片或參數：`409 PREPARE_PARAMS_MISMATCH`。前處理的完成標記不記錄參數，續跑會混用舊資料。\n"
            "- 同一專案已有進行中的前處理：`409 JOB_STATE_CONFLICT`。\n"
            "- 剩餘空間不足：`507 INSUFFICIENT_DISK_SPACE`（輸出約 7 GB，預設至少要有 15 GiB）。\n"
            "- 缺少 `ffmpeg` 等工具：`503 PREPARE_TOOLS_MISSING`。\n\n"
            "影片若在抽取式磁碟（例如相機記憶卡）上，Docker 無法掛載，`video/` 會是空的，請先複製到固定磁碟。"
        ),
        errors=("UNAUTHORIZED", "VALIDATION_ERROR", "BATCH_NOT_FOUND", "PATH_NOT_ALLOWED", "PREPARE_OUTPUT_FROZEN", "PREPARE_PARAMS_MISMATCH", "JOB_STATE_CONFLICT", "IDEMPOTENCY_CONFLICT", "SERVICE_STOPPING", "PREPARE_TOOLS_MISSING", "INSUFFICIENT_DISK_SPACE"),
        ok_description="已建立任務",
        ok_example={**ACCEPTED, "type": "pano_prepare", "resolved": {
            "kind": "video", "project": "專案A", "video_dir": "/volume/video/專案A",
            "insv": ["VID_20250527_105015_00_005.insv", "VID_20250527_105015_00_006.insv"],
            "mp4": "20250527_105015_005_006.mp4", "gpx": None,
            "output_dir": "/volume/output/prepare/專案A", "host_output_dir": "F:\\geovisio_volume\\output\\prepare\\專案A"}},
        params={"Idempotency-Key": IDEMPOTENCY},
        body_examples={
            "預演": {"summary": "預設：只列出步驟與前置檢查", "value": {
                "project": "專案A", "insv": ["VID_20250527_105015_00_005.insv", "VID_20250527_105015_00_006.insv"], "mp4": "20250527_105015_005_006.mp4",
                "sequence_id": "pano_projA", "sequence_title": "全景影像巡檢"}},
            "真正開始": {"summary": "會抽幀並停在方向確認", "value": {
                "project": "專案A", "insv": ["VID_20250527_105015_00_005.insv", "VID_20250527_105015_00_006.insv"], "mp4": "20250527_105015_005_006.mp4",
                "gpx": "20250527_105015_005_006.gpx", "sequence_id": "pano_projA", "sequence_title": "全景影像巡檢",
                "interval_sec": 1.0, "dry_run": False}},
        },
    ),
    ("post", "/pano/prepare/{job_id}/continue"): EndpointDoc(
        summary="確認方向，繼續前處理",
        description=(
            "你看過方向檢查圖、確認『畫面中央是車頭』之後，才呼叫這個端點。它會繼續做：\n\n"
            "5. `embed_metadata`：把 GPS、拍攝時間、方位角與全景標記寫進每張 JPG，並產出 `records.jsonl`。\n"
            "6. **凍結**：記錄 `records.jsonl` 與全部 JPG 的 SHA-256 到 `SHA256SUMS.txt`。\n\n"
            "凍結後可以用同一個專案名稱做 360 上傳（`POST /pano/uploads` 的 `batch` 填專案名稱，先預演）；"
            "**開始上傳後不得再重產 JSONL 或 JPG**。\n\n"
            "`job_id` 必須是**結果為 `awaiting_direction_confirmation` 的真正前處理任務**（不是預演），否則回傳 `409`。"
            "請求必須明確傳 `direction_confirmed: true`；不是 `true` 回傳 `422 GUARD_REJECTED`（`details.guard` 為 `direction_confirmed`）。"
            "方向錯了（通常是 Studio 匯出時開了方向鎖定）不要繼續：關閉方向鎖定重新匯出，並改用新的專案名稱。\n\n"
            "**輸出資料夾也必須仍然停在方向確認**：指紋相符、`geo_align` 的完成標記與方向檢查圖都還在。"
            "資料夾被刪掉或重建過（沒有新的檢查圖給你看）會回傳 `409 JOB_STATE_CONFLICT`，`details.problems` 列出缺少什麼；"
            "請重新開始前處理，看過新的檢查圖再確認。\n\n"
            "會建立**新任務**，`resumed_from` 指向原任務；確認的時間就是新任務的建立時間。"
        ),
        errors=("UNAUTHORIZED", "VALIDATION_ERROR", "GUARD_REJECTED", "JOB_NOT_FOUND", "JOB_STATE_CONFLICT", "PREPARE_OUTPUT_FROZEN", "PREPARE_PARAMS_MISMATCH", "IDEMPOTENCY_CONFLICT", "SERVICE_STOPPING", "PREPARE_TOOLS_MISSING", "INSUFFICIENT_DISK_SPACE"),
        ok_description="已建立任務",
        ok_example={**ACCEPTED, "type": "pano_prepare", "dry_run": False, "resolved": {
            "kind": "video", "project": "專案A", "video_dir": "/volume/video/專案A",
            "insv": ["VID_20250527_105015_00_005.insv", "VID_20250527_105015_00_006.insv"],
            "mp4": "20250527_105015_005_006.mp4", "gpx": None,
            "output_dir": "/volume/output/prepare/專案A", "host_output_dir": None}},
        params={"job_id": JOB_ID + "必須是停在方向確認的前處理任務。", "Idempotency-Key": IDEMPOTENCY},
        body_examples={"確認方向": {"summary": "我已看過方向檢查圖，畫面中央是車頭", "value": {"direction_confirmed": True}}},
    ),
    ("get", "/pano/prepare/{project}/direction-check"): EndpointDoc(
        summary="列出方向檢查圖",
        description=(
            "列出專案的方向檢查圖。前處理跑完 `geo_align` 之後才有。\n\n"
            "每組是**速度最高處、相隔約 3 秒的兩個影格**（`a` 較早、`b` 較晚），預設 3 組，每個影格各兩張，共約 12 張：\n\n"
            "| `variant` | 內容 | 怎麼看 |\n|---|---|---|\n"
            "| `front` | 畫面中央 1/4 寬的裁切 | 這是車頭方向。`a` 到 `b` 之間，前方物體應該變大、向兩側擴張 |\n"
            "| `full` | 整張縮成 1920×960 | 確認畫面沒有被旋轉或鏡射 |\n\n"
            "用 `GET /pano/prepare/{project}/direction-check/{name}` 取得圖片。**只列出白名單內的檔名**。"
        ),
        errors=("UNAUTHORIZED", "VALIDATION_ERROR", "BATCH_NOT_FOUND", "PATH_NOT_ALLOWED"),
        ok_description="方向檢查圖清單",
        ok_example={"project": "專案A", "count": 4, "items": [
            {"name": "pair1_a_front.jpg", "pair": 1, "role": "a", "variant": "front", "size_bytes": 412345},
            {"name": "pair1_a_full.jpg", "pair": 1, "role": "a", "variant": "full", "size_bytes": 301220},
            {"name": "pair1_b_front.jpg", "pair": 1, "role": "b", "variant": "front", "size_bytes": 415002},
            {"name": "pair1_b_full.jpg", "pair": 1, "role": "b", "variant": "full", "size_bytes": 300871}]},
        params={"project": PROJECT_HELP},
    ),
    ("get", "/pano/prepare/{project}/direction-check/{name}"): EndpointDoc(
        summary="取得單張方向檢查圖",
        description=(
            "回傳一張方向檢查圖（`image/jpeg`），Swagger 會直接顯示。`name` 必須是 `GET .../direction-check` 列出的檔名；"
            "其他檔名、含路徑分隔或 `..` 的一律拒絕，符號連結指向資料夾以外的也拒絕。\n\n"
            "這個端點和其他端點一樣**需要 `X-API-Key`**：瀏覽器直接開網址帶不了金鑰，所以請在 Swagger 裡看（先按 Authorize）。"
        ),
        errors=("UNAUTHORIZED", "VALIDATION_ERROR", "BATCH_NOT_FOUND", "PATH_NOT_ALLOWED"),
        ok_description="JPEG 圖片（`image/jpeg`）",
        params={"project": PROJECT_HELP, "name": "檢查圖檔名，例如 `pair1_a_front.jpg`（見 `GET .../direction-check`）。"},
    ),
    # ---------------- E. 任務
    ("get", "/jobs"): EndpointDoc(
        summary="任務列表（由新到舊）",
        description=(
            "列出任務，最新的在最前面。可以用 `status`、`type` 篩選。\n\n"
            "分頁：回傳的 `next_cursor` 不是 `null` 時，把它當作下一次請求的 `cursor`，直到 `next_cursor` 為 `null`。\n\n"
            "常用查法：`?status=failed` 找失敗的、`?status=interrupted` 找被中斷而可以接續的。"
        ),
        errors=("UNAUTHORIZED", "VALIDATION_ERROR"),
        ok_description="任務列表",
        params={
            "status": "只列出這個狀態的任務：`queued`、`running`、`succeeded`、`failed`、`cancelled`、`interrupted`。",
            "type": "只列出這個類型的任務，例如 `standard_upload`、`pano_verify`。",
            "limit": "每頁筆數，1 到 200，預設 50。",
            "cursor": "分頁游標：上一頁回傳的 `next_cursor`（上一頁最後一筆的任務 ID）。第一頁不用填。",
        },
    ),
    ("get", "/jobs/{job_id}"): EndpointDoc(
        summary="任務狀態、解析路徑、進度與結果",
        description=(
            "查詢單一任務。上傳是非同步的，**真正的結果都在這裡**。\n\n"
            "- `status`：`queued`、`running`、`succeeded`、`failed`、`cancelled`、`interrupted`。\n"
            "- `resolved`：實際解析到的輸入與影像資料夾，請確認是你要的。\n"
            "- `progress`：已完成與失敗的序列數、目前的序列；360 另有照片張數。\n"
            "- `result`：成功時的結果。預演有 `plan`；平面任務有 `stats`、`outcome`、`warnings`、`effective`（實際生效的設定）、`artifacts`。\n"
            "- `error`：失敗時的 `code`、`message`、`details`。全部序列失敗（`ALL_SEQUENCES_FAILED`）時 `result` 仍會保留。\n\n"
            "建議每隔數秒輪詢，直到 `status` 不是 `queued` 或 `running`。"
        ),
        errors=("UNAUTHORIZED", "JOB_NOT_FOUND"),
        ok_description="任務詳情",
        params={"job_id": JOB_ID},
    ),
    ("get", "/jobs/{job_id}/events"): EndpointDoc(
        summary="進度事件（以序號輪詢）",
        description=(
            "取得任務的進度事件，每個事件有遞增的序號 `seq`。\n\n"
            "輪詢方式：第一次不帶 `after`；之後把上一次回傳的 `last_seq` 當作 `after`，就只會拿到新的事件。"
            "一次最多回傳 `limit` 筆（預設 1000）；`has_more` 為 `true` 表示後面還有，請立刻用 `last_seq` 再取一次。"
            "取新事件的成本與新事件的數量成正比，不會隨事件總數變大。\n\n"
            "事件種類：`run_started`、`date_started`、`sequence_started`、`sequence_finished`、`sequence_error`、`pictures_progress`（360 的張數進度）、`run_finished`。"
        ),
        errors=("UNAUTHORIZED", "JOB_NOT_FOUND", "VALIDATION_ERROR"),
        ok_description="事件列表",
        params={
            "job_id": JOB_ID,
            "after": "只回傳序號大於此值的事件；不填或 0 表示從頭開始。",
            "limit": "最多回傳幾筆（1 到 5000，預設 1000）。還有更多時 `has_more` 為 `true`。",
        },
    ),
    ("get", "/jobs/{job_id}/logs"): EndpointDoc(
        summary="日誌尾端（純文字）",
        description=(
            "取得任務日誌的最後幾行，純文字。日誌只包含這個任務自己的訊息，不會混入其他並行任務。\n\n"
            "任務失敗時先看這裡。360 與驗證任務是子行程，它們的完整輸出在產出檔案 `pano_cli_output.log`（見 `GET /jobs/{job_id}/artifacts`）。"
        ),
        errors=("UNAUTHORIZED", "JOB_NOT_FOUND", "VALIDATION_ERROR"),
        ok_description="日誌（純文字；任務還沒產生日誌時為空字串）",
        params={"job_id": JOB_ID, "tail": "取最後幾行，1 到 5000，預設 200。"},
    ),
    ("get", "/jobs/{job_id}/artifacts"): EndpointDoc(
        summary="列出處理結果與失敗清單",
        description=(
            "列出任務的產出檔案，再用 `GET /jobs/{job_id}/artifacts/{name}` 下載。\n\n"
            "常見產出檔案：`result.json`（結果）、`plan.json`（預演的計畫）、`upload_failures.csv`（上傳失敗的照片清單，有失敗時才有）、"
            "`pano_cli_output.log`（360 子行程輸出）、`verify_report.json`（驗證報告）。"
        ),
        errors=("UNAUTHORIZED", "JOB_NOT_FOUND"),
        ok_description="產出檔案清單（沒有產出檔案時為空陣列）",
        params={"job_id": JOB_ID},
    ),
    ("get", "/jobs/{job_id}/artifacts/{name}"): EndpointDoc(
        summary="下載單一產出檔案",
        description=(
            "下載任務的某個產出檔案。`name` 只能是單層檔名（見 `GET /jobs/{job_id}/artifacts` 的清單）；含路徑分隔符號、`..` 或不存在的檔名一律回傳 `404`。\n\n"
            "`upload_failures.csv` 為 UTF-8（含 BOM），可以直接用 Excel 開啟。"
        ),
        errors=("UNAUTHORIZED", "JOB_NOT_FOUND"),
        ok_description="檔案內容（以附件方式下載）",
        params={"job_id": JOB_ID, "name": "產出檔案的檔名，例如 `result.json`、`upload_failures.csv`。"},
    ),
    ("post", "/jobs/{job_id}/cancel"): EndpointDoc(
        summary="取消任務",
        description=(
            "取消排隊中或執行中的任務。取消是協作式的：任務會在安全的地方停下，狀態變成 `cancelled`（用 `GET /jobs/{job_id}` 確認）。\n\n"
            "**取消是安全的**：上傳本來就可以續傳，已上傳的照片不受影響，之後可以用 `resume` 接續。\n\n"
            "已經結束的任務（`succeeded`、`failed` 等）不能取消，回傳 `409`。"
        ),
        errors=("UNAUTHORIZED", "JOB_NOT_FOUND", "JOB_STATE_CONFLICT"),
        ok_description="已送出取消；回傳取消當下的任務狀態（可能仍是 `running`，稍後會變成 `cancelled`）",
        params={"job_id": JOB_ID},
    ),
    ("post", "/jobs/{job_id}/resume"): EndpointDoc(
        summary="接續被中斷、失敗或取消的任務",
        description=(
            "為 `interrupted`、`failed` 或 `cancelled` 的任務**建立一個新任務**接續（原任務保持原樣），新任務沿用相同的類型、參數與解析結果，並記錄 `resumed_from`。\n\n"
            "已上傳的照片不會重傳：平面靠資料庫去重，360 靠狀態檔。\n\n"
            "典型情境：服務重啟後任務變成 `interrupted`；token 過期造成全部失敗後，更新 token 再 `resume`。\n\n"
            "`succeeded`、`queued`、`running` 的任務不能接續，回傳 `409`。部分失敗（`outcome` 為 `partial`）的任務狀態是 `succeeded`，所以也不能接續；請改為重新送出同一個上傳請求（不要沿用上次的 `Idempotency-Key`）。部分失敗（`outcome` 為 `partial`）的任務狀態是 `succeeded`，所以也不能接續；請改為重新送出同一個上傳請求（不要沿用上次的 `Idempotency-Key`）。"
        ),
        errors=("UNAUTHORIZED", "JOB_NOT_FOUND", "JOB_STATE_CONFLICT", "IDEMPOTENCY_CONFLICT", "SERVICE_STOPPING"),
        ok_description="已建立接續的新任務",
        ok_example=ACCEPTED,
        params={"job_id": "要接續的原任務 ID。", "Idempotency-Key": IDEMPOTENCY},
    ),
}


def apply_docs(schema: dict[str, Any]) -> dict[str, Any]:
    """把說明套進 FastAPI 產生的 OpenAPI 規格（就地修改並回傳）。"""
    from src.service.api.schemas import ErrorOut

    schema.setdefault("components", {}).setdefault("schemas", {})["ErrorOut"] = ErrorOut.model_json_schema(
        ref_template="#/components/schemas/{model}"
    )
    paths = schema["paths"]
    for (method, path), doc in ENDPOINTS.items():
        operation = paths[API_PREFIX + path][method]
        operation["summary"] = doc.summary
        operation["description"] = doc.description

        responses = operation.setdefault("responses", {})
        ok_status = "202" if "202" in responses else "200"
        ok = responses.setdefault(ok_status, {})
        ok["description"] = doc.ok_description
        if doc.ok_example is not None:
            content = ok.setdefault("content", {}).setdefault("application/json", {})
            content["example"] = doc.ok_example
        for status, extra in doc.extra_responses.items():
            responses[status] = extra
        for status, entry in error_responses(*doc.errors).items():
            if status == "422" and "422" in responses:
                # FastAPI 預設的 422 說明；換成本服務實際的統一錯誤格式
                responses["422"] = entry
            else:
                responses.setdefault(status, entry)

        for parameter in operation.get("parameters", []):
            text = doc.params.get(parameter["name"])
            if text:
                parameter["description"] = text

        if doc.body_examples and "requestBody" in operation:
            operation["requestBody"]["content"]["application/json"]["examples"] = doc.body_examples
    return schema
