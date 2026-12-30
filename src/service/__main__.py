"""啟動上傳 API：`python -m src.service`。

綁定位置與埠來自 `SERVICE_BIND_HOST`、`SERVICE_PORT`（本機預設只綁 127.0.0.1）。
"""

from __future__ import annotations

import uvicorn

from src.service.api import create_app
from src.service.service_config import ServiceConfig


def main() -> None:
    config = ServiceConfig.from_settings()
    problems = config.problems()
    if problems:
        raise SystemExit("服務設定不完整，拒絕啟動: " + "；".join(problems))
    uvicorn.run(create_app(config), host=config.bind_host, port=config.port)


if __name__ == "__main__":
    main()
