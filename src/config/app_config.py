"""可注入的設定快照。

`Settings` 是 class 層級單例，匯入時一次讀完環境變數，無法為每個任務使用不同設定。
`AppConfig` 是它的不可變快照：用 `from_settings()` 取得，用 `with_overrides()` 衍生出
只改幾個欄位的新副本，原本的副本不受影響。

`Settings` 保留為外觀，既有程式碼與測試不受影響。
"""

from __future__ import annotations

import dataclasses
import datetime
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional, Sequence
from urllib.parse import urlparse

from src.config.settings import BatchTier, Settings


@dataclass(frozen=True)
class EnvironmentConfig:
    """環境特定值（網址、路徑、憑證）。"""

    geovisio_url: str
    enable_auth: bool
    api_token: Optional[str]
    csv_folder_path: Optional[str]
    csv_file_path: Optional[str]
    image_base_path: Optional[str]
    database_url: Optional[str]
    discord_bot_token: Optional[str]
    discord_channel_id: Optional[str]

    @property
    def docker_target_ip(self) -> str:
        """Docker 監控主機：與 `Settings.DOCKER_TARGET_IP` 相同，直接取自 GeoVisio 網址的主機名稱。"""
        return urlparse(self.geovisio_url).hostname or ""


@dataclass(frozen=True)
class UploadConfig:
    """上傳核心參數。"""

    pipeline_mode: str
    input_adapter: str
    project_name: str
    vehicle_type: str
    specified_dates: str
    cutoff_date: str
    default_image_width: int
    default_image_height: int
    max_concurrent_uploads: int
    upload_timeout: int
    item_ready_timeout: int
    collection_reuse_time_margin: int
    sequence_delay: int
    batch_delay: int
    default_visibility: str
    relative_heading: float
    upload_set_poll_min_seconds: int
    upload_set_poll_seconds_per_photo: float


@dataclass(frozen=True)
class ConnectionConfig:
    max_pool_size: int
    dns_cache_ttl: int
    connect_timeout: int
    read_timeout: int
    keepalive_timeout: int


@dataclass(frozen=True)
class RetryConfig:
    attempts: int
    min_wait: int
    max_wait: int


@dataclass(frozen=True)
class BatchConfig:
    small_threshold: int
    medium_threshold: int
    tiers: tuple[BatchTier, ...]


@dataclass(frozen=True)
class MonitorConfig:
    """資源監控（Job Queue）與 Docker 容器監控的閾值。"""

    job_queue_safe_threshold: int
    job_queue_warning_threshold: int
    resource_check_interval: int
    resource_queue_cache_ttl: int
    docker_container_name: str
    monitor_interval: int
    monitor_mem_threshold_mb: int


@dataclass(frozen=True)
class DedupConfig:
    max_cache_size: int
    failure_behavior: str

    @property
    def preload_limit(self) -> int:
        """預載量固定取快取容量的一半，與 `Settings.DEDUP_PRELOAD_LIMIT` 相同。"""
        return self.max_cache_size // 2


@dataclass(frozen=True)
class FeaturesConfig:
    enable_deduplication: bool
    enable_md5_check: bool
    enable_resource_monitor: bool
    enable_semantics_upload: bool
    enable_collection_semantics_upload: bool
    enable_keyname_semantic: bool
    enable_ai_percentage_semantic: bool
    enable_annotations_upload: bool
    enable_heading_calculation: bool
    overwrite_existing_semantics: bool
    overwrite_existing_annotations: bool
    backfill_dry_run: bool
    use_upload_set_api: bool


@dataclass(frozen=True)
class AdapterConfig:
    """標準資料轉接器（StandardSchemaAdapter）設定。"""

    time_threshold: float
    distance_threshold: float
    project_name: str
    timezone: str
    auto_heading: bool
    fallback_image_size: Optional[tuple[int, ...]]


