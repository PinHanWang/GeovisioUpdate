"""
全域設定模組

優先順序：.env 環境變數 > config.toml > 程式碼內建預設值
- 環境特定值（URL、路徑、Token）：只在 .env 設定
- 可調校參數（速度、批次、重試）：預設值在 config.toml，需要時可在 .env 覆蓋
"""

import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Optional, Sequence
from urllib.parse import urlparse
from dotenv import load_dotenv

load_dotenv()


# ============================================================
# TOML 設定載入
# ============================================================
_CONFIG_FILE = Path(__file__).parent.parent.parent / "config.toml"


def _load_toml() -> dict:
    if not _CONFIG_FILE.exists():
        return {}
    if sys.version_info >= (3, 11):
        import tomllib
        with open(_CONFIG_FILE, "rb") as f:
            return tomllib.load(f)
    try:
        import tomli
        with open(_CONFIG_FILE, "rb") as f:
            return tomli.load(f)
    except ImportError:
        print("警告: 找不到 tomli 套件，請執行 pip install tomli")
        return {}


_cfg = _load_toml()


def _cfg_get(path: str):
    """以點分隔路徑取得 TOML 設定值，例如 'upload.max_concurrent'"""
    val = _cfg
    for part in path.split("."):
        if isinstance(val, dict) and part in val:
            val = val[part]
        else:
            return None
    return val


def _env_int(env_key: str, cfg_path: str, default: int) -> int:
    v = os.getenv(env_key)
    if v is not None:
        return int(v)
    c = _cfg_get(cfg_path)
    return int(c) if c is not None else default


def _env_bool(env_key: str, cfg_path: str, default: bool) -> bool:
    v = os.getenv(env_key)
    if v is not None:
        return v.lower() == "true"
    c = _cfg_get(cfg_path)
    return bool(c) if c is not None else default


def _env_str(env_key: str, cfg_path: str, default: str) -> str:
    v = os.getenv(env_key)
    if v is not None:
        return v
    c = _cfg_get(cfg_path)
    return str(c) if c is not None else default


def _env_float(env_key: str, cfg_path: str, default: float) -> float:
    v = os.getenv(env_key)
    if v is not None:
        return float(v)
    c = _cfg_get(cfg_path)
    return float(c) if c is not None else default


# ============================================================
@dataclass(frozen=True)
class BatchTier:
    """單一序列大小分級的批次配置"""
    name: str
    batch_size: int
    batch_delay: int
    max_concurrent: int


