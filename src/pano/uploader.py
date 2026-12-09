"""
360 全景照片表單組裝、非同步上傳與本機續傳狀態管理模組（第三批 Task 2 / P5）

設計原則（嚴格遵守第三批定案規格）：
- 獨立於平面上傳，絕不匯入或呼叫 `ImageUploader`，亦不重用 `DuplicateChecker`
- 僅引用既有公開介面：`GeoVisioAPIClient`、`Settings`、`StandardImageRecord`、`SequenceBatch`、
  `ImageAlreadyExistsError`、`RetryableUploadError`
- 建構 `GeoVisioAPIClient` 必須明確傳 `dry_run=False`，`create_collection` 回 `None` 視為致命錯誤
- 請求網址一律使用 `guards.validate_target_url` 回傳的已驗證 `base_url`
- 影像寬高透過純標準庫 `read_jpeg_dimensions` 讀取實際檔案尺寸並強制檢查 2:1 比例
- 重試機制使用 `tenacity`（指數退避），並發以 `asyncio.Semaphore` 控管，日誌絕不輸出 token
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import datetime
import json
import logging
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import aiohttp
from aiohttp import ClientTimeout
from tenacity import AsyncRetrying, retry_if_exception_type, stop_after_attempt, wait_exponential

from src.api.exceptions import ImageAlreadyExistsError, RetryableUploadError
from src.api.geovisio_api_client import GeoVisioAPIClient
from src.config.settings import Settings
from src.models.schema import SequenceBatch, StandardImageRecord
from src.pano.guards import validate_concurrency, validate_state_dir
from src.pano.jpeg_size import InvalidJpegError, is_equirectangular_2_to_1, read_jpeg_dimensions

logger = logging.getLogger(__name__)

STATE_FILENAME = "pano_upload_state.jsonl"


@dataclass(frozen=True)
class UploadResult:
    """單張 360 照片的上傳結果"""

    keyname: str
    status: str  # "uploaded" | "skipped_state" | "skipped_409" | "failed"
    collection_id: Optional[str] = None
    picture_id: Optional[str] = None
    attributes_written: bool = True
    annotations_done: bool = True
    annotations_written: int = 0
    annotations_failed_indices: Tuple[int, ...] = ()
    error: Optional[str] = None


@dataclass
class PanoUploadSummary:
    """整批 360 上傳彙總統計"""

    uploaded: int = 0
    skipped_state: int = 0
    skipped_409: int = 0
    failed: int = 0
    annotations_written: int = 0
    attributes_unwritten_keynames: List[str] = field(default_factory=list)
    annotations_unwritten: List[Tuple[str, Tuple[int, ...]]] = field(default_factory=list)
    failed_sequences: List[str] = field(default_factory=list)
    results: List[UploadResult] = field(default_factory=list)


def create_pano_api_client(
    verified_base_url: str,
    session: aiohttp.ClientSession,
    auth_config: Optional[Dict[str, Any]] = None,
) -> GeoVisioAPIClient:
    """
    以已驗證的 `base_url` 建立 `GeoVisioAPIClient`，並明確傳入 `dry_run=False`。

    避免 `Settings.BACKFILL_DRY_RUN=True` 導致 POST/PATCH 被靜默攔截、使 `create_collection` 回 None。
    """
    return GeoVisioAPIClient(
        base_url=verified_base_url,
        session=session,
        auth_config=auth_config,
        dry_run=False,
    )


def build_form_fields(
    record: StandardImageRecord,
    image_path: Path,
    width: int,
    height: int,
    *,
    send_gpano_overrides: bool,
    is_blurred: bool,
) -> List[Tuple[str, str]]:
    """
    組裝 360 照片上傳的 multipart 文字欄位（不含 `picture` 檔案），欄位順序固定供測試斷言。

    規則：
    - `heading` 為 None 時不加 `override_Exif.GPSInfo.GPSImgDirection` 與 `GPSImgDirectionRef`
    - 有 `heading` 時使用 `record.normalized_heading`（整數 0~359，與平面舊流程一致）
    - `send_gpano_overrides=False` 時不加三個 `override_Xmp.GPano.*`
    - 寬高一律使用傳入的實際圖檔 `width`、`height`，絕不使用預設 1920x1080
    """
    _ = image_path  # 保留簽名一致性，檔案由呼叫端以欄位名 picture 串流附加
    fields: List[Tuple[str, str]] = [
        ("position", str(record.seq)),
        ("isBlurred", "true" if is_blurred else "false"),
        ("override_capture_time", record.formatted_gps_time),
        ("override_latitude", str(record.gps_y)),
        ("override_longitude", str(record.gps_x)),
    ]

    norm_heading = record.normalized_heading
    if norm_heading is not None:
        fields.append(("override_Exif.GPSInfo.GPSImgDirection", str(norm_heading)))
        fields.append(("override_Exif.GPSInfo.GPSImgDirectionRef", "T"))

    if send_gpano_overrides:
        fields.append(("override_Xmp.GPano.ProjectionType", "equirectangular"))
        fields.append(("override_Xmp.GPano.FullPanoWidthPixels", str(int(width))))
        fields.append(("override_Xmp.GPano.FullPanoHeightPixels", str(int(height))))

    return fields


def build_pano_picture_semantics(
    record: StandardImageRecord,
    *,
    include_keyname: Optional[bool] = None,
    warn_annotations: bool = True,
) -> List[Dict[str, str]]:
    """
    組裝 360 照片上傳後要寫入的 semantics（比照平面格式，不呼叫 ImageUploader）。

    - 只寫 `record.semantics` 中的項目（例如 `speed`）
    - 若 `Settings.ENABLE_KEYNAME_SEMANTIC`（或顯式參數）為真，加上 `keyname` 標籤
    - 不在此處處理 `annotations`；當 `warn_annotations=True`（例如停用辨識框寫入或單獨呼叫）時記一則警告
    """
    if warn_annotations and record.annotations:
        logger.warning(
            "360 上傳 - 暫不處理辨識框 (annotations)，已忽略: keyname=%s (%d 筆)",
            record.keyname,
            len(record.annotations),
        )

    use_keyname = Settings.ENABLE_KEYNAME_SEMANTIC if include_keyname is None else include_keyname
    items: List[Dict[str, str]] = []
    seen: set[Tuple[str, str, str]] = set()

    if use_keyname and record.keyname:
        entry = {"key": "keyname", "value": str(record.keyname)[:256], "action": "add"}
        seen.add((entry["key"], entry["value"], entry["action"]))
        items.append(entry)

    for tag in record.semantics:
        d = tag.to_api_dict()
        if not d["key"] or not d["value"]:
            continue
        sig = (d["key"], d["value"], d["action"])
        if sig not in seen:
            seen.add(sig)
            items.append(d)

    return items


class PanoUploadStateStore:
    """本機續傳狀態檔管理（`{state_dir}/pano_upload_state.jsonl`）。"""

    def __init__(self, state_dir: Path):
        self.state_dir: Path = validate_state_dir(str(state_dir))
        self.state_file: Path = self.state_dir / STATE_FILENAME
        self.uploaded_keynames: set[str] = set()
        self.sequence_collections: Dict[str, str] = {}
        self.entries_by_keyname: Dict[str, Dict[str, Any]] = {}
        self._load()

    def _load(self) -> None:
        if not self.state_file.is_file():
            return
        with self.state_file.open("r", encoding="utf-8") as f:
            for line_no, raw in enumerate(f, start=1):
                line = raw.strip()
                if not line:
                    continue
                try:
                    data = json.loads(line)
                except json.JSONDecodeError as exc:
                    raise ValueError(f"續傳狀態檔第 {line_no} 行 JSON 損毀: {self.state_file} ({exc})") from exc
                kn = str(data.get("keyname") or "").strip()
                cid = str(data.get("collection_id") or "").strip()
                sid = str(data.get("sequence_id") or "").strip()
                if kn:
                    self.uploaded_keynames.add(kn)
                    self.entries_by_keyname[kn] = data
                if sid and cid and sid not in self.sequence_collections:
                    self.sequence_collections[sid] = cid

    def get_collection_id(self, sequence_id: str) -> Optional[str]:
        return self.sequence_collections.get(sequence_id)

    def get_entry(self, keyname: str) -> Optional[Dict[str, Any]]:
        return self.entries_by_keyname.get(keyname)

    def has_uploaded(self, keyname: str) -> bool:
        return keyname in self.uploaded_keynames

    def is_annotations_done(self, keyname: str) -> bool:
        entry = self.entries_by_keyname.get(keyname)
        if not entry:
            return False
        return bool(entry.get("annotations_done", False))

    def record_uploaded(
        self,
        *,
        keyname: str,
        collection_id: str,
        picture_id: str,
        sequence_id: Optional[str] = None,
        annotations_done: bool = True,
    ) -> None:
        self.state_dir.mkdir(parents=True, exist_ok=True)
        now_iso = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
        entry: Dict[str, Any] = {
            "keyname": keyname,
            "collection_id": collection_id,
            "picture_id": picture_id,
            "uploaded_at": now_iso,
            "annotations_done": bool(annotations_done),
        }
        if sequence_id:
            entry["sequence_id"] = sequence_id
        with self.state_file.open("a", encoding="utf-8", newline="\n") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
            f.flush()
        self.uploaded_keynames.add(keyname)
        self.entries_by_keyname[keyname] = entry
        if sequence_id and collection_id:
            self.sequence_collections[sequence_id] = collection_id


class PanoImageUploader:
    """單張 360 全景照片上傳器（支援 tenacity 指數退避重試與上傳後語意寫入）。"""

    def __init__(
        self,
        api_client: GeoVisioAPIClient,
        session: aiohttp.ClientSession,
        *,
        verified_base_url: str,
        send_gpano_overrides: Optional[bool] = None,
        is_blurred: Optional[bool] = None,
        write_annotations: Optional[bool] = None,
        max_annotations_per_picture: Optional[int] = None,
    ):
        if not isinstance(verified_base_url, str) or not verified_base_url.strip():
            raise ValueError("verified_base_url 為必填參數且不可為空（須由 guards.validate_target_url 回傳）")
        self.api_client = api_client
        self.session = session
        self.base_url: str = verified_base_url.strip().rstrip("/")
        self.send_gpano_overrides: bool = (
            Settings.PANO_SEND_GPANO_OVERRIDES if send_gpano_overrides is None else send_gpano_overrides
        )
        self.is_blurred: bool = Settings.PANO_IS_BLURRED if is_blurred is None else is_blurred
        self.write_annotations: bool = (
            Settings.PANO_WRITE_ANNOTATIONS if write_annotations is None else write_annotations
        )
        self.max_annotations_per_picture: int = (
            Settings.PANO_MAX_ANNOTATIONS_PER_PICTURE
            if max_annotations_per_picture is None
            else int(max_annotations_per_picture)
        )
        self.upload_timeout: int = Settings.UPLOAD_TIMEOUT
        self.retry_attempts: int = Settings.RETRY_ATTEMPTS
        self.retry_min_wait: int = Settings.RETRY_MIN_WAIT
        self.retry_max_wait: int = Settings.RETRY_MAX_WAIT
        self.item_ready_timeout: int = Settings.ITEM_READY_TIMEOUT

    async def _post_picture_once(
        self,
        url: str,
        form_fields: Sequence[Tuple[str, str]],
        image_path: Path,
        keyname: str,
    ) -> Tuple[str, Optional[str], Optional[str]]:
        """
        執行單次 POST 上傳嘗試。

        Returns:
            `(outcome, picture_id, error_msg)` 其中 `outcome` 為 `"ok"` 或 `"client_error"`。
            遇 409 拋 `ImageAlreadyExistsError`；遇 5xx 或網路例外拋 `RetryableUploadError`。
        """
        headers: Dict[str, str] = {}
        if self.api_client.auth_config:
            token = await self.api_client.get_token()
            if token:
                headers["Authorization"] = f"Bearer {token}"

        try:
            with image_path.open("rb") as img_file:
                form_data = aiohttp.FormData()
                for field_name, field_value in form_fields:
                    form_data.add_field(field_name, field_value)
                form_data.add_field(
                    "picture",
                    img_file,
                    filename=image_path.name,
                    content_type="image/jpeg",
                )

                timeout = ClientTimeout(total=self.upload_timeout)
                async with self.session.post(url, data=form_data, headers=headers, timeout=timeout) as resp:
                    if resp.status in (200, 201, 202):
                        picture_id: Optional[str] = None
                        try:
                            resp_json = await resp.json()
                            if isinstance(resp_json, dict) and resp_json.get("id"):
                                picture_id = str(resp_json["id"])
                        except Exception:
                            pass
                        return "ok", picture_id, None

                    if resp.status == 409:
                        body = await resp.text()
                        logger.info("360 上傳 - 照片已存在 (HTTP 409)，跳過: keyname=%s", keyname)
                        raise ImageAlreadyExistsError(f"HTTP 409: {body[:200]}")

                    if resp.status >= 500:
                        body = await resp.text()
                        logger.warning(
                            "360 上傳 - 伺服器錯誤 (HTTP %d，將重試): keyname=%s, body=%s",
                            resp.status,
                            keyname,
                            body[:200],
                        )
                        raise RetryableUploadError(f"HTTP {resp.status}: {body[:200]}")

                    # 其他 4xx：不重試，記錄前 200 字元並回報失敗
                    body = await resp.text()
                    snippet = body[:200]
                    logger.error(
                        "360 上傳 - 客戶端錯誤 (HTTP %d，不重試): keyname=%s, body=%s",
                        resp.status,
                        keyname,
                        snippet,
                    )
                    return "client_error", None, f"HTTP {resp.status}: {snippet}"

        except (ImageAlreadyExistsError, RetryableUploadError):
            raise
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as exc:
            logger.warning(
                "360 上傳 - 網路例外 (%s，將重試): keyname=%s, 錯誤=%s",
                type(exc).__name__,
                keyname,
                str(exc),
            )
            raise RetryableUploadError(f"{type(exc).__name__}: {exc}") from exc

    async def write_annotations_for_picture(
        self,
        collection_id: str,
        picture_id: str,
        record: StandardImageRecord,
        img_width: int,
        img_height: int,
    ) -> Tuple[bool, int, Tuple[int, ...]]:
        """
        在照片 ready 後，將 `record.annotations` 逐一寫入 GeoVisio。

        規則：
        - `shape` 與 `semantics` 直接取自 `StandardAnnotation.to_api_payload(img_width, img_height)`，
          使用實際圖檔尺寸（非 1920×1080 預設值）。
        - 超過 `max_annotations_per_picture` 時只寫前 N 個並記錄警告。
        - 回傳 `None` 或 API 寫入失敗／例外之單一框記為失敗並繼續，絕不中止整張或整批。

        Returns:
            `(annotations_done, written_count, failed_1based_indices)`
        """
        total = len(record.annotations)
        if total == 0:
            return True, 0, ()

        cap = max(0, self.max_annotations_per_picture)
        if total > cap:
            logger.warning(
                "360 上傳 - 辨識框數量超過上限 (%d > %d)，僅寫入前 %d 個: keyname=%s",
                total,
                cap,
                cap,
                record.keyname,
            )
            target_anns = record.annotations[:cap]
        else:
            target_anns = record.annotations

        written_count = 0
        failed_indices: List[int] = []
        for idx, ann in enumerate(target_anns, start=1):
            payload = ann.to_api_payload(img_width=img_width, img_height=img_height)
            if payload is None:
                logger.warning(
                    "360 上傳 - 辨識框 payload 無效 (to_api_payload 回傳 None)，記為失敗並繼續: keyname=%s, 框序號=%d",
                    record.keyname,
                    idx,
                )
                failed_indices.append(idx)
                continue

            try:
                created = await self.api_client.create_item_annotation(
                    collection_id=collection_id,
                    item_id=picture_id,
                    shape=payload["shape"],
                    semantics=payload["semantics"],
                )
            except Exception as exc:
                logger.warning(
                    "360 上傳 - 辨識框寫入發生例外，記為失敗並繼續: keyname=%s, pic_id=%s, 框序號=%d, 錯誤=%s",
                    record.keyname,
                    picture_id,
                    idx,
                    type(exc).__name__,
                )
                failed_indices.append(idx)
                continue

            if created is None:
                logger.warning(
                    "360 上傳 - 辨識框寫入失敗 (API 回傳 None)，記為失敗並繼續: keyname=%s, pic_id=%s, 框序號=%d",
                    record.keyname,
                    picture_id,
                    idx,
                )
                failed_indices.append(idx)
            else:
                written_count += 1

        return (len(failed_indices) == 0), written_count, tuple(failed_indices)

    async def upload_one(
        self,
        collection_id: str,
        record: StandardImageRecord,
        image_path: Path,
    ) -> UploadResult:
        """讀取實際圖檔尺寸、驗證 2:1、重試上傳並寫入照片層級語意與辨識框。"""
        keyname = record.keyname
        try:
            width, height = read_jpeg_dimensions(image_path)
        except (FileNotFoundError, InvalidJpegError, OSError) as exc:
            logger.error("360 上傳 - 無法讀取圖檔尺寸，拒絕上傳: keyname=%s, 錯誤=%s", keyname, exc)
            return UploadResult(keyname=keyname, status="failed", collection_id=collection_id, error=str(exc))

        if not is_equirectangular_2_to_1(width, height):
            msg = f"影像寬高比非 2:1 ({width}x{height})，拒絕上傳: {image_path.name}"
            logger.error("360 上傳 - %s", msg)
            return UploadResult(keyname=keyname, status="failed", collection_id=collection_id, error=msg)

        form_fields = build_form_fields(
            record,
            image_path,
            width,
            height,
            send_gpano_overrides=self.send_gpano_overrides,
            is_blurred=self.is_blurred,
        )
        url = f"{self.base_url}/api/collections/{collection_id}/items"

        retryer = AsyncRetrying(
            stop=stop_after_attempt(max(1, self.retry_attempts)),
            wait=wait_exponential(multiplier=1, min=self.retry_min_wait, max=self.retry_max_wait),
            retry=retry_if_exception_type(RetryableUploadError),
            reraise=True,
        )

        try:
            outcome, picture_id, err_msg = await retryer(
                self._post_picture_once,
                url,
                form_fields,
                image_path,
                keyname,
            )
        except ImageAlreadyExistsError:
            return UploadResult(keyname=keyname, status="skipped_409", collection_id=collection_id)
        except RetryableUploadError as exc:
            logger.error("360 上傳 - 重試耗盡仍失敗: keyname=%s, 錯誤=%s", keyname, exc)
            return UploadResult(keyname=keyname, status="failed", collection_id=collection_id, error=str(exc))

        if outcome != "ok":
            return UploadResult(keyname=keyname, status="failed", collection_id=collection_id, error=err_msg)

        # 上傳成功後寫入照片語意與辨識框（沒有 annotations 時行為與第三批完全相同）
        has_annotations = bool(record.annotations)
        need_annotations = bool(self.write_annotations and has_annotations)
        semantics = build_pano_picture_semantics(record, warn_annotations=not self.write_annotations)
        need_semantics = bool(semantics)

        attributes_written = True
        # 無辨識框時 annotations_done=True；有辨識框但停用寫入時 annotations_done=False（日後開啟可補寫）
        annotations_done = not has_annotations
        annotations_written = 0
        annotations_failed_indices: Tuple[int, ...] = ()

        if need_semantics or need_annotations:
            planned_ann_count = min(len(record.annotations), max(0, self.max_annotations_per_picture)) if need_annotations else 0
            if not picture_id:
                logger.warning("360 上傳 - 回應缺少 picture id，無法寫入語意或辨識框: keyname=%s", keyname)
                if need_semantics:
                    attributes_written = False
                if need_annotations:
                    annotations_done = False
                    annotations_failed_indices = tuple(range(1, planned_ann_count + 1))
            else:
                ready = await self.api_client.wait_item_ready(
                    collection_id,
                    picture_id,
                    timeout=self.item_ready_timeout,
                )
                if not ready:
                    logger.warning(
                        "360 上傳 - 照片未在 %d 秒內 ready，略過語意與辨識框寫入並繼續: keyname=%s, pic_id=%s",
                        self.item_ready_timeout,
                        keyname,
                        picture_id,
                    )
                    if need_semantics:
                        attributes_written = False
                    if need_annotations:
                        annotations_done = False
                        annotations_failed_indices = tuple(range(1, planned_ann_count + 1))
                else:
                    if need_semantics:
                        ok = await self.api_client.update_item_metadata(
                            collection_id,
                            picture_id,
                            semantics=semantics,
                        )
                        if not ok:
                            logger.warning(
                                "360 上傳 - 語意 PATCH 失敗，標記為屬性未寫入並繼續: keyname=%s, pic_id=%s",
                                keyname,
                                picture_id,
                            )
                            attributes_written = False

                    if need_annotations:
                        (
                            annotations_done,
                            annotations_written,
                            annotations_failed_indices,
                        ) = await self.write_annotations_for_picture(
                            collection_id=collection_id,
                            picture_id=picture_id,
                            record=record,
                            img_width=width,
                            img_height=height,
                        )

        return UploadResult(
            keyname=keyname,
            status="uploaded",
            collection_id=collection_id,
            picture_id=picture_id,
            attributes_written=attributes_written,
            annotations_done=annotations_done,
            annotations_written=annotations_written,
            annotations_failed_indices=annotations_failed_indices,
        )


class PanoUploadRunner:
    """360 序列上傳協調器（負責序列建立／續傳重用、Semaphore 並發控管與狀態檔持久化）。"""

    def __init__(
        self,
        api_client: GeoVisioAPIClient,
        uploader: PanoImageUploader,
        state_store: PanoUploadStateStore,
        *,
        title_prefix: str,
        max_concurrent: int = 1,
    ):
        self.api_client = api_client
        self.uploader = uploader
        self.state_store = state_store
        self.title_prefix = title_prefix
        self.max_concurrent = validate_concurrency(max_concurrent)

    async def run(
        self,
        batches: Sequence[SequenceBatch],
        images_dir: Path,
    ) -> PanoUploadSummary:
        """依序處理每個 SequenceBatch，並以 Semaphore 控制單序列內並發數。"""
        summary = PanoUploadSummary()
        sem = asyncio.Semaphore(self.max_concurrent)

        for batch in batches:
            seq_key = batch.sequence_id
            pending_records: List[StandardImageRecord] = []

            for rec in batch.records:
                if self.state_store.has_uploaded(rec.keyname):
                    # 狀態檔已上傳：若無需寫辨識框或已標記 annotations_done=True，直接跳過（不重傳亦不重寫辨識框）
                    need_backfill_anns = bool(
                        self.uploader.write_annotations
                        and rec.annotations
                        and not self.state_store.is_annotations_done(rec.keyname)
                    )
                    entry = self.state_store.get_entry(rec.keyname) or {}
                    prev_cid = str(entry.get("collection_id") or self.state_store.get_collection_id(seq_key) or "").strip()
                    prev_pid = str(entry.get("picture_id") or "").strip()

                    if need_backfill_anns and prev_cid and prev_pid:
                        img_path = images_dir / f"{rec.keyname}.jpg"
                        try:
                            w, h = read_jpeg_dimensions(img_path)
                        except (FileNotFoundError, InvalidJpegError, OSError) as exc:
                            logger.warning(
                                "360 上傳 - 續傳補寫辨識框無法讀取圖檔尺寸，略過: keyname=%s, 錯誤=%s",
                                rec.keyname,
                                exc,
                            )
                            planned = min(len(rec.annotations), max(0, self.uploader.max_annotations_per_picture))
                            failed_idxs = tuple(range(1, planned + 1))
                            res = UploadResult(
                                keyname=rec.keyname,
                                status="skipped_state",
                                collection_id=prev_cid,
                                picture_id=prev_pid,
                                annotations_done=False,
                                annotations_written=0,
                                annotations_failed_indices=failed_idxs,
                            )
                            summary.skipped_state += 1
                            if failed_idxs:
                                summary.annotations_unwritten.append((rec.keyname, failed_idxs))
                            summary.results.append(res)
                            continue

                        ready = await self.api_client.wait_item_ready(
                            prev_cid,
                            prev_pid,
                            timeout=self.uploader.item_ready_timeout,
                        )
                        if not ready:
                            planned = min(len(rec.annotations), max(0, self.uploader.max_annotations_per_picture))
                            failed_idxs = tuple(range(1, planned + 1))
                            ann_done, ann_written = False, 0
                        else:
                            ann_done, ann_written, failed_idxs = await self.uploader.write_annotations_for_picture(
                                collection_id=prev_cid,
                                picture_id=prev_pid,
                                record=rec,
                                img_width=w,
                                img_height=h,
                            )
                        if ann_done:
                            self.state_store.record_uploaded(
                                keyname=rec.keyname,
                                collection_id=prev_cid,
                                picture_id=prev_pid,
                                sequence_id=seq_key,
                                annotations_done=True,
                            )
                        res = UploadResult(
                            keyname=rec.keyname,
                            status="skipped_state",
                            collection_id=prev_cid,
                            picture_id=prev_pid,
                            annotations_done=ann_done,
                            annotations_written=ann_written,
                            annotations_failed_indices=failed_idxs,
                        )
                        summary.skipped_state += 1
                        summary.annotations_written += ann_written
                        if failed_idxs:
                            summary.annotations_unwritten.append((rec.keyname, failed_idxs))
                        summary.results.append(res)
                    else:
                        res = UploadResult(
                            keyname=rec.keyname,
                            status="skipped_state",
                            collection_id=self.state_store.get_collection_id(seq_key),
                            picture_id=prev_pid or None,
                            annotations_done=self.state_store.is_annotations_done(rec.keyname) or (not rec.annotations),
                        )
                        summary.skipped_state += 1
                        summary.results.append(res)
                else:
                    pending_records.append(rec)

            if not pending_records:
                continue

            # 同 sequence_id 優先沿用續傳狀態檔中的 collection_id
            collection_id = self.state_store.get_collection_id(seq_key)
            if not collection_id:
                full_title = f"{self.title_prefix}{batch.title}"
                collection_id = await self.api_client.create_collection(title=full_title)
                if not collection_id:
                    logger.error(
                        "360 上傳 - create_collection 回傳空值，中止該序列（不上傳任何照片）: sequence_id=%s, title=%s",
                        seq_key,
                        full_title,
                    )
                    summary.failed_sequences.append(seq_key)
                    for rec in pending_records:
                        summary.failed += 1
                        summary.results.append(
                            UploadResult(
                                keyname=rec.keyname,
                                status="failed",
                                error=f"序列建立失敗 (create_collection 回傳 None): {seq_key}",
                            )
                        )
                    continue

            async def _upload_task(rec: StandardImageRecord) -> UploadResult:
                async with sem:
                    img_path = images_dir / f"{rec.keyname}.jpg"
                    res = await self.uploader.upload_one(collection_id, rec, img_path)
                    if res.status == "uploaded":
                        self.state_store.record_uploaded(
                            keyname=rec.keyname,
                            collection_id=collection_id,
                            picture_id=res.picture_id or "",
                            sequence_id=seq_key,
                            annotations_done=res.annotations_done,
                        )
                    return res

            task_results = await asyncio.gather(*(_upload_task(r) for r in pending_records))
            for res in task_results:
                summary.results.append(res)
                if res.status == "uploaded":
                    summary.uploaded += 1
                    summary.annotations_written += res.annotations_written
                    if not res.attributes_written:
                        summary.attributes_unwritten_keynames.append(res.keyname)
                    if res.annotations_failed_indices:
                        summary.annotations_unwritten.append((res.keyname, res.annotations_failed_indices))
                elif res.status == "skipped_409":
                    summary.skipped_409 += 1
                else:
                    summary.failed += 1

        return summary
