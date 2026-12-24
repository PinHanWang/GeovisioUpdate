"""
GeoVisio 上傳與屬性回填流程管理 (重構優化版)

優化重點:
1. 固定核心契約: 透過 Adapter 將特定專案 CSV 轉為標準 `SequenceBatch` 與 `StandardImageRecord`。
2. 雙模式支援: 同時支援 `upload` (新照片上傳/續傳 + 附加屬性) 與 `backfill` (針對已上傳照片新增或智慧覆蓋更新方位角、Semantics 與 Annotations)。
3. 毫秒級 DB 續傳: 使用 PostgreSQL `get_sequence_db_state` 取代舊版失效的 `keywords` 分頁搜尋。
4. 全域 Session 與共用 DB Pool 管理: 統一初始化並注入子模組，解決連線池洩漏與重複連線問題。
"""

import time
import gc
import asyncio
import datetime
import logging
import logging.config
import aiohttp
import asyncpg
from pathlib import Path
from typing import Any, List, Optional, Union
import pandas as pd

# 導入自定義模組
try:
    from src.adapters import get_upload_adapter, BaseUploadAdapter
    from src.models.schema import SequenceBatch, SequenceDBState, compute_semantics_upsert_diff
    from src.config.logging_config import LOGGING_CONFIG
    from src.config.app_config import AppConfig, ConfigHolder
    from src.config.settings import Settings
    from src.api.geovisio_api_client import GeoVisioAPIClient
    from src.api.image_uploader import ImageUploader
    from src.reporting.failure_tracker import get_failure_tracker
    from src.optimization.duplicate_checker import get_duplicate_checker
    from src.optimization.resource_monitor import get_resource_monitor
    from src.optimization.sequence_batch_handler import get_sequence_batch_handler
except ImportError:
    from .adapters import get_upload_adapter, BaseUploadAdapter
    from .models.schema import SequenceBatch, SequenceDBState, compute_semantics_upsert_diff
    from .config.logging_config import LOGGING_CONFIG
    from .config.app_config import AppConfig, ConfigHolder
    from .config.settings import Settings
    from .api.geovisio_api_client import GeoVisioAPIClient
    from .api.image_uploader import ImageUploader
    from .reporting.failure_tracker import get_failure_tracker
    from .optimization.duplicate_checker import get_duplicate_checker
    from .optimization.resource_monitor import get_resource_monitor
    from .optimization.sequence_batch_handler import get_sequence_batch_handler

# 設定日誌配置
logging.config.dictConfig(LOGGING_CONFIG)
logger = logging.getLogger(__name__)