@dataclass(frozen=True)
class PanoConfig:
    """360 全景上傳設定，含護欄。"""

    state_dir: str
    exiftool_path: str
    title_prefix: str
    max_concurrent: int
    max_pictures_per_run: int
    allowed_ports: tuple[int, ...]
    blocked_ports: tuple[int, ...]
    send_gpano_overrides: bool
    send_heading_override: bool
    is_blurred: bool
    write_annotations: bool
    max_annotations_per_picture: int
    hide_new_sequences: bool
    protected_collection_ids: tuple[str, ...]
    inter_picture_delay_sec: float
    pause_every_n: int
    pause_sec: float
    max_consecutive_failures: int
    verify_heading_at_end: bool
    heading_tolerance_deg: float


# 群組名稱 → 子設定類別。順序即 AppConfig 的欄位順序。
_GROUP_TYPES: dict[str, type] = {
    "environment": EnvironmentConfig,
    "upload": UploadConfig,
    "connection": ConnectionConfig,
    "retry": RetryConfig,
    "batch": BatchConfig,
    "monitor": MonitorConfig,
    "dedup": DedupConfig,
    "features": FeaturesConfig,
    "adapter": AdapterConfig,
    "pano": PanoConfig,
}

# 群組 → {AppConfig 欄位名: Settings 屬性名}
SETTINGS_MAP: dict[str, dict[str, str]] = {
    "environment": dict(
        geovisio_url="TMS_GEOVISIO_URL", enable_auth="ENABLE_AUTH", api_token="GEOVISIO_API_TOKEN",
        csv_folder_path="CSV_FOLDER_PATH", csv_file_path="CSV_FILE_PATH", image_base_path="IMAGE_BASE_PATH",
        database_url="DATABASE_URL", discord_bot_token="DISCORD_BOT_TOKEN", discord_channel_id="DISCORD_CHANNEL_ID",
    ),
    "upload": dict(
        pipeline_mode="PIPELINE_MODE", input_adapter="INPUT_ADAPTER", project_name="PROJECT_NAME",
        vehicle_type="VEHICLE_TYPE", specified_dates="SPECIFIED_DATES", cutoff_date="CUTOFF_DATE",
        default_image_width="DEFAULT_IMAGE_WIDTH", default_image_height="DEFAULT_IMAGE_HEIGHT",
        max_concurrent_uploads="MAX_CONCURRENT_UPLOADS", upload_timeout="UPLOAD_TIMEOUT",
        item_ready_timeout="ITEM_READY_TIMEOUT", collection_reuse_time_margin="COLLECTION_REUSE_TIME_MARGIN",
        sequence_delay="SEQUENCE_DELAY", batch_delay="BATCH_DELAY", default_visibility="DEFAULT_VISIBILITY",
        relative_heading="RELATIVE_HEADING", upload_set_poll_min_seconds="UPLOAD_SET_POLL_MIN_SECONDS",
        upload_set_poll_seconds_per_photo="UPLOAD_SET_POLL_SECONDS_PER_PHOTO",
    ),
    "connection": dict(
        max_pool_size="MAX_POOL_SIZE", dns_cache_ttl="DNS_CACHE_TTL", connect_timeout="CONNECT_TIMEOUT",
        read_timeout="READ_TIMEOUT", keepalive_timeout="KEEPALIVE_TIMEOUT",
    ),
    "retry": dict(attempts="RETRY_ATTEMPTS", min_wait="RETRY_MIN_WAIT", max_wait="RETRY_MAX_WAIT"),
    "batch": dict(
        small_threshold="SEQUENCE_SMALL_THRESHOLD", medium_threshold="SEQUENCE_MEDIUM_THRESHOLD",
        tiers="BATCH_TIERS",
    ),
    "monitor": dict(
        job_queue_safe_threshold="JOB_QUEUE_SAFE_THRESHOLD",
        job_queue_warning_threshold="JOB_QUEUE_WARNING_THRESHOLD",
        resource_check_interval="RESOURCE_CHECK_INTERVAL", resource_queue_cache_ttl="RESOURCE_QUEUE_CACHE_TTL",
        docker_container_name="DOCKER_CONTAINER_NAME", monitor_interval="MONITOR_INTERVAL",
        monitor_mem_threshold_mb="MONITOR_MEM_THRESHOLD_MB",
    ),
    "dedup": dict(max_cache_size="DEDUP_MAX_CACHE_SIZE", failure_behavior="DEDUP_FAILURE_BEHAVIOR"),
    "features": dict(
        enable_deduplication="ENABLE_DEDUPLICATION", enable_md5_check="ENABLE_MD5_CHECK",
        enable_resource_monitor="ENABLE_RESOURCE_MONITOR", enable_semantics_upload="ENABLE_SEMANTICS_UPLOAD",
        enable_collection_semantics_upload="ENABLE_COLLECTION_SEMANTICS_UPLOAD",
        enable_keyname_semantic="ENABLE_KEYNAME_SEMANTIC", enable_ai_percentage_semantic="ENABLE_AI_PERCENTAGE_SEMANTIC",
        enable_annotations_upload="ENABLE_ANNOTATIONS_UPLOAD", enable_heading_calculation="ENABLE_HEADING_CALCULATION",
        overwrite_existing_semantics="OVERWRITE_EXISTING_SEMANTICS",
        overwrite_existing_annotations="OVERWRITE_EXISTING_ANNOTATIONS",
        backfill_dry_run="BACKFILL_DRY_RUN", use_upload_set_api="USE_UPLOAD_SET_API",
    ),
    "adapter": dict(
        time_threshold="STANDARD_TIME_THRESHOLD", distance_threshold="STANDARD_DISTANCE_THRESHOLD",
        project_name="STANDARD_PROJECT_NAME", timezone="STANDARD_TIMEZONE", auto_heading="STANDARD_AUTO_HEADING",
        fallback_image_size="STANDARD_FALLBACK_IMAGE_SIZE",
    ),
    "pano": dict(
        state_dir="PANO_STATE_DIR", exiftool_path="EXIFTOOL_PATH", title_prefix="PANO_TITLE_PREFIX",
        max_concurrent="PANO_MAX_CONCURRENT", max_pictures_per_run="PANO_MAX_PICTURES_PER_RUN",
        allowed_ports="PANO_ALLOWED_PORTS", blocked_ports="PANO_BLOCKED_PORTS",
        send_gpano_overrides="PANO_SEND_GPANO_OVERRIDES", send_heading_override="PANO_SEND_HEADING_OVERRIDE",
        is_blurred="PANO_IS_BLURRED", write_annotations="PANO_WRITE_ANNOTATIONS",
        max_annotations_per_picture="PANO_MAX_ANNOTATIONS_PER_PICTURE",
        hide_new_sequences="PANO_HIDE_NEW_SEQUENCES", protected_collection_ids="PANO_PROTECTED_COLLECTION_IDS",
        inter_picture_delay_sec="PANO_INTER_PICTURE_DELAY_SEC", pause_every_n="PANO_PAUSE_EVERY_N",
        pause_sec="PANO_PAUSE_SEC", max_consecutive_failures="PANO_MAX_CONSECUTIVE_FAILURES",
        verify_heading_at_end="PANO_VERIFY_HEADING_AT_END", heading_tolerance_deg="PANO_HEADING_TOLERANCE_DEG",
    ),
}

