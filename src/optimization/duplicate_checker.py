"""
重複性檢查與資料庫狀態查詢模組 (重構優化版)

功能:
1. KeyName 檢查 (基於 metadata->>'originalFileName')
2. MD5 檢查 (基於 original_content_md5，使用 asyncio.to_thread 避免阻塞 Event Loop)
3. 支援本地檔案和遠端 URL 的 MD5 計算與批次預載
4. 序列續傳與智慧覆蓋回填 (Smart Upsert Backfill) 的 PostgreSQL 毫秒級狀態反查 (`get_sequence_db_state`)，
   一次載入既有照片的 `heading`、`pictures_semantics`、`annotations` 與 `sequences_semantics`
5. 快取機制與共用連線池提升性能
"""

import hashlib
import json
import os
import re
import asyncio
import logging
from datetime import datetime, timedelta
from pathlib import Path
from collections import OrderedDict, Counter
from typing import Optional, Set, Tuple, List, Dict, Any
import aiohttp
import asyncpg
from tenacity import retry, stop_after_attempt, wait_exponential, retry_if_exception_type

# 導入設定與資料模型
try:
    from src.config.app_config import AppConfig, ConfigHolder
    from src.config.settings import Settings
    from src.models.schema import AnnotationDBRecord, PictureDBRecord, SequenceDBState
except ImportError:
    from ..config.app_config import AppConfig, ConfigHolder
    from ..config.settings import Settings
    from ..models.schema import AnnotationDBRecord, PictureDBRecord, SequenceDBState

# 取得日誌器
logger = logging.getLogger(__name__)

# 載入環境變數
IMAGE_BASE_PATH = Settings.IMAGE_BASE_PATH

# MD5 下載時視為暫時性、值得重試的網路錯誤
MD5_DOWNLOAD_RETRYABLE_EXCEPTIONS = (
    aiohttp.ServerDisconnectedError,
    aiohttp.ClientConnectorError,
    aiohttp.ServerTimeoutError,
    aiohttp.ClientOSError,
    asyncio.TimeoutError,
    ConnectionResetError,
    OSError,
)



_KEYNAME_TS_RE = re.compile(r"^(\d{14})(\d{3})")


def parse_keyname_time(name: str) -> Optional[datetime]:
    """解析 KeyName／檔名前綴 `YYYYMMDDHHMMSSmmm` 為時間；格式不符回傳 None"""
    m = _KEYNAME_TS_RE.match(name or "")
    if not m:
        return None
    try:
        return datetime.strptime(m.group(1), "%Y%m%d%H%M%S") + timedelta(milliseconds=int(m.group(2)))
    except ValueError:
        return None


def has_foreign_pictures(
    existing_filenames: List[str],
    own_filenames: Set[str],
    time_range: Optional[Tuple[datetime, datetime]],
    margin_seconds: int,
) -> bool:
    """
    判斷既有 Collection 內是否有別批資料。

    不在本序列 CSV 內、且拍攝時間落在「本序列時間範圍 ± margin」之外的照片，視為別批資料。
    無法判斷時間範圍時不做限制（回傳 False）。
    """
    if not time_range:
        return False
    lo = time_range[0] - timedelta(seconds=margin_seconds)
    hi = time_range[1] + timedelta(seconds=margin_seconds)
    for fn in existing_filenames:
        if fn in own_filenames:
            continue
        ts = parse_keyname_time(fn)
        if ts is not None and not (lo <= ts <= hi):
            return True
    return False

class LRUCache:
    """
    簡易 LRU 快取實作
    
    使用 OrderedDict 維護插入順序，
    存取時會將項目移到最後（最近使用）。
    """
    
    def __init__(self, max_size: int = 100000):
        self.max_size = max_size
        self._cache: OrderedDict[str, bool] = OrderedDict()
    
    def __contains__(self, key: str) -> bool:
        """檢查 key 是否存在，存在則移到最後（標記為最近使用）"""
        if key in self._cache:
            # 移到最後（最近使用）
            self._cache.move_to_end(key)
            return True
        return False
    
    def add(self, key: str):
        """新增 key 到快取"""
        if key in self._cache:
            # 已存在，移到最後
            self._cache.move_to_end(key)
        else:
            # 新增
            self._cache[key] = True
            # 檢查是否超過上限
            self._evict_if_needed()
    
    def _evict_if_needed(self):
        """如果超過上限，移除最舊的項目"""
        while len(self._cache) > self.max_size:
            # popitem(last=False) 移除最舊的（最前面的）
            self._cache.popitem(last=False)
    
    def __len__(self) -> int:
        return len(self._cache)
    
    def clear(self):
        """清空快取"""
        self._cache.clear()


