"""
影像上傳與屬性回填管理器模組 (重構優化版)

負責影像上傳與既有照片屬性回填/更新 (Smart Upsert Backfill) 的核心邏輯，包括:
- 標準化資料契約接收 (`StandardImageRecord` / `SequenceBatch`)
- 重試機制 (Tenacity 預綁定指數退避)
- 去重檢查 (Deduplication)
- 資源監控與動態批次延遲 (Resource-Aware Batch Sleep)
- 記憶體優化 (Streaming Upload & GC)
- 自動寫入與覆蓋更新車頭方位角 (`heading` / `GPSImgDirection`)、照片語意標籤 (`semantics`) 與多模型標註 (`annotations`)
"""

import os
import gc
import asyncio
import logging
from pathlib import Path
from typing import Optional, Dict, List, Any, Union, Tuple, TYPE_CHECKING
import aiohttp
from aiohttp import (
    ClientTimeout,
    ServerDisconnectedError,
    ClientConnectorError,
    ServerTimeoutError,
    ClientOSError,
    ClientResponseError,
)
import pandas as pd
import psutil
from tenacity import (
    retry,
    stop_after_attempt,
    wait_exponential,
    retry_if_exception_type,
)

# 從獨立模組導入異常類別與設定 (避免循環 import)
try:
    from src.api.exceptions import (
        ImageAlreadyExistsError,
        RetryableUploadError,
    )
    from src.config.app_config import AppConfig, ConfigHolder
    from src.models.schema import (
        StandardImageRecord,
        ImageRecord,
        SequenceBatch,
        PictureDBRecord,
        AnnotationDBRecord,
        compute_semantics_upsert_diff,
    )
except ImportError:
    from .exceptions import ImageAlreadyExistsError, RetryableUploadError
    from ..config.app_config import AppConfig, ConfigHolder
    from ..models.schema import (
        StandardImageRecord,
        ImageRecord,
        SequenceBatch,
        PictureDBRecord,
        AnnotationDBRecord,
        compute_semantics_upsert_diff,
    )

# Type hint 用 (避免循環 import)
if TYPE_CHECKING:
    from src.api.geovisio_api_client import GeoVisioAPIClient

logger = logging.getLogger(__name__)


RETRYABLE_EXCEPTIONS = (
    RetryableUploadError,
    asyncio.TimeoutError,
    ServerDisconnectedError,
    ClientConnectorError,
    ServerTimeoutError,
    ConnectionResetError,
    ClientOSError,  # 包含更多網路錯誤
    OSError,  # 底層網路錯誤
)


def _normalize_shape_key(shape: Any) -> Optional[Tuple[Any, ...]]:
    """
    將 BBox `[minx, miny, maxx, maxy]` 或 GeoVisio PostgreSQL 儲存的 GeoJSON Polygon
    轉為統一的可雜湊結構，以便比對新舊外框是否為同一個位置。
    """
    if isinstance(shape, (list, tuple)) and len(shape) == 4:
        try:
            return ("bbox", int(shape[0]), int(shape[1]), int(shape[2]), int(shape[3]))
        except (TypeError, ValueError):
            return None

    if isinstance(shape, dict) and shape.get("type") == "Polygon":
        coords = shape.get("coordinates")
        if isinstance(coords, list) and len(coords) >= 1 and isinstance(coords[0], list):
            ring = coords[0]
            try:
                pts = [(int(p[0]), int(p[1])) for p in ring if len(p) >= 2]
            except (TypeError, ValueError):
                return None
            # 若為 5 個頂點（首尾閉合之 4 個不重複頂點）且構成軸對齊矩形，統一轉為 ("bbox", minx, miny, maxx, maxy)
            unique_pts = set(pts)
            if len(pts) == 5 and pts[0] == pts[-1] and len(unique_pts) == 4:
                xs = sorted({p[0] for p in unique_pts})
                ys = sorted({p[1] for p in unique_pts})
                if len(xs) == 2 and len(ys) == 2:
                    return ("bbox", xs[0], ys[0], xs[1], ys[1])
            return ("polygon", tuple(pts))
    return None


class MemoryAwareGC:
    """
    記憶體感知的 GC 管理器
    
    只在記憶體使用率超過閾值時才觸發 GC，
    並且限制 GC 頻率避免過度呼叫。
    """
    
    def __init__(
        self,
        memory_threshold_percent: float = 75.0,
        min_interval_seconds: float = 30.0
    ):
        """
        Args:
            memory_threshold_percent: 記憶體使用率閾值（超過才觸發 GC）
            min_interval_seconds: 兩次 GC 之間的最小間隔
        """
        self.memory_threshold = memory_threshold_percent
        self.min_interval = min_interval_seconds
        self._last_gc_time: float = 0
        self._gc_count: int = 0
    
    def should_collect(self) -> bool:
        """判斷是否應該執行 GC"""
        import time
        
        # 檢查時間間隔
        current_time = time.time()
        if current_time - self._last_gc_time < self.min_interval:
            return False
        
        # 檢查記憶體使用率
        try:
            memory_percent = psutil.virtual_memory().percent
            return memory_percent > self.memory_threshold
        except Exception:
            # psutil 失敗時，使用保守策略（不觸發）
            return False
    
    def collect_if_needed(self, force: bool = False) -> bool:
        """
        按需執行 GC
        
        Args:
            force: 是否強制執行（忽略閾值檢查）
            
        Returns:
            是否實際執行了 GC
        """
        import time
        
        if not force and not self.should_collect():
            return False
        
        # 執行 GC
        collected = gc.collect()
        self._last_gc_time = time.time()
        self._gc_count += 1
        
        try:
            memory_percent = psutil.virtual_memory().percent
            logger.info(
                "記憶體管理 - GC 執行完成: 回收 %d 物件, 目前記憶體使用率 %.1f%%",
                collected, memory_percent
            )
        except Exception:
            logger.info("記憶體管理 - GC 執行完成: 回收 %d 物件", collected)
        
        return True
    
    def get_stats(self) -> dict:
        """取得統計資訊"""
        try:
            mem = psutil.virtual_memory()
            return {
                'gc_count': self._gc_count,
                'memory_percent': mem.percent,
                'memory_available_mb': mem.available / (1024 * 1024),
            }
        except Exception:
            return {'gc_count': self._gc_count}


# 全域實例
memory_gc = MemoryAwareGC(
    memory_threshold_percent=75.0,
    min_interval_seconds=30.0
)