class GeoVisioUploadPipeline(ConfigHolder):
    def __init__(
        self,
        mode: Optional[str] = None,
        adapter_name: Optional[str] = None,
        dry_run: Optional[bool] = None,
        config: Optional[AppConfig] = None,
        progress: Optional[Any] = None,
        plan_only: bool = False,
    ) -> None:
        """
        初始化流程管理

        Args:
            mode: 執行模式 ("upload" 或 "backfill"，預設讀取 Settings.PIPELINE_MODE)
            adapter_name: 資料來源轉接器名稱 (預設讀取 Settings.INPUT_ADAPTER)
            dry_run: 是否啟用 dry-run 預覽模式 (預設讀取 Settings.BACKFILL_DRY_RUN)
            config: 可選的 AppConfig 實例（注入時整條管線不讀 Settings）
        """
        self._config = config
        self.pipeline_mode: str = (mode or self.config.upload.pipeline_mode or "upload").lower().strip()
        self.dry_run: bool = dry_run if dry_run is not None else self.config.features.backfill_dry_run
        self.adapter: BaseUploadAdapter = get_upload_adapter(adapter_name, config=self._config)
        self._current_subproject_name: str = ""

        # 模組實例 (延遲初始化)
        self.session: aiohttp.ClientSession | None = None  # 全域 HTTP Session
        self.db_pool: asyncpg.Pool | None = None           # 全域共用 PostgreSQL 連線池
        self.api_client: GeoVisioAPIClient | None = None
        self.uploader: ImageUploader | None = None
        # 序列層級屬性寫入失敗的 Collection ID（序列已建立，但屬性沒寫成功；重跑續傳會補寫）
        self.collection_semantics_failures: list[str] = []
        self.failure_tracker = None
        self.dedup_checker = None
        self.resource_monitor = None
        self.seq_handler = None
        self._specified_dates_cache: list | None = None  # 快取已解析的指定日期
        # 進度回報（選用）：任何有 event(kind, **data) 方法的物件；沒傳就不回報
        self._progress = progress
        # 預演（僅上傳模式）：讀檔、切序列、查資料庫去重，只產出「會上傳或略過什麼」的計畫，不送任何寫入請求。
        # 一律連帶開啟 dry_run，讓 API 客戶端最底層也攔截寫入（雙重保險）。
        self.plan_only: bool = plan_only
        self.plan: list[dict[str, Any]] = []
        if plan_only:
            self.dry_run = True

        self.stats: dict[str, Any] = {
            'start_time': None,
            'end_time': None,
            'mode': self.pipeline_mode,
            'total_csv': 0,
            'total_dates': 0,
            'total_sequences': 0,
            'successful_sequences': 0,
            'failed_sequences': 0
        }
        self.backfill_summary: dict[str, int] = {
            "total_matched": 0,
            "total_skipped": 0,
            "total_unchanged": 0,
            "total_semantics_added": 0,
            "total_semantics_deleted": 0,
            "total_annotations_added": 0,
            "total_annotations_deleted": 0,
            "total_annotations_updated": 0,
            "total_heading_patched": 0,
        }
        self.data_results: list[dict] = []

        logger.info("流程管理 - 初始化完成 (模式=%s, 轉接器=%s)", self.pipeline_mode, type(self.adapter).__name__)

    def _emit(self, kind: str, **data: Any) -> None:
        """回報進度。沒有 sink 就什麼都不做；sink 出錯只記警告，不影響上傳。"""
        if self._progress is None:
            return
        try:
            self._progress.event(kind, **data)
        except Exception as exc:  # noqa: BLE001
            logger.warning("流程管理 - 進度回報失敗（已忽略）: %s", exc)

    def validate_env(self) -> None:
        """驗證環境變數"""
        if not self.config.validate():
            raise ValueError("必要的環境變數未設定，請檢查 .env 檔案")

        Path("logs").mkdir(parents=True, exist_ok=True)

        # CLI（沒注入設定）維持原本的設定總覽輸出；注入設定時由呼叫端自行記錄，不印 Settings 的值
        if self._config is None:
            Settings.print_config()
        logger.info("流程管理 - 環境變數驗證通過")

    async def initialize_modules(self) -> None:
        """初始化各功能模組、全域 HTTP Session 與共用 PostgreSQL 連線池"""
        logger.info("流程管理 - 開始初始化模組與 Session")

        # 1. 建立全局 HTTP 連線池
        connector = aiohttp.TCPConnector(
            limit=self.config.connection.max_pool_size,
            limit_per_host=self.config.connection.max_pool_size,
            ttl_dns_cache=self.config.connection.dns_cache_ttl,
            keepalive_timeout=self.config.connection.keepalive_timeout,
            enable_cleanup_closed=True,
            force_close=False,
        )

        timeout = aiohttp.ClientTimeout(
            total=None,
            connect=self.config.connection.connect_timeout,
            sock_read=self.config.connection.read_timeout,
            sock_connect=self.config.connection.connect_timeout,
        )

        self.session = aiohttp.ClientSession(
            connector=connector,
            timeout=timeout,
            headers={"Accept-Encoding": "gzip, deflate, identity"},
            raise_for_status=False,
        )

        logger.info(
            "流程管理 - Session 建立完成: 連線池=%d, DNS快取=%d秒, 連線超時=%d秒",
            self.config.connection.max_pool_size,
            self.config.connection.dns_cache_ttl,
            self.config.connection.connect_timeout
        )

        # 2. 初始化 API 客戶端並注入 Session
        self.api_client = GeoVisioAPIClient(
            base_url=self.config.environment.geovisio_url,
            session=self.session,
            auth_config=self.config.get_auth_config(),
            dry_run=self.dry_run,
            config=self._config,
        )

        # 3. 建立共用 PostgreSQL 連線池（供 DuplicateChecker 與 ResourceMonitor 共用）
        if self.config.environment.database_url and (
            self.config.features.enable_deduplication
            or self.config.features.enable_resource_monitor
            or self.pipeline_mode == "backfill"
        ):
            try:
                self.db_pool = await asyncpg.create_pool(
                    self.config.environment.database_url,
                    min_size=3,
                    max_size=12,
                    timeout=30,
                )
                logger.info("流程管理 - 共用 PostgreSQL 連線池建立成功")
            except Exception as e:
                logger.error("流程管理 - 共用 PostgreSQL 連線池建立失敗: %s", str(e))
                self.db_pool = None

        # 4. 初始化其餘模組
        try:
            if self._config is not None:
                # 注入設定（服務模式）：每個任務用自己的追蹤器。預演（讀鎖）可能與真實上傳並行，
                # 共用單例並 clear() 會清掉進行中上傳的失敗紀錄
                from src.reporting.failure_tracker import FailureTracker

                self.failure_tracker = FailureTracker()
            else:
                self.failure_tracker = get_failure_tracker()
                self.failure_tracker.clear()
        except Exception:
            logger.warning("失敗追蹤器初始化失敗")

        if self.config.features.enable_deduplication or self.pipeline_mode == "backfill":
            try:
                self.dedup_checker = get_duplicate_checker(self._config)
                # 預演不預載快取：預演用的查詢本來就不走快取，省下一次對 pictures 表的排序查詢
                await self.dedup_checker.initialize(db_pool=self.db_pool, preload=not self.plan_only)
            except Exception as e:
                logger.error("去重檢查器初始化失敗: %s", str(e))
                self.dedup_checker = None

        if self.config.features.enable_resource_monitor:
            try:
                self.resource_monitor = get_resource_monitor(self._config)
                await self.resource_monitor.initialize(db_pool=self.db_pool)
            except Exception as e:
                logger.error("資源監控器初始化失敗: %s", str(e))
                self.resource_monitor = None

        self.seq_handler = get_sequence_batch_handler(self._config)

        # 5. 初始化上傳與回填管理器
        self.uploader = ImageUploader(
            api_client=self.api_client,
            dedup_checker=self.dedup_checker,
            resource_monitor=self.resource_monitor,
            seq_handler=self.seq_handler,
            failure_tracker=self.failure_tracker,
            dry_run=self.dry_run,
            config=self._config,
        )

        logger.info("流程管理 - 所有模組初始化完成")

    async def _sync_collection_semantics(
        self,
        collection_id: str,
        batch: SequenceBatch,
        db_state: SequenceDBState,
    ) -> None:
        """
        同步更新序列層級 (Collection) 的語意標籤：
        若啟用 `OVERWRITE_EXISTING_SEMANTICS`，自動與 `db_state.collection_semantics` 比對差異，
        僅在有變更時發送 `delete` 舊值 + `add` 新值，完全一致時直接跳過 API 呼叫。
        """
        if (
            not collection_id
            or not self.config.features.enable_semantics_upload
            or not self.config.features.enable_collection_semantics_upload
        ):
            return

        desired_col_sem = batch.build_collection_semantics()
        if self.config.features.overwrite_existing_semantics and db_state.collection_semantics:
            col_sem_ops = compute_semantics_upsert_diff(
                existing_pairs=db_state.collection_semantics,
                desired_items=desired_col_sem,
            )
        else:
            col_sem_ops = desired_col_sem

        if col_sem_ops:
            if not self.dry_run:
                updated = await self.api_client.update_collection_semantics(
                    collection_id=collection_id,
                    semantics=col_sem_ops,
                )
                if not updated:
                    logger.warning("流程管理 - 序列層級屬性寫入失敗: Collection=%s", collection_id)
                    self.collection_semantics_failures.append(collection_id)
            else:
                logger.info(
                    "[DRY-RUN] 序列層級 Semantics 預計更新 (%d 筆標籤操作，略過 API 寫入): Collection=%s",
                    len(col_sem_ops),
                    collection_id,
                )

    async def process_csv_file(self, csv_path: Path) -> pd.DataFrame:
        """
        透過來源轉接器 (Adapter) 處理檔案並進行前處理
        （自動相容 UTF-8 與 CP950，無須先覆寫磁碟，避免中文 label 亂碼）
        """
        if not csv_path.exists():
            raise FileNotFoundError(f"CSV 檔案不存在: {csv_path}")

        logger.info("流程管理 - 開始透過 %s 前處理檔案: %s", type(self.adapter).__name__, csv_path)
        return await asyncio.to_thread(self.adapter.preprocess_to_dataframe, csv_path)

    def should_skip_date(self, collection_date: datetime.date) -> bool:
        """
        檢查是否應該跳過指定日期

        支援三種模式 (依優先順序):
        1. SPECIFIED_DATES: 只處理指定的日期列表 (最高優先)
        2. CUTOFF_DATE: 跳過早於該日期的資料
        3. 都未設定: 處理所有日期

        Returns:
            True = 跳過此日期, False = 處理此日期
        """
        # 模式 1: 指定日期列表 (最高優先)：快取解析結果，避免每次呼叫都重新分割字串
        if self._specified_dates_cache is None:
            self._specified_dates_cache = self.config.get_specified_dates()
        specified_dates = self._specified_dates_cache

        if specified_dates:
            if collection_date in specified_dates:
                logger.info(
                    "流程管理 - 處理指定日期: %s ✓ (共 %d 天待處理)",
                    collection_date, len(specified_dates)
                )
                return False
            logger.info("流程管理 - 跳過日期: %s (不在指定日期列表中)", collection_date)
            return True

        # 模式 2: 截止日期 (次優先)
        if self.config.upload.cutoff_date:
            try:
                cutoff_date = datetime.datetime.strptime(self.config.upload.cutoff_date, "%Y-%m-%d").date()
                if collection_date < cutoff_date:
                    logger.info(
                        "流程管理 - 跳過日期: %s (早於截止日期 %s)",
                        collection_date, cutoff_date
                    )
                    return True
            except ValueError:
                logger.warning(
                    "流程管理 - CUTOFF_DATE 格式錯誤: %s，忽略此設定",
                    self.config.upload.cutoff_date
                )

        # 模式 3: 處理所有日期
        return False

    async def upload_single_sequence(
        self,
        seq_data: Union[pd.DataFrame, SequenceBatch],
        seq_id: str,
        collection_date: datetime.date,
        subproject_name: str = "",
    ) -> str | None:
        """
        處理單個序列（支援 `upload` 標準上傳/續傳模式 與 `backfill` 既有照片屬性新增/覆蓋更新模式）

        流程：
        1. 將序列資料封裝為標準化 `SequenceBatch`（含 1..N 連續 position、方位角、Semantics 與 Annotations）
        2. 透過 PostgreSQL `get_sequence_db_state` 毫秒級反查既有 `collection_id`、已上傳照片清單與現有屬性
        3. 依 `self.pipeline_mode` 執行上傳/續傳或屬性智慧覆蓋更新 (Upsert Backfill)
        """
        subproj = subproject_name or self._current_subproject_name
        if isinstance(seq_data, SequenceBatch):
            batch = seq_data
        elif hasattr(self.adapter, "dataframe_to_batch"):
            if getattr(seq_data, "empty", False):
                logger.error("流程管理 - 序列資料為空: ID=%s", seq_id)
                return None
            batch = self.adapter.dataframe_to_batch(
                df=seq_data,
                seq_id=seq_id,
                collection_date=collection_date,
                subproject_name=subproj,
            )
        else:
            raise TypeError(f"不支援的序列資料型別: {type(seq_data)}")

        if not batch.records:
            logger.error("流程管理 - 序列無有效影像記錄: ID=%s", seq_id)
            return None

        csv_total = len(batch.records)
        all_keynames = [r.keyname for r in batch.records]

        # 2. 查詢 PostgreSQL 取得該序列的既有狀態與現有標籤 (< 5ms)
        db_state = SequenceDBState()
        if self.dedup_checker and self.dedup_checker.db_pool:
            db_state = await self.dedup_checker.get_sequence_db_state(
                keynames=all_keynames,
                title=batch.title,
            )

        # =========================================================
        # 預演：只記錄計畫，不呼叫任何寫入 API（回填模式沿用既有的 dry_run 預覽）
        # =========================================================
        if self.plan_only and self.pipeline_mode != "backfill":
            already = set(db_state.uploaded_pictures) | set(db_state.uploaded_keynames)
            pending = [k for k in all_keynames if k not in already]
            action = "skip" if not pending else ("resume" if db_state.collection_id else "create")
            self.plan.append({
                "sequence_id": str(seq_id),
                "title": batch.title,
                "date": str(collection_date),
                "total": csv_total,
                "already_uploaded": csv_total - len(pending),
                "to_upload": len(pending),
                "collection_id": db_state.collection_id,
                "action": action,
                # 沒有資料庫時（去重停用或連線失敗）查不到已上傳的照片，計畫只能全部當成新的
                "dedup_checked": bool(self.dedup_checker and getattr(self.dedup_checker, "db_pool", None)),
            })
            return db_state.collection_id or "planned"

        # =========================================================
        # 模式 B: Backfill (針對已上傳照片新增或覆蓋更新方位角、Semantics、Annotations)
        # =========================================================
        if self.pipeline_mode == "backfill":
            if not db_state.uploaded_pictures:
                logger.warning(
                    "屬性回填 - 序列尚未上傳任何照片，跳過: ID=%s, 日期=%s",
                    seq_id,
                    collection_date,
                )
                return None

            collection_id = db_state.collection_id
            if collection_id:
                await self._sync_collection_semantics(collection_id, batch, db_state)

            backfill_res = await self.uploader.backfill_sequence(
                records=batch.records,
                uploaded_pictures=db_state.uploaded_pictures,
                default_collection_id=collection_id,
                dry_run=self.dry_run,
            )
            if isinstance(backfill_res, dict):
                self.backfill_summary["total_matched"] += backfill_res.get("matched", 0)
                self.backfill_summary["total_skipped"] += backfill_res.get("skipped", 0)
                self.backfill_summary["total_unchanged"] += backfill_res.get("unchanged", 0)
                self.backfill_summary["total_semantics_added"] += backfill_res.get("semantics_added", 0)
                self.backfill_summary["total_semantics_deleted"] += backfill_res.get("semantics_deleted", 0)
                self.backfill_summary["total_annotations_added"] += backfill_res.get("annotations_added", 0)
                self.backfill_summary["total_annotations_deleted"] += backfill_res.get("annotations_deleted", 0)
                self.backfill_summary["total_annotations_updated"] += backfill_res.get("annotations_updated", 0)
                self.backfill_summary["total_heading_patched"] += backfill_res.get("heading_patched", 0)

            if backfill_res.get("successful", 0) > 0:
                return collection_id or "backfilled"
            return None

        # =========================================================
        # 模式 A: Upload (標準上傳與斷點續傳)
        # =========================================================
        use_upload_set = self.config.features.use_upload_set_api
        if use_upload_set:
            # 只有「已進序列」的照片才算完成。仍在未完成 UploadSet 裡的照片
            # （collection_id 為空）要交給 UploadSet 流程接續 complete。
            in_sequence = [p for p in db_state.uploaded_pictures.values() if p.collection_id]
            if in_sequence and len(in_sequence) >= csv_total:
                logger.info("流程管理 - 序列照片皆已在庫，跳過: ID=%s", seq_id)
                return in_sequence[0].collection_id
            if in_sequence:
                # 舊流程留下的半成品：UploadSet 無法補進既有序列，會把同一路段拆成兩個序列
                logger.warning(
                    "流程管理 - 序列已有 %d/%d 張在既有序列中，UploadSet 無法接續，改走舊流程補齊: ID=%s",
                    len(in_sequence), csv_total, seq_id,
                )
                use_upload_set = False

        if use_upload_set:
            uploaded_result = await self.uploader.upload_sequence(batch)
            if (
                uploaded_result
                and uploaded_result.get("failed", 0) == 0
                and (uploaded_result.get("successful", 0) > 0 or uploaded_result.get("skipped", 0) > 0)
            ):
                target_id = getattr(batch, "upload_set_id", None) or "uploadset_completed"
                logger.info(
                    "流程管理 - UploadSet 序列上傳完成: ID=%s, 成功=%d, 略過=%d, upload_set_id=%s",
                    seq_id,
                    uploaded_result.get("successful", 0),
                    uploaded_result.get("skipped", 0),
                    target_id,
                )
                return target_id
            return None

        collection_id = db_state.collection_id
        uploaded_keynames = db_state.uploaded_keynames

        # Fallback: 若未連線 DB，退回使用 API 搜尋
        if not collection_id and (not self.dedup_checker or not self.dedup_checker.db_pool):
            existing_col = await self.api_client.find_collection_by_sequence(
                seq_id=str(seq_id),
                collection_date=str(collection_date),
            )
            if existing_col:
                collection_id = existing_col.get("id")
                if collection_id:
                    uploaded_keynames = await self.api_client.get_uploaded_keynames(collection_id)

        if collection_id:
            uploaded_count = len(uploaded_keynames)
            logger.info(
                "流程管理 - 發現既有 Collection: %s (已上傳=%d/%d)",
                collection_id,
                uploaded_count,
                csv_total,
            )

            # 同步更新序列層級 Semantics
            await self._sync_collection_semantics(collection_id, batch, db_state)

            if uploaded_count >= csv_total:
                logger.info(
                    "流程管理 - 序列已完成，跳過: ID=%s (已上傳=%d, CSV總數=%d)",
                    seq_id,
                    uploaded_count,
                    csv_total,
                )
                return collection_id

            # 僅篩選尚未上傳的記錄（保留原記錄在序列中的 1..N `seq` 順序編號）
            pending_records = [
                r for r in batch.records if r.keyname not in uploaded_keynames
            ]
            logger.info(
                "流程管理 - 續傳模式: ID=%s, 已上傳=%d, 待上傳=%d",
                seq_id,
                uploaded_count,
                len(pending_records),
            )
        else:
            # 照片已在其他 Collection（例如被誤併入別批序列）時不重複上傳
            pending_records = [
                r for r in batch.records if r.keyname not in db_state.uploaded_pictures
            ]
            if not pending_records and db_state.uploaded_pictures:
                logger.info("流程管理 - 序列照片皆已在庫（分屬其他 Collection），不新建: ID=%s", seq_id)
                return next(iter(db_state.uploaded_pictures.values())).collection_id or "existing"

            # 新序列：建立新 Collection
            collection_id = await self.api_client.create_collection(title=batch.title)
            if not collection_id:
                logger.error("流程管理 - 建立 Collection 失敗: ID=%s", seq_id)
                return None

            # 寫入序列層級 Semantics (project, subproject, transport, capture_date, sequence_id)
            await self._sync_collection_semantics(collection_id, batch, db_state)

            logger.info(
                "流程管理 - 新建 Collection: %s, 待上傳=%d 張（CSV 共 %d 張）",
                collection_id,
                len(pending_records),
                csv_total,
            )

        # 4. 執行影像上傳
        # 舊流程路徑一律明確指定 False：旗標開啟時走到這裡，代表該序列是舊流程留下的半成品
        uploaded_result = await self.uploader.upload_sequence(
            pending_records, collection_id, use_upload_set=False
        )

        if uploaded_result and uploaded_result.get("successful", 0) > 0:
            logger.info(
                "流程管理 - 序列上傳完成: ID=%s, 本次成功=%d",
                seq_id,
                uploaded_result["successful"],
            )
            return collection_id

        return None

    async def _resource_aware_sleep(self, delay_seconds: int) -> None:
        """
        依 resource_monitor 狀態決定是否需要延遲

        Job Queue 狀態安全時直接跳過固定延遲，加速閒置時的處理；
        警告/危險時維持原本的延遲，讓伺服器有時間消化積壓。
        """
        if delay_seconds <= 0:
            return

        if self.config.features.enable_resource_monitor and self.resource_monitor:
            _, stats = await self.resource_monitor.check_resources()
            if stats.get('status') == 'safe':
                logger.debug("流程管理 - Job Queue 安全，跳過延遲 (%d 秒)", delay_seconds)
                return
            logger.info(
                "流程管理 - Job Queue 未達安全水位 (%s)，維持延遲 %d 秒",
                stats.get('status'), delay_seconds
            )

        await asyncio.sleep(delay_seconds)

    async def upload_date_group(
        self,
        collection_date: datetime.date,
        group_data: Union[List[SequenceBatch], pd.DataFrame]
    ) -> dict[str, Any]:
        """
        處理單日資料（支援 upload 與 backfill 模式）
        接收已由 Adapter 封裝之 SequenceBatch 清單，亦向下相容傳入 DataFrame。

        Returns:
            結果統計
        """
        logger.info("流程管理 - 處理日期: %s (模式=%s)", collection_date, self.pipeline_mode)

        if self.should_skip_date(collection_date):
            return {"date": collection_date, "total_seq": 0, "successful_seq": 0, "failed_seq": 0, "skipped": True}

        batches: List[SequenceBatch] = []
        if isinstance(group_data, list):
            batches = group_data
        elif hasattr(self.adapter, "build_date_sequence_batches") and hasattr(group_data, "groupby"):
            # 向下相容傳入 DataFrame
            subproj_path = Path(self._current_subproject_name or "legacy")
            built = self.adapter.build_date_sequence_batches(group_data, source_path=subproj_path)
            for _, b_list in built:
                batches.extend(b_list)
        else:
            raise TypeError(f"不支援的群組資料型別: {type(group_data)}")

        total_seq = len(batches)
        if total_seq == 0:
            logger.warning("流程管理 - 無序列資料: %s", collection_date)
            return {"date": collection_date, "total_seq": 0, "successful_seq": 0, "failed_seq": 0, "skipped": False}

        logger.info("流程管理 - 日期 %s 共有 %d 個序列", collection_date, total_seq)
        self._emit("date_started", date=str(collection_date), total_sequences=total_seq)

        successful_seq = 0
        failed_seq = 0

        for count, batch in enumerate(batches, 1):
            seq_id = batch.sequence_id
            logger.info(
                "流程管理 - 處理序列 %d/%d: ID=%s, 日期=%s",
                count, total_seq, seq_id, collection_date
            )
            self._emit("sequence_started", sequence_id=seq_id, index=count, total=total_seq)
            try:
                collection_id = await self.upload_single_sequence(
                    seq_data=batch,
                    seq_id=seq_id,
                    collection_date=collection_date,
                    subproject_name=self._current_subproject_name,
                )

                if collection_id:
                    successful_seq += 1
                else:
                    failed_seq += 1
                self._emit("sequence_finished", sequence_id=seq_id, ok=bool(collection_id))

                if count < total_seq:
                    await self._resource_aware_sleep(self.config.upload.sequence_delay)

            except Exception as e:
                logger.error(
                    "流程管理 - 序列處理錯誤: ID=%s, 日期=%s, 錯誤=%s",
                    seq_id, collection_date, str(e),
                    exc_info=True
                )
                failed_seq += 1
                self._emit("sequence_error", sequence_id=seq_id, error=f"{type(e).__name__}: {str(e)[:200]}")

        logger.info(
            "流程管理 - 日期完成: %s, 成功=%d/%d",
            collection_date, successful_seq, total_seq
        )

        return {
            "date": collection_date,
            "total_seq": total_seq,
            "successful_seq": successful_seq,
            "failed_seq": failed_seq,
            "skipped": False
        }

    async def _process_single_csv(self, csv_path: Path, csv_index: int, csv_total: int) -> None:
        """處理單一 CSV 檔案"""
        logger.info("=" * 60)
        logger.info("流程管理 - 處理 CSV [%d/%d]: %s", csv_index, csv_total, csv_path.name)
        logger.info("=" * 60)

        self._current_subproject_name = csv_path.stem
        # 透過 Adapter load_batches 標準介面載入 [(date, [SequenceBatch, ...]), ...]
        date_batches = await asyncio.to_thread(self.adapter.load_batches, csv_path)

        if not date_batches:
            logger.warning("流程管理 - 檔案無資料需處理: %s", csv_path.name)
            return

        num_dates = len(date_batches)
        self.stats['total_dates'] += num_dates

        logger.info("流程管理 - 檔案 %s 包含 %d 個日期組", csv_path.name, num_dates)

        for date_count, (collection_date, seq_batches) in enumerate(date_batches, 1):
            logger.info(
                "流程管理 - [檔案 %d/%d] 日期進度 [%d/%d]: %s",
                csv_index, csv_total, date_count, num_dates, collection_date
            )

            try:
                result = await self.upload_date_group(collection_date, seq_batches)
                if result:
                    self.data_results.append(result)
                    self.stats['total_sequences'] += result.get('total_seq', 0)
                    self.stats['successful_sequences'] += result.get('successful_seq', 0)
                    self.stats['failed_sequences'] += result.get('failed_seq', 0)

                del seq_batches
                gc.collect()

                if date_count < num_dates:
                    await self._resource_aware_sleep(self.config.upload.batch_delay)

            except asyncio.CancelledError:
                logger.warning("流程管理 - 收到取消訊號，準備儲存進度...")
                raise
            except Exception as e:
                logger.error("日期 %s 處理中斷: %s", collection_date, str(e))

        del date_batches
        gc.collect()
        logger.info("流程管理 - CSV 處理完成: %s", csv_path.name)

    async def run(self) -> None:
        """執行主流程（支援多 CSV 批次處理）"""
        self.stats['start_time'] = time.time()
        self._emit("run_started", mode=self.pipeline_mode)

        try:
            if self.dry_run:
                from urllib.parse import urlparse
                parsed_db = urlparse(self.config.environment.database_url) if self.config.environment.database_url else None
                db_target = f"{parsed_db.hostname}:{parsed_db.port or 5432}" if parsed_db and parsed_db.hostname else "未設定"
                logger.info(
                    "[DRY-RUN] 不會對 API 寫入任何資料 (目標 API: %s, 資料庫: %s)",
                    self.config.environment.geovisio_url,
                    db_target,
                )

            self.validate_env()
            await self.initialize_modules()

            # 資料夾掃描的副檔名由目前的 Adapter 決定（交工為 .csv，標準格式為 .jsonl／.json）
            input_extensions = tuple(getattr(self.adapter, "input_extensions", (".csv",)))
            csv_files = self.config.get_csv_files(extensions=input_extensions)
            if not csv_files:
                logger.error("流程管理 - 找不到任何輸入檔案 (副檔名: %s)", "、".join(input_extensions))
                return

            csv_total = len(csv_files)
            self.stats['total_csv'] = csv_total
            logger.info("流程管理 - 共找到 %d 個輸入檔案待處理", csv_total)
            for i, f in enumerate(csv_files, 1):
                logger.info("  [%d] %s", i, f.name)

            for csv_index, csv_path in enumerate(csv_files, 1):
                try:
                    await self._process_single_csv(csv_path, csv_index, csv_total)

                    if csv_index < csv_total:
                        await self._resource_aware_sleep(self.config.upload.batch_delay)

                except asyncio.CancelledError:
                    logger.warning("流程管理 - 任務被取消")
                    raise
                except Exception as e:
                    logger.error(
                        "流程管理 - CSV 處理失敗: %s, 錯誤: %s，繼續處理下一個",
                        csv_path.name, str(e), exc_info=True
                    )

        except asyncio.CancelledError:
            logger.warning("流程管理 - 任務被取消")
            raise
        except Exception as e:
            logger.error("流程發生嚴重錯誤: %s", str(e), exc_info=True)
            raise
        finally:
            self.stats['end_time'] = time.time()
            self._emit(
                "run_finished",
                stats={k: v for k, v in self.stats.items() if k not in ("start_time", "end_time")},
            )
            await self._finalize()

    async def _finalize(self) -> None:
        """最終處理（無論成功或失敗都會執行）"""
        logger.info("流程管理 - 開始最終處理...")
        self.print_final_summary()
        await self.save_reports(self.data_results)
        await self.cleanup()
        logger.info("流程管理 - 最終處理完成")

    async def cleanup(self) -> None:
        """清理所有資源（確保每個資源都嘗試清理，即使某個失敗也不影響其他資源）"""
        logger.info("流程管理 - 開始清理資源")

        cleanup_tasks = [
            ("去重檢查器", self.dedup_checker, "close"),
            ("資源監控器", self.resource_monitor, "close"),
            ("共用 DB 連線池", self.db_pool, "close"),
            ("全域 Session", self.session, "close"),
        ]

        errors = []

        for name, obj, method_name in cleanup_tasks:
            if obj is None:
                continue
            try:
                method = getattr(obj, method_name, None)
                if method is None:
                    logger.warning("流程管理 - %s 沒有 %s 方法", name, method_name)
                    continue
                if asyncio.iscoroutinefunction(method):
                    await method()
                else:
                    method()
                logger.debug("流程管理 - %s 清理成功", name)
            except Exception as e:
                errors.append((name, e))
                logger.error("流程管理 - %s 清理失敗: %s", name, str(e))

        if errors:
            logger.warning(
                "流程管理 - 資源清理完成，但有 %d 個錯誤: %s",
                len(errors),
                ", ".join(name for name, _ in errors)
            )
        else:
            logger.info("流程管理 - 所有資源清理完成")

        self.dedup_checker = None
        self.resource_monitor = None
        self.db_pool = None
        self.session = None
        self.api_client = None
        self.uploader = None

    def print_final_summary(self) -> None:
        """列印最終統計報告"""
        logger.info("=" * 80)
        logger.info("最終處理摘要 (模式: %s)", self.pipeline_mode)
        logger.info("=" * 80)
        logger.info("%-30s: %10d", "CSV 檔案總數", self.stats['total_csv'])
        logger.info("%-30s: %10d", "處理日期總數", self.stats['total_dates'])
        logger.info("%-30s: %10d", "序列總數", self.stats['total_sequences'])
        logger.info("%-30s: %10d", "成功序列", self.stats['successful_sequences'])
        logger.info("%-30s: %10d", "失敗序列", self.stats['failed_sequences'])

        if self.failure_tracker:
            logger.info("%-30s: %10d", "上傳失敗", self.failure_tracker.get_upload_failure_count())
            logger.info("%-30s: %10d", "Collection 失敗", self.failure_tracker.get_collection_failure_count())

        logger.info("%-30s: %10d", "序列屬性寫入失敗", len(self.collection_semantics_failures))
        if self.collection_semantics_failures:
            logger.warning(
                "流程管理 - %d 個序列已建立但序列屬性未寫入，重跑續傳會補寫。前 5 筆: %s",
                len(self.collection_semantics_failures),
                ", ".join(self.collection_semantics_failures[:5]),
            )

        if self.uploader is not None:
            attr_failures = len(self.uploader.attribute_failures)
            logger.info("%-30s: %10d", "屬性寫入失敗(照片已上傳)", attr_failures)
            if attr_failures:
                logger.warning(
                    "流程管理 - %d 張照片已上傳但屬性或辨識框未寫入，可用回填模式補寫。前 5 筆: %s",
                    attr_failures,
                    ", ".join(self.uploader.attribute_failures[:5]),
                )

        logger.info("=" * 80)

        if self.dedup_checker:
            self.dedup_checker.print_stats()

    async def save_reports(self, date_results: list[dict]) -> None:
        """儲存報告"""
        timestamp = time.strftime('%Y-%m-%d_%H-%M-%S')

        if self.failure_tracker:
            await self.failure_tracker.save_reports()

        if date_results:
            try:
                results_df = pd.DataFrame(date_results)
                results_path = Path("logs") / f"{timestamp}_processing_results.csv"
                results_df.to_csv(results_path, index=False, encoding='utf-8-sig')
                logger.info("流程管理 - 處理結果已儲存: %s", results_path)
            except Exception as e:
                logger.error("流程管理 - 儲存處理結果失敗: %s", str(e))

        if self.stats['start_time'] and self.stats['end_time']:
            elapsed_time = self.stats['end_time'] - self.stats['start_time']
            logger.info("流程管理 - 總執行時間: %.2f 秒", elapsed_time)
