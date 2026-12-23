"""
GeoVisio API 客戶端模組 (重構優化版)

負責 GeoVisio API 的基本操作。
優化重點：
- 支援外部 Session 注入，解決連線池資源洩漏。
- 統一請求處理機制。
- 強化資源清理與錯誤日誌。
- 支援 GeoVisio 2.9.0 Sequence Semantics、Picture Semantics / Heading 與 Object Annotations 新增與修改。
"""

import json
import os
import time
import logging
from pathlib import Path
from typing import Optional, List, Dict, Any
import aiohttp
import aiofiles
from tenacity import AsyncRetrying, RetryError, retry_if_result, stop_after_delay, wait_exponential

# 從獨立模組導入異常類別
try:
    from src.config.app_config import AppConfig, ConfigHolder
except ImportError:
    from ..config.app_config import AppConfig, ConfigHolder

try:
    from src.api.exceptions import (
        ImageAlreadyExistsError,
        RetryableUploadError
    )
except ImportError:
    from .exceptions import ImageAlreadyExistsError, RetryableUploadError

logger = logging.getLogger(__name__)

# ========================================
# GeoVisio API 客戶端
# ========================================
class GeoVisioAPIClient(ConfigHolder):
    """
    GeoVisio API 客戶端
    
    Attributes:
        base_url: GeoVisio API 基礎 URL
        session: 外部傳入的 aiohttp.ClientSession 實例
    """
    
    def __init__(
        self,
        base_url: str,
        session: aiohttp.ClientSession,
        auth_config: Optional[Dict] = None,
        dry_run: Optional[bool] = None,
        config: Optional[AppConfig] = None,
    ):
        """
        初始化 API 客戶端
        
        Args:
            base_url: GeoVisio API 基礎 URL
            session: aiohttp 連線會話 (建議由 Pipeline 統一管理生命週期)
            auth_config: OAuth 認證配置，由 Settings.get_auth_config() 取得
            dry_run: 是否啟用 dry-run（未指定時由設定決定）
            config: 可選的 AppConfig 實例（未提供時即時讀取 Settings）
        """
        self._config = config
        self.base_url = base_url.rstrip('/')
        self.session = session
        self.auth_config = auth_config
        self.dry_run: bool = dry_run if dry_run is not None else self.config.features.backfill_dry_run
        
        # OAuth token 狀態
        self._access_token: Optional[str] = None
        self._token_expires_at: float = 0  # Unix timestamp
        
        # 修正編碼問題
        self.headers = {"Accept-Encoding": "gzip, deflate, identity"}

        # Collection 清單快取 (供續傳查詢重用，避免同一次執行內重複全量拉取)
        self._collections_cache: Optional[Dict] = None

        if auth_config:
            logger.info("API 客戶端 - 初始化完成, URL: %s, 認證: 啟用 (static token)", self.base_url)
        else:
            logger.info("API 客戶端 - 初始化完成, URL: %s, 認證: 未啟用", self.base_url)

    async def get_token(self) -> Optional[str]:
        """
        取得 GeoVisio API token
        
        使用靜態 JWT token（由 GeoVisio 內部產生，與 Keycloak 無關）
        
        Returns:
            JWT token 字串，未設定則回傳 None
        """
        if not self.auth_config:
            return None
        
        # 直接回傳靜態 token
        if "static_token" in self.auth_config:
            return self.auth_config["static_token"]
        
        return None

    def _get_auth_headers(self) -> Dict[str, str]:
        """取得帶有 token 的 headers (同步版，用於已有 token 的場景)"""
        headers = {}
        if self._access_token:
            headers["Authorization"] = f"Bearer {self._access_token}"
        return headers

    async def _request(self, method: str, path: str, **kwargs) -> Optional[Any]:
        """
        統一請求處理封裝（帶 OAuth 認證）

        傳入 `quiet=True` 時，失敗只記 DEBUG 不記 ERROR（供輪詢使用：照片處理中時
        GeoVisio 2.9.0 回 `102 PROCESSING`，aiohttp 無法解析，屬於預期的「還沒好」）。
        """
        quiet = kwargs.pop("quiet", False)
        fail_log = logger.debug if quiet else logger.error

        if self.dry_run and method.upper() in ("POST", "PATCH", "PUT", "DELETE"):
            logger.debug("[DRY-RUN] API 客戶端最底層已攔截寫入請求: %s %s", method, path)
            return {}

        url = f"{self.base_url}{path}"
        # 合併全域 headers
        kwargs['headers'] = {**self.headers, **kwargs.get('headers', {})}
        
        # 加入 OAuth token
        if self.auth_config:
            token = await self.get_token()
            if token:
                kwargs['headers']['Authorization'] = f"Bearer {token}"
        
        try:
            async with self.session.request(method, url, **kwargs) as response:
                # 401 時重新取 token 並重試一次
                if response.status == 401 and self.auth_config:
                    logger.warning("API 認證失敗 (401)，重新取得 token...")
                    self._access_token = None  # 強制重新取得
                    token = await self.get_token()
                    if token:
                        kwargs['headers']['Authorization'] = f"Bearer {token}"
                        async with self.session.request(method, url, **kwargs) as retry_resp:
                            if retry_resp.status in [200, 201, 202, 204]:
                                if retry_resp.status == 204:
                                    return {}
                                return await retry_resp.json()
                            error_text = await retry_resp.text()
                            logger.error(
                                "API 請求重試仍失敗 - Method: %s, Path: %s, Status: %d, Error: %s",
                                method, path, retry_resp.status, error_text
                            )
                            return None
                    else:
                        logger.error("API 請求失敗 - 無法取得 token")
                        return None
                
                if response.status in [200, 201, 202, 204]:
                    if response.status == 204:
                        return {}
                    return await response.json()
                else:
                    error_text = await response.text()
                    fail_log(
                        "API 請求失敗 - Method: %s, Path: %s, Status: %d, Error: %s",
                        method, path, response.status, error_text
                    )
                    return None
        except Exception as e:
            fail_log("API 請求發生異常 - Path: %s, Error: %s", path, str(e))
            return None

    async def _save_json_output(self, data: Dict, filename: str):
        """儲存 API 回應到檔案 (輔助方法)"""
        try:
            output_dir = Path('output/geovisio')
            output_dir.mkdir(parents=True, exist_ok=True)
            output_file = output_dir / filename
            
            async with aiofiles.open(output_file, 'w', encoding='utf-8') as f:
                await f.write(json.dumps(data, ensure_ascii=False, indent=4))
            logger.debug("API 數據已快取至: %s", output_file)
        except Exception as e:
            logger.warning("無法儲存 API 快取檔案: %s", str(e))

    async def get_all_collections(
        self,
        use_cache: bool = False,
        max_pages: int = 100,
    ) -> Optional[Dict]:
        """
        取得所有 Collection（跟隨 STAC `links` 中的 `rel="next"` 分頁）

        Args:
            use_cache: True 時若本次執行已快取過，直接回傳快取結果，
                不再重新拉取。適用於同一次執行內只需要「已存在的 Collection 清單」
                的場景 (例如續傳搜尋)，本次執行才建立的 Collection 不會出現在快取中，
                但那些 Collection 本來就不會被續傳搜尋用到。
            max_pages: 最大分頁拉取上限，防止異常連結造成無窮迴圈。
        """
        if use_cache and self._collections_cache is not None:
            return self._collections_cache

        from urllib.parse import parse_qs, urlparse

        all_collections: List[Dict[str, Any]] = []
        seen_ids: set = set()
        first_page_data: Optional[Dict[str, Any]] = None
        last_links: List[Dict[str, Any]] = []
        params: Optional[Dict[str, str]] = None
        visited_next_urls: set = set()
        page_count = 0
        partial_failure = False

        while True:
            page_count += 1
            if params:
                data = await self._request("GET", "/api/collections", params=params)
            else:
                data = await self._request("GET", "/api/collections")

            if not data:
                if first_page_data is None:
                    return None
                logger.warning(
                    "API 查詢 - get_all_collections 第 %d 頁請求失敗，結果不完整且不寫入快取 (累計 %d 筆)",
                    page_count,
                    len(all_collections),
                )
                partial_failure = True
                break

            if first_page_data is None:
                first_page_data = dict(data)

            for col in data.get("collections", []):
                col_id = col.get("id")
                if col_id is not None:
                    if col_id in seen_ids:
                        continue
                    seen_ids.add(col_id)
                all_collections.append(col)

            links = data.get("links", [])
            last_links = links
            next_link = next((l for l in links if l.get("rel") == "next"), None)
            if not next_link:
                break

            next_url = next_link.get("href", "")
            if not next_url or next_url in visited_next_urls:
                break

            if page_count >= max_pages:
                logger.warning(
                    "API 查詢 - get_all_collections 已達最大頁數上限 (%d 頁，累計 %d 筆)，停止繼續分頁拉取",
                    max_pages,
                    len(all_collections),
                )
                break

            visited_next_urls.add(next_url)
            parsed = urlparse(next_url)
            params = {k: v[0] for k, v in parse_qs(parsed.query).items()}
            if not params:
                break

        result = dict(first_page_data)
        result["collections"] = all_collections
        result["links"] = last_links
        await self._save_json_output(result, 'all_collections.json')
        if not partial_failure:
            self._collections_cache = result
        return result
    
    async def get_collection_by_id(self, collection_id: str) -> Optional[Dict]:
        """取得指定 Collection 的詳細資訊"""
        data = await self._request("GET", f"/api/collections/{collection_id}")
        if data:
            await self._save_json_output(data, f'collection_{collection_id}.json')
        return data
    
    async def create_collection(
        self,
        title: str,
        description: Optional[str] = None,
        keywords: Optional[List[str]] = None,
        bbox: Optional[List[float]] = None,
        start_time: Optional[str] = None
    ) -> Optional[str]:
        """
        創建 Collection (對齊 GeoVisio 2.9.0 `GeoVisioPostCollection` 規格，僅需 `title`)
        保留其餘選填參數以維持向下相容。
        """
        payload = {"title": title}
        
        data = await self._request("POST", "/api/collections", json=payload)
        if data and "id" in data:
            logger.info("API 請求 - Collection 已創建: %s", data["id"])
            return data["id"]
        return None

    async def update_collection_semantics(
        self,
        collection_id: str,
        semantics: List[Dict[str, str]],
        relative_heading: Optional[int] = None,
    ) -> bool:
        """
        更新序列 (Collection) 層級的語意標籤 (`PATCH /api/collections/{collectionId}`)

        Args:
            collection_id: Collection UUID
            semantics: `[{"key": "...", "value": "...", "action": "add"|"delete"}]`
            relative_heading: 可選的相對角度修正 (-180 ~ 180)
        """
        if not collection_id or (not semantics and relative_heading is None):
            return True

        payload: Dict[str, Any] = {}
        if semantics:
            payload["semantics"] = semantics
        if relative_heading is not None:
            payload["relative_heading"] = int(relative_heading)

        data = await self._request(
            "PATCH",
            f"/api/collections/{collection_id}",
            json=payload,
            headers={"Content-Type": "application/json"},
        )
        if data is not None:
            logger.debug(
                "API 請求 - Collection %s Semantics 更新成功 (%d 筆標籤操作)",
                collection_id,
                len(semantics),
            )
            return True
        return False

    async def wait_item_ready(
        self,
        collection_id: str,
        item_id: str,
        timeout: Optional[float] = None,
        initial_wait: float = 0.5,
        max_wait: float = 4.0,
    ) -> bool:
        """
        等待照片處理完成 (`geovisio:status` 變成 `ready`)。

        GeoVisio 2.9.0 對處理中 (waiting-for-process) 的照片會拒絕任何 PATCH，
        所以上傳後要先等到 ready 才能寫屬性。用 tenacity 指數退避輪詢。

        Returns:
            True: 已 ready（dry-run 直接回傳 True）
            False: 照片 broken、逾時，或查詢持續失敗
        """
        if self.dry_run:
            return True
        if not collection_id or not item_id:
            return False

        timeout = self.config.upload.item_ready_timeout if timeout is None else timeout

        async def _status() -> Optional[str]:
            data = await self._request(
                "GET", f"/api/collections/{collection_id}/items/{item_id}", quiet=True
            )
            if not isinstance(data, dict):
                return None  # 處理中 (102) 或查詢失敗，視為未就緒繼續輪詢
            return (data.get("properties") or {}).get("geovisio:status")

        retryer = AsyncRetrying(
            stop=stop_after_delay(timeout),
            wait=wait_exponential(multiplier=initial_wait, max=max_wait),
            retry=retry_if_result(lambda status: status not in ("ready", "broken")),
        )
        try:
            status = await retryer(_status)
        except RetryError:
            logger.warning("API 請求 - Item %s 在 %s 秒內未處理完成", item_id, timeout)
            return False
        if status == "broken":
            logger.warning("API 請求 - Item %s 處理失敗 (broken)", item_id)
        return status == "ready"

    async def update_item_metadata(
        self,
        collection_id: str,
        item_id: str,
        semantics: Optional[List[Dict[str, str]]] = None,
        heading: Optional[int] = None,
        visible: Optional[bool] = None,
    ) -> bool:
        """
        更新單張照片 (Item) 的語意標籤或車頭方位角 (`PATCH /api/collections/{collectionId}/items/{itemId}`)

        Args:
            collection_id: Collection UUID
            item_id: Picture UUID
            semantics: `[{"key": "...", "value": "...", "action": "add"|"delete"}]`
            heading: 車頭方位角 (0 ~ 360 整數度數，北為 0，東為 90)
            visible: 是否公開可見
        """
        if not collection_id or not item_id:
            return False

        payload: Dict[str, Any] = {}
        if semantics:
            payload["semantics"] = semantics
        if heading is not None:
            payload["heading"] = max(0, min(360, int(round(heading))))
        if visible is not None:
            payload["visible"] = str(bool(visible)).lower()

        if not payload:
            return True

        data = await self._request(
            "PATCH",
            f"/api/collections/{collection_id}/items/{item_id}",
            json=payload,
            headers={"Content-Type": "application/json"},
        )
        if data is not None:
            logger.debug(
                "API 請求 - Item %s 屬性更新成功 (semantics=%d, heading=%s)",
                item_id,
                len(semantics) if semantics else 0,
                heading,
            )
            return True
        return False

    async def create_item_annotation(
        self,
        collection_id: str,
        item_id: str,
        shape: Any,
        semantics: List[Dict[str, str]],
    ) -> Optional[Dict[str, Any]]:
        """
        為照片新增物件外框 (BBox) 或語意分割多邊形 (Polygon) 標註
        (`POST /api/collections/{collectionId}/items/{itemId}/annotations`)

        Args:
            collection_id: Collection UUID
            item_id: Picture UUID
            shape: `[minx, miny, maxx, maxy]` 像素整數陣列或 GeoJSON Polygon
            semantics: `[{"key": "...", "value": "...", "action": "add"}]`
        """
        if not collection_id or not item_id or not shape or not semantics:
            return None

        payload = {
            "shape": shape,
            "semantics": semantics,
        }
        return await self._request(
            "POST",
            f"/api/collections/{collection_id}/items/{item_id}/annotations",
            json=payload,
            headers={"Content-Type": "application/json"},
        )

    async def patch_item_annotation(
        self,
        collection_id: str,
        item_id: str,
        annotation_id: str,
        semantics: List[Dict[str, str]],
    ) -> bool:
        """
        更新或刪除既有的物件標註 (`PATCH /api/collections/{collectionId}/items/{itemId}/annotations/{annotationId}`)

        註：在 GeoVisio 2.9.0 中，當把某個 Annotation 現有的所有 semantics 都以 `{"action": "delete"}` 送出時，
        GeoVisio 會自動刪除該空 Annotation 並回傳 `204`。
        """
        if not collection_id or not item_id or not annotation_id or not semantics:
            return False

        payload = {"semantics": semantics}
        res = await self._request(
            "PATCH",
            f"/api/collections/{collection_id}/items/{item_id}/annotations/{annotation_id}",
            json=payload,
            headers={"Content-Type": "application/json"},
        )
        return res is not None
    
    async def health_check(self) -> bool:
        """檢查 GeoVisio API 健康狀態"""
        try:
            async with self.session.get(
                f"{self.base_url}/health",
                timeout=aiohttp.ClientTimeout(total=5)
            ) as resp:
                return resp.status == 200
        except Exception as e:
            logger.warning("API 健康檢查失敗: %s", str(e))
            return False

    async def get_collection_items(
        self,
        collection_id: str,
        limit: int = 10000
    ) -> List[Dict]:
        """
        取得 Collection 內所有 Items
        
        Args:
            collection_id: Collection ID
            limit: 最大數量
            
        Returns:
            Items 列表
        """
        all_items = []
        
        try:
            # GeoVisio 可能有分頁，需要處理
            path = f"/api/collections/{collection_id}/items"
            params = {"limit": min(limit, 1000)}  # 每次最多取 1000
            
            while True:
                data = await self._request("GET", path, params=params)
                
                if not data:
                    break
                
                items = data.get('features', [])
                all_items.extend(items)
                
                # 檢查是否有下一頁
                links = data.get('links', [])
                next_link = next((l for l in links if l.get('rel') == 'next'), None)
                
                if next_link and len(all_items) < limit:
                    # 取得下一頁的參數
                    from urllib.parse import urlparse, parse_qs
                    next_url = next_link.get('href', '')
                    if next_url:
                        parsed = urlparse(next_url)
                        params = {k: v[0] for k, v in parse_qs(parsed.query).items()}
                    else:
                        break
                else:
                    break
            
            logger.debug("API 查詢 - Collection %s 共有 %d 個 items", collection_id, len(all_items))
            return all_items
            
        except Exception as e:
            logger.error("API 查詢 - 取得 items 失敗: %s", str(e))
            return []

    async def get_uploaded_keynames(self, collection_id: str) -> set:
        """
        取得 Collection 內已上傳的 KeyName 集合
        
        用於續傳檢查：取得該 Collection 內已有的影像清單。
        
        Args:
            collection_id: Collection ID
            
        Returns:
            KeyName 集合 (set)
        """
        items = await self.get_collection_items(collection_id)
        
        keynames = set()
        for item in items:
            # 從 properties.original_file:name 取得檔名
            properties = item.get('properties', {})
            original_name = properties.get('original_file:name', '')
            
            if original_name:
                # 移除 .jpg 副檔名
                keyname = original_name.replace('.jpg', '').replace('.JPG', '')
                keynames.add(keyname)
        
        logger.info("API 查詢 - Collection %s 已有 %d 張影像", collection_id, len(keynames))
        return keynames

    async def find_collection_by_sequence(
        self,
        seq_id: str,
        collection_date: str
    ) -> Optional[Dict]:
        """
        根據 Sequence ID 和日期搜尋對應的 Collection
        
        用於續傳 fallback（無資料庫連線時）：在 API 中同時搜尋 title 與 keywords。
        
        Args:
            seq_id: 序列 ID
            collection_date: 日期字串 (e.g., '2025-06-01')
            
        Returns:
            Collection 字典，或 None
        """
        try:
            data = await self.get_all_collections(use_cache=True)
            if not data:
                return None
            
            collections = data.get('collections', [])
            
            for col in collections:
                title_text = str(col.get('title', ''))
                keywords = col.get('keywords', [])
                keywords_text = ' '.join(keywords) if isinstance(keywords, list) else str(keywords)
                combined_text = f"{title_text} {keywords_text}"
                
                # 檢查 title 或 keywords 是否包含 Sequence ID 和日期
                if (
                    f"Sequence ID: {seq_id}" in combined_text
                    or f"Sequence ID:{seq_id}" in combined_text
                ) and str(collection_date) in combined_text:
                    logger.info(
                        "API 查詢 - 找到匹配 Collection: ID=%s, SeqID=%s, Date=%s",
                        col.get('id'), seq_id, collection_date
                    )
                    return col
            
            logger.debug(
                "API 查詢 - 未找到匹配的 Collection: SeqID=%s, Date=%s",
                seq_id, collection_date
            )
            return None
            
        except Exception as e:
            logger.error("API 查詢 - 搜尋 Collection 失敗: %s", str(e))
            return None

    # ========================================
    # UploadSet 一階段上傳端點封裝
    # ========================================
    async def create_upload_set(
        self,
        title: str,
        estimated_nb_files: int | None = None,
        semantics: list[dict[str, Any]] | None = None,
        metadata: dict[str, Any] | None = None,
        relative_heading: float | None = None,
        visibility: str | None = None,
    ) -> dict[str, Any] | None:
        """
        建立 UploadSet (一階段上傳用)
        
        固定帶 no_split: true, no_deduplication: true
        """
        payload: dict[str, Any] = {
            "title": title,
            "no_split": True,
            "no_deduplication": True,
        }
        if estimated_nb_files is not None:
            payload["estimated_nb_files"] = estimated_nb_files
        if semantics:
            payload["semantics"] = semantics
        if metadata:
            payload["metadata"] = metadata
        if relative_heading is not None:
            payload["relative_heading"] = int(round(relative_heading))
        if visibility:
            payload["visibility"] = visibility

        return await self._request("POST", "/api/upload_sets", json=payload)

    async def get_upload_set(
        self,
        upload_set_id: str,
        quiet: bool = False,
    ) -> dict[str, Any] | None:
        """取得 UploadSet 詳細狀態與關聯序列"""
        return await self._request("GET", f"/api/upload_sets/{upload_set_id}", quiet=quiet)

    async def complete_upload_set(
        self,
        upload_set_id: str,
    ) -> dict[str, Any] | None:
        """標記 UploadSet 檔案已全數上傳完成，觸發背景序列派送處理"""
        return await self._request("POST", f"/api/upload_sets/{upload_set_id}/complete")

    async def list_upload_set_files(
        self,
        upload_set_id: str,
    ) -> dict[str, Any] | None:
        """取得 UploadSet 伺服器端已接收的檔案清單 (GET /api/upload_sets/{id}/files)"""
        return await self._request("GET", f"/api/upload_sets/{upload_set_id}/files")

    async def find_open_upload_set(
        self,
        first_keyname: str,
        max_pages: int = 10,
    ) -> dict[str, Any] | None:
        """
        以序列第一張照片 KeyName 找回未派送的進行中 UploadSet。
        
        使用 GET /api/users/me/upload_sets?limit=100 翻頁查詢 metadata 內
        tms_first_keyname 相符且未派送 (dispatched=false) 的項目。
        若有多筆相符，取最新的一筆並記錄 warning。
        """
        from urllib.parse import parse_qs, urlparse

        matched_sets: list[dict[str, Any]] = []
        params: dict[str, Any] = {"limit": 100}
        visited_urls: set = set()
        page_count = 0

        while True:
            page_count += 1
            data = await self._request("GET", "/api/users/me/upload_sets", params=params)
            if not data:
                break

            upload_sets = data.get("upload_sets", [])
            for us in upload_sets:
                if us.get("dispatched") is True:
                    continue
                meta = us.get("metadata") or {}
                if meta.get("tms_first_keyname") == first_keyname:
                    matched_sets.append(us)

            links = data.get("links", [])
            next_link = next((l for l in links if l.get("rel") == "next"), None)
            if not next_link:
                break

            next_url = next_link.get("href", "")
            if not next_url or next_url in visited_urls or page_count >= max_pages:
                break

            visited_urls.add(next_url)
            parsed = urlparse(next_url)
            next_params = {k: v[0] for k, v in parse_qs(parsed.query).items()}
            if not next_params:
                break
            params = next_params

        if not matched_sets:
            return None

        if len(matched_sets) == 1:
            return matched_sets[0]

        # 多筆相符時，取建立時間最新者
        matched_sets.sort(key=lambda x: str(x.get("created_at", "")), reverse=True)
        chosen = matched_sets[0]
        logger.warning(
            "API 查詢 - find_open_upload_set 找到 %d 筆未派送 UploadSet (keyname=%s)，取最新的一筆 ID=%s",
            len(matched_sets),
            first_keyname,
            chosen.get("id"),
        )
        return chosen

# ========================================
# 向後相容函數 (修正：這些函數現在應僅作為快速 Entry Point，不建議高頻使用)
# ========================================

async def _get_compat_client():
    """內部輔助：建立一個臨時的 Client"""
    session = aiohttp.ClientSession()
    client = GeoVisioAPIClient(
        base_url=AppConfig.default().environment.geovisio_url,
        session=session
    )
    return client, session