# ========================================
# 影像上傳與回填管理器
# ========================================
class ImageUploader(ConfigHolder):
    """
    影像上傳與屬性回填管理器
    
    負責接收標準化的 `StandardImageRecord`，執行流式上傳、斷點續傳、
    或針對既有照片新增與覆蓋更新 (Smart Upsert) 方位角、Semantics 與 Annotations。
    """
    
    def __init__(
        self,
        api_client: "GeoVisioAPIClient",
        dedup_checker=None,
        resource_monitor=None,
        seq_handler=None,
        failure_tracker=None,
        dry_run: Optional[bool] = None,
        config: Optional[AppConfig] = None,
    ):
        """
        初始化上傳管理器
        
        Args:
            api_client: GeoVisioAPIClient 實例 (需包含已初始化的 session)
            dedup_checker: 去重檢查器
            resource_monitor: 資源監控器
            seq_handler: 序列批次處理器
            failure_tracker: 失敗追蹤器
            dry_run: 是否啟用 dry-run（未指定時由設定決定）
            config: 可選的 AppConfig 實例（未提供時即時讀取 Settings）
        """
        self._config = config
        cfg = self.config
        self.api_client = api_client
        # 直接使用注入的全域 Session，不再於內部自行建立
        self.session = api_client.session 
        
        self.dedup_checker = dedup_checker
        self.resource_monitor = resource_monitor
        self.seq_handler = seq_handler
        self.failure_tracker = failure_tracker
        
        # 從設定讀取參數（維持建構時讀一次）
        self.image_base_path = cfg.environment.image_base_path
        self.max_concurrent = cfg.upload.max_concurrent_uploads
        self.upload_timeout = cfg.upload.upload_timeout
        self.item_ready_timeout = cfg.upload.item_ready_timeout
        # 照片已上傳成功，但屬性或辨識框沒寫成功的 KeyName（不重傳照片，之後用回填模式補寫）
        self.attribute_failures: List[str] = []
        # 本次執行中，上傳曾因網路錯誤進入重試的 KeyName。伺服器可能已收下照片只是回應遺失，
        # 重試時若被判定「已存在」而跳過，屬性就沒人寫了
        self._retried_keynames: set[str] = set()
        self.default_width = cfg.upload.default_image_width
        self.default_height = cfg.upload.default_image_height
        
        # 功能開關
        self.enable_deduplication = cfg.features.enable_deduplication
        self.enable_md5_check = cfg.features.enable_md5_check
        self.enable_resource_monitor = cfg.features.enable_resource_monitor
        self.enable_semantics_upload = cfg.features.enable_semantics_upload
        self.enable_keyname_semantic = cfg.features.enable_keyname_semantic
        self.enable_ai_percentage_semantic = cfg.features.enable_ai_percentage_semantic
        self.enable_annotations_upload = cfg.features.enable_annotations_upload
        self.enable_heading_calculation = cfg.features.enable_heading_calculation
        self.overwrite_existing_semantics = cfg.features.overwrite_existing_semantics
        self.overwrite_existing_annotations = cfg.features.overwrite_existing_annotations
        self.dry_run: bool = dry_run if dry_run is not None else cfg.features.backfill_dry_run
        
        # 重試設定
        self.retry_attempts = cfg.retry.attempts
        self.retry_min_wait = cfg.retry.min_wait
        self.retry_max_wait = cfg.retry.max_wait
        
        # 去重失敗行為
        self.dedup_failure_behavior = cfg.dedup.failure_behavior

        self.memory_gc = MemoryAwareGC(
            memory_threshold_percent=75.0,
            min_interval_seconds=30.0
        )

        # 預先綁定 tenacity 重試裝飾器，避免每張照片上傳都重新建立裝飾器物件
        self._upload_with_retry = retry(
            stop=stop_after_attempt(self.retry_attempts),
            wait=wait_exponential(
                multiplier=1,
                min=self.retry_min_wait,
                max=self.retry_max_wait
            ),
            retry=retry_if_exception_type(RETRYABLE_EXCEPTIONS),
            before_sleep=self._log_retry_attempt,
            retry_error_callback=self._log_retry_exhausted,
            reraise=False
        )(self._upload_single_image_impl)

        self._upload_uploadset_file_with_retry = retry(
            stop=stop_after_attempt(self.retry_attempts),
            wait=wait_exponential(
                multiplier=1,
                min=self.retry_min_wait,
                max=self.retry_max_wait
            ),
            retry=retry_if_exception_type(RETRYABLE_EXCEPTIONS),
            before_sleep=self._log_retry_attempt,
            retry_error_callback=self._log_retry_exhausted,
            reraise=False
        )(self._upload_single_uploadset_file_impl)
        
        logger.info("影像上傳 - 初始化完成 (連線複用與流式傳輸模式)")
        logger.info(
            "影像上傳 - 參數設定：併發數量: %d, 超時: %d 秒, 重試: %d 次, Semantics=%s, Annotations=%s, Heading=%s",
            self.max_concurrent,
            self.upload_timeout,
            self.retry_attempts,
            self.enable_semantics_upload,
            self.enable_annotations_upload,
            self.enable_heading_calculation,
        )

    def record_attribute_result(self, keyname: str, result: Optional[Dict[str, Any]]) -> None:
        """記錄上傳後屬性寫入的結果；失敗的 KeyName 會累積到 attribute_failures，不再被悄悄丟棄"""
        if result is not None and not result.get("ok", True):
            self.attribute_failures.append(keyname)

    async def _apply_post_upload_attributes(
        self,
        collection_id: str,
        picture_id: str,
        record: StandardImageRecord,
        img_width: int,
        img_height: int,
        include_heading_patch: bool = False,
        existing_db_record: Optional[PictureDBRecord] = None,
        dry_run: Optional[bool] = None,
        wait_ready: bool = False,
    ) -> Dict[str, Any]:
        """
        將標準記錄中的照片層級 Semantics、車頭方位角 (Backfill 時) 與物件 Annotations
        寫入或智慧覆蓋更新 (Upsert) 至 GeoVisio API。
        dry_run 模式下僅比對與計算差異統計，不送出任何 PATCH/POST/DELETE。
        wait_ready=True（上傳路徑）時，先等照片處理完成才寫入；回填的照片早已 ready，不必等。
        """
        if not collection_id or not picture_id:
            return {
                "ok": False,
                "semantics_added": 0,
                "semantics_deleted": 0,
                "annotations_added": 0,
                "annotations_deleted": 0,
                "annotations_updated": 0,
                "heading_patched": 0,
                "unchanged": False,
            }

        is_dry = self.dry_run if dry_run is None else dry_run
        ok = True

        # =========================================================
        # 1. 照片層級 Semantics 與 Heading 智慧比對更新 (Upsert)
        # =========================================================
        semantics_payload: Optional[List[Dict[str, str]]] = None
        if self.enable_semantics_upload:
            desired_sem = record.build_picture_semantics(
                include_keyname=self.enable_keyname_semantic,
                include_ai_percentage=self.enable_ai_percentage_semantic,
            )
            if existing_db_record is not None and self.overwrite_existing_semantics:
                semantics_payload = compute_semantics_upsert_diff(
                    existing_pairs=existing_db_record.existing_semantics,
                    desired_items=desired_sem,
                )
            else:
                semantics_payload = desired_sem

        sem_added = sum(1 for item in (semantics_payload or []) if item.get("action") == "add")
        sem_deleted = sum(1 for item in (semantics_payload or []) if item.get("action") == "delete")

        heading_val: Optional[int] = None
        heading_patched = 0
        if include_heading_patch and self.enable_heading_calculation:
            desired_heading = record.normalized_heading
            if desired_heading is not None:
                # 若 DB 中已有完全相同的方位角，則不需重複更新
                if (
                    existing_db_record is None
                    or existing_db_record.existing_heading != desired_heading
                ):
                    heading_val = desired_heading
                    heading_patched = 1

        # GeoVisio 對「處理中」(waiting-for-process) 的照片會拒絕任何 PATCH，上傳後要先等到 ready
        has_work = (
            bool(semantics_payload)
            or heading_val is not None
            or (self.enable_annotations_upload and bool(record.annotations))
        )
        if wait_ready and has_work and not is_dry:
            ready = await self.api_client.wait_item_ready(
                collection_id, picture_id, timeout=self.item_ready_timeout
            )
            if not ready:
                logger.warning(
                    "影像屬性 - 照片未在 %d 秒內處理完成，略過屬性與辨識框寫入: KeyName=%s, PicID=%s",
                    self.item_ready_timeout,
                    record.keyname,
                    picture_id,
                )
                return {
                    "ok": False,
                    "semantics_added": 0,
                    "semantics_deleted": 0,
                    "annotations_added": 0,
                    "annotations_deleted": 0,
                    "annotations_updated": 0,
                    "heading_patched": 0,
                    "unchanged": False,
                }

        if semantics_payload or heading_val is not None:
            if not is_dry:
                patched = await self.api_client.update_item_metadata(
                    collection_id=collection_id,
                    item_id=picture_id,
                    semantics=semantics_payload if semantics_payload else None,
                    heading=heading_val,
                )
                if not patched:
                    logger.warning(
                        "影像屬性 - 寫入/更新 Picture Semantics/Heading 失敗: KeyName=%s, PicID=%s",
                        record.keyname,
                        picture_id,
                    )
                    ok = False

        # =========================================================
        # 2. 局部物件標註 (Annotations: BBox / Polygon) 新增與覆蓋更新
        # =========================================================
        ann_added = 0
        ann_deleted = 0
        ann_updated = 0

        if self.enable_annotations_upload:
            ann_payloads = (
                record.build_annotation_payloads(
                    img_width=img_width or self.default_width,
                    img_height=img_height or self.default_height,
                )
                if record.annotations
                else []
            )

            existing_anns: Tuple[AnnotationDBRecord, ...] = (
                existing_db_record.existing_annotations if existing_db_record else ()
            )

            if existing_anns:
                # 建立既有外框的索引: shape_key -> AnnotationDBRecord
                existing_by_shape: Dict[Tuple[Any, ...], AnnotationDBRecord] = {}
                for old_ann in existing_anns:
                    skey = _normalize_shape_key(old_ann.shape)
                    if skey is not None:
                        existing_by_shape[skey] = old_ann

                matched_old_ids: set[str] = set()

                for ann in ann_payloads:
                    skey = _normalize_shape_key(ann["shape"])
                    if skey is not None and skey in existing_by_shape:
                        old_ann = existing_by_shape[skey]
                        matched_old_ids.add(old_ann.annotation_id)
                        # 相同外框座標：比對標籤差異
                        ann_diff = (
                            compute_semantics_upsert_diff(old_ann.semantics, ann["semantics"])
                            if self.overwrite_existing_semantics
                            else ann["semantics"]
                        )
                        if ann_diff:
                            ann_updated += 1
                            if not is_dry:
                                updated = await self.api_client.patch_item_annotation(
                                    collection_id=collection_id,
                                    item_id=picture_id,
                                    annotation_id=old_ann.annotation_id,
                                    semantics=ann_diff,
                                )
                                if not updated:
                                    ok = False
                    else:
                        # 全新外框座標：呼叫 POST /annotations
                        ann_added += 1
                        if not is_dry:
                            created = await self.api_client.create_item_annotation(
                                collection_id=collection_id,
                                item_id=picture_id,
                                shape=ann["shape"],
                                semantics=ann["semantics"],
                            )
                            if created is None:
                                ok = False

                # 若啟用 overwrite_existing_annotations，將不再出現在新辨識結果中的舊外框清除
                if self.overwrite_existing_annotations:
                    for old_ann in existing_anns:
                        if old_ann.annotation_id not in matched_old_ids and old_ann.semantics:
                            ann_deleted += 1
                            if not is_dry:
                                delete_ops = [
                                    {"key": k, "value": v, "action": "delete"}
                                    for k, v in old_ann.semantics
                                ]
                                deleted = await self.api_client.patch_item_annotation(
                                    collection_id=collection_id,
                                    item_id=picture_id,
                                    annotation_id=old_ann.annotation_id,
                                    semantics=delete_ops,
                                )
                                if not deleted:
                                    ok = False
            else:
                # 資料庫中尚無任何舊標註，直接為所有新標註呼叫 POST /annotations
                for ann in ann_payloads:
                    ann_added += 1
                    if not is_dry:
                        created = await self.api_client.create_item_annotation(
                            collection_id=collection_id,
                            item_id=picture_id,
                            shape=ann["shape"],
                            semantics=ann["semantics"],
                        )
                        if created is None:
                            logger.warning(
                                "影像屬性 - 寫入 Annotation 失敗: KeyName=%s, PicID=%s, Shape=%s",
                                record.keyname,
                                picture_id,
                                ann["shape"],
                            )
                            ok = False

        is_unchanged = (
            sem_added == 0
            and sem_deleted == 0
            and heading_patched == 0
            and ann_added == 0
            and ann_deleted == 0
            and ann_updated == 0
        )

        return {
            "ok": ok,
            "semantics_added": sem_added,
            "semantics_deleted": sem_deleted,
            "annotations_added": ann_added,
            "annotations_deleted": ann_deleted,
            "annotations_updated": ann_updated,
            "heading_patched": heading_patched,
            "unchanged": is_unchanged,
        }

    async def _upload_single_image_impl(
        self,
        collection_id: str,
        record: StandardImageRecord,
    ) -> bool:
        """上傳單張影像並附加語意與標註屬性的實際實現"""
        if self.dry_run:
            logger.info(
                "[DRY-RUN] 攔截單張照片上傳請求，略過實際寫入: KeyName=%s, Collection=%s",
                record.keyname,
                collection_id,
            )
            return True

        keyname = record.keyname
        formatted_gps_time = record.formatted_gps_time

        # 1. 去重檢查
        if self.enable_deduplication and self.dedup_checker:
            try:
                should_skip, reason = await self.dedup_checker.should_skip_upload(
                    keyname=keyname,
                    img_url=record.img_url,
                    check_md5=self.enable_md5_check,
                    session=self.session
                )
                if should_skip:
                    logger.info("影像上傳 - 跳過重複: KeyName=%s, 原因=%s", keyname, reason)
                    raise ImageAlreadyExistsError(reason)
            except ImageAlreadyExistsError:
                raise
            except Exception as e:
                logger.warning("影像上傳 - 重複性檢查失敗, KeyName=%s, 錯誤=%s", keyname, str(e))
                # 根據設定決定失敗時的行為
                if self.dedup_failure_behavior == "skip":
                    logger.warning("影像上傳 - 重複性檢查失敗策略為 skip，跳過此影像: %s", keyname)
                    raise ImageAlreadyExistsError(f"重複性檢查失敗，保守跳過: {keyname}")

        # 2. 準備上傳
        url = f"{self.api_client.base_url}/api/collections/{collection_id}/items"
        image_path = os.path.join(self.image_base_path, f'{keyname}.jpg')

        if not os.path.exists(image_path):
            raise FileNotFoundError(f"影像檔案不存在: {image_path}")

        try:
            # 取得 OAuth token headers
            auth_headers = {}
            if self.api_client.auth_config:
                token = await self.api_client.get_token()
                if token:
                    auth_headers["Authorization"] = f"Bearer {token}"

            with open(image_path, 'rb') as img_file:
                form_data = aiohttp.FormData()
                form_data.add_field("position", str(record.seq))
                form_data.add_field("isBlurred", "true" if record.is_blurred else "false")
                form_data.add_field("override_capture_time", formatted_gps_time)
                form_data.add_field("override_latitude", str(record.gps_y))
                form_data.add_field("override_longitude", str(record.gps_x))

                # 若啟用方位角計算且有值，透過 EXIF override 傳送車頭方向 (供前端 view:azimuth 使用)
                if self.enable_heading_calculation and record.normalized_heading is not None:
                    form_data.add_field(
                        "override_Exif.GPSInfo.GPSImgDirection",
                        str(record.normalized_heading),
                    )
                    form_data.add_field("override_Exif.GPSInfo.GPSImgDirectionRef", "T")

                form_data.add_field(
                    'picture',
                    img_file,
                    filename=os.path.basename(image_path),
                    content_type='image/jpeg'
                )

                timeout = ClientTimeout(total=self.upload_timeout)

                async with self.session.post(url, data=form_data, headers=auth_headers, timeout=timeout) as resp:
                    if resp.status in [200, 201, 202]:
                        picture_id = None
                        img_w, img_h = self.default_width, self.default_height
                        try:
                            resp_json = await resp.json()
                            if isinstance(resp_json, dict):
                                picture_id = resp_json.get("id")
                                dims = (
                                    resp_json.get("properties", {})
                                    .get("pers:interior_orientation", {})
                                    .get("sensor_array_dimensions")
                                )
                                if isinstance(dims, list) and len(dims) == 2 and dims[0] and dims[1]:
                                    img_w, img_h = int(dims[0]), int(dims[1])
                        except Exception:
                            pass

                        # 3. 上傳成功後，若啟用 Semantics 或 Annotations，立即寫入該照片的附加屬性
                        if picture_id and (self.enable_semantics_upload or self.enable_annotations_upload):
                            attr_result = await self._apply_post_upload_attributes(
                                collection_id=collection_id,
                                picture_id=picture_id,
                                record=record,
                                img_width=img_w,
                                img_height=img_h,
                                include_heading_patch=False,
                                wait_ready=True,
                            )
                            self.record_attribute_result(keyname, attr_result)

                        logger.debug("影像上傳 - 成功: KeyName=%s, PicID=%s", keyname, picture_id)
                        return True
                    elif resp.status == 409:
                        error_text = await resp.text()
                        logger.info("影像上傳 - 影像已存在 (409): KeyName=%s", keyname)
                        raise ImageAlreadyExistsError(f"影像已存在: {error_text}")
                    elif resp.status >= 500:
                        # 伺服器錯誤，應該重試
                        error_text = await resp.text()
                        raise RetryableUploadError(
                            f"伺服器錯誤 (HTTP {resp.status}): {error_text[:200]}"
                        )
                    else:
                        # 4xx 客戶端錯誤（除了 409），不應重試
                        error_text = await resp.text()
                        logger.error(
                            "影像上傳 - 客戶端錯誤 (不重試): KeyName=%s, HTTP %d, %s",
                            keyname, resp.status, error_text[:200]
                        )
                        return False

        except ImageAlreadyExistsError:
            raise  # 直接拋出，讓上層處理

        except (ServerDisconnectedError, ClientConnectorError,
                ServerTimeoutError, asyncio.TimeoutError,
                ConnectionResetError, ClientOSError, OSError) as e:
            # ✅ 網路相關錯誤，記錄後重新拋出以觸發重試
            logger.warning(
                "影像上傳 - 網路錯誤 (將重試): KeyName=%s, 類型=%s, 錯誤=%s",
                keyname, type(e).__name__, str(e)
            )
            raise RetryableUploadError(f"網路錯誤: {type(e).__name__} - {str(e)}")

        except FileNotFoundError:
            raise  # 檔案不存在，不重試

        except Exception as e:
            # 未列入 RETRYABLE_EXCEPTIONS 的例外（如程式邏輯錯誤、資料格式錯誤）
            # 視為永久性失敗，記錄完整資訊後直接失敗，不重試
            logger.error(
                "影像上傳 - 非預期例外 (視為永久性失敗，不重試): KeyName=%s, 類型=%s, 錯誤=%s",
                keyname, type(e).__name__, str(e),
                exc_info=True  # 包含完整 traceback
            )
            raise

    async def safe_upload_image(
        self,
        semaphore: asyncio.Semaphore,
        collection_id: str,
        record: StandardImageRecord,
    ) -> bool:
        """安全上傳影像（使用預綁定的指數退避重試器）"""
        async with semaphore:
            try:
                result = await self._upload_with_retry(collection_id, record)
                return True if result else False

            except ImageAlreadyExistsError:
                if record.keyname in self._retried_keynames:
                    # 先前的上傳因網路錯誤中斷，伺服器其實已收下，屬性沒有人寫；記錄下來避免靜默遺失
                    logger.warning(
                        "影像屬性 - 重試後判定照片已存在，屬性未寫入（上一次上傳可能已成功）: KeyName=%s",
                        record.keyname,
                    )
                    self.attribute_failures.append(record.keyname)
                return True
            except Exception as e:
                # 只有非重試類型的異常才會到這裡
                logger.error(
                    "影像上傳 - 非預期錯誤 (非網路問題): KeyName=%s, 類型=%s, 錯誤=%s",
                    record.keyname, type(e).__name__, str(e)
                )
                return False
    async def _upload_single_uploadset_file_impl(
        self,
        upload_set_id: str,
        record: StandardImageRecord,
    ) -> bool:
        """上傳單張照片至 UploadSet (POST /api/upload_sets/{id}/files)"""
        if self.dry_run:
            logger.info(
                "[DRY-RUN] 略過 UploadSet 單張照片上傳: KeyName=%s, UploadSet=%s",
                record.keyname,
                upload_set_id,
            )
            return True

        keyname = record.keyname
        image_path = os.path.join(self.image_base_path, f"{keyname}.jpg")
        if not os.path.exists(image_path):
            raise FileNotFoundError(f"影像檔案不存在: {image_path}")

        try:
            auth_headers = {}
            if self.api_client.auth_config:
                token = await self.api_client.get_token()
                if token:
                    auth_headers["Authorization"] = f"Bearer {token}"

            with open(image_path, "rb") as img_file:
                form_data = aiohttp.FormData()
                form_data.add_field("isBlurred", "true" if record.is_blurred else "false")
                if record.formatted_gps_time:
                    form_data.add_field("override_capture_time", record.formatted_gps_time)
                form_data.add_field("override_latitude", str(record.gps_y))
                form_data.add_field("override_longitude", str(record.gps_x))

                extra_payload = record.to_upload_set_file_payload(config=self._config)
                if "semantics" in extra_payload:
                    form_data.add_field("semantics", extra_payload["semantics"], content_type="application/json")
                if "annotations" in extra_payload:
                    form_data.add_field("annotations", extra_payload["annotations"], content_type="application/json")

                # 不送 heading
                form_data.add_field(
                    "file",
                    img_file,
                    filename=os.path.basename(image_path),
                    content_type="image/jpeg",
                )

                url = f"{self.api_client.base_url}/api/upload_sets/{upload_set_id}/files"
                timeout = ClientTimeout(total=self.upload_timeout)

                async with self.session.post(url, data=form_data, headers=auth_headers, timeout=timeout) as resp:
                    if resp.status in (200, 201, 202):
                        logger.debug("UploadSet 檔案上傳成功: KeyName=%s", keyname)
                        return "success"
                    elif resp.status == 409:
                        error_text = await resp.text()
                        logger.info("UploadSet 檔案已存在 (409): KeyName=%s", keyname)
                        return "skipped"
                    elif resp.status >= 500:
                        error_text = await resp.text()
                        raise RetryableUploadError(
                            f"伺服器錯誤 (HTTP {resp.status}): {error_text[:200]}"
                        )
                    else:
                        error_text = await resp.text()
                        logger.error(
                            "UploadSet 檔案客戶端錯誤 (不重試): KeyName=%s, HTTP %d, %s",
                            keyname, resp.status, error_text[:200]
                        )
                        return "failed" 

        except ImageAlreadyExistsError:
            raise
        except (ServerDisconnectedError, ClientConnectorError,
                ServerTimeoutError, asyncio.TimeoutError,
                ConnectionResetError, ClientOSError, OSError) as e:
            logger.warning(
                "UploadSet 檔案網路錯誤 (將重試): KeyName=%s, 類型=%s, 錯誤=%s",
                keyname, type(e).__name__, str(e)
            )
            raise RetryableUploadError(f"網路錯誤: {type(e).__name__} - {str(e)}")
        except FileNotFoundError:
            raise
        except Exception as e:
            logger.error(
                "UploadSet 檔案非預期例外 (不重試): KeyName=%s, 類型=%s, 錯誤=%s",
                keyname, type(e).__name__, str(e),
                exc_info=True
            )
            raise

    async def safe_upload_uploadset_file(
        self,
        semaphore: asyncio.Semaphore,
        upload_set_id: str,
        record: StandardImageRecord,
    ) -> str:
        """
        安全上傳單張照片至 UploadSet（使用重試裝飾器）
        回傳: 'success' | 'skipped' | 'failed'
        """
        async with semaphore:
            try:
                result = await self._upload_uploadset_file_with_retry(upload_set_id, record)
                if result == "skipped" or isinstance(result, ImageAlreadyExistsError):
                    return "skipped"
                return "success" if result is True or result == "success" else "failed"
            except ImageAlreadyExistsError:
                logger.info("UploadSet - 照片已存在 (409)，計入略過: KeyName=%s", record.keyname)
                return "skipped"
            except Exception as e:
                logger.error(
                    "UploadSet - 非預期錯誤: KeyName=%s, 類型=%s, 錯誤=%s",
                    record.keyname, type(e).__name__, str(e)
                )
                return "failed" 

    def _log_retry_attempt(self, retry_state):
        """重試前記錄日誌"""
        exception = retry_state.outcome.exception()
        attempt = retry_state.attempt_number
        wait_time = retry_state.next_action.sleep if retry_state.next_action else 0

        # args = (collection_id, record)，self 已綁定不計入
        keyname = "Unknown"
        if hasattr(retry_state, 'args') and len(retry_state.args) >= 2:
            keyname = retry_state.args[1].keyname
            self._retried_keynames.add(keyname)

        logger.warning(
            "影像上傳 - 重試中: KeyName=%s, 第 %d 次嘗試, 等待 %.1f 秒, 錯誤類型=%s",
            keyname, attempt, wait_time, type(exception).__name__
        )

    def _log_retry_exhausted(self, retry_state):
        """重試用盡時的回調"""
        exception = retry_state.outcome.exception() if retry_state.outcome else None

        # args = (collection_id, record)，self 已綁定不計入
        keyname = "Unknown"
        collection_id = "Unknown"
        if hasattr(retry_state, 'args') and len(retry_state.args) >= 2:
            collection_id = retry_state.args[0]
            keyname = retry_state.args[1].keyname

        error_msg = str(exception) if exception else "Unknown error"
        error_type = type(exception).__name__ if exception else "Unknown"
        
        # 409 或已存在錯誤視為成功
        if exception and isinstance(exception, ImageAlreadyExistsError):
            logger.info("影像上傳 - 影像已存在，視為成功: KeyName=%s", keyname)
            return True  # 返回成功
        
        logger.error(
            "影像上傳 - 重試用盡: KeyName=%s, 嘗試次數=%d, 錯誤類型=%s, 錯誤=%s",
            keyname, retry_state.attempt_number, error_type, error_msg
        )
        
        # 記錄到失敗追蹤器
        if self.failure_tracker:
            self.failure_tracker.record_upload_failure(
                keyname=keyname,
                collection_id=collection_id,
                error=f"[{error_type}] {error_msg}",
                retry_count=retry_state.attempt_number
            )
            self.failure_tracker.record_collection_failure(collection_id)
        
        return False  # 返回失敗

    async def _sleep_between_batches(self, batch_delay: int) -> None:
        """
        資源感知 (Resource-Aware) 的批次間延遲：
        當 ResourceMonitor 回報 Job Queue 為 safe 時直接跳過長延遲，加速閒置時的處理。
        """
        if batch_delay <= 0:
            return
        if self.enable_resource_monitor and self.resource_monitor:
            _, stats = await self.resource_monitor.check_resources()
            if stats.get("status") == "safe":
                logger.debug("影像上傳 - Job Queue 安全，跳過批次延遲 (%d 秒)", batch_delay)
                return
        await asyncio.sleep(batch_delay)

    @staticmethod
    def _normalize_to_records(
        data: Union[pd.DataFrame, SequenceBatch, List[StandardImageRecord]],
    ) -> List[StandardImageRecord]:
        """將輸入統一轉為 `List[StandardImageRecord]`（向下相容 DataFrame 輸入）"""
        if isinstance(data, SequenceBatch):
            return list(data.records)
        if isinstance(data, list):
            return data
        if isinstance(data, pd.DataFrame):
            if data.empty:
                return []
            records: List[StandardImageRecord] = []
            for rank, (_, row) in enumerate(data.iterrows(), start=1):
                if pd.isna(row.get("KeyName")) or pd.isna(row.get("GPSTime")):
                    continue
                seq_pos = int(row["seq_position"]) if "seq_position" in row and not pd.isna(row["seq_position"]) else rank
                records.append(StandardImageRecord.from_row(row, seq=seq_pos))
            return records
        return []
    
    async def upload_sequence(
        self,
        df: Union[pd.DataFrame, SequenceBatch, List[StandardImageRecord]],
        collection_id: Optional[str] = None,
        use_upload_set: Optional[bool] = None,
    ) -> Dict[str, int]:
        """
        上傳完整序列。
        若 use_upload_set 為 True（未指定時取 Settings.USE_UPLOAD_SET_API），
        則導向 UploadSet 一階段上傳模式；否則走 legacy Collection + Items 流程。
        呼叫端可明確傳 False，讓特定序列（例如舊流程留下的半成品）退回 legacy 接續。
        """
        if use_upload_set is None:
            use_upload_set = self.config.features.use_upload_set_api
        if use_upload_set:
            return await self._upload_sequence_uploadset(df)
        return await self._upload_sequence_legacy(df, collection_id)

    async def _upload_sequence_uploadset(
        self,
        df: Union[pd.DataFrame, SequenceBatch, List[StandardImageRecord]],
    ) -> Dict[str, int]:
        """
        UploadSet 一階段上傳模式核心演算法：
        1. 去重照舊（DuplicateChecker：KeyName + MD5），已存在者跳過。
        2. 以序列第一張的 KeyName 呼叫 find_open_upload_set。
           - 找到 → 沿用該 UploadSet（續傳）。
           - 沒找到 → create_upload_set。
        3. list_upload_set_files 取得伺服器已收清單，只上傳不在清單內的照片。
        4. 逐張 POST /files（不送 heading）。409 視為已存在不算失敗。
        5. complete_upload_set 並輪詢至 completed 且 dispatched 且 ready（上限 10 分鐘）。
        6. 沿用既有並發控制、ResourceMonitor 節流、批次策略與 GC。
        """
        records = self._normalize_to_records(df)
        if not records:
            return {"successful": 0, "failed": 0, "skipped": 0, "total": 0}

        # 1. 去重照舊
        pending_records: List[StandardImageRecord] = []
        skipped_records: List[StandardImageRecord] = []

        if self.enable_deduplication and self.dedup_checker:
            all_keynames = [r.keyname for r in records if r.keyname]
            await self.dedup_checker.preload_keynames(all_keynames)
            for rec in records:
                try:
                    should_skip, reason = await self.dedup_checker.should_skip_upload(
                        keyname=rec.keyname,
                        img_url=rec.img_url,
                        check_md5=self.enable_md5_check,
                        session=self.session,
                    )
                    if should_skip:
                        logger.info("UploadSet 去重 - 跳過已存在照片: KeyName=%s, 原因=%s", rec.keyname, reason)
                        skipped_records.append(rec)
                    else:
                        pending_records.append(rec)
                except Exception as e:
                    logger.warning("UploadSet 去重 - 檢查失敗: KeyName=%s, 錯誤=%s", rec.keyname, e)
                    if self.dedup_failure_behavior == "skip":
                        skipped_records.append(rec)
                    else:
                        pending_records.append(rec)
        else:
            pending_records = list(records)

        # 2. 以序列第一張 KeyName 尋找未完成的 UploadSet。
        # 要在「全部已在庫」的提前結束之前找：照片都送完、但 complete 前中斷時，
        # 照片已在資料庫（尚未進序列），此時仍須接續完成該 UploadSet，否則序列永遠不會出現。
        first_keyname = records[0].keyname
        open_us = await self.api_client.find_open_upload_set(first_keyname)

        if not pending_records and not open_us:
            logger.info("UploadSet - 所有照片已在庫，全部跳過 (共 %d 張)", len(records))
            return {
                "successful": 0,
                "failed": 0,
                "skipped": len(skipped_records),
                "total": len(records),
            }

        if open_us:
            upload_set_id = open_us["id"]
            logger.info("UploadSet - 沿用既有未派送之 UploadSet: ID=%s (first_keyname=%s)", upload_set_id, first_keyname)
        else:
            title = getattr(df, "title", None) or f"Sequence {records[0].formatted_gps_time or first_keyname}"
            semantics = getattr(df, "build_collection_semantics", lambda: [])()
            metadata = {"tms_first_keyname": first_keyname}
            estimated_nb_files = len(pending_records)
            created = await self.api_client.create_upload_set(
                title=title,
                metadata=metadata,
                semantics=semantics,
                estimated_nb_files=estimated_nb_files,
                visibility=self.config.upload.default_visibility,
                relative_heading=self.config.upload.relative_heading,
            )
            if not created or not created.get("id"):
                logger.error("UploadSet - 建立失敗: first_keyname=%s", first_keyname)
                return {
                    "successful": 0,
                    "failed": len(pending_records),
                    "skipped": len(skipped_records),
                    "total": len(records),
                }
            upload_set_id = created["id"]
            logger.info("UploadSet - 新建成功: ID=%s (first_keyname=%s, title=%s)", upload_set_id, first_keyname, title)

        if isinstance(df, SequenceBatch):
            df.upload_set_id = upload_set_id

        # 3. 取得已收清單
        files_resp = await self.api_client.list_upload_set_files(upload_set_id)
        server_files = set()
        if files_resp and isinstance(files_resp, dict):
            for item in files_resp.get("files", []):
                fn = item.get("file_name") or item.get("filename") or ""
                if fn:
                    server_files.add(fn)
                    if fn.endswith(".jpg"):
                        server_files.add(fn[:-4])

        to_upload: List[StandardImageRecord] = []
        already_in_set = 0
        for rec in pending_records:
            if rec.keyname in server_files or f"{rec.keyname}.jpg" in server_files:
                already_in_set += 1
            else:
                to_upload.append(rec)

        logger.info(
            "UploadSet - 檔案狀態: 待傳=%d, 已收=%d, 去重略過=%d, 總計=%d",
            len(to_upload), already_in_set, len(skipped_records), len(records),
        )

        # 4. 分批上傳
        sequence_size = len(to_upload)
        if self.seq_handler:
            batch_config = self.seq_handler.get_batch_config(sequence_size)
        else:
            batch_config = {'batch_size': 30, 'batch_delay': 15, 'max_concurrent': 2}

        if self.enable_resource_monitor and self.resource_monitor:
            batch_size = await self.resource_monitor.get_dynamic_batch_size(batch_config['batch_size'], sequence_size)
            batch_delay = await self.resource_monitor.get_dynamic_batch_delay(batch_config['batch_delay'])
        else:
            batch_size, batch_delay = batch_config['batch_size'], batch_config['batch_delay']

        batches = [to_upload[i:i + batch_size] for i in range(0, len(to_upload), batch_size)]
        semaphore = asyncio.Semaphore(batch_config['max_concurrent'])

        total_successful = 0
        total_skipped = len(skipped_records) + already_in_set
        total_failed = 0

        for batch_num, batch_records in enumerate(batches, 1):
            logger.info("UploadSet - 處理批次 %d/%d (筆數: %d)", batch_num, len(batches), len(batch_records))

            if self.enable_resource_monitor and self.resource_monitor:
                is_safe, _ = await self.resource_monitor.check_resources()
                if not is_safe:
                    logger.warning("UploadSet - 系統資源緊張，等待恢復...")
                    await self.resource_monitor.wait_for_resources(max_wait=300)

            tasks = [
                self.safe_upload_uploadset_file(semaphore, upload_set_id, rec)
                for rec in batch_records
            ]

            if tasks:
                results = await asyncio.gather(*tasks, return_exceptions=True)
                for r in results:
                    if r == "success":
                        total_successful += 1
                    elif r == "skipped":
                        total_skipped += 1
                    else:
                        total_failed += 1
                tasks.clear()
                self.memory_gc.collect_if_needed()

            if batch_num < len(batches):
                await self._sleep_between_batches(batch_delay)

        # 5. 若有失敗照片，保留未派送的 UploadSet 供續傳重跑，不呼叫 complete
        if total_failed > 0:
            logger.warning(
                "UploadSet - 序列有 %d 張照片上傳失敗，不呼叫 complete，保留 UploadSet %s 供後續重跑續傳",
                total_failed,
                upload_set_id,
            )
            self.memory_gc.collect_if_needed(force=True)
            return {
                "successful": total_successful,
                "failed": total_failed,
                "skipped": total_skipped,
                "total": total_successful + total_failed + total_skipped,
            }

        # 全部成功或略過，呼叫 complete_upload_set
        logger.info("UploadSet - 呼叫 complete: ID=%s", upload_set_id)
        comp_res = await self.api_client.complete_upload_set(upload_set_id)
        if not comp_res:
            logger.error(
                "UploadSet - 呼叫 complete_upload_set 失敗，不執行輪詢且不回報成功: ID=%s",
                upload_set_id,
            )
            self.memory_gc.collect_if_needed(force=True)
            return {
                "successful": total_successful,
                "failed": 1,
                "skipped": total_skipped,
                "total": total_successful + total_skipped + 1,
            }

        # 等待上限依照片數量調整：伺服器逐張處理，大序列固定 10 分鐘不夠
        max_poll_seconds = max(
            self.config.upload.upload_set_poll_min_seconds,
            int(len(records) * self.config.upload.upload_set_poll_seconds_per_photo),
        )
        poll_interval = 5
        max_polls = max_poll_seconds // poll_interval
        is_ready = False

        for _ in range(max_polls):
            info = await self.api_client.get_upload_set(upload_set_id, quiet=True)
            if info and info.get("completed") and info.get("dispatched") and info.get("ready"):
                is_ready = True
                logger.info("UploadSet - 派送就緒 (completed+dispatched+ready): ID=%s", upload_set_id)
                break
            await asyncio.sleep(poll_interval)

        if not is_ready:
            logger.warning("UploadSet - 輪詢派送就緒逾時 (%d 秒): ID=%s", max_poll_seconds, upload_set_id)
            self.memory_gc.collect_if_needed(force=True)
            return {
                "successful": total_successful,
                "failed": 1,
                "skipped": total_skipped,
                "total": total_successful + total_skipped + 1,
            }

        self.memory_gc.collect_if_needed(force=True)

        return {
            "successful": total_successful,
            "failed": 0,
            "skipped": total_skipped,
            "total": total_successful + total_skipped,
        }

    async def _upload_sequence_legacy(
        self,
        df: Union[pd.DataFrame, SequenceBatch, List[StandardImageRecord]],
        collection_id: str,
    ) -> Dict[str, int]:
        """上傳完整序列 (接收標準化 `StandardImageRecord` 清單或 DataFrame，整合資源管理與批次清理)"""
        records = self._normalize_to_records(df)
        if not records:
            return {"successful": 0, "failed": 0, "total": 0}

        # 1. 取得批次配置 (動態或預設)
        sequence_size = len(records)
        if self.seq_handler:
            batch_config = self.seq_handler.get_batch_config(sequence_size)
        else:
            batch_config = {'batch_size': 30, 'batch_delay': 15, 'max_concurrent': 2}
        
        # 資源監控動態調整
        if self.enable_resource_monitor and self.resource_monitor:
            batch_size = await self.resource_monitor.get_dynamic_batch_size(batch_config['batch_size'], sequence_size)
            batch_delay = await self.resource_monitor.get_dynamic_batch_delay(batch_config['batch_delay'])
        else:
            batch_size, batch_delay = batch_config['batch_size'], batch_config['batch_delay']
        
        logger.info("影像上傳 - 序列啟動: %d 張, Batch: %d, 併發限制: %d", sequence_size, batch_size, batch_config['max_concurrent'])

        # 2. 分批處理
        batches = [records[i:i + batch_size] for i in range(0, len(records), batch_size)]
        semaphore = asyncio.Semaphore(batch_config['max_concurrent'])
        
        total_successful = 0
        total_failed = 0

        for batch_num, batch_records in enumerate(batches, 1):
            logger.info("影像上傳 - 處理批次 %d/%d (資料筆數: %d)", batch_num, len(batches), len(batch_records))
            
            # 資源預檢查
            if self.enable_resource_monitor and self.resource_monitor:
                is_safe, _ = await self.resource_monitor.check_resources()
                if not is_safe:
                    logger.warning("影像上傳 - 系統資源緊張, 等待恢復...")
                    await self.resource_monitor.wait_for_resources(max_wait=300)

            # 批次預載 KeyName 存在狀態：1 次 IN 查詢取代批次內逐張的個別查詢
            if self.enable_deduplication and self.dedup_checker:
                batch_keynames = [r.keyname for r in batch_records if r.keyname]
                await self.dedup_checker.preload_keynames(batch_keynames)

            tasks = [
                self.safe_upload_image(semaphore, collection_id, rec)
                for rec in batch_records
            ]
            
            if tasks:
                results = await asyncio.gather(*tasks, return_exceptions=True)
                
                batch_successful = sum(1 for r in results if r is True)
                total_successful += batch_successful
                total_failed += (len(tasks) - batch_successful)
                
                # 顯式釋放任務物件記憶體並觸發 GC
                tasks.clear()
                self.memory_gc.collect_if_needed()
                
                logger.info(
                    "影像上傳 - 批次 %d 完成: 成功 %d, 失敗 %d",
                    batch_num, batch_successful, len(results) - batch_successful
                )

            # 資源感知批次延遲
            if batch_num < len(batches):
                await self._sleep_between_batches(batch_delay)

        self.memory_gc.collect_if_needed(force=True)
        
        return {
            "successful": total_successful,
            "failed": total_failed,
            "total": total_successful + total_failed
        }

    async def backfill_sequence(
        self,
        records: List[StandardImageRecord],
        uploaded_pictures: Dict[str, PictureDBRecord],
        default_collection_id: Optional[str] = None,
        dry_run: Optional[bool] = None,
    ) -> Dict[str, int]:
        """
        針對已上傳至 GeoVisio 的既有照片，批次新增或智慧覆蓋更新 (Smart Upsert)
        車頭方位角 (`heading`)、照片層級 `semantics` (`speed`, `ai_percentage` 等) 與物件標註 `annotations`。
        若啟用 dry_run，則不發送任何 PATCH/POST/DELETE 修改請求，僅輸出預計變更統計。
        """
        is_dry = self.dry_run if dry_run is None else dry_run

        if not records:
            return {
                "successful": 0,
                "failed": 0,
                "skipped": 0,
                "total": 0,
                "matched": 0,
                "semantics_added": 0,
                "semantics_deleted": 0,
                "annotations_added": 0,
                "annotations_deleted": 0,
                "annotations_updated": 0,
                "heading_patched": 0,
                "unchanged": 0,
            }

        matched_pairs: List[tuple[StandardImageRecord, PictureDBRecord]] = []
        skipped_count = 0
        for rec in records:
            db_pic = uploaded_pictures.get(rec.keyname)
            if db_pic and (db_pic.collection_id or default_collection_id):
                matched_pairs.append((rec, db_pic))
            else:
                skipped_count += 1

        if not matched_pairs:
            logger.warning("屬性回填 - 此序列在資料庫中找不到已上傳的照片 (略過 %d 張)", skipped_count)
            return {
                "successful": 0,
                "failed": 0,
                "skipped": skipped_count,
                "total": len(records),
                "matched": 0,
                "semantics_added": 0,
                "semantics_deleted": 0,
                "annotations_added": 0,
                "annotations_deleted": 0,
                "annotations_updated": 0,
                "heading_patched": 0,
                "unchanged": 0,
            }

        sequence_size = len(matched_pairs)
        if self.seq_handler:
            batch_config = self.seq_handler.get_batch_config(sequence_size)
        else:
            batch_config = {"batch_size": 50, "batch_delay": 5, "max_concurrent": 5}

        batch_size = batch_config["batch_size"]
        batch_delay = 0 if is_dry else batch_config["batch_delay"]
        semaphore = asyncio.Semaphore(max(batch_config["max_concurrent"], 5))

        batches = [
            matched_pairs[i : i + batch_size]
            for i in range(0, len(matched_pairs), batch_size)
        ]

        total_successful = 0
        total_failed = 0
        total_semantics_added = 0
        total_semantics_deleted = 0
        total_annotations_added = 0
        total_annotations_deleted = 0
        total_annotations_updated = 0
        total_heading_patched = 0
        total_unchanged = 0

        async def _backfill_one(rec: StandardImageRecord, db_pic: PictureDBRecord) -> Dict[str, Any]:
            async with semaphore:
                cid = db_pic.collection_id or default_collection_id
                return await self._apply_post_upload_attributes(
                    collection_id=cid,
                    picture_id=db_pic.picture_id,
                    record=rec,
                    img_width=db_pic.width,
                    img_height=db_pic.height,
                    include_heading_patch=True,
                    existing_db_record=db_pic,
                    dry_run=is_dry,
                )

        for batch_num, batch_items in enumerate(batches, 1):
            tasks = [_backfill_one(rec, db_pic) for rec, db_pic in batch_items]
            results = await asyncio.gather(*tasks, return_exceptions=True)

            for r in results:
                if isinstance(r, dict):
                    if r.get("ok", False):
                        total_successful += 1
                    else:
                        total_failed += 1
                    total_semantics_added += r.get("semantics_added", 0)
                    total_semantics_deleted += r.get("semantics_deleted", 0)
                    total_annotations_added += r.get("annotations_added", 0)
                    total_annotations_deleted += r.get("annotations_deleted", 0)
                    total_annotations_updated += r.get("annotations_updated", 0)
                    total_heading_patched += r.get("heading_patched", 0)
                    if r.get("unchanged", False):
                        total_unchanged += 1
                elif r is True:
                    total_successful += 1
                else:
                    total_failed += 1

            tasks.clear()

            if batch_num < len(batches) and batch_delay > 0:
                await self._sleep_between_batches(batch_delay)

        if is_dry:
            logger.info(
                "[DRY-RUN] 序列回填預覽完成: 比對=%d, 略過=%d, 無需變更=%d | "
                "預計變更: Semantics 新增=%d, 刪除=%d | "
                "Annotations 新增=%d, 刪除=%d (更新=%d) | "
                "PATCH Heading=%d 張",
                len(matched_pairs),
                skipped_count,
                total_unchanged,
                total_semantics_added,
                total_semantics_deleted,
                total_annotations_added,
                total_annotations_deleted,
                total_annotations_updated,
                total_heading_patched,
            )
        else:
            logger.info(
                "屬性回填 - 序列回填/更新完成: 成功=%d, 失敗=%d, 未上傳略過=%d, 無需變更=%d | "
                "變更統計: Semantics 新增=%d, 刪除=%d | "
                "Annotations 新增=%d, 刪除=%d (更新=%d) | "
                "PATCH Heading=%d 張",
                total_successful,
                total_failed,
                skipped_count,
                total_unchanged,
                total_semantics_added,
                total_semantics_deleted,
                total_annotations_added,
                total_annotations_deleted,
                total_annotations_updated,
                total_heading_patched,
            )

        return {
            "successful": total_successful,
            "failed": total_failed,
            "skipped": skipped_count,
            "total": len(records),
            "matched": len(matched_pairs),
            "semantics_added": total_semantics_added,
            "semantics_deleted": total_semantics_deleted,
            "annotations_added": total_annotations_added,
            "annotations_deleted": total_annotations_deleted,
            "annotations_updated": total_annotations_updated,
            "heading_patched": total_heading_patched,
            "unchanged": total_unchanged,
        }