class DuplicateChecker(ConfigHolder):
    """
    重複性檢查器與資料庫序列狀態查詢器
    
    支援兩種重複性方式:
    1. KeyName 檢查 (快速,基於檔名)
    2. MD5 檢查 (精確,基於檔案內容)
    並提供 `get_sequence_db_state` 支援續傳與屬性智慧覆蓋回填 (Upsert Backfill)。
    
    Attributes:
        db_url: 資料庫連線字串
        db_pool: 資料庫連線池
        md5_cache: MD5 快取 (Set)
        keyname_cache: KeyName 快取 (Set)
        stats: 統計資訊
    """
    
    def __init__(self, db_url: Optional[str] = None, config: Optional[AppConfig] = None):
        """
        初始化重複性檢查器
        
        Args:
            db_url: PostgreSQL 連線字串 (預設從環境變數讀取)
            config: 可選的 AppConfig 實例（未提供時即時讀取 Settings）
        """
        self._config = config
        cfg = self.config
        self.db_url = db_url or cfg.environment.database_url
        self.db_pool: Optional[asyncpg.Pool] = None
        self._owns_pool: bool = False
        self.max_cache_size = cfg.dedup.max_cache_size
        # 快取
        self.md5_cache = LRUCache(max_size=self.max_cache_size) 
        self.keyname_cache = LRUCache(max_size=self.max_cache_size)
        
        # 統計
        self.stats = {
            'checked': 0,
            'duplicates_md5': 0,
            'duplicates_keyname': 0,
            'cache_hits': 0,
            'md5_calculated': 0,
            'md5_skipped': 0
        }
    
    async def initialize(self, db_pool: Optional[asyncpg.Pool] = None, preload: bool = True):
        """
        初始化資料庫連線池並載入快取
        
        Args:
            db_pool: 可選的外部共用 asyncpg.Pool 實例
            preload: 是否預載最近的 KeyName 快取。快取只是加速：未命中一定會回頭查資料庫，
                所以結果不受影響。預演（plan_only）不需要，略過可省下一次對 pictures 表的排序查詢。
        """
        if db_pool is not None:
            self.db_pool = db_pool
            self._owns_pool = False
            logger.info("重複性檢查 - 使用外部注入的共用資料庫連線池")
            if preload:
                await self._load_keyname_cache()
            return

        if not self.db_url:
            logger.warning("重複性檢查 - 未提供資料庫連線,功能將被停用")
            return
        
        try:
            # 建立連線池
            self.db_pool = await asyncpg.create_pool(
                self.db_url,
                min_size=3,
                max_size=10,
                timeout=30
            )
            self._owns_pool = True
            logger.info("重複性檢查 - 資料庫連線池建立成功")
            
            # 載入現有的 KeyName 快取
            if preload:
                await self._load_keyname_cache()
            
        except Exception as e:
            logger.error("重複性檢查 - 資料庫連線失敗: %s", str(e))
            logger.warning("重複性檢查 - 功能將被停用")
            self.db_pool = None
            self._owns_pool = False
    
    async def close(self):
        """關閉資料庫連線池（僅當連線池由本實例自行建立時才關閉）"""
        if self.db_pool and self._owns_pool:
            await self.db_pool.close()
            logger.info("重複性檢查 - 資料庫連線池已關閉")
        self.db_pool = None
        self._owns_pool = False
    
    async def _load_keyname_cache(self, limit: int = 50000):
        """
        載入現有的 KeyName 到快取
        
        Args:
            limit: 載入的最大數量
        """
        if not self.db_pool:
            return
        
        try:
            async with self.db_pool.acquire() as conn:
                # 查詢最近的 originalFileName (使用子查詢處理 DISTINCT + ORDER BY)
                records = await conn.fetch(
                    """
                    SELECT DISTINCT filename
                    FROM (
                        SELECT 
                            metadata->>'originalFileName' as filename,
                            inserted_at
                        FROM pictures 
                        WHERE metadata->>'originalFileName' IS NOT NULL
                        ORDER BY inserted_at DESC
                        LIMIT $1 * 2
                    ) sub
                    LIMIT $1
                    """,
                    self.config.dedup.preload_limit
                )
                
                # 儲存到快取 (逐筆加入既有 LRUCache,保留淘汰機制)
                for r in records:
                    if r['filename']:
                        self.keyname_cache.add(r['filename'])

                logger.info("重複性檢查 - 快取載入完成,檔名數量: %d", len(self.keyname_cache))
                
        except Exception as e:
            logger.error("重複性檢查 - 快取載入失敗: %s", str(e))

    async def preload_keynames(self, keynames: list) -> None:
        """
        批次預載一批 KeyName 的存在狀態到快取

        取代逐筆呼叫 check_keyname_exists 造成的 N+1 查詢：
        一個批次只送 1 次 IN 查詢，命中的直接寫入快取，
        後續同批次內每張影像各自呼叫 check_keyname_exists 時就會直接命中快取。

        Args:
            keynames: 這個批次要上傳的 KeyName 清單 (不含副檔名)
        """
        if not self.db_pool or not keynames:
            return

        filenames = [f"{k}.jpg" for k in keynames if k]
        # 已在快取中的不必再查
        to_check = [f for f in filenames if f not in self.keyname_cache]
        if not to_check:
            return

        try:
            async with self.db_pool.acquire() as conn:
                records = await conn.fetch(
                    """
                    SELECT metadata->>'originalFileName' AS filename
                    FROM pictures
                    WHERE metadata->>'originalFileName' = ANY($1::text[])
                    """,
                    to_check
                )

            for r in records:
                if r['filename']:
                    self.keyname_cache.add(r['filename'])

            logger.debug(
                "重複性檢查 - 批次預載完成: 查詢 %d 筆, 命中 %d 筆",
                len(to_check), len(records)
            )

        except Exception as e:
            logger.error("重複性檢查 - 批次預載 KeyName 失敗: %s", str(e))

    async def preload_md5s(self, md5_list: List[str]) -> None:
        """
        批次預載一批 MD5 雜湊值的存在狀態到快取

        Args:
            md5_list: 32 字元 hex MD5 字串清單
        """
        if not self.db_pool or not md5_list:
            return

        to_check = [m for m in md5_list if m and m not in self.md5_cache]
        if not to_check:
            return

        try:
            async with self.db_pool.acquire() as conn:
                records = await conn.fetch(
                    """
                    SELECT REPLACE(original_content_md5::text, '-', '') AS md5
                    FROM pictures
                    WHERE original_content_md5 = ANY($1::uuid[])
                    """,
                    to_check
                )
            for r in records:
                if r["md5"]:
                    self.md5_cache.add(r["md5"])
        except Exception as e:
            logger.error("重複性檢查 - 批次預載 MD5 失敗: %s", str(e))

    async def get_sequence_db_state(
        self,
        keynames: List[str],
        title: Optional[str] = None,
    ) -> SequenceDBState:
        """
        從 PostgreSQL 毫秒級反查指定序列的已上傳狀態與既有屬性（供續傳與智慧覆蓋回填 Upsert 共用）

        流程：
        1. 一次查詢該序列所有 `KeyName.jpg` 在 `pictures` 與 `sequences_pictures`
           中的 `(picture_id, collection_id, width, height, heading)`。
        2. 批次查詢這些 `picture_id` 在 `pictures_semantics` 與 `annotations` + `annotations_semantics`
           中現有的標籤與外框，供後續比對差異並進行 `delete` 舊值 + `add` 新值的覆蓋更新。
        3. 查詢 `sequences_semantics` 中該序列現有的標籤。

        Args:
            keynames: 該序列所有影像的 KeyName 清單 (不含 `.jpg`)
            title: 序列標題 (例如 `"Project Date: 2025-06-01; Sequence ID: 0"`)

        Returns:
            `SequenceDBState`: 包含 `collection_id`、`collection_semantics` 與 `uploaded_pictures`
        """
        state = SequenceDBState()
        if not self.db_pool or not keynames:
            return state

        filenames = [f"{k}.jpg" for k in keynames if k]
        default_w = self.config.upload.default_image_width
        default_h = self.config.upload.default_image_height

        try:
            async with self.db_pool.acquire() as conn:
                rows = await conn.fetch(
                    """
                    SELECT
                        p.id::text AS picture_id,
                        sp.seq_id::text AS collection_id,
                        p.metadata->>'originalFileName' AS filename,
                        COALESCE((p.metadata->>'width')::int, $2) AS width,
                        COALESCE((p.metadata->>'height')::int, $3) AS height,
                        p.heading AS heading
                    FROM pictures p
                    LEFT JOIN sequences_pictures sp ON sp.pic_id = p.id
                    WHERE p.metadata->>'originalFileName' = ANY($1::text[])
                    """,
                    filenames,
                    default_w,
                    default_h,
                )

                seq_counter: Counter = Counter()
                pic_ids: List[str] = []
                base_pics: Dict[str, Dict[str, Any]] = {}

                for row in rows:
                    fname = row["filename"] or ""
                    if not fname:
                        continue
                    self.keyname_cache.add(fname)
                    kname = fname[:-4] if fname.lower().endswith(".jpg") else fname
                    cid = row["collection_id"]
                    pid = row["picture_id"]
                    if cid:
                        seq_counter[cid] += 1
                    if pid:
                        pic_ids.append(pid)
                        base_pics[pid] = {
                            "keyname": kname,
                            "picture_id": pid,
                            "collection_id": cid,
                            "width": int(row["width"] or default_w),
                            "height": int(row["height"] or default_h),
                            "existing_heading": int(row["heading"]) if row["heading"] is not None else None,
                        }

                # 批次載入既有照片的 semantics 與 annotations
                pic_sem_map: Dict[str, List[Tuple[str, str]]] = {}
                pic_ann_map: Dict[str, List[AnnotationDBRecord]] = {}

                if pic_ids:
                    sem_rows = await conn.fetch(
                        """
                        SELECT picture_id::text AS picture_id, key, value
                        FROM pictures_semantics
                        WHERE picture_id = ANY($1::uuid[])
                        """,
                        pic_ids,
                    )
                    for sr in sem_rows:
                        if sr["key"] is not None and sr["value"] is not None:
                            pic_sem_map.setdefault(sr["picture_id"], []).append(
                                (str(sr["key"]), str(sr["value"]))
                            )

                    ann_rows = await conn.fetch(
                        """
                        SELECT
                            a.id::text AS annotation_id,
                            a.picture_id::text AS picture_id,
                            a.shape AS shape,
                            s.key AS key,
                            s.value AS value
                        FROM annotations a
                        LEFT JOIN annotations_semantics s ON s.annotation_id = a.id
                        WHERE a.picture_id = ANY($1::uuid[])
                        """,
                        pic_ids,
                    )
                    ann_grouped: Dict[str, Dict[str, Any]] = {}
                    for ar in ann_rows:
                        aid = ar["annotation_id"]
                        if aid not in ann_grouped:
                            raw_shape = ar["shape"]
                            if isinstance(raw_shape, str):
                                try:
                                    raw_shape = json.loads(raw_shape)
                                except Exception:
                                    pass
                            ann_grouped[aid] = {
                                "annotation_id": aid,
                                "picture_id": ar["picture_id"],
                                "shape": raw_shape,
                                "semantics": [],
                            }
                        if ar["key"] is not None and ar["value"] is not None:
                            ann_grouped[aid]["semantics"].append(
                                (str(ar["key"]), str(ar["value"]))
                            )

                    for aid_info in ann_grouped.values():
                        pic_ann_map.setdefault(aid_info["picture_id"], []).append(
                            AnnotationDBRecord(
                                annotation_id=aid_info["annotation_id"],
                                shape=aid_info["shape"],
                                semantics=tuple(aid_info["semantics"]),
                            )
                        )

                # 組裝完整的 PictureDBRecord
                for pid, info in base_pics.items():
                    kname = info["keyname"]
                    state.uploaded_pictures[kname] = PictureDBRecord(
                        keyname=kname,
                        picture_id=pid,
                        collection_id=info["collection_id"],
                        width=info["width"],
                        height=info["height"],
                        existing_heading=info["existing_heading"],
                        existing_semantics=tuple(pic_sem_map.get(pid, [])),
                        existing_annotations=tuple(pic_ann_map.get(pid, [])),
                    )

                own_filenames = set(filenames)
                times = [t for t in (parse_keyname_time(f) for f in filenames) if t]
                time_range = (min(times), max(times)) if times else None
                margin = self.config.upload.collection_reuse_time_margin

                async def is_foreign(cid: str) -> bool:
                    """既有 Collection 是否混有別批資料（同標題但不同 CSV 的序列）"""
                    names = await conn.fetch(
                        """
                        SELECT p.metadata->>'originalFileName' AS filename
                        FROM sequences_pictures sp
                        JOIN pictures p ON p.id = sp.pic_id
                        WHERE sp.seq_id = $1::uuid
                        """,
                        cid,
                    )
                    return has_foreign_pictures(
                        [r["filename"] for r in names if r["filename"]],
                        own_filenames,
                        time_range,
                        margin,
                    )

                for cid, _ in seq_counter.most_common():
                    if await is_foreign(cid):
                        logger.warning(
                            "重複性檢查 - Collection %s 含有別批資料（時間範圍不符），不重用: %s",
                            cid,
                            title or "",
                        )
                        continue
                    state.collection_id = cid
                    break

                if not state.collection_id and not seq_counter and title:
                    # Fallback: 檢查 sequences 表是否已建立過同名且未刪除的 Collection
                    # 只重用空的或僅含本序列照片的 Collection，避免併入不同 CSV 的同名序列
                    candidates = await conn.fetch(
                        """
                        SELECT id::text AS id
                        FROM sequences
                        WHERE metadata->>'title' = $1
                          AND status != 'deleted'
                        ORDER BY inserted_at DESC
                        """,
                        title,
                    )
                    for cand in candidates:
                        if await is_foreign(cand["id"]):
                            logger.warning(
                                "重複性檢查 - 同名 Collection %s 含有別批資料，不重用: %s",
                                cand["id"],
                                title,
                            )
                            continue
                        state.collection_id = cand["id"]
                        break

                # 若找到 collection_id，一併查詢該序列現有的 sequences_semantics
                if state.collection_id:
                    seq_sem_rows = await conn.fetch(
                        """
                        SELECT key, value
                        FROM sequences_semantics
                        WHERE sequence_id = $1::uuid
                        """,
                        state.collection_id,
                    )
                    state.collection_semantics = [
                        (str(r["key"]), str(r["value"]))
                        for r in seq_sem_rows
                        if r["key"] is not None and r["value"] is not None
                    ]

            return state

        except Exception as e:
            logger.error("重複性檢查 - 查詢序列 DB 狀態失敗: %s", str(e))
            return state

    @staticmethod
    def calculate_md5_from_bytes(data: bytes) -> str:
        """
        從 bytes 計算 MD5
        
        Args:
            data: 檔案內容
            
        Returns:
            MD5 字串 (32 字元 hex)
        """
        return hashlib.md5(data).hexdigest()
    
    @staticmethod
    def calculate_md5_from_file(file_path: str) -> str:
        """
        從本地檔案計算 MD5
        
        Args:
            file_path: 檔案路徑
            
        Returns:
            MD5 字串 (32 字元 hex)
            
        Raises:
            FileNotFoundError: 檔案不存在
            IOError: 檔案讀取失敗
        """
        md5_hash = hashlib.md5()
        
        with open(file_path, 'rb') as f:
            for chunk in iter(lambda: f.read(8192), b""):
                md5_hash.update(chunk)
        
        return md5_hash.hexdigest()
    
    @retry(
        stop=stop_after_attempt(3),
        wait=wait_exponential(multiplier=1, min=1, max=10),
        retry=retry_if_exception_type(MD5_DOWNLOAD_RETRYABLE_EXCEPTIONS),
    )
    async def _download_and_hash(self, url: str, session: aiohttp.ClientSession) -> Optional[str]:
        """下載影像並計算 MD5 (內部方法，網路錯誤會被 tenacity 重試最多 3 次)"""
        async with session.get(url, timeout=aiohttp.ClientTimeout(total=30)) as resp:
            if resp.status == 200:
                data = await resp.read()
                md5 = self.calculate_md5_from_bytes(data)
                logger.debug("MD5 計算 - 來源: URL, MD5: %s..., 大小: %d bytes",
                           md5[:8], len(data))
                return md5
            else:
                logger.error("MD5 計算 - URL 下載失敗,狀態碼: %d, URL: %s",
                           resp.status, url)
                return None

    async def calculate_md5_from_url(
        self,
        url: str,
        session: Optional[aiohttp.ClientSession] = None
    ) -> Optional[str]:
        """
        從 URL 下載並計算 MD5

        Args:
            url: 影像 URL
            session: 可選的 aiohttp session (重用連線)

        Returns:
            MD5 字串,失敗時返回 None
        """
        close_session = False

        try:
            if session is None:
                session = aiohttp.ClientSession()
                close_session = True

            return await self._download_and_hash(url, session)

        except Exception as e:
            logger.error("MD5 計算 - 從 URL 計算失敗 (已重試): %s", str(e))
            return None
        
        finally:
            if close_session and session:
                await session.close()

    async def check_md5_exists(self, md5: str) -> bool:
        """檢查 MD5 是否已存在"""
        if not md5:
            return False
        
        # 1. 快取檢查（LRU：存取時自動移到最後）
        if md5 in self.md5_cache:
            self.stats['cache_hits'] += 1
            logger.debug("重複性檢查 - MD5 快取命中: %s...", md5[:8])
            return True
        
        # 2. 資料庫檢查
        if not self.db_pool:
            return False
        
        try:
            async with self.db_pool.acquire() as conn:
                exists = await conn.fetchval(
                    """
                    SELECT EXISTS(
                        SELECT 1 FROM pictures 
                        WHERE original_content_md5 = $1::uuid
                    )
                    """,
                    md5
                )
                
                if exists:
                    # ✅ 使用 LRU 快取的 add 方法
                    self.md5_cache.add(md5)
                    logger.debug("重複性檢查 - MD5 資料庫命中: %s...", md5[:8])
                    return True
                
                return False
                
        except Exception as e:
            logger.error("重複性檢查 - MD5 查詢失敗: %s", str(e))
            return False
    
    async def check_keyname_exists(self, keyname: str) -> bool:
        """檢查 KeyName 是否已存在"""
        if not keyname:
            return False
        
        filename = f"{keyname}.jpg"
        
        # 1. 快取檢查
        if filename in self.keyname_cache:
            self.stats['cache_hits'] += 1
            logger.debug("重複性檢查 - KeyName 快取命中: %s", filename)
            return True
        
        # 2. 資料庫檢查
        if not self.db_pool:
            return False
        
        try:
            async with self.db_pool.acquire() as conn:
                exists = await conn.fetchval(
                    """
                    SELECT EXISTS(
                        SELECT 1 FROM pictures 
                        WHERE metadata->>'originalFileName' = $1
                    )
                    """,
                    filename
                )
                
                if exists:
                    self.keyname_cache.add(filename)
                    logger.debug("重複性檢查 - KeyName 資料庫命中: %s", filename)
                    return True
                
                return False
                
        except Exception as e:
            logger.error("重複性檢查 - KeyName 查詢失敗: %s", str(e))
            return False

    async def check_keyname_exists_in_db(self, keyname: str) -> bool:
        """
        檢查 KeyName 是否已存在於資料庫中（不含快取）
        
        用於續傳檢查：確認該 KeyName 是否已經上傳過。
        
        Args:
            keyname: 影像 KeyName（不含副檔名）
            
        Returns:
            是否存在
        """
        if not keyname:
            return False
        
        filename = f"{keyname}.jpg"
        
        if not self.db_pool:
            logger.warning("重複性檢查 - 資料庫未連線")
            return False
        
        try:
            async with self.db_pool.acquire() as conn:
                exists = await conn.fetchval(
                    """
                    SELECT EXISTS(
                        SELECT 1 FROM pictures 
                        WHERE metadata->>'originalFileName' = $1
                    )
                    """,
                    filename
                )
                return exists
                
        except Exception as e:
            logger.error(
                "重複性檢查 - 查詢 KeyName 失敗: KeyName=%s, 錯誤=%s",
                keyname, str(e)
            )
            return False
        
    async def should_skip_upload(
        self, 
        keyname: str,
        img_url: Optional[str] = None,
        check_md5: bool = True,
        session: Optional[aiohttp.ClientSession] = None
    ) -> Tuple[bool, str]:
        """
        判斷是否應該跳過上傳
        
        檢查流程:
        1. 檢查 KeyName (最快)
        2. 檢查 MD5 (可選,較慢但更準確，使用執行緒池計算避免阻塞 Event Loop)
        
        Args:
            keyname: 檔案名稱 (不含副檔名)
            img_url: 影像 URL (用於下載計算 MD5)
            check_md5: 是否檢查 MD5
            session: 可選的 aiohttp session
            
        Returns:
            (should_skip, reason): 是否跳過, 跳過原因
        """
        self.stats['checked'] += 1
        
        # ========================================
        # 1. KeyName 檢查 (優先,最快)
        # ========================================
        if await self.check_keyname_exists(keyname):
            self.stats['duplicates_keyname'] += 1
            reason = f"檔名重複: {keyname}.jpg"
            logger.info("重複性檢查 - 跳過上傳: %s", reason)
            return (True, reason)
        
        # ========================================
        # 2. MD5 檢查 (可選)
        # ========================================
        if check_md5:
            md5 = None
            base_path = self.config.environment.image_base_path or IMAGE_BASE_PATH
            
            # 2.1 嘗試從本地檔案非同步計算 (移至背景執行緒，不阻塞 Event Loop)
            if base_path:
                image_path = os.path.join(base_path, f"{keyname}.jpg")
                
                if os.path.exists(image_path):
                    try:
                        md5 = await asyncio.to_thread(self.calculate_md5_from_file, image_path)
                        self.stats['md5_calculated'] += 1
                        logger.debug("MD5 計算 - 來源: 本地檔案, KeyName: %s", keyname)
                    except Exception as e:
                        logger.error("MD5 計算 - 本地檔案失敗,KeyName: %s, 錯誤: %s", 
                                   keyname, str(e))
            
            # 2.2 嘗試從 URL 下載計算
            if md5 is None and img_url:
                logger.debug("MD5 計算 - 嘗試從 URL,KeyName: %s", keyname)
                md5 = await self.calculate_md5_from_url(img_url, session)
                
                if md5:
                    self.stats['md5_calculated'] += 1
            
            # 2.3 檢查 MD5 是否存在
            if md5:
                if await self.check_md5_exists(md5):
                    self.stats['duplicates_md5'] += 1
                    reason = f"MD5 重複: {md5[:8]}..."
                    logger.info("重複性檢查 - 跳過上傳: %s", reason)
                    return (True, reason)
            else:
                # MD5 計算失敗,記錄但不阻止上傳
                self.stats['md5_skipped'] += 1
                logger.warning("重複性檢查 - MD5 計算失敗,KeyName: %s (仍會繼續上傳)", keyname)
        
        # ========================================
        # 3. 不重複,可以上傳
        # ========================================
        logger.debug("重複性檢查 - 可上傳: %s", keyname)
        return (False, "可上傳")
    
    def get_stats(self) -> dict:
        """
        取得統計資訊
        
        Returns:
            統計資訊字典
        """
        return {
            **self.stats,
            'cache_size_md5': len(self.md5_cache),
            'cache_size_keyname': len(self.keyname_cache)
        }
    
    def print_stats(self):
        """列印統計報告 (格式化表格)"""
        stats = self.get_stats()
        
        logger.info("=" * 80)
        logger.info("重複性檢查統計報告")
        logger.info("=" * 80)
        logger.info("%-30s: %10d", "檢查總數", stats['checked'])
        logger.info("%-30s: %10d", "KeyName 重複", stats['duplicates_keyname'])
        logger.info("%-30s: %10d", "MD5 重複", stats['duplicates_md5'])
        logger.info("%-30s: %10d", "快取命中", stats['cache_hits'])
        logger.info("%-30s: %10d", "MD5 已計算", stats['md5_calculated'])
        logger.info("%-30s: %10d", "MD5 跳過", stats['md5_skipped'])
        logger.info("=" * 80)
        logger.info("%-30s: %10d", "MD5 快取大小", stats['cache_size_md5'])
        logger.info("%-30s: %10d", "KeyName 快取大小", stats['cache_size_keyname'])
        logger.info("=" * 80)
    
    def reset_stats(self):
        """重置統計資訊"""
        self.stats = {
            'checked': 0,
            'duplicates_md5': 0,
            'duplicates_keyname': 0,
            'cache_hits': 0,
            'md5_calculated': 0,
            'md5_skipped': 0
        }
        logger.info("重複性檢查 - 統計資訊已重置")


# ========================================
# 全域實例 (單例模式)
# ========================================
_duplicate_checker_instance = None


def get_duplicate_checker(config: Optional[AppConfig] = None) -> DuplicateChecker:
    """
    取得全域重複性檢查器實例

    沒傳設定：回傳全域單例（行為同前）。
    傳了設定：回傳用該設定建立的新實例，不快取。

    Returns:
        DuplicateChecker 實例
    """
    if config is not None:
        return DuplicateChecker(config=config)
    global _duplicate_checker_instance
    if _duplicate_checker_instance is None:
        _duplicate_checker_instance = DuplicateChecker()
    return _duplicate_checker_instance
