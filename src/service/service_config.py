"""服務本身的設定（與任務設定 AppConfig 分開）。

值來自 `Settings`（環境變數與 config.toml），本模組不自行讀環境變數。
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from src.config.settings import Settings


@dataclass(frozen=True)
class ServiceConfig:
    volume_dir: Path
    api_key: str
    write_concurrency: int = 1
    read_concurrency: int = 2
    stable_seconds: float = 3.0
    prepare_min_free_gib: float = 15.0
    bind_host: str = "127.0.0.1"
    port: int = 8000
    host_volume_label: str = ""

    @classmethod
    def from_settings(cls) -> "ServiceConfig":
        """每次呼叫都重新讀 `Settings`（不快取），與 `AppConfig.default()` 一致。"""
        return cls(
            volume_dir=Path(Settings.SERVICE_VOLUME_DIR),
            api_key=Settings.SERVICE_API_KEY,
            write_concurrency=Settings.SERVICE_WRITE_CONCURRENCY,
            read_concurrency=Settings.SERVICE_READ_CONCURRENCY,
            stable_seconds=Settings.SERVICE_STABLE_SECONDS,
            prepare_min_free_gib=Settings.SERVICE_PREPARE_MIN_FREE_GIB,
            bind_host=Settings.SERVICE_BIND_HOST,
            port=Settings.SERVICE_PORT,
            host_volume_label=Settings.SERVICE_HOST_VOLUME_LABEL,
        )

    def problems(self) -> list[str]:
        """啟動前的設定檢查；回傳問題清單（空清單表示通過）。"""
        found = []
        if not self.api_key.strip():
            found.append("SERVICE_API_KEY 未設定")
        if self.write_concurrency < 1:
            found.append(f"SERVICE_WRITE_CONCURRENCY 必須 >= 1，目前為 {self.write_concurrency}")
        if self.read_concurrency < 1:
            found.append(f"SERVICE_READ_CONCURRENCY 必須 >= 1，目前為 {self.read_concurrency}")
        if not 1 <= self.port <= 65535:
            found.append(f"SERVICE_PORT 必須在 1 到 65535 之間，目前為 {self.port}")
        if self.stable_seconds < 0:
            found.append(f"SERVICE_STABLE_SECONDS 不可為負數，目前為 {self.stable_seconds}")
        if self.prepare_min_free_gib < 0:
            found.append(f"SERVICE_PREPARE_MIN_FREE_GIB 不可為負數，目前為 {self.prepare_min_free_gib}")
        return found