# ============================================================
class Settings:
    """應用程式設定 — 集中管理所有設定值"""

    # ========================================
    # GeoVisio API 設定（必填，.env 設定）
    # ========================================
    TMS_GEOVISIO_URL: str = os.getenv("TMS_GEOVISIO_URL", "")

    # ========================================
    # 認證設定（.env 設定）
    # ========================================
    ENABLE_AUTH: bool = os.getenv("ENABLE_AUTH", "false").lower() == "true"
    GEOVISIO_API_TOKEN: str = os.getenv("GEOVISIO_API_TOKEN", "")

    # ========================================
    # 檔案路徑設定（必填，.env 設定）
    # ========================================
    CSV_FOLDER_PATH: Optional[str] = os.getenv("CSV_FOLDER_PATH")
    CSV_FILE_PATH: Optional[str] = os.getenv("CSV_FILE_PATH")
    IMAGE_BASE_PATH: Optional[str] = os.getenv("IMAGE_BASE_PATH")

    # ========================================
    # 資料庫設定（必填，.env 設定）
    # ========================================
    DATABASE_URL: Optional[str] = os.getenv("DATABASE_URL")

    # ========================================
    # 專案與資料預處理設定（.env 設定）
    # ========================================
    PROJECT_NAME: str = os.getenv("PROJECT_NAME", "DefaultProject")
    VEHICLE_TYPE: str = os.getenv("VEHICLE_TYPE", "CAR")

    # ========================================
    # 日期過濾設定（.env 設定，每次執行可能不同）
    # ========================================
    SPECIFIED_DATES: Optional[str] = os.getenv("SPECIFIED_DATES", "")
    CUTOFF_DATE: Optional[str] = os.getenv("CUTOFF_DATE", "")

    # ========================================
    # Discord 通知（選用，.env 設定）
    # ========================================
    DISCORD_BOT_TOKEN: Optional[str] = os.getenv("DISCORD_BOT_TOKEN")
    DISCORD_CHANNEL_ID: Optional[str] = os.getenv("DISCORD_CHANNEL_ID")

    # ========================================
    # Docker 監控 — 主機位址
    # ========================================
    # GeoVisio API 與 Docker 監控主機目前部署上總是同一台，
    # 直接從 TMS_GEOVISIO_URL 解析 hostname，不再需要獨立設定
    DOCKER_TARGET_IP: str = urlparse(TMS_GEOVISIO_URL).hostname or ""

    # ========================================
    # 上傳核心參數（config.toml，可用 .env 覆蓋）
    # ========================================
    PIPELINE_MODE: str          = _env_str("PIPELINE_MODE",          "upload.pipeline_mode",        "upload")
    INPUT_ADAPTER: str          = _env_str("INPUT_ADAPTER",          "upload.input_adapter",        "tms_csv")
    DEFAULT_IMAGE_WIDTH: int    = _env_int("DEFAULT_IMAGE_WIDTH",    "upload.default_image_width",  1920)
    DEFAULT_IMAGE_HEIGHT: int   = _env_int("DEFAULT_IMAGE_HEIGHT",   "upload.default_image_height", 1080)
    MAX_CONCURRENT_UPLOADS: int = _env_int("MAX_CONCURRENT_UPLOADS", "upload.max_concurrent", 10)
    UPLOAD_TIMEOUT: int        = _env_int("UPLOAD_TIMEOUT",          "upload.timeout",        60)
    # 上傳後等待照片處理完成（geovisio:status = ready）才寫屬性的最長秒數
    ITEM_READY_TIMEOUT: int    = _env_int("ITEM_READY_TIMEOUT",      "upload.item_ready_timeout", 60)
    COLLECTION_REUSE_TIME_MARGIN: int = _env_int("COLLECTION_REUSE_TIME_MARGIN", "upload.collection_reuse_time_margin", 600)
    SEQUENCE_DELAY: int        = _env_int("SEQUENCE_DELAY",          "upload.sequence_delay", 2)
    BATCH_DELAY: int           = _env_int("BATCH_DELAY",             "upload.batch_delay",    120)

    # ========================================
    # 連線設定（config.toml，可用 .env 覆蓋）
    # ========================================
    MAX_POOL_SIZE: int      = _env_int("MAX_POOL_SIZE",      "connection.max_pool_size",    20)
    DNS_CACHE_TTL: int      = _env_int("DNS_CACHE_TTL",      "connection.dns_cache_ttl",    300)
    CONNECT_TIMEOUT: int    = _env_int("CONNECT_TIMEOUT",    "connection.connect_timeout",  10)
    READ_TIMEOUT: int       = _env_int("READ_TIMEOUT",       "connection.read_timeout",     60)
    KEEPALIVE_TIMEOUT: int  = _env_int("KEEPALIVE_TIMEOUT",  "connection.keepalive_timeout", 30)

    # ========================================
    # 重試設定（config.toml，可用 .env 覆蓋）
    # ========================================
    RETRY_ATTEMPTS: int  = _env_int("RETRY_ATTEMPTS",  "retry.attempts",  3)
    RETRY_MIN_WAIT: int  = _env_int("RETRY_MIN_WAIT",  "retry.min_wait",  1)
    RETRY_MAX_WAIT: int  = _env_int("RETRY_MAX_WAIT",  "retry.max_wait",  30)

    # ========================================
    # 批次處理策略（config.toml，可用 .env 覆蓋）
    # ========================================
    SEQUENCE_SMALL_THRESHOLD: int  = _env_int("SEQUENCE_SMALL_THRESHOLD",  "batch.small_threshold",  500)
    SEQUENCE_MEDIUM_THRESHOLD: int = _env_int("SEQUENCE_MEDIUM_THRESHOLD", "batch.medium_threshold", 2000)

    # 三個分級的批次配置整合成一個 tuple，取代原本 9 個扁平常數。
    # env var 名稱與 config.toml 的 key 都維持不變，只有 Python 端的存取方式改變。
    BATCH_TIERS: tuple = (
        BatchTier(
            "小型序列",
            _env_int("BATCH_SIZE_SMALL", "batch.small.size", 100),
            _env_int("BATCH_DELAY_SMALL", "batch.small.delay", 5),
            _env_int("CONCURRENT_SMALL", "batch.small.concurrent", 5),
        ),
        BatchTier(
            "中型序列",
            _env_int("BATCH_SIZE_MEDIUM", "batch.medium.size", 50),
            _env_int("BATCH_DELAY_MEDIUM", "batch.medium.delay", 10),
            _env_int("CONCURRENT_MEDIUM", "batch.medium.concurrent", 3),
        ),
        BatchTier(
            "大型序列",
            _env_int("BATCH_SIZE_LARGE", "batch.large.size", 30),
            _env_int("BATCH_DELAY_LARGE", "batch.large.delay", 15),
            _env_int("CONCURRENT_LARGE", "batch.large.concurrent", 2),
        ),
    )

    # ========================================
    # 資源監控閾值（config.toml，可用 .env 覆蓋）
    # ========================================
    JOB_QUEUE_SAFE_THRESHOLD: int    = _env_int("JOB_QUEUE_SAFE_THRESHOLD",    "monitor.job_queue_safe_threshold",    200)
    JOB_QUEUE_WARNING_THRESHOLD: int = _env_int("JOB_QUEUE_WARNING_THRESHOLD", "monitor.job_queue_warning_threshold", 1000)
    RESOURCE_CHECK_INTERVAL: int     = _env_int("RESOURCE_CHECK_INTERVAL",     "monitor.resource_check_interval",     60)
    RESOURCE_QUEUE_CACHE_TTL: int    = _env_int("RESOURCE_QUEUE_CACHE_TTL",    "monitor.resource_query_cache_ttl",    5)

    # ========================================
    # 去重檢查設定（config.toml，可用 .env 覆蓋）
    # ========================================
    DEDUP_MAX_CACHE_SIZE: int  = _env_int("DEDUP_MAX_CACHE_SIZE",  "dedup.max_cache_size",  100000)
    # 預載量不該超過快取容量，固定取快取容量的一半，不需要獨立設定
    DEDUP_PRELOAD_LIMIT: int   = DEDUP_MAX_CACHE_SIZE // 2
    DEDUP_FAILURE_BEHAVIOR: str = _env_str("DEDUP_FAILURE_BEHAVIOR", "dedup.failure_behavior", "continue")

    # ========================================
    # 功能開關（config.toml，可用 .env 覆蓋）
    # ========================================
    ENABLE_DEDUPLICATION: bool           = _env_bool("ENABLE_DEDUPLICATION",           "features.enable_deduplication",           True)
    ENABLE_MD5_CHECK: bool               = _env_bool("ENABLE_MD5_CHECK",               "features.enable_md5_check",               True)
    ENABLE_RESOURCE_MONITOR: bool        = _env_bool("ENABLE_RESOURCE_MONITOR",        "features.enable_resource_monitor",        True)
    ENABLE_SEMANTICS_UPLOAD: bool        = _env_bool("ENABLE_SEMANTICS_UPLOAD",        "features.enable_semantics_upload",        True)
    ENABLE_COLLECTION_SEMANTICS_UPLOAD: bool = _env_bool("ENABLE_COLLECTION_SEMANTICS_UPLOAD", "features.enable_collection_semantics_upload", True)
    ENABLE_KEYNAME_SEMANTIC: bool        = _env_bool("ENABLE_KEYNAME_SEMANTIC",        "features.enable_keyname_semantic",        True)
    ENABLE_AI_PERCENTAGE_SEMANTIC: bool  = _env_bool("ENABLE_AI_PERCENTAGE_SEMANTIC",  "features.enable_ai_percentage_semantic",  True)
    ENABLE_ANNOTATIONS_UPLOAD: bool      = _env_bool("ENABLE_ANNOTATIONS_UPLOAD",      "features.enable_annotations_upload",      True)
    ENABLE_HEADING_CALCULATION: bool     = _env_bool("ENABLE_HEADING_CALCULATION",     "features.enable_heading_calculation",     True)
    OVERWRITE_EXISTING_SEMANTICS: bool   = _env_bool("OVERWRITE_EXISTING_SEMANTICS",   "features.overwrite_existing_semantics",   True)
    OVERWRITE_EXISTING_ANNOTATIONS: bool = _env_bool("OVERWRITE_EXISTING_ANNOTATIONS", "features.overwrite_existing_annotations", True)
    BACKFILL_DRY_RUN: bool               = _env_bool("BACKFILL_DRY_RUN",               "features.backfill_dry_run",               False)
    USE_UPLOAD_SET_API: bool             = _env_bool("USE_UPLOAD_SET_API",             "features.use_upload_set_api",             False)
    DEFAULT_VISIBILITY: str              = _env_str("DEFAULT_VISIBILITY",              "upload.default_visibility",              "anyone")
    RELATIVE_HEADING: float              = _env_float("RELATIVE_HEADING",              "upload.relative_heading",                0.0)
    UPLOAD_SET_POLL_MIN_SECONDS: int     = _env_int("UPLOAD_SET_POLL_MIN_SECONDS",     "upload.upload_set_poll_min_seconds",     600)
    UPLOAD_SET_POLL_SECONDS_PER_PHOTO: float = _env_float("UPLOAD_SET_POLL_SECONDS_PER_PHOTO", "upload.upload_set_poll_seconds_per_photo", 2.0)

    # ========================================
    # Docker 容器監控 — 調校值（config.toml，可用 .env 覆蓋）
    # ========================================
    DOCKER_CONTAINER_NAME: str       = _env_str("DOCKER_CONTAINER_NAME",       "docker.container_name",         "geovisio_dev-api-1")
    MONITOR_INTERVAL: int            = _env_int("MONITOR_INTERVAL",            "docker.monitor_interval",       300)
    MONITOR_MEM_THRESHOLD_MB: int    = _env_int("MONITOR_MEM_THRESHOLD_MB",    "docker.monitor_mem_threshold_mb", 3072)

    # ========================================
    # 標準資料轉接器 (StandardSchemaAdapter) 設定
    # ========================================
    STANDARD_TIME_THRESHOLD: float     = _env_float("STANDARD_TIME_THRESHOLD",     "adapter.standard.default_time_threshold",     300.0)
    STANDARD_DISTANCE_THRESHOLD: float = _env_float("STANDARD_DISTANCE_THRESHOLD", "adapter.standard.default_distance_threshold", 100.0)
    STANDARD_PROJECT_NAME: str         = _env_str("STANDARD_PROJECT_NAME",         "adapter.standard.default_project_name",         "StandardUpload")
    STANDARD_TIMEZONE: str             = _env_str("STANDARD_TIMEZONE",             "adapter.standard.timezone",                     "Asia/Taipei")
    STANDARD_AUTO_HEADING: bool        = _env_bool("STANDARD_AUTO_HEADING",        "adapter.standard.auto_heading",                True)
    STANDARD_FALLBACK_IMAGE_SIZE: Optional[list[int]] = _cfg_get("adapter.standard.fallback_image_size")

    # ========================================
    # 360 影片前處理 (src/video/) 設定
    # ========================================
    # 環境特定值（路徑與外部工具，.env 設定；輸出預設空，不可指向 D 槽）
    VIDEO_PREP_INPUT_DIR: str  = os.getenv("VIDEO_PREP_INPUT_DIR", "")
    VIDEO_PREP_OUTPUT_DIR: str = os.getenv("VIDEO_PREP_OUTPUT_DIR", "")
    EXIFTOOL_PATH: str         = os.getenv("EXIFTOOL_PATH", "exiftool")
    FFMPEG_PATH: str           = os.getenv("FFMPEG_PATH", "ffmpeg")
    FFPROBE_PATH: str          = os.getenv("FFPROBE_PATH", "ffprobe")

    # 可調校參數（config.toml [video_prep]，可用 .env 覆蓋）
    VIDEO_PREP_EXTRACT_INTERVAL_SEC: float    = _env_float("VIDEO_PREP_EXTRACT_INTERVAL_SEC",    "video_prep.extract_interval_sec",    1.0)
    VIDEO_PREP_HEADING_WINDOW_SEC: float      = _env_float("VIDEO_PREP_HEADING_WINDOW_SEC",      "video_prep.heading_window_sec",      3.0)
    VIDEO_PREP_HEADING_OFFSET_DEG: float      = _env_float("VIDEO_PREP_HEADING_OFFSET_DEG",      "video_prep.heading_offset_deg",      0.0)
    VIDEO_PREP_HEADING_MIN_SPEED_KMH: float   = _env_float("VIDEO_PREP_HEADING_MIN_SPEED_KMH",   "video_prep.heading_min_speed_kmh",   2.0)
    VIDEO_PREP_FRAME_RATE_NUM: int            = _env_int("VIDEO_PREP_FRAME_RATE_NUM",            "video_prep.frame_rate_num",          30000)
    VIDEO_PREP_FRAME_RATE_DEN: int            = _env_int("VIDEO_PREP_FRAME_RATE_DEN",            "video_prep.frame_rate_den",          1001)
    VIDEO_PREP_EXPECTED_WIDTH: int            = _env_int("VIDEO_PREP_EXPECTED_WIDTH",            "video_prep.expected_width",          7680)
    VIDEO_PREP_EXPECTED_HEIGHT: int           = _env_int("VIDEO_PREP_EXPECTED_HEIGHT",           "video_prep.expected_height",         3840)
    VIDEO_PREP_EXPECTED_TIMECODE_CHECK: bool  = _env_bool("VIDEO_PREP_EXPECTED_TIMECODE_CHECK",  "video_prep.expected_timecode_check", True)
    VIDEO_PREP_MIN_MOVE_M: float              = _env_float("VIDEO_PREP_MIN_MOVE_M",              "video_prep.min_move_m",              2.0)
    VIDEO_PREP_MANDATORY_EXCLUSION_SEC: float = _env_float("VIDEO_PREP_MANDATORY_EXCLUSION_SEC", "video_prep.mandatory_exclusion_sec", 0.5)

    # ========================================
    # 360 全景上傳 (src/pano/) 設定
    # ========================================
    # 環境特定值（狀態檔資料夾，.env 設定；預設空，不可指向 D 槽或 repo 內）
    PANO_STATE_DIR: str = os.getenv("PANO_STATE_DIR", "")

    # 可調校與護欄參數（config.toml [pano]；埠白名單／黑名單 fail-closed，缺漏時退回安全預設）
    PANO_TITLE_PREFIX: str              = _env_str("PANO_TITLE_PREFIX",         "pano.title_prefix",         "__test_360_")
    PANO_MAX_CONCURRENT: int            = _env_int("PANO_MAX_CONCURRENT",       "pano.max_concurrent",       1)
    PANO_MAX_PICTURES_PER_RUN: int      = _env_int("PANO_MAX_PICTURES_PER_RUN", "pano.max_pictures_per_run", 100)
    PANO_ALLOWED_PORTS: tuple[int, ...] = tuple(int(p) for p in (_cfg_get("pano.allowed_ports") or (3000,)))
    PANO_BLOCKED_PORTS: tuple[int, ...] = tuple(int(p) for p in (_cfg_get("pano.blocked_ports") or (5000, 5001, 5446)))
    PANO_SEND_GPANO_OVERRIDES: bool     = _env_bool("PANO_SEND_GPANO_OVERRIDES", "pano.send_gpano_overrides", False)
    PANO_SEND_HEADING_OVERRIDE: bool    = _env_bool("PANO_SEND_HEADING_OVERRIDE", "pano.send_heading_override", True)
    PANO_IS_BLURRED: bool               = _env_bool("PANO_IS_BLURRED",           "pano.is_blurred",           True)
    PANO_WRITE_ANNOTATIONS: bool        = _env_bool("PANO_WRITE_ANNOTATIONS",        "pano.write_annotations",        True)
    PANO_MAX_ANNOTATIONS_PER_PICTURE: int = _env_int("PANO_MAX_ANNOTATIONS_PER_PICTURE", "pano.max_annotations_per_picture", 100)
    PANO_HIDE_NEW_SEQUENCES: bool       = _env_bool("PANO_HIDE_NEW_SEQUENCES",       "pano.hide_new_sequences",       False)
    PANO_PROTECTED_COLLECTION_IDS: tuple[str, ...] = tuple(str(cid).strip().lower() for cid in (_cfg_get("pano.protected_collection_ids") if _cfg_get("pano.protected_collection_ids") is not None else ("a581d3fe-7656-4dd9-a6e7-7ce04d7d2b2d", "f5b47c7f-93c8-47cc-b156-be79e661e10c")) if str(cid).strip())
    PANO_INTER_PICTURE_DELAY_SEC: float = _env_float("PANO_INTER_PICTURE_DELAY_SEC", "pano.inter_picture_delay_sec", 0.0)
    PANO_PAUSE_EVERY_N: int             = _env_int("PANO_PAUSE_EVERY_N",             "pano.pause_every_n",           0)
    PANO_PAUSE_SEC: float               = _env_float("PANO_PAUSE_SEC",               "pano.pause_sec",               0.0)
    PANO_MAX_CONSECUTIVE_FAILURES: int  = _env_int("PANO_MAX_CONSECUTIVE_FAILURES",  "pano.max_consecutive_failures", 5)
    PANO_VERIFY_HEADING_AT_END: bool    = _env_bool("PANO_VERIFY_HEADING_AT_END",    "pano.verify_heading_at_end",   True)
    PANO_HEADING_TOLERANCE_DEG: float   = _env_float("PANO_HEADING_TOLERANCE_DEG",   "pano.heading_tolerance_deg",   1.0)

    # ========================================
    # 上傳 API 服務 (src/service/) 設定
    # ========================================
    # 環境特定值（.env 設定）：掛載的 volume 位置與 API 金鑰（空字串表示尚未設定，服務拒絕啟動）
    SERVICE_VOLUME_DIR: str = os.getenv("SERVICE_VOLUME_DIR", "/volume")
    SERVICE_API_KEY: str    = os.getenv("SERVICE_API_KEY", "")
    # 綁定位置與埠（本機預設只綁 127.0.0.1；容器內由 compose 設成 0.0.0.0，再由 compose 只發布到主機的 127.0.0.1）
    SERVICE_BIND_HOST: str  = os.getenv("SERVICE_BIND_HOST", "127.0.0.1")
    SERVICE_PORT: int       = int(os.getenv("SERVICE_PORT", "8000"))
    # 主機端 volume 的標籤（例如 F:\geovisio_volume），容器內無法得知，由 compose 傳入，供 GET /mounts 顯示給人核對
    SERVICE_HOST_VOLUME_LABEL: str = os.getenv("SERVICE_HOST_VOLUME_LABEL", "")

    # 可調校參數（config.toml [service]，可用 .env 覆蓋）
    SERVICE_WRITE_CONCURRENCY: int = _env_int("SERVICE_WRITE_CONCURRENCY", "service.write_concurrency", 1)
    SERVICE_READ_CONCURRENCY: int  = _env_int("SERVICE_READ_CONCURRENCY",  "service.read_concurrency",  2)
    SERVICE_STABLE_SECONDS: float  = _env_float("SERVICE_STABLE_SECONDS",  "service.stable_seconds",    3.0)
    # 360 前處理開始前，輸出位置至少要有的剩餘空間（GiB）。輸出約 7 GB（抽幀＋寫入中繼資料後的複本），留餘裕
    SERVICE_PREPARE_MIN_FREE_GIB: float = _env_float("SERVICE_PREPARE_MIN_FREE_GIB", "service.prepare_min_free_gib", 15.0)

    # ============================================================

    @classmethod
    def get_specified_dates(cls) -> list:
        """解析 SPECIFIED_DATES 為 datetime.date 列表"""
        import datetime

        if not cls.SPECIFIED_DATES:
            return []

        dates = []
        for date_str in cls.SPECIFIED_DATES.split(","):
            date_str = date_str.strip()
            if date_str:
                try:
                    dates.append(datetime.datetime.strptime(date_str, "%Y-%m-%d").date())
                except ValueError:
                    print(f"警告: 日期格式錯誤: {date_str}")

        return sorted(set(dates))

    @classmethod
    def get_csv_files(cls, extensions: Sequence[str] = (".csv",)) -> list:
        """
        取得要處理的輸入檔案列表

        優先順序:
        1. CSV_FOLDER_PATH — 掃描資料夾內符合 `extensions` 的檔案（不遞迴、不分大小寫、依檔名排序）
        2. CSV_FILE_PATH   — 單一檔案（不限副檔名）

        Args:
            extensions: 資料夾掃描要收的副檔名。預設只收 `.csv`（向下相容，交工案不受影響）；
                由管線依目前 Adapter 的 `input_extensions` 傳入，例如標準格式為 `.jsonl`、`.json`。
        """
        if cls.CSV_FOLDER_PATH:
            folder = Path(cls.CSV_FOLDER_PATH)
            if not folder.exists():
                print(f"錯誤: 輸入資料夾不存在: {folder}")
                return []
            wanted = {ext.lower() for ext in extensions}
            csv_files = sorted(
                (p for p in folder.iterdir() if p.is_file() and p.suffix.lower() in wanted),
                key=lambda p: p.name,
            )
            if not csv_files:
                print(f"警告: 輸入資料夾內無 {'、'.join(sorted(wanted))} 檔案: {folder}")
            return csv_files

        if cls.CSV_FILE_PATH:
            p = Path(cls.CSV_FILE_PATH)
            if p.exists():
                return [p]
            print(f"錯誤: CSV 檔案不存在: {p}")
            return []

        return []

    @classmethod
    def get_auth_config(cls) -> Optional[dict]:
        if not cls.ENABLE_AUTH:
            return None

        if not cls.GEOVISIO_API_TOKEN:
            print("警告: ENABLE_AUTH=true 但 GEOVISIO_API_TOKEN 未設定")
            return None

        return {"static_token": cls.GEOVISIO_API_TOKEN}

    @classmethod
    def validate(cls) -> bool:
        """驗證必要設定"""
        errors = []

        if not cls.TMS_GEOVISIO_URL:
            errors.append("TMS_GEOVISIO_URL 未設定")

        if not cls.CSV_FOLDER_PATH and not cls.CSV_FILE_PATH:
            errors.append("CSV_FOLDER_PATH 或 CSV_FILE_PATH 至少需設定一個")

        if cls.PIPELINE_MODE.lower() != "backfill" and not cls.IMAGE_BASE_PATH:
            errors.append("IMAGE_BASE_PATH 未設定")

        if cls.PIPELINE_MODE.lower() == "backfill" and not cls.DATABASE_URL:
            errors.append("PIPELINE_MODE=backfill 時必須設定 DATABASE_URL")

        if cls.ENABLE_AUTH and not cls.GEOVISIO_API_TOKEN:
            errors.append("ENABLE_AUTH=true 但 GEOVISIO_API_TOKEN 未設定")

        valid_visibilities = {"anyone", "logged-only", "owner-only"}
        if cls.DEFAULT_VISIBILITY not in valid_visibilities:
            errors.append(f"DEFAULT_VISIBILITY 必須為 {sorted(valid_visibilities)} 之一，目前為: {cls.DEFAULT_VISIBILITY}")

        if cls.UPLOAD_SET_POLL_MIN_SECONDS <= 0:
            errors.append(f"UPLOAD_SET_POLL_MIN_SECONDS 必須大於 0，目前為: {cls.UPLOAD_SET_POLL_MIN_SECONDS}")
        if cls.UPLOAD_SET_POLL_SECONDS_PER_PHOTO < 0:
            errors.append(f"UPLOAD_SET_POLL_SECONDS_PER_PHOTO 不可為負數，目前為: {cls.UPLOAD_SET_POLL_SECONDS_PER_PHOTO}")

        if errors:
            for error in errors:
                print(f"設定錯誤: {error}")
            return False

        return True

    @classmethod
    def get_batch_config(cls, size: int) -> dict:
        """根據序列大小取得批次配置"""
        if size < cls.SEQUENCE_SMALL_THRESHOLD:
            tier = cls.BATCH_TIERS[0]
            description = f"{tier.name} (< {cls.SEQUENCE_SMALL_THRESHOLD} 張)"
        elif size < cls.SEQUENCE_MEDIUM_THRESHOLD:
            tier = cls.BATCH_TIERS[1]
            description = f"{tier.name} ({cls.SEQUENCE_SMALL_THRESHOLD}-{cls.SEQUENCE_MEDIUM_THRESHOLD} 張)"
        else:
            tier = cls.BATCH_TIERS[2]
            description = f"{tier.name} (> {cls.SEQUENCE_MEDIUM_THRESHOLD} 張)"

        return {
            "batch_size": tier.batch_size,
            "batch_delay": tier.batch_delay,
            "max_concurrent": tier.max_concurrent,
            "description": description,
        }

    @classmethod
    def print_config(cls):
        """列印目前的設定值（用於除錯）"""
        cfg_source = "[OK]" if _CONFIG_FILE.exists() else "[X] (未找到 config.toml，使用內建預設值)"
        print("=" * 80)
        print("GeoVisio 上傳系統設定")
        print(f"config.toml: {cfg_source}")
        print("=" * 80)
        print(f"{'API URL':<35}: {cls.TMS_GEOVISIO_URL}")
        if cls.CSV_FOLDER_PATH:
            print(f"{'CSV 資料夾':<35}: {cls.CSV_FOLDER_PATH}")
        if cls.CSV_FILE_PATH:
            print(f"{'CSV 檔案 (單檔)':<35}: {cls.CSV_FILE_PATH}")
        print(f"{'影像路徑':<35}: {cls.IMAGE_BASE_PATH}")
        print(f"{'車輛類型':<35}: {cls.VEHICLE_TYPE}")
        print(f"{'執行模式 (PIPELINE_MODE)':<35}: {cls.PIPELINE_MODE}")
        print(f"{'來源轉接器 (INPUT_ADAPTER)':<35}: {cls.INPUT_ADAPTER}")
        print("-" * 80)
        print(f"{'最大並發上傳數':<35}: {cls.MAX_CONCURRENT_UPLOADS}")
        print(f"{'上傳超時 (秒)':<35}: {cls.UPLOAD_TIMEOUT}")
        print(f"{'序列間延遲 (秒)':<35}: {cls.SEQUENCE_DELAY}")
        print(f"{'日期間延遲 (秒)':<35}: {cls.BATCH_DELAY}")
        print(f"{'連線池大小':<35}: {cls.MAX_POOL_SIZE}")
        print("-" * 80)
        print(f"{'重試次數':<35}: {cls.RETRY_ATTEMPTS}")
        print(f"{'去重失敗行為':<35}: {cls.DEDUP_FAILURE_BEHAVIOR}")
        print("-" * 80)
        for tier in cls.BATCH_TIERS:
            print(f"{tier.name + '批次':<35}: {tier.batch_size} 張/批，並發 {tier.max_concurrent}")
        print("-" * 80)
        print(f"{'Job Queue 安全閾值':<35}: {cls.JOB_QUEUE_SAFE_THRESHOLD}")
        print(f"{'Job Queue 警告閾值':<35}: {cls.JOB_QUEUE_WARNING_THRESHOLD}")
        print("-" * 80)
        print(f"{'啟用去重檢查':<35}: {cls.ENABLE_DEDUPLICATION}")
        print(f"{'啟用 MD5 檢查':<35}: {cls.ENABLE_MD5_CHECK}")
        print(f"{'啟用資源監控':<35}: {cls.ENABLE_RESOURCE_MONITOR}")
        print(f"{'啟用 Semantics 屬性寫入':<35}: {cls.ENABLE_SEMANTICS_UPLOAD}")
        print(f"{'  └ 含序列層級屬性':<35}: {cls.ENABLE_COLLECTION_SEMANTICS_UPLOAD}")
        print(f"{'  └ 照片屬性帶 keyname 標籤':<35}: {cls.ENABLE_KEYNAME_SEMANTIC}")
        print(f"{'啟用 Annotations 標註寫入':<35}: {cls.ENABLE_ANNOTATIONS_UPLOAD}")
        print(f"{'啟用方位角 (Heading) 計算':<35}: {cls.ENABLE_HEADING_CALCULATION}")
        print(f"{'覆蓋更新既有 Semantics':<35}: {cls.OVERWRITE_EXISTING_SEMANTICS}")
        print(f"{'覆蓋更新既有 Annotations':<35}: {cls.OVERWRITE_EXISTING_ANNOTATIONS}")
        print(f"{'回填模式 Dry-Run 預覽':<35}: {cls.BACKFILL_DRY_RUN}")
        print(f"{'啟用 UploadSet 模式':<35}: {cls.USE_UPLOAD_SET_API}")
        print(f"{'UploadSet 預設可見度':<35}: {cls.DEFAULT_VISIBILITY}")
        print(f"{'UploadSet 相對方位角':<35}: {cls.RELATIVE_HEADING}")
        print(f"{'UploadSet 輪詢最短上限 (秒)':<35}: {cls.UPLOAD_SET_POLL_MIN_SECONDS}")
        print(f"{'UploadSet 每張加算等待 (秒)':<35}: {cls.UPLOAD_SET_POLL_SECONDS_PER_PHOTO}")
        print("-" * 80)
        print(f"{'啟用 API 認證':<35}: {cls.ENABLE_AUTH}")
        if cls.ENABLE_AUTH:
            token_display = cls.GEOVISIO_API_TOKEN[:20] + "..." if cls.GEOVISIO_API_TOKEN else "(未設定)"
            print(f"{'GeoVisio API Token':<35}: {token_display}")
        specified_dates = cls.get_specified_dates()
        if specified_dates:
            dates_str = ", ".join(str(d) for d in specified_dates)
            print(f"{'指定日期':<35}: {dates_str} ({len(specified_dates)} 天)")
        else:
            print(f"{'指定日期':<35}: (未設定)")
        print(f"{'截止日期':<35}: {cls.CUTOFF_DATE or '(未設定)'}")
        print("=" * 80)


# 全域設定實例（向後相容）
settings = Settings()


if __name__ == "__main__":
    Settings.print_config()
    print(f"\n設定驗證: {'通過' if Settings.validate() else '失敗'}")