# 由其他欄位算出，不另存欄位的 Settings 屬性（改成 AppConfig 上的唯讀屬性）
DERIVED_SETTINGS: frozenset[str] = frozenset({"DOCKER_TARGET_IP", "DEDUP_PRELOAD_LIMIT"})

# 刻意不納入的 Settings 屬性：上傳 API 服務設定（ServiceConfig 讀取），以及 src/video 前處理設定（CLI 專用，API 不會呼叫）
UNMAPPED_SETTINGS: frozenset[str] = frozenset({
    # 上傳 API 服務設定，由 src/service/service_config.py 的 ServiceConfig 讀取，不屬於任務設定
    "SERVICE_VOLUME_DIR", "SERVICE_API_KEY", "SERVICE_WRITE_CONCURRENCY",
    "SERVICE_READ_CONCURRENCY", "SERVICE_STABLE_SECONDS", "SERVICE_PREPARE_MIN_FREE_GIB",
    "SERVICE_BIND_HOST", "SERVICE_PORT", "SERVICE_HOST_VOLUME_LABEL",
    "FFMPEG_PATH", "FFPROBE_PATH",
    "VIDEO_PREP_INPUT_DIR", "VIDEO_PREP_OUTPUT_DIR",
    "VIDEO_PREP_EXTRACT_INTERVAL_SEC", "VIDEO_PREP_HEADING_WINDOW_SEC", "VIDEO_PREP_HEADING_OFFSET_DEG",
    "VIDEO_PREP_HEADING_MIN_SPEED_KMH", "VIDEO_PREP_FRAME_RATE_NUM", "VIDEO_PREP_FRAME_RATE_DEN",
    "VIDEO_PREP_EXPECTED_WIDTH", "VIDEO_PREP_EXPECTED_HEIGHT", "VIDEO_PREP_EXPECTED_TIMECODE_CHECK",
    "VIDEO_PREP_MIN_MOVE_M", "VIDEO_PREP_MANDATORY_EXCLUSION_SEC",
})

