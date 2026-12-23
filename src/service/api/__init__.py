"""上傳 API 的 HTTP 層（FastAPI）。"""

from src.service.api.app import create_app

__all__ = ["create_app"]