# 護欄欄位：with_overrides 一律拒絕。這些值只能由使用者改設定檔（config.toml），
# API 請求不能放寬（360 上傳規範第 2 條：護欄只能由使用者決定放寬）。
LOCKED_FIELDS: frozenset[tuple[str, str]] = frozenset({
    ("pano", "allowed_ports"),
    ("pano", "blocked_ports"),
    ("pano", "protected_collection_ids"),
})


def _freeze(value):
    """list 轉 tuple（遞迴），讓快照真正不可變。"""
    if isinstance(value, list):
        return tuple(_freeze(v) for v in value)
    return value


@dataclass(frozen=True)
class AppConfig:
    environment: EnvironmentConfig
    upload: UploadConfig
    connection: ConnectionConfig
    retry: RetryConfig
    batch: BatchConfig
    monitor: MonitorConfig
    dedup: DedupConfig
    features: FeaturesConfig
    adapter: AdapterConfig
    pano: PanoConfig

    @classmethod
    def from_settings(cls) -> "AppConfig":
        """讀取目前 `Settings` 的值，建立一份不可變快照。之後 `Settings` 再變動，不影響這份快照。"""
        groups = {
            name: group_type(**{
                field_name: _freeze(getattr(Settings, attr))
                for field_name, attr in SETTINGS_MAP[name].items()
            })
            for name, group_type in _GROUP_TYPES.items()
        }
        return cls(**groups)

    @classmethod
    def default(cls) -> "AppConfig":
        """模組的預設設定。每次呼叫都重新讀取，**不可快取**：
        既有測試靠 patch `Settings` 改變行為，快取會讓那些測試悄悄失效。"""
        return cls.from_settings()

    def with_overrides(self, **groups: dict[str, Any]) -> "AppConfig":
        """回傳只改指定欄位的新副本；原副本不變。

        用法：`config.with_overrides(upload={"pipeline_mode": "backfill"}, retry={"attempts": 5})`。
        群組或欄位不存在、或欄位屬於護欄（`LOCKED_FIELDS`）時拋 `ValueError`，且不會回傳部分結果。
        """
        new_groups = {}
        for group_name, changes in groups.items():
            if group_name not in _GROUP_TYPES:
                raise ValueError(f"未知的設定群組: {group_name}")
            current = getattr(self, group_name)
            valid = {f.name for f in dataclasses.fields(current)}
            for field_name in changes:
                if field_name not in valid:
                    raise ValueError(f"未知的設定欄位: {group_name}.{field_name}")
                if (group_name, field_name) in LOCKED_FIELDS:
                    raise ValueError(f"護欄欄位不可覆寫: {group_name}.{field_name}")
            new_groups[group_name] = dataclasses.replace(
                current, **{k: _freeze(v) for k, v in changes.items()}
            )
        return dataclasses.replace(self, **new_groups)

    def get_specified_dates(self) -> list:
        """解析 specified_dates 為 datetime.date 列表（排序、去重）。"""
        if not self.upload.specified_dates:
            return []

        dates = []
        for date_str in self.upload.specified_dates.split(","):
            date_str = date_str.strip()
            if date_str:
                try:
                    dates.append(datetime.datetime.strptime(date_str, "%Y-%m-%d").date())
                except ValueError:
                    print(f"警告: 日期格式錯誤: {date_str}")

        return sorted(set(dates))

    def get_csv_files(self, extensions: Sequence[str] = (".csv",)) -> list:
        """取得要處理的輸入檔案列表。資料夾優先（不遞迴、不分大小寫、依檔名排序），其次單一檔案。"""
        env = self.environment
        if env.csv_folder_path:
            folder = Path(env.csv_folder_path)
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

        if env.csv_file_path:
            p = Path(env.csv_file_path)
            if p.exists():
                return [p]
            print(f"錯誤: CSV 檔案不存在: {p}")
            return []

        return []

    def get_auth_config(self) -> Optional[dict]:
        env = self.environment
        if not env.enable_auth:
            return None

        if not env.api_token:
            print("警告: ENABLE_AUTH=true 但 GEOVISIO_API_TOKEN 未設定")
            return None

        return {"static_token": env.api_token}

    def validate(self) -> bool:
        """驗證必要設定（規則與 Settings.validate 相同）。"""
        env, up = self.environment, self.upload
        errors = []

        if not env.geovisio_url:
            errors.append("TMS_GEOVISIO_URL 未設定")

        if not env.csv_folder_path and not env.csv_file_path:
            errors.append("CSV_FOLDER_PATH 或 CSV_FILE_PATH 至少需設定一個")

        if up.pipeline_mode.lower() != "backfill" and not env.image_base_path:
            errors.append("IMAGE_BASE_PATH 未設定")

        if up.pipeline_mode.lower() == "backfill" and not env.database_url:
            errors.append("PIPELINE_MODE=backfill 時必須設定 DATABASE_URL")

        if env.enable_auth and not env.api_token:
            errors.append("ENABLE_AUTH=true 但 GEOVISIO_API_TOKEN 未設定")

        valid_visibilities = {"anyone", "logged-only", "owner-only"}
        if up.default_visibility not in valid_visibilities:
            errors.append(f"DEFAULT_VISIBILITY 必須為 {sorted(valid_visibilities)} 之一，目前為: {up.default_visibility}")

        if up.upload_set_poll_min_seconds <= 0:
            errors.append(f"UPLOAD_SET_POLL_MIN_SECONDS 必須大於 0，目前為: {up.upload_set_poll_min_seconds}")
        if up.upload_set_poll_seconds_per_photo < 0:
            errors.append(f"UPLOAD_SET_POLL_SECONDS_PER_PHOTO 不可為負數，目前為: {up.upload_set_poll_seconds_per_photo}")

        if errors:
            for error in errors:
                print(f"設定錯誤: {error}")
            return False

        return True

    def get_batch_config(self, size: int) -> dict:
        """根據序列大小取得批次配置。"""
        small, medium = self.batch.small_threshold, self.batch.medium_threshold
        if size < small:
            tier = self.batch.tiers[0]
            description = f"{tier.name} (< {small} 張)"
        elif size < medium:
            tier = self.batch.tiers[1]
            description = f"{tier.name} ({small}-{medium} 張)"
        else:
            tier = self.batch.tiers[2]
            description = f"{tier.name} (> {medium} 張)"

        return {
            "batch_size": tier.batch_size,
            "batch_delay": tier.batch_delay,
            "max_concurrent": tier.max_concurrent,
            "description": description,
        }


class ConfigHolder:
    """給「要用設定的類別」繼承的基底：提供唯讀屬性 `config`。

    子類別在 `__init__` 設 `self._config = config`（可為 None）。
    - 有注入：一律回傳注入的設定，完全不讀 `Settings`。
    - 沒注入：每次存取都即時呼叫 `AppConfig.default()`。既有測試在建構物件之後才 patch
      `Settings`，即時讀取才能讓那些測試維持有效。
    類別層級預設 `_config = None`，讓繞過 `__init__` 的測試（`__new__`、`MagicMock`）仍可用。
    """

    _config: Optional[AppConfig] = None

    @property
    def config(self) -> AppConfig:
        return self._config if self._config is not None else AppConfig.default()
