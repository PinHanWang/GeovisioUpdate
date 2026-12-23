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
import math
from pathlib import Path
import subprocess
import time
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

import aiohttp
from aiohttp import ClientTimeout
from tenacity import AsyncRetrying, retry_if_exception_type, stop_after_attempt, wait_exponential

from src.api.exceptions import ImageAlreadyExistsError, RetryableUploadError
from src.api.geovisio_api_client import GeoVisioAPIClient
from src.config.app_config import AppConfig, ConfigHolder
from src.models.schema import SequenceBatch, StandardImageRecord
from src.pano.guards import (
    validate_concurrency,
    validate_not_protected_collection,
    validate_state_dir,
)
from src.pano.jpeg_size import InvalidJpegError, is_equirectangular_2_to_1, read_jpeg_dimensions
from src.pano.registry import PanoCollectionRegistry

logger = logging.getLogger(__name__)

# 單張 360 照片讀入記憶體上傳之大小保護上限（50 MB；實際全景照約 2～4 MB）
MAX_PANO_IMAGE_BYTES: int = 50 * 1024 * 1024

STATE_FILENAME = "pano_upload_state.jsonl"


class ItemStateFetchError(RuntimeError):
    """查詢 GeoVisio 單張照片狀態（GET /api/collections/{cid}/items/{iid}）失敗時拋出。"""


class ItemNotReadyError(ItemStateFetchError):
    """照片仍在伺服器處理中（HTTP 102、aiohttp 無法解析之 ClientError 或逾時），可輪詢重試。"""


@dataclass(frozen=True)
class RemoteAnnotation:
    """GeoVisio 伺服器端既有辨識框資料"""

    annotation_id: str
    shape: Any
    semantics: Tuple[Dict[str, str], ...] = ()


@dataclass(frozen=True)
class ItemState:
    """GeoVisio 伺服器端單張照片狀態（由 GET /api/collections/{cid}/items/{iid} 解析）"""

    collection_id: str
    picture_id: str
    status: Optional[str] = None
    view_azimuth: Optional[float] = None
    annotations: Tuple[RemoteAnnotation, ...] = ()
    semantics: Tuple[Dict[str, str], ...] = ()


@dataclass(frozen=True)
class AnnotationWriteResult:
    """單張照片執行冪等辨識框寫入的統計結果"""

    annotations_done: bool
    written: int
    skipped_existing: int
    failed_indices: Tuple[int, ...] = ()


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
    annotations_skipped_existing: int = 0
    annotations_failed_indices: Tuple[int, ...] = ()
    error: Optional[str] = None


@dataclass(frozen=True)
class SequenceVisibilityRecord:
    """單一序列在本次上傳流程中的隱藏狀態記錄"""

    sequence_id: str
    collection_id: Optional[str]
    status: str  # "hidden" | "hide_failed" | "skipped_disabled" | "reused"
    detail: str = ""


@dataclass(frozen=True)
class HeadingMismatchItem:
    """序列結束方位角唯讀驗證之單筆不一致記錄"""

    keyname: str
    server_azimuth: Optional[float]
    expected_heading: int
    diff_deg: Optional[float]
    detail: str = ""


@dataclass
class SequenceHeadingVerification:
    """單一序列結束時之方位角唯讀驗證彙總（只讀、只報告、絕不 PATCH、不影響結束碼）"""

    sequence_id: str
    collection_id: str
    total_checked: int = 0
    matched: int = 0
    mismatched: List[HeadingMismatchItem] = field(default_factory=list)
    fetch_failed: List[str] = field(default_factory=list)


@dataclass
class PanoUploadSummary:
    """整批 360 上傳彙總統計"""

    uploaded: int = 0
    skipped_state: int = 0
    skipped_409: int = 0
    failed: int = 0
    annotations_written: int = 0
    annotations_skipped_existing: int = 0
    attributes_unwritten_keynames: List[str] = field(default_factory=list)
    annotations_unwritten: List[Tuple[str, Tuple[int, ...]]] = field(default_factory=list)
    failed_sequences: List[str] = field(default_factory=list)
    failed_sequence_collection_ids: Dict[str, str] = field(default_factory=dict)
    sequence_visibility: List[SequenceVisibilityRecord] = field(default_factory=list)
    heading_verifications: List[SequenceHeadingVerification] = field(default_factory=list)
    stopped_reason: Optional[str] = None
    interrupted: bool = False
    remaining_unprocessed: int = 0
    progress_lines: List[str] = field(default_factory=list)
    results: List[UploadResult] = field(default_factory=list)


def extract_detection_label(semantics: Any) -> str:
    """
    從 semantics 清單中提取 `detection_label` 的值（相容伺服器回傳與本地 payload 格式）。

    - 優先取 `key == "detection_label"` 的 `value`（去前後空白）
    - 若無則退回第一個不含 qualifier `[` 的標籤值；仍無回傳空字串
    """
    if not semantics or not isinstance(semantics, (list, tuple)):
        return ""

    fallback = ""
    for item in semantics:
        if isinstance(item, dict):
            k = str(item.get("key") or "").strip()
            v = str(item.get("value") or "").strip()
        elif isinstance(item, (list, tuple)) and len(item) >= 2:
            k = str(item[0] or "").strip()
            v = str(item[1] or "").strip()
        else:
            continue

        if k == "detection_label" and v:
            return v
        if not fallback and k and "[" not in k and v:
            fallback = v
    return fallback


def annotation_key(shape: Any, label_value: str) -> Optional[Tuple[Any, str]]:
    """
    計算辨識框去重比對鍵（依第五批定案規格）：

    - GeoJSON Polygon：`(((x1, y1), (x2, y2), ..., (x1, y1)), detection_label)`，
      外環座標四捨五入成整數且統一首尾閉合，使伺服器回傳與本地送出的形狀算出相同鍵。
    - BBox 陣列 `[minx, miny, maxx, maxy]`：`((minx, miny, maxx, maxy), detection_label)`，
      座標四捨五入成整數。
    - 無效形狀回傳 `None`。
    """
    clean_label = str(label_value or "").strip()

    if isinstance(shape, dict):
        stype = str(shape.get("type") or "").strip().lower()
        coords = shape.get("coordinates")
        if (
            stype == "polygon"
            and isinstance(coords, (list, tuple))
            and len(coords) > 0
            and isinstance(coords[0], (list, tuple))
            and len(coords[0]) >= 3
        ):
            ring_pts: List[Tuple[int, int]] = []
            for pt in coords[0]:
                if not isinstance(pt, (list, tuple)) or len(pt) < 2:
                    return None
                if not (_is_finite_number(pt[0]) and _is_finite_number(pt[1])):
                    return None
                ring_pts.append((int(round(float(pt[0]))), int(round(float(pt[1])))))
            # 確保外環首尾閉合，避免 4 點未閉合與 5 點閉合鍵值不同
            if ring_pts[0] != ring_pts[-1]:
                ring_pts.append(ring_pts[0])
            return (tuple(ring_pts), clean_label)
        return None

    if isinstance(shape, (list, tuple)) and len(shape) == 4:
        if all(_is_finite_number(v) for v in shape):
            bbox_tuple = tuple(int(round(float(v))) for v in shape)
            return (bbox_tuple, clean_label)
        return None

    return None


def _normalize_semantics_list(raw: Any) -> Tuple[Dict[str, str], ...]:
    if not isinstance(raw, (list, tuple)):
        return ()
    out: List[Dict[str, str]] = []
    for item in raw:
        if isinstance(item, dict):
            k = str(item.get("key") or "").strip()
            v = str(item.get("value") or "").strip()
            if k:
                out.append({"key": k, "value": v})
        elif isinstance(item, (list, tuple)) and len(item) >= 2:
            k = str(item[0] or "").strip()
            v = str(item[1] or "").strip()
            if k:
                out.append({"key": k, "value": v})
    return tuple(out)


def parse_item_state_json(
    data: Any,
    *,
    collection_id: str,
    picture_id: str,
) -> ItemState:
    """從 GeoVisio `GET /api/collections/{cid}/items/{iid}` JSON 回應解析 `ItemState`。"""
    if not isinstance(data, dict):
        raise ItemStateFetchError(
            f"照片狀態回應格式錯誤（非 JSON 物件）: collection_id={collection_id}, picture_id={picture_id}"
        )

    props = data.get("properties")
    if not isinstance(props, dict):
        props = {}

    status_raw = props.get("geovisio:status")
    status = str(status_raw).strip() if status_raw is not None and str(status_raw).strip() else None

    az_raw = props.get("view:azimuth")
    view_azimuth = float(az_raw) if _is_finite_number(az_raw) else None

    raw_anns = props.get("annotations")
    remote_anns: List[RemoteAnnotation] = []
    if isinstance(raw_anns, list):
        for a in raw_anns:
            if not isinstance(a, dict):
                continue
            remote_anns.append(
                RemoteAnnotation(
                    annotation_id=str(a.get("id") or "").strip(),
                    shape=a.get("shape"),
                    semantics=_normalize_semantics_list(a.get("semantics")),
                )
            )

    item_semantics = _normalize_semantics_list(props.get("semantics"))

    return ItemState(
        collection_id=collection_id,
        picture_id=picture_id,
        status=status,
        view_azimuth=view_azimuth,
        annotations=tuple(remote_anns),
        semantics=item_semantics,
    )


async def fetch_item_state(
    session: aiohttp.ClientSession,
    verified_base_url: str,
    collection_id: str,
    picture_id: str,
    *,
    api_client: Optional[GeoVisioAPIClient] = None,
    timeout_sec: Optional[int] = None,
    config: Optional[AppConfig] = None,
) -> ItemState:
    """
    自組 `GET {verified_base_url}/api/collections/{cid}/items/{iid}` 取得單張照片狀態。

    - 若提供帶 `auth_config` 之 `api_client`，以 `await api_client.get_token()` 帶上 Bearer token。
    - 日誌與例外訊息絕不包含 token。
    - HTTP 102、`aiohttp.ClientError` 或 `asyncio.TimeoutError` 拋出 `ItemNotReadyError`（`ItemStateFetchError` 子類別，表示處理中可輪詢）；
      其他非 HTTP 200、JSON 解析失敗或系統例外拋出 `ItemStateFetchError`（fail-closed）。
    """
    cfg = config or AppConfig.default()
    base = verified_base_url.strip().rstrip("/")
    url = f"{base}/api/collections/{collection_id}/items/{picture_id}"
    headers: Dict[str, str] = {}
    if api_client is not None and getattr(api_client, "auth_config", None):
        token = await api_client.get_token()
        if token:
            headers["Authorization"] = f"Bearer {token}"

    timeout = ClientTimeout(total=timeout_sec if timeout_sec is not None else cfg.upload.upload_timeout)
    try:
        async with session.get(url, headers=headers, timeout=timeout) as resp:
            if resp.status == 102:
                raise ItemNotReadyError(
                    f"照片仍在處理中 (HTTP 102): collection_id={collection_id}, picture_id={picture_id}"
                )
            if resp.status != 200:
                body = ""
                try:
                    body = (await resp.text())[:200]
                except Exception:
                    pass
                raise ItemStateFetchError(
                    f"查詢照片狀態失敗 (HTTP {resp.status}): collection_id={collection_id}, "
                    f"picture_id={picture_id}, body={body}"
                )
            try:
                data = await resp.json()
            except Exception as exc:
                raise ItemStateFetchError(
                    f"查詢照片狀態 JSON 解析失敗: collection_id={collection_id}, picture_id={picture_id}"
                ) from exc
    except ItemStateFetchError:
        raise
    except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
        raise ItemNotReadyError(
            f"查詢照片狀態時連線異常或逾時 ({type(exc).__name__})，視為尚未就緒: "
            f"collection_id={collection_id}, picture_id={picture_id}"
        ) from exc
    except OSError as exc:
        raise ItemStateFetchError(
            f"查詢照片狀態發生系統例外 ({type(exc).__name__}): collection_id={collection_id}, picture_id={picture_id}"
        ) from exc

    return parse_item_state_json(data, collection_id=collection_id, picture_id=picture_id)


def _is_collection_confirmed_hidden(info: Any) -> Tuple[bool, str]:
    """
    從 `GET /api/collections/{cid}` 的 JSON 回應嚴格確認序列已隱藏（fail-closed）。

    唯一判定依據為 `geovisio:visibility == "owner-only"`（不分大小寫、去前後空白）；
    `"anyone"`、`"logged-only"`、缺少、`None` 或任何無法判斷的值一律視為未隱藏。
    `geovisio:status`（處理狀態）與 `visible` 欄位絕不作為可見度判定依據。
    """
    if not isinstance(info, dict):
        return (
            False,
            f"GET 回應非 JSON 物件，無法確認已隱藏 (geovisio:visibility=<非物件:{type(info).__name__}>)",
        )

    if "geovisio:visibility" not in info:
        return (
            False,
            "GET 回應缺少可見度欄位 (geovisio:visibility=缺失)，基於 fail-closed 原則視為未確認隱藏",
        )

    vis_raw = info.get("geovisio:visibility")
    if vis_raw is None:
        return False, "GET 確認序列未處於隱藏狀態 (geovisio:visibility=None)"

    if not isinstance(vis_raw, str):
        return False, f"GET 確認序列可見度無法判斷 (geovisio:visibility={vis_raw!r})"

    vs = vis_raw.strip().lower()
    if vs == "owner-only":
        return True, "GET 確認 geovisio:visibility='owner-only'"

    return False, f"GET 確認序列非隱藏可見度 (geovisio:visibility={vis_raw!r})"


async def hide_collection_and_verify(
    *,
    session: aiohttp.ClientSession,
    verified_base_url: str,
    collection_id: str,
    api_client: Optional[GeoVisioAPIClient] = None,
    timeout_sec: Optional[int] = None,
    config: Optional[AppConfig] = None,
) -> Tuple[bool, str]:
    """
    將新建立的序列設為隱藏並讀回確認（fail-closed）：

    1. 送出 `PATCH {verified_base_url}/api/collections/{collection_id}`，body 嚴格為字串 `{"visible": "false"}`
    2. 送出 `GET {verified_base_url}/api/collections/{collection_id}` 確認伺服器端已隱藏
    3. 絕不使用 `GeoVisioAPIClient.get_collection_by_id`（避免寫檔進 `output/`），日誌絕不印出 token
    """
    cfg = config or AppConfig.default()
    base = verified_base_url.strip().rstrip("/")
    url = f"{base}/api/collections/{collection_id}"
    headers: Dict[str, str] = {}
    if api_client is not None and api_client.auth_config:
        token = await api_client.get_token()
        if token:
            headers["Authorization"] = f"Bearer {token}"

    patch_headers = dict(headers)
    patch_headers["Content-Type"] = "application/json"
    timeout = ClientTimeout(total=timeout_sec if timeout_sec is not None else cfg.upload.upload_timeout)

    try:
        async with session.patch(
            url,
            json={"visible": "false"},
            headers=patch_headers,
            timeout=timeout,
        ) as resp:
            if resp.status not in (200, 204):
                body = ""
                try:
                    body = (await resp.text())[:200]
                except Exception:
                    pass
                return False, f"PATCH visible='false' 失敗 (HTTP {resp.status}): {body}"
    except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as exc:
        return False, f"PATCH visible='false' 發生網路例外 ({type(exc).__name__})"

    try:
        async with session.get(url, headers=headers, timeout=timeout) as resp:
            if resp.status != 200:
                body = ""
                try:
                    body = (await resp.text())[:200]
                except Exception:
                    pass
                return False, f"PATCH 後 GET 確認失敗 (HTTP {resp.status}): {body}"
            try:
                after_info = await resp.json()
            except Exception:
                return False, "PATCH 後 GET 確認 JSON 解析失敗"
    except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as exc:
        return False, f"PATCH 後 GET 確認發生網路例外 ({type(exc).__name__})"

    ok, verify_detail = _is_collection_confirmed_hidden(after_info)
    if not ok:
        return False, verify_detail
    return True, f"已隱藏 (visible='false')，{verify_detail}"


@dataclass(frozen=True)
class RegistryReuseCheckResult:
    """註冊表既有序列重用檢查結果（唯讀 GET，絕不變更可見度）。"""

    action: str  # "reuse" | "create_new" | "abort"
    collection_id: str
    detail: str


async def inspect_registry_collection_for_reuse(
    *,
    session: aiohttp.ClientSession,
    verified_base_url: str,
    collection_id: str,
    sequence_id: str,
    expected_title: str,
    require_empty: bool = True,
    api_client: Optional[GeoVisioAPIClient] = None,
    timeout_sec: Optional[int] = None,
    config: Optional[AppConfig] = None,
) -> RegistryReuseCheckResult:
    """
    在重用本機序列註冊表 `pano_collections.jsonl` 內的既有序列前執行嚴格唯讀檢查（fail-closed）：

    1. 序列 ID 不得在受保護清單（否則立即拋出 `ProtectedCollectionGuardError` 中止）。
    2. 自組 `GET {verified_base_url}/api/collections/{collection_id}`（帶 Bearer token，絕不記錄 token）。
    3. 僅當 HTTP 404（序列已被刪除）時回傳 `action="create_new"`；
       其餘非 200（401、403、5xx）、逾時或連線例外一律 `action="abort"`，絕不建立新序列。
    4. HTTP 200 時必須同時滿足：
       - `title` 與預期完整標題 `expected_title` 完全一致
       - `_is_collection_confirmed_hidden(info)` 為 True（唯一依據 `geovisio:visibility == "owner-only"`）
       - 當 `require_empty=True`（狀態檔沒有該序列記錄）時，`stats:items.count` 必須嚴格等於 0
    5. 本函式純唯讀，絕不送出任何 PATCH（不改變既有序列可見度）。
    """
    cfg = config or AppConfig.default()
    validate_not_protected_collection(collection_id, mode="upload", sequence_id=sequence_id, config=config)

    base = verified_base_url.strip().rstrip("/")
    url = f"{base}/api/collections/{collection_id}"
    headers: Dict[str, str] = {}
    if api_client is not None and api_client.auth_config:
        token = await api_client.get_token()
        if token:
            headers["Authorization"] = f"Bearer {token}"

    timeout = ClientTimeout(total=timeout_sec if timeout_sec is not None else cfg.upload.upload_timeout)

    try:
        async with session.get(url, headers=headers, timeout=timeout) as resp:
            if resp.status == 404:
                return RegistryReuseCheckResult(
                    action="create_new",
                    collection_id=collection_id,
                    detail=f"註冊表序列於伺服器已不存在 (HTTP 404, collection_id={collection_id})，允許改建新序列",
                )
            if resp.status != 200:
                body = ""
                try:
                    body = (await resp.text())[:200]
                except Exception:
                    pass
                return RegistryReuseCheckResult(
                    action="abort",
                    collection_id=collection_id,
                    detail=(
                        f"查詢註冊表序列失敗 (HTTP {resp.status}, collection_id={collection_id}): {body}"
                    ),
                )
            try:
                info = await resp.json()
            except Exception:
                return RegistryReuseCheckResult(
                    action="abort",
                    collection_id=collection_id,
                    detail=f"查詢註冊表序列 JSON 解析失敗 (collection_id={collection_id})",
                )
    except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as exc:
        return RegistryReuseCheckResult(
            action="abort",
            collection_id=collection_id,
            detail=f"查詢註冊表序列發生網路例外或逾時 ({type(exc).__name__}, collection_id={collection_id})",
        )

    if not isinstance(info, dict):
        return RegistryReuseCheckResult(
            action="abort",
            collection_id=collection_id,
            detail=f"查詢註冊表序列回應非 JSON 物件 (collection_id={collection_id})",
        )

    server_title = info.get("title")
    if not isinstance(server_title, str) or server_title != expected_title:
        return RegistryReuseCheckResult(
            action="abort",
            collection_id=collection_id,
            detail=(
                f"註冊表序列標題與預期不符（伺服器={server_title!r}, 預期={expected_title!r}，"
                "可能已被改名），中止且不建立新序列"
            ),
        )

    hidden_ok, hidden_detail = _is_collection_confirmed_hidden(info)
    if not hidden_ok:
        return RegistryReuseCheckResult(
            action="abort",
            collection_id=collection_id,
            detail=f"註冊表序列已不是隱藏狀態，需 Peter 決定（{hidden_detail}）",
        )

    if require_empty:
        stats_items = info.get("stats:items")
        item_count = stats_items.get("count") if isinstance(stats_items, dict) else None
        if isinstance(item_count, bool) or not isinstance(item_count, int):
            return RegistryReuseCheckResult(
                action="abort",
                collection_id=collection_id,
                detail=(
                    f"註冊表序列缺少有效的 stats:items.count（實得={item_count!r}），"
                    "無法確認為空序列，中止且不建立新序列"
                ),
            )
        if item_count != 0:
            return RegistryReuseCheckResult(
                action="abort",
                collection_id=collection_id,
                detail=(
                    f"註冊表序列內已有 {item_count} 張來源不明的照片（stats:items.count={item_count} != 0），"
                    "重用會造成 position 衝突與混入，中止且不建立新序列"
                ),
            )

    return RegistryReuseCheckResult(
        action="reuse",
        collection_id=collection_id,
        detail=f"重用註冊表既有隱藏空序列 (collection_id={collection_id}, count=0)，不變更可見度",
    )


def create_pano_api_client(
    verified_base_url: str,
    session: aiohttp.ClientSession,
    auth_config: Optional[Dict[str, Any]] = None,
    config: Optional[AppConfig] = None,
) -> GeoVisioAPIClient:
    """
    以已驗證的 `base_url` 建立 `GeoVisioAPIClient`，並明確傳入 `dry_run=False`。

    避免 `Settings.BACKFILL_DRY_RUN=True` 導致 POST/PATCH 被靜默攔截、使 `create_collection` 回 None。
    只有在注入設定時才傳入 `config=`，維持既有測試對呼叫引數的精確斷言。
    """
    kwargs: Dict[str, Any] = {
        "base_url": verified_base_url,
        "session": session,
        "auth_config": auth_config,
        "dry_run": False,
    }
    if config is not None:
        kwargs["config"] = config
    return GeoVisioAPIClient(**kwargs)


@dataclass(frozen=True)
class PreflightCheckResult:
    """單張 360 照片的上傳前中繼資料檢查結果（不修改檔案）"""

    keyname: str
    image_path: Path
    ok: bool
    width: Optional[int] = None
    height: Optional[int] = None
    errors: Tuple[str, ...] = ()


def _is_finite_number(val: Any) -> bool:
    if isinstance(val, bool) or val is None:
        return False
    try:
        return math.isfinite(float(val))
    except (TypeError, ValueError):
        return False


def _parse_int_tag(val: Any) -> Optional[int]:
    if isinstance(val, bool) or val is None:
        return None
    try:
        fval = float(val)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(fval):
        return None
    ival = int(round(fval))
    if abs(fval - ival) > 1e-6:
        return None
    return ival


async def read_exiftool_metadata_batch(
    image_paths: Sequence[Path],
    exiftool_path: Optional[str] = None,
    config: Optional[AppConfig] = None,
) -> Dict[Path, Dict[str, Any]]:
    """
    以非同步子行程批次呼叫 `exiftool -json -n` 讀取多張照片的必要 EXIF／XMP 標籤。

    - 使用 `asyncio.to_thread(subprocess.run, ...)` 避免阻塞事件迴圈。
    - 純唯讀讀取，絕不修改任何檔案。
    """
    cfg = config or AppConfig.default()
    unique_paths: List[Path] = []
    seen: set[Path] = set()
    for p in image_paths:
        rp = p.resolve()
        if rp not in seen:
            seen.add(rp)
            unique_paths.append(rp)

    if not unique_paths:
        return {}

    exe = exiftool_path or cfg.pano.exiftool_path
    cmd: List[str] = [
        exe,
        "-json",
        "-n",
        "-GPSLatitude",
        "-GPSLongitude",
        "-DateTimeOriginal",
        "-GPSImgDirection",
        "-XMP-GPano:ProjectionType",
        "-XMP-GPano:FullPanoWidthPixels",
        "-XMP-GPano:FullPanoHeightPixels",
        *(str(p) for p in unique_paths),
    ]

    try:
        proc = await asyncio.to_thread(
            subprocess.run,
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
    except FileNotFoundError as exc:
        raise RuntimeError(f"找不到 exiftool 執行檔 ({exe}): {exc}") from exc

    stdout = (proc.stdout or "").strip()
    if proc.returncode != 0 and not stdout:
        stderr = (proc.stderr or "").strip()
        raise RuntimeError(f"exiftool 讀取中繼資料失敗 (exit={proc.returncode}): {stderr[:200]}")

    try:
        parsed = json.loads(stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"exiftool JSON 輸出解析失敗: {exc}") from exc

    if not isinstance(parsed, list):
        raise RuntimeError("exiftool JSON 輸出格式非陣列")

    result: Dict[Path, Dict[str, Any]] = {}
    for entry in parsed:
        if not isinstance(entry, dict):
            continue
        src_raw = entry.get("SourceFile")
        if src_raw:
            result[Path(str(src_raw)).resolve()] = entry
    return result


def validate_image_metadata_tags(
    record: StandardImageRecord,
    width: int,
    height: int,
    tags: Optional[Dict[str, Any]],
) -> List[str]:
    """
    檢查單張待上傳 360 照片之 EXIF／XMP-GPano 標籤是否齊全且與實際尺寸一致。

    必填項目：
    - GPSLatitude、GPSLongitude（有限數值）
    - DateTimeOriginal（非空字串）
    - XMP GPano:ProjectionType 等於 `equirectangular`
    - FullPanoWidthPixels、FullPanoHeightPixels 與實際圖檔尺寸一致
    - 若記錄有 `heading`（`record.normalized_heading is not None`），另須具 `GPSImgDirection`
    """
    if not tags:
        return ["無法以 exiftool 讀取檔案中繼資料"]

    errors: List[str] = []
    if not _is_finite_number(tags.get("GPSLatitude")):
        errors.append("缺少 GPSLatitude")
    if not _is_finite_number(tags.get("GPSLongitude")):
        errors.append("缺少 GPSLongitude")

    dto = tags.get("DateTimeOriginal")
    if not isinstance(dto, str) or not dto.strip():
        errors.append("缺少 DateTimeOriginal")

    proj = tags.get("ProjectionType")
    proj_str = str(proj).strip() if proj is not None else ""
    if proj_str != "equirectangular":
        errors.append(
            f"XMP GPano:ProjectionType 必須為 'equirectangular'（實得: {proj_str or '缺失'}）"
        )

    fp_w = _parse_int_tag(tags.get("FullPanoWidthPixels"))
    if fp_w is None:
        errors.append("缺少 XMP GPano:FullPanoWidthPixels")
    elif fp_w != width:
        errors.append(f"FullPanoWidthPixels ({fp_w}) 與實際圖檔寬度 ({width}) 不一致")

    fp_h = _parse_int_tag(tags.get("FullPanoHeightPixels"))
    if fp_h is None:
        errors.append("缺少 XMP GPano:FullPanoHeightPixels")
    elif fp_h != height:
        errors.append(f"FullPanoHeightPixels ({fp_h}) 與實際圖檔高度 ({height}) 不一致")

    if record.normalized_heading is not None:
        if not _is_finite_number(tags.get("GPSImgDirection")):
            errors.append("記錄具 heading 但圖檔缺少 EXIF GPSImgDirection")

    return errors


async def preflight_check_images(
    records: Sequence[StandardImageRecord],
    images_dir: Path,
    exiftool_path: Optional[str] = None,
    config: Optional[AppConfig] = None,
) -> Dict[str, PreflightCheckResult]:
    """
    對一批待上傳記錄執行上傳前檢查（圖檔實際尺寸 2:1 ＋ 批次 exiftool 中繼資料檢查）。

    - 不修改任何檔案。
    - 任一張缺少任一必要標籤或尺寸不符即標記 `ok=False` 與原因清單，不中止整批。
    """
    eff_exiftool_path = (
        exiftool_path
        if exiftool_path is not None
        else (config.pano.exiftool_path if config is not None else None)
    )
    results: Dict[str, PreflightCheckResult] = {}
    valid_dims: List[Tuple[StandardImageRecord, Path, int, int]] = []

    for rec in records:
        img_path = images_dir / f"{rec.keyname}.jpg"
        try:
            width, height = read_jpeg_dimensions(img_path)
        except (FileNotFoundError, InvalidJpegError, OSError) as exc:
            results[rec.keyname] = PreflightCheckResult(
                keyname=rec.keyname,
                image_path=img_path,
                ok=False,
                errors=(f"無法讀取圖檔尺寸: {exc}",),
            )
            continue

        if not is_equirectangular_2_to_1(width, height):
            results[rec.keyname] = PreflightCheckResult(
                keyname=rec.keyname,
                image_path=img_path,
                ok=False,
                width=width,
                height=height,
                errors=(f"影像寬高比非 2:1 ({width}x{height})",),
            )
            continue

        valid_dims.append((rec, img_path, width, height))

    if not valid_dims:
        return results

    try:
        tags_map = await read_exiftool_metadata_batch(
            [item[1] for item in valid_dims],
            exiftool_path=eff_exiftool_path,
        )
    except Exception as exc:
        err_msg = f"exiftool 批次檢查失敗: {exc}"
        for rec, img_path, width, height in valid_dims:
            results[rec.keyname] = PreflightCheckResult(
                keyname=rec.keyname,
                image_path=img_path,
                ok=False,
                width=width,
                height=height,
                errors=(err_msg,),
            )
        return results

    for rec, img_path, width, height in valid_dims:
        tags = tags_map.get(img_path.resolve())
        errs = validate_image_metadata_tags(rec, width, height, tags)
        results[rec.keyname] = PreflightCheckResult(
            keyname=rec.keyname,
            image_path=img_path,
            ok=(len(errs) == 0),
            width=width,
            height=height,
            errors=tuple(errs),
        )

    return results


def format_heading_rational(heading_deg: float) -> str:
    """
    將方位角（度，浮點數）轉為 GeoVisio 接受之 EXIF Rational 分數字串 `<整數>/10`（P6c 定案）。

    範例：141.3 -> '1413/10'、142.4 -> '1424/10'、359.96 -> '0/10'、0 -> '0/10'、359.9 -> '3599/10'。
    """
    return f"{round(float(heading_deg) * 10) % 3600}/10"


def build_form_fields(
    record: StandardImageRecord,
    image_path: Path,
    width: int,
    height: int,
    *,
    send_gpano_overrides: bool,
    is_blurred: bool,
    send_heading_override: bool = True,
) -> List[Tuple[str, str]]:
    """
    組裝 360 照片上傳的 multipart 文字欄位（不含 `picture` 檔案），欄位順序固定供測試斷言。

    規則：
    - `send_heading_override=True`（P6c 實測後預設）且記錄具 `heading` 時，
      `override_Exif.GPSInfo.GPSImgDirection` 送出分數字串 `f"{round(h * 10) % 3600}/10"`
      （`h` 為 `record.heading` 浮點數），`override_Exif.GPSInfo.GPSImgDirectionRef` 固定 `"T"`；
      不得送整數或小數格式。
    - `send_heading_override=False` 或 `heading` 為 None 時，不送這兩個欄位。
    - `send_gpano_overrides=False`（預設）時不加三個 `override_Xmp.GPano.*`。
    - 寬高一律使用傳入的實際圖檔 `width`、`height`，絕不使用預設 1920x1080。
    """
    _ = image_path  # 保留簽名一致性，檔案由呼叫端以欄位名 picture 串流附加
    fields: List[Tuple[str, str]] = [
        ("position", str(record.seq)),
        ("isBlurred", "true" if is_blurred else "false"),
        ("override_capture_time", record.formatted_gps_time),
        ("override_latitude", str(record.gps_y)),
        ("override_longitude", str(record.gps_x)),
    ]

    if send_heading_override and _is_finite_number(record.heading):
        fields.append(("override_Exif.GPSInfo.GPSImgDirection", format_heading_rational(float(record.heading))))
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
    config: Optional[AppConfig] = None,
) -> List[Dict[str, str]]:
    """
    組裝 360 照片上傳後要寫入的 semantics（比照平面格式，不呼叫 ImageUploader）。

    - 只寫 `record.semantics` 中的項目（例如 `speed`）
    - 若 `Settings.ENABLE_KEYNAME_SEMANTIC`（或顯式參數）為真，加上 `keyname` 標籤
    - 不在此處處理 `annotations`；當 `warn_annotations=True`（例如停用辨識框寫入或單獨呼叫）時記一則警告
    """
    cfg = config or AppConfig.default()
    if warn_annotations and record.annotations:
        logger.warning(
            "360 上傳 - 暫不處理辨識框 (annotations)，已忽略: keyname=%s (%d 筆)",
            record.keyname,
            len(record.annotations),
        )

    use_keyname = cfg.features.enable_keyname_semantic if include_keyname is None else include_keyname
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


class PanoImageUploader(ConfigHolder):
    """單張 360 全景照片上傳器（支援 tenacity 指數退避重試與上傳後語意寫入）。"""

    def __init__(
        self,
        api_client: GeoVisioAPIClient,
        session: aiohttp.ClientSession,
        *,
        verified_base_url: str,
        send_gpano_overrides: Optional[bool] = None,
        send_heading_override: Optional[bool] = None,
        is_blurred: Optional[bool] = None,
        write_annotations: Optional[bool] = None,
        max_annotations_per_picture: Optional[int] = None,
        config: Optional[AppConfig] = None,
    ):
        self._config = config
        if not isinstance(verified_base_url, str) or not verified_base_url.strip():
            raise ValueError("verified_base_url 為必填參數且不可為空（須由 guards.validate_target_url 回傳）")
        cfg = self.config
        self.api_client = api_client
        self.session = session
        self.base_url: str = verified_base_url.strip().rstrip("/")
        self.send_gpano_overrides: bool = (
            cfg.pano.send_gpano_overrides if send_gpano_overrides is None else send_gpano_overrides
        )
        self.send_heading_override: bool = (
            cfg.pano.send_heading_override if send_heading_override is None else send_heading_override
        )
        self.is_blurred: bool = cfg.pano.is_blurred if is_blurred is None else is_blurred
        self.write_annotations: bool = (
            cfg.pano.write_annotations if write_annotations is None else write_annotations
        )
        self.max_annotations_per_picture: int = (
            cfg.pano.max_annotations_per_picture
            if max_annotations_per_picture is None
            else int(max_annotations_per_picture)
        )
        self.upload_timeout: int = cfg.upload.upload_timeout
        self.retry_attempts: int = cfg.retry.attempts
        self.retry_min_wait: int = cfg.retry.min_wait
        self.retry_max_wait: int = cfg.retry.max_wait
        self.item_ready_timeout: int = cfg.upload.item_ready_timeout

    async def _handle_post_response(
        self,
        resp: aiohttp.ClientResponse,
        *,
        keyname: str,
        method: str,
        attempt_number: int,
    ) -> Tuple[str, Optional[str], Optional[str]]:
        """統一處理單次 POST 上傳之 HTTP 回應（200/201/202、409、5xx、其他 4xx）。"""
        if resp.status in (200, 201, 202):
            picture_id: Optional[str] = None
            try:
                resp_json = await resp.json()
                if isinstance(resp_json, dict) and resp_json.get("id"):
                    picture_id = str(resp_json["id"])
            except Exception:
                pass
            logger.info(
                "360 上傳 - 上傳成功: keyname=%s, attempt=%d, method=%s, picture_id=%s",
                keyname,
                attempt_number,
                method,
                picture_id,
            )
            return "ok", picture_id, None

        if resp.status == 409:
            body = await resp.text()
            logger.info(
                "360 上傳 - 照片已存在 (HTTP 409)，跳過: keyname=%s, attempt=%d, method=%s",
                keyname,
                attempt_number,
                method,
            )
            raise ImageAlreadyExistsError(f"HTTP 409: {body[:200]}")

        if resp.status >= 500:
            body = await resp.text()
            logger.warning(
                "360 上傳 - 伺服器錯誤 (HTTP %d，將重試): keyname=%s, attempt=%d, method=%s, body=%s",
                resp.status,
                keyname,
                attempt_number,
                method,
                body[:200],
            )
            raise RetryableUploadError(f"HTTP {resp.status}: {body[:200]}")

        # 其他 4xx：不重試，記錄前 200 字元並回報失敗
        body = await resp.text()
        snippet = body[:200]
        logger.error(
            "360 上傳 - 客戶端錯誤 (HTTP %d，不重試): keyname=%s, attempt=%d, method=%s, body=%s",
            resp.status,
            keyname,
            attempt_number,
            method,
            snippet,
        )
        return "client_error", None, f"HTTP {resp.status}: {snippet}"

    async def _post_picture_once(
        self,
        url: str,
        form_fields: Sequence[Tuple[str, str]],
        image_path: Path,
        keyname: str,
        *,
        method: str = "bytes",
        attempt_number: int = 1,
    ) -> Tuple[str, Optional[str], Optional[str]]:
        """
        執行單次 POST 上傳嘗試。

        Args:
            method: 照片傳送方式，`"bytes"`（記憶體 bytes，預設）或 `"stream"`（檔案物件串流）。
            attempt_number: 目前為第幾次嘗試（從 1 起算，供日誌記錄）。

        Returns:
            `(outcome, picture_id, error_msg)` 其中 `outcome` 為 `"ok"`、`"client_error"` 或 `"file_error"`。
            遇 409 拋 `ImageAlreadyExistsError`；遇 5xx 或網路例外拋 `RetryableUploadError`。
        """
        if method not in ("bytes", "stream"):
            raise ValueError(f"不支援的傳送方式: {method!r}（僅允許 'bytes' 或 'stream'）")

        headers: Dict[str, str] = {}
        if self.api_client.auth_config:
            token = await self.api_client.get_token()
            if token:
                headers["Authorization"] = f"Bearer {token}"

        # 50 MB 大小上限保護對 bytes 與 stream 兩條路徑皆先行檢查
        try:
            file_size = image_path.stat().st_size
        except FileNotFoundError:
            msg = f"圖檔不存在，無法讀取: {image_path}"
            logger.error("360 上傳 - %s (keyname=%s, attempt=%d, method=%s)", msg, keyname, attempt_number, method)
            return "file_error", None, msg
        except OSError as exc:
            msg = f"無法取得圖檔大小 ({type(exc).__name__}): {exc}"
            logger.error("360 上傳 - %s (keyname=%s, attempt=%d, method=%s)", msg, keyname, attempt_number, method)
            return "file_error", None, msg

        if file_size > MAX_PANO_IMAGE_BYTES:
            msg = (
                f"圖檔大小超過上限 ({file_size} bytes > {MAX_PANO_IMAGE_BYTES} bytes / "
                f"{MAX_PANO_IMAGE_BYTES / (1024 * 1024):.1f} MB)，拒絕上傳: {image_path.name}"
            )
            logger.error("360 上傳 - %s (keyname=%s, attempt=%d, method=%s)", msg, keyname, attempt_number, method)
            return "file_error", None, msg

        logger.debug(
            "360 上傳 - 開始上傳嘗試: keyname=%s, attempt=%d, method=%s",
            keyname,
            attempt_number,
            method,
        )
        timeout = ClientTimeout(total=self.upload_timeout)

        if method == "bytes":
            try:
                image_bytes = image_path.read_bytes()
            except (FileNotFoundError, OSError) as exc:
                msg = f"讀取圖檔內容失敗 ({type(exc).__name__}): {exc}"
                logger.error("360 上傳 - %s (keyname=%s, attempt=%d, method=%s)", msg, keyname, attempt_number, method)
                return "file_error", None, msg

            if len(image_bytes) > MAX_PANO_IMAGE_BYTES:
                msg = (
                    f"圖檔大小超過上限 ({len(image_bytes)} bytes > {MAX_PANO_IMAGE_BYTES} bytes)，"
                    f"拒絕上傳: {image_path.name}"
                )
                logger.error("360 上傳 - %s (keyname=%s, attempt=%d, method=%s)", msg, keyname, attempt_number, method)
                return "file_error", None, msg

            try:
                # 每次嘗試（含 tenacity 重試）皆建立全新 FormData，並以記憶體 bytes 送出 picture 欄位
                form_data = aiohttp.FormData()
                for field_name, field_value in form_fields:
                    form_data.add_field(field_name, field_value)
                form_data.add_field(
                    "picture",
                    image_bytes,
                    filename=image_path.name,
                    content_type="image/jpeg",
                )
                async with self.session.post(url, data=form_data, headers=headers, timeout=timeout) as resp:
                    return await self._handle_post_response(
                        resp,
                        keyname=keyname,
                        method=method,
                        attempt_number=attempt_number,
                    )
            except (ImageAlreadyExistsError, RetryableUploadError):
                raise
            except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as exc:
                logger.warning(
                    "360 上傳 - 網路例外 (%s，將重試): keyname=%s, attempt=%d, method=%s, 錯誤=%s",
                    type(exc).__name__,
                    keyname,
                    attempt_number,
                    method,
                    str(exc),
                )
                raise RetryableUploadError(f"{type(exc).__name__}: {exc}") from exc

        # method == "stream"：開檔以串流檔案物件送出（每次嘗試建立全新 FormData）
        try:
            img_file = image_path.open("rb")
        except (FileNotFoundError, OSError) as exc:
            msg = f"開啟圖檔串流失敗 ({type(exc).__name__}): {exc}"
            logger.error("360 上傳 - %s (keyname=%s, attempt=%d, method=%s)", msg, keyname, attempt_number, method)
            return "file_error", None, msg

        try:
            with img_file:
                form_data = aiohttp.FormData()
                for field_name, field_value in form_fields:
                    form_data.add_field(field_name, field_value)
                form_data.add_field(
                    "picture",
                    img_file,
                    filename=image_path.name,
                    content_type="image/jpeg",
                )
                async with self.session.post(url, data=form_data, headers=headers, timeout=timeout) as resp:
                    return await self._handle_post_response(
                        resp,
                        keyname=keyname,
                        method=method,
                        attempt_number=attempt_number,
                    )
        except (ImageAlreadyExistsError, RetryableUploadError):
            raise
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as exc:
            logger.warning(
                "360 上傳 - 網路例外 (%s，將重試): keyname=%s, attempt=%d, method=%s, 錯誤=%s",
                type(exc).__name__,
                keyname,
                attempt_number,
                method,
                str(exc),
            )
            raise RetryableUploadError(f"{type(exc).__name__}: {exc}") from exc

    async def fetch_item_state(
        self,
        collection_id: str,
        picture_id: str,
    ) -> ItemState:
        """透過注入的 `session` 與已驗證 `base_url` 查詢單張照片目前在伺服器端的狀態。"""
        return await fetch_item_state(
            session=self.session,
            verified_base_url=self.base_url,
            collection_id=collection_id,
            picture_id=picture_id,
            api_client=self.api_client,
            timeout_sec=self.upload_timeout,
            config=self._config,
        )

    async def write_annotations_for_picture(
        self,
        collection_id: str,
        picture_id: str,
        record: StandardImageRecord,
        img_width: int,
        img_height: int,
    ) -> AnnotationWriteResult:
        """
        在照片 ready 後，以冪等方式將 `record.annotations` 逐一寫入 GeoVisio。

        規則：
        - 寫入前先呼叫 `fetch_item_state` 取得伺服器既有辨識框，只寫入尚未存在的框。
        - 若 `fetch_item_state` 失敗（fail-closed），絕不盲寫，全部待寫框記為失敗並繼續。
        - `shape` 與 `semantics` 直接取自 `StandardAnnotation.to_api_payload(img_width, img_height)`，
          使用實際圖檔尺寸（非 1920×1080 預設值）。
        - 超過 `max_annotations_per_picture` 時只處理前 N 個並記錄警告。
        - 回傳 `None` 或 API 寫入失敗／例外之單一框記為失敗並繼續，絕不中止整張或整批；
          任何失敗時 `annotations_done` 必為 `False`。
        """
        total = len(record.annotations)
        if total == 0:
            return AnnotationWriteResult(annotations_done=True, written=0, skipped_existing=0, failed_indices=())

        cap = max(0, self.max_annotations_per_picture)
        if total > cap:
            logger.warning(
                "360 上傳 - 辨識框數量超過上限 (%d > %d)，僅處理前 %d 個: keyname=%s",
                total,
                cap,
                cap,
                record.keyname,
            )
            target_anns = record.annotations[:cap]
        else:
            target_anns = record.annotations

        if not target_anns:
            return AnnotationWriteResult(annotations_done=True, written=0, skipped_existing=0, failed_indices=())

        # 寫入前先向伺服器查詢既有辨識框；若尚未就緒則以既有 wait_item_ready 輪詢後重查，失敗絕不盲寫（fail-closed）
        try:
            item_state = await self.fetch_item_state(collection_id, picture_id)
        except ItemNotReadyError as exc:
            logger.info(
                "360 上傳 - 查詢照片狀態顯示尚未就緒 (%s)，改以 wait_item_ready 輪詢等待: keyname=%s, pic_id=%s",
                type(exc).__name__,
                record.keyname,
                picture_id,
            )
            ready = await self.api_client.wait_item_ready(
                collection_id,
                picture_id,
                timeout=self.item_ready_timeout,
            )
            if not ready:
                logger.warning(
                    "360 上傳 - 輪詢後照片仍未就緒，基於 fail-closed 原則不寫入任何辨識框並繼續: "
                    "keyname=%s, pic_id=%s",
                    record.keyname,
                    picture_id,
                )
                return AnnotationWriteResult(
                    annotations_done=False,
                    written=0,
                    skipped_existing=0,
                    failed_indices=tuple(range(1, len(target_anns) + 1)),
                )
            try:
                item_state = await self.fetch_item_state(collection_id, picture_id)
            except Exception as retry_exc:
                logger.warning(
                    "360 上傳 - wait_item_ready 後重新查詢既有辨識框仍失敗，基於 fail-closed 原則不寫入任何框: "
                    "keyname=%s, pic_id=%s, 錯誤=%s",
                    record.keyname,
                    picture_id,
                    type(retry_exc).__name__,
                )
                return AnnotationWriteResult(
                    annotations_done=False,
                    written=0,
                    skipped_existing=0,
                    failed_indices=tuple(range(1, len(target_anns) + 1)),
                )
        except Exception as exc:
            logger.warning(
                "360 上傳 - 查詢伺服器既有辨識框失敗，基於 fail-closed 原則不寫入任何框: "
                "keyname=%s, pic_id=%s, 錯誤=%s",
                record.keyname,
                picture_id,
                type(exc).__name__,
            )
            return AnnotationWriteResult(
                annotations_done=False,
                written=0,
                skipped_existing=0,
                failed_indices=tuple(range(1, len(target_anns) + 1)),
            )

        existing_keys: set[Tuple[Any, str]] = set()
        for remote_ann in item_state.annotations:
            r_label = extract_detection_label(remote_ann.semantics)
            r_key = annotation_key(remote_ann.shape, r_label)
            if r_key is not None:
                existing_keys.add(r_key)

        written_count = 0
        skipped_existing = 0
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

            local_label = extract_detection_label(payload["semantics"])
            local_key = annotation_key(payload["shape"], local_label)
            if local_key is not None and local_key in existing_keys:
                skipped_existing += 1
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
                if local_key is not None:
                    existing_keys.add(local_key)

        return AnnotationWriteResult(
            annotations_done=(len(failed_indices) == 0),
            written=written_count,
            skipped_existing=skipped_existing,
            failed_indices=tuple(failed_indices),
        )

    async def upload_one(
        self,
        collection_id: str,
        record: StandardImageRecord,
        image_path: Path,
        *,
        preflight_checked: bool = False,
    ) -> UploadResult:
        """讀取實際圖檔尺寸、驗證 2:1 與檔內 EXIF／XMP-GPano、重試上傳並寫入語意與辨識框。"""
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

        if not preflight_checked:
            try:
                if self._config is not None:
                    tags_map = await read_exiftool_metadata_batch(
                        [image_path], exiftool_path=self._config.pano.exiftool_path
                    )
                else:
                    tags_map = await read_exiftool_metadata_batch([image_path])
            except Exception as exc:
                msg = f"上傳前中繼資料檢查失敗: {exc}"
                logger.error("360 上傳 - %s (keyname=%s)", msg, keyname)
                return UploadResult(keyname=keyname, status="failed", collection_id=collection_id, error=msg)
            meta_errors = validate_image_metadata_tags(record, width, height, tags_map.get(image_path.resolve()))
            if meta_errors:
                msg = "上傳前中繼資料檢查失敗，拒絕上傳: " + "；".join(meta_errors)
                logger.error("360 上傳 - %s (keyname=%s)", msg, keyname)
                return UploadResult(keyname=keyname, status="failed", collection_id=collection_id, error=msg)

        form_fields = build_form_fields(
            record,
            image_path,
            width,
            height,
            send_gpano_overrides=self.send_gpano_overrides,
            is_blurred=self.is_blurred,
            send_heading_override=self.send_heading_override,
        )
        url = f"{self.base_url}/api/collections/{collection_id}/items"

        retryer = AsyncRetrying(
            stop=stop_after_attempt(max(1, self.retry_attempts)),
            wait=wait_exponential(multiplier=1, min=self.retry_min_wait, max=self.retry_max_wait),
            retry=retry_if_exception_type(RetryableUploadError),
            reraise=True,
        )

        outcome: str = "client_error"
        picture_id: Optional[str] = None
        err_msg: Optional[str] = None
        try:
            async for attempt in retryer:
                with attempt:
                    attempt_no = attempt.retry_state.attempt_number
                    # 奇數次用記憶體 bytes、偶數次改用檔案串流（1:bytes → 2:stream → 3:bytes → ...）
                    upload_method = "bytes" if (attempt_no % 2 == 1) else "stream"
                    outcome, picture_id, err_msg = await self._post_picture_once(
                        url,
                        form_fields,
                        image_path,
                        keyname,
                        method=upload_method,
                        attempt_number=attempt_no,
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
        semantics = build_pano_picture_semantics(
            record, warn_annotations=not self.write_annotations, config=self._config
        )
        need_semantics = bool(semantics)

        attributes_written = True
        # 無辨識框時 annotations_done=True；有辨識框但停用寫入時 annotations_done=False（日後開啟可補寫）
        annotations_done = not has_annotations
        annotations_written = 0
        annotations_skipped_existing = 0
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
                        ann_res = await self.write_annotations_for_picture(
                            collection_id=collection_id,
                            picture_id=picture_id,
                            record=record,
                            img_width=width,
                            img_height=height,
                        )
                        annotations_done = ann_res.annotations_done
                        annotations_written = ann_res.written
                        annotations_skipped_existing = ann_res.skipped_existing
                        annotations_failed_indices = ann_res.failed_indices

        return UploadResult(
            keyname=keyname,
            status="uploaded",
            collection_id=collection_id,
            picture_id=picture_id,
            attributes_written=attributes_written,
            annotations_done=annotations_done,
            annotations_written=annotations_written,
            annotations_skipped_existing=annotations_skipped_existing,
            annotations_failed_indices=annotations_failed_indices,
        )


class PanoUploadRunner(ConfigHolder):
    """360 序列上傳協調器（負責序列建立／續傳重用、Semaphore 並發控管與狀態檔持久化）。"""

    def __init__(
        self,
        api_client: GeoVisioAPIClient,
        uploader: PanoImageUploader,
        state_store: PanoUploadStateStore,
        *,
        title_prefix: str,
        max_concurrent: int = 1,
        hide_new_sequences: Optional[bool] = None,
        collection_registry: Optional[PanoCollectionRegistry] = None,
        inter_picture_delay_sec: Optional[float] = None,
        pause_every_n: Optional[int] = None,
        pause_sec: Optional[float] = None,
        max_consecutive_failures: Optional[int] = None,
        verify_heading_at_end: Optional[bool] = None,
        heading_tolerance_deg: Optional[float] = None,
        progress_interval: int = 10,
        progress_callback: Optional[Callable[[str], None]] = None,
        config: Optional[AppConfig] = None,
    ):
        self._config = config
        cfg = self.config
        self.api_client = api_client
        self.uploader = uploader
        self.state_store = state_store
        self.title_prefix = title_prefix
        self.max_concurrent = validate_concurrency(max_concurrent, config=config)
        self.hide_new_sequences: bool = (
            cfg.pano.hide_new_sequences if hide_new_sequences is None else bool(hide_new_sequences)
        )
        self.collection_registry: PanoCollectionRegistry = (
            collection_registry
            if collection_registry is not None
            else PanoCollectionRegistry(self.state_store.state_dir)
        )
        self.inter_picture_delay_sec: float = float(
            cfg.pano.inter_picture_delay_sec if inter_picture_delay_sec is None else inter_picture_delay_sec
        )
        self.pause_every_n: int = int(
            cfg.pano.pause_every_n if pause_every_n is None else pause_every_n
        )
        self.pause_sec: float = float(
            cfg.pano.pause_sec if pause_sec is None else pause_sec
        )
        self.max_consecutive_failures: int = int(
            cfg.pano.max_consecutive_failures if max_consecutive_failures is None else max_consecutive_failures
        )
        self.verify_heading_at_end: bool = (
            cfg.pano.verify_heading_at_end if verify_heading_at_end is None else bool(verify_heading_at_end)
        )
        self.heading_tolerance_deg: float = float(
            cfg.pano.heading_tolerance_deg if heading_tolerance_deg is None else heading_tolerance_deg
        )
        self.progress_interval: int = max(1, int(progress_interval))
        self.progress_callback = progress_callback

    def _is_record_fully_done(self, rec: StandardImageRecord) -> bool:
        if not self.state_store.has_uploaded(rec.keyname):
            return False
        if self.uploader.write_annotations and rec.annotations and not self.state_store.is_annotations_done(rec.keyname):
            return False
        return True

    async def _verify_sequence_headings_readonly(
        self,
        sequence_id: str,
        collection_id: str,
        seq_records: Sequence[StandardImageRecord],
    ) -> SequenceHeadingVerification:
        """
        序列結束唯讀方位角驗證（Task 3b，只讀不 PATCH，不影響結束碼）。

        共用 `src.pano.backfill.circular_heading_diff_deg`（不重寫圓周差公式）。
        """
        from src.pano.backfill import circular_heading_diff_deg

        validate_not_protected_collection(
            collection_id, mode="verify_heading", sequence_id=sequence_id, config=self._config
        )
        ver = SequenceHeadingVerification(sequence_id=sequence_id, collection_id=collection_id)

        for rec in seq_records:
            expected = rec.normalized_heading
            if expected is None:
                continue
            entry = self.state_store.get_entry(rec.keyname) or {}
            cid = str(entry.get("collection_id") or collection_id or "").strip()
            pid = str(entry.get("picture_id") or "").strip()
            if not cid or not pid:
                continue

            ver.total_checked += 1
            try:
                item_state = await self.uploader.fetch_item_state(cid, pid)
            except ItemNotReadyError:
                ready = await self.api_client.wait_item_ready(cid, pid, timeout=self.uploader.item_ready_timeout)
                if not ready:
                    ver.fetch_failed.append(rec.keyname)
                    logger.warning(
                        "360 序列結束驗證 - 照片逾時仍未就緒，略過方位角檢查: keyname=%s, pic_id=%s",
                        rec.keyname,
                        pid,
                    )
                    continue
                try:
                    item_state = await self.uploader.fetch_item_state(cid, pid)
                except Exception as exc:
                    ver.fetch_failed.append(rec.keyname)
                    logger.warning(
                        "360 序列結束驗證 - 查詢方位角失敗，略過: keyname=%s, pic_id=%s, 錯誤=%s",
                        rec.keyname,
                        pid,
                        type(exc).__name__,
                    )
                    continue
            except Exception as exc:
                ver.fetch_failed.append(rec.keyname)
                logger.warning(
                    "360 序列結束驗證 - 查詢方位角失敗，略過: keyname=%s, pic_id=%s, 錯誤=%s",
                    rec.keyname,
                    pid,
                    type(exc).__name__,
                )
                continue

            if item_state.view_azimuth is None:
                ver.mismatched.append(
                    HeadingMismatchItem(
                        keyname=rec.keyname,
                        server_azimuth=None,
                        expected_heading=expected,
                        diff_deg=None,
                        detail="伺服器未回傳 view:azimuth",
                    )
                )
                continue

            diff = circular_heading_diff_deg(item_state.view_azimuth, float(expected))
            if diff <= self.heading_tolerance_deg:
                ver.matched += 1
            else:
                ver.mismatched.append(
                    HeadingMismatchItem(
                        keyname=rec.keyname,
                        server_azimuth=item_state.view_azimuth,
                        expected_heading=expected,
                        diff_deg=diff,
                        detail=f"圓周差 {diff:.2f}° > 容差 {self.heading_tolerance_deg:.2f}°",
                    )
                )

        if ver.mismatched or ver.fetch_failed:
            logger.warning(
                "360 序列結束方位角驗證警示（只讀不 PATCH）: sequence_id=%s, collection_id=%s, "
                "檢查=%d, 一致=%d, 不一致=%d, 查詢失敗=%d",
                sequence_id,
                collection_id,
                ver.total_checked,
                ver.matched,
                len(ver.mismatched),
                len(ver.fetch_failed),
            )
        else:
            logger.info(
                "360 序列結束方位角驗證通過: sequence_id=%s, collection_id=%s, 檢查=%d, 一致=%d",
                sequence_id,
                collection_id,
                ver.total_checked,
                ver.matched,
            )
        return ver

    async def run(
        self,
        batches: Sequence[SequenceBatch],
        images_dir: Path,
        *,
        full_batches: Optional[Sequence[SequenceBatch]] = None,
    ) -> PanoUploadSummary:
        """依序處理每個 SequenceBatch，並以 Semaphore 控制單序列內並發數。"""
        summary = PanoUploadSummary()
        sem = asyncio.Semaphore(self.max_concurrent)
        total_planned = sum(len(b.records) for b in batches)
        run_start = time.monotonic()
        processed_count = 0
        attempted_uploads = 0
        consecutive_failures = 0
        stop_all = False

        def _emit_progress_if_due() -> None:
            if processed_count > 0 and processed_count % self.progress_interval == 0:
                elapsed = max(0.0, time.monotonic() - run_start)
                avg_sec = elapsed / processed_count
                remaining = max(0, total_planned - processed_count)
                eta_sec = avg_sec * remaining
                line = (
                    f"進度: {processed_count}/{total_planned} 張 | "
                    f"已用 {elapsed:.1f}s | 平均 {avg_sec:.2f}s/張 | 預估剩餘 {eta_sec:.1f}s"
                )
                summary.progress_lines.append(line)
                logger.info("360 上傳 - %s", line)
                if self.progress_callback is not None:
                    self.progress_callback(line)

        def _record_upload_result(res: UploadResult) -> None:
            nonlocal processed_count, attempted_uploads, consecutive_failures, stop_all
            summary.results.append(res)
            processed_count += 1
            attempted_uploads += 1
            if res.status == "uploaded":
                summary.uploaded += 1
                summary.annotations_written += res.annotations_written
                summary.annotations_skipped_existing += res.annotations_skipped_existing
                consecutive_failures = 0
                if not res.attributes_written:
                    summary.attributes_unwritten_keynames.append(res.keyname)
                if res.annotations_failed_indices:
                    summary.annotations_unwritten.append((res.keyname, res.annotations_failed_indices))
            elif res.status == "skipped_409":
                summary.skipped_409 += 1
                # 409 不計入連續失敗
            else:
                summary.failed += 1
                consecutive_failures += 1
                if self.max_consecutive_failures > 0 and consecutive_failures >= self.max_consecutive_failures:
                    stop_all = True
                    if summary.stopped_reason is None:
                        summary.stopped_reason = (
                            f"連續上傳失敗達上限 ({consecutive_failures}/{self.max_consecutive_failures} 次)，"
                            "已立即停止執行"
                        )
                        logger.error("360 上傳 - %s", summary.stopped_reason)
            _emit_progress_if_due()

        # 受保護序列檢查（fail-closed）：在任何預檢、補寫辨識框、建序列或上傳之前，
        # 先確認所有待處理序列與記錄均未對應到受保護序列清單，命中立即中止並提示改用新 sequence_id
        for batch in batches:
            seq_key = batch.sequence_id
            state_cid = self.state_store.get_collection_id(seq_key)
            validate_not_protected_collection(state_cid, mode="upload", sequence_id=seq_key, config=self._config)
            for reg_cid in self.collection_registry.get_all_collection_ids_for_sequence(seq_key):
                validate_not_protected_collection(reg_cid, mode="upload", sequence_id=seq_key, config=self._config)
            for rec in batch.records:
                entry = self.state_store.get_entry(rec.keyname)
                if entry:
                    validate_not_protected_collection(
                        str(entry.get("collection_id") or "").strip() or None,
                        mode="upload",
                        sequence_id=seq_key,
                        config=self._config,
                    )

        for batch_idx, batch in enumerate(batches):
            if stop_all:
                break
            seq_key = batch.sequence_id
            pending_records: List[StandardImageRecord] = []

            for rec in batch.records:
                if stop_all:
                    break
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
                            processed_count += 1
                            _emit_progress_if_due()
                            continue

                        ready = await self.api_client.wait_item_ready(
                            prev_cid,
                            prev_pid,
                            timeout=self.uploader.item_ready_timeout,
                        )
                        if not ready:
                            planned = min(len(rec.annotations), max(0, self.uploader.max_annotations_per_picture))
                            failed_idxs = tuple(range(1, planned + 1))
                            ann_done, ann_written, ann_skipped_existing = False, 0, 0
                        else:
                            ann_res = await self.uploader.write_annotations_for_picture(
                                collection_id=prev_cid,
                                picture_id=prev_pid,
                                record=rec,
                                img_width=w,
                                img_height=h,
                            )
                            ann_done = ann_res.annotations_done
                            ann_written = ann_res.written
                            ann_skipped_existing = ann_res.skipped_existing
                            failed_idxs = ann_res.failed_indices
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
                            annotations_skipped_existing=ann_skipped_existing,
                            annotations_failed_indices=failed_idxs,
                        )
                        summary.skipped_state += 1
                        summary.annotations_written += ann_written
                        summary.annotations_skipped_existing += ann_skipped_existing
                        if failed_idxs:
                            summary.annotations_unwritten.append((rec.keyname, failed_idxs))
                        summary.results.append(res)
                        processed_count += 1
                        _emit_progress_if_due()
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
                        processed_count += 1
                        _emit_progress_if_due()
                else:
                    pending_records.append(rec)

            if not pending_records or stop_all:
                continue

            # 上傳前檢查必須在 create_collection 之前完成，避免全部失敗時留下空序列
            if self._config is not None:
                preflight_map = await preflight_check_images(pending_records, images_dir, config=self._config)
            else:
                preflight_map = await preflight_check_images(pending_records, images_dir)
            passed_records: List[StandardImageRecord] = []
            for rec in pending_records:
                pf = preflight_map[rec.keyname]
                if pf.ok:
                    passed_records.append(rec)
                else:
                    reason = "上傳前中繼資料檢查失敗，拒絕上傳: " + "；".join(pf.errors)
                    logger.error("360 上傳 - %s (keyname=%s)", reason, rec.keyname)
                    summary.failed += 1
                    summary.results.append(
                        UploadResult(
                            keyname=rec.keyname,
                            status="failed",
                            error=reason,
                        )
                    )
                    processed_count += 1
                    _emit_progress_if_due()

            if not passed_records:
                logger.error(
                    "360 上傳 - 序列內所有待上傳照片均未通過上傳前檢查，不建立序列: sequence_id=%s",
                    seq_key,
                )
                summary.failed_sequences.append(seq_key)
                continue

            # 序列決定順序（第六批 Task 2）：
            # (1) 狀態檔內該 sequence_id 已有的序列（既有續傳行為，絕不改變可見度）
            # (2) 註冊表 pano_collections.jsonl 內該 sequence_id 最近一筆記錄（嚴格唯讀 GET 檢查，只重用、絕不 PATCH）
            # (3) 皆無（或註冊表序列 GET 404 已被刪除）才呼叫 create_collection
            full_title = f"{self.title_prefix}{batch.title}"
            collection_id = self.state_store.get_collection_id(seq_key)
            if collection_id:
                summary.sequence_visibility.append(
                    SequenceVisibilityRecord(
                        sequence_id=seq_key,
                        collection_id=collection_id,
                        status="reused",
                        detail="續傳沿用既有序列，不重送隱藏",
                    )
                )
            else:
                reg_cid = self.collection_registry.get_collection_id_for_sequence(seq_key)
                if reg_cid:
                    reuse_check = await inspect_registry_collection_for_reuse(
                        session=self.uploader.session,
                        verified_base_url=self.uploader.base_url,
                        collection_id=reg_cid,
                        sequence_id=seq_key,
                        expected_title=full_title,
                        require_empty=True,
                        api_client=self.api_client,
                        timeout_sec=self.uploader.upload_timeout,
                        config=self._config,
                    )
                    if reuse_check.action == "reuse":
                        collection_id = reg_cid
                        logger.info(
                            "360 上傳 - 重用註冊表既有隱藏空序列（不呼叫 create_collection、不送 PATCH）: "
                            "sequence_id=%s, collection_id=%s",
                            seq_key,
                            collection_id,
                        )
                        summary.sequence_visibility.append(
                            SequenceVisibilityRecord(
                                sequence_id=seq_key,
                                collection_id=collection_id,
                                status="reused",
                                detail=reuse_check.detail,
                            )
                        )
                    elif reuse_check.action == "abort":
                        logger.error(
                            "360 上傳 - 註冊表序列無法安全重用，中止該序列（不建立新序列、不變更可見度、不上傳照片）: "
                            "sequence_id=%s, collection_id=%s, 原因=%s",
                            seq_key,
                            reg_cid,
                            reuse_check.detail,
                        )
                        summary.sequence_visibility.append(
                            SequenceVisibilityRecord(
                                sequence_id=seq_key,
                                collection_id=reg_cid,
                                status="reuse_aborted",
                                detail=reuse_check.detail,
                            )
                        )
                        summary.failed_sequences.append(seq_key)
                        summary.failed_sequence_collection_ids[seq_key] = reg_cid
                        for rec in passed_records:
                            summary.failed += 1
                            summary.results.append(
                                UploadResult(
                                    keyname=rec.keyname,
                                    status="failed",
                                    collection_id=reg_cid,
                                    error=f"註冊表序列重用檢查中止 (collection_id={reg_cid}): {reuse_check.detail}",
                                )
                            )
                            processed_count += 1
                            _emit_progress_if_due()
                        continue
                    else:
                        logger.info(
                            "360 上傳 - 註冊表序列已刪除 (404)，將建立新序列: sequence_id=%s, 舊 collection_id=%s",
                            seq_key,
                            reg_cid,
                        )

            if not collection_id:
                collection_id = await self.api_client.create_collection(title=full_title)
                if not collection_id:
                    logger.error(
                        "360 上傳 - create_collection 回傳空值，中止該序列（不上傳任何照片）: sequence_id=%s, title=%s",
                        seq_key,
                        full_title,
                    )
                    summary.failed_sequences.append(seq_key)
                    for rec in passed_records:
                        summary.failed += 1
                        summary.results.append(
                            UploadResult(
                                keyname=rec.keyname,
                                status="failed",
                                error=f"序列建立失敗 (create_collection 回傳 None): {seq_key}",
                            )
                        )
                        processed_count += 1
                        _emit_progress_if_due()
                    continue

                validate_not_protected_collection(collection_id, mode="upload", sequence_id=seq_key, config=self._config)
                # 註冊表寫入（Task 2b）：create_collection 成功後、隱藏與上傳任何照片之前立即落盤
                self.collection_registry.register_collection(
                    collection_id=collection_id,
                    sequence_id=seq_key,
                    title=full_title,
                )

                if self.hide_new_sequences:
                    hide_ok, hide_detail = await hide_collection_and_verify(
                        session=self.uploader.session,
                        verified_base_url=self.uploader.base_url,
                        collection_id=collection_id,
                        api_client=self.api_client,
                        timeout_sec=self.uploader.upload_timeout,
                        config=self._config,
                    )
                    if not hide_ok:
                        logger.error(
                            "360 上傳 - 新序列隱藏或確認失敗，中止該序列（不上傳任何照片，請手動刪除殘留序列）: "
                            "sequence_id=%s, collection_id=%s, 原因=%s",
                            seq_key,
                            collection_id,
                            hide_detail,
                        )
                        summary.sequence_visibility.append(
                            SequenceVisibilityRecord(
                                sequence_id=seq_key,
                                collection_id=collection_id,
                                status="hide_failed",
                                detail=hide_detail,
                            )
                        )
                        summary.failed_sequences.append(seq_key)
                        summary.failed_sequence_collection_ids[seq_key] = collection_id
                        for rec in passed_records:
                            summary.failed += 1
                            summary.results.append(
                                UploadResult(
                                    keyname=rec.keyname,
                                    status="failed",
                                    collection_id=collection_id,
                                    error=f"新序列隱藏失敗 (collection_id={collection_id}): {hide_detail}",
                                )
                            )
                            processed_count += 1
                            _emit_progress_if_due()
                        continue

                    logger.info(
                        "360 上傳 - 新序列已設為隱藏並確認完成: sequence_id=%s, collection_id=%s",
                        seq_key,
                        collection_id,
                    )
                    summary.sequence_visibility.append(
                        SequenceVisibilityRecord(
                            sequence_id=seq_key,
                            collection_id=collection_id,
                            status="hidden",
                            detail=hide_detail,
                        )
                    )
                else:
                    summary.sequence_visibility.append(
                        SequenceVisibilityRecord(
                            sequence_id=seq_key,
                            collection_id=collection_id,
                            status="skipped_disabled",
                            detail="hide_new_sequences=False，維持預設可見度",
                        )
                    )

            async def _upload_task(rec: StandardImageRecord) -> UploadResult:
                async with sem:
                    img_path = images_dir / f"{rec.keyname}.jpg"
                    res = await self.uploader.upload_one(
                        collection_id,
                        rec,
                        img_path,
                        preflight_checked=True,
                    )
                    if res.status == "uploaded":
                        self.state_store.record_uploaded(
                            keyname=rec.keyname,
                            collection_id=collection_id,
                            picture_id=res.picture_id or "",
                            sequence_id=seq_key,
                            annotations_done=res.annotations_done,
                        )
                    return res

            has_more_batches = batch_idx < len(batches) - 1
            rec_idx = 0
            in_flight: set[asyncio.Task[UploadResult]] = set()

            while rec_idx < len(passed_records) or in_flight:
                while not stop_all and rec_idx < len(passed_records) and len(in_flight) < self.max_concurrent:
                    target_rec = passed_records[rec_idx]
                    rec_idx += 1
                    in_flight.add(asyncio.create_task(_upload_task(target_rec)))

                if not in_flight:
                    break

                try:
                    done, in_flight = await asyncio.wait(in_flight, return_when=asyncio.FIRST_COMPLETED)
                except KeyboardInterrupt:
                    stop_all = True
                    summary.interrupted = True
                    summary.stopped_reason = "因中斷而停止 (KeyboardInterrupt)"
                    logger.warning("360 上傳 - 收到 KeyboardInterrupt，等待當前進行中照片完成並寫入狀態後優雅結束")
                    if in_flight:
                        settled = await asyncio.gather(*in_flight)
                        in_flight = set()
                        for res in settled:
                            _record_upload_result(res)
                    break

                for task in done:
                    res = task.result()
                    _record_upload_result(res)

                    has_more_work = (rec_idx < len(passed_records)) or bool(in_flight) or has_more_batches
                    if not stop_all and has_more_work:
                        try:
                            if self.inter_picture_delay_sec > 0:
                                await asyncio.sleep(self.inter_picture_delay_sec)
                            if (
                                self.pause_every_n > 0
                                and self.pause_sec > 0
                                and attempted_uploads % self.pause_every_n == 0
                            ):
                                logger.info(
                                    "360 上傳 - 已處理 %d 張，定期暫停 %.1f 秒",
                                    attempted_uploads,
                                    self.pause_sec,
                                )
                                await asyncio.sleep(self.pause_sec)
                        except KeyboardInterrupt:
                            stop_all = True
                            summary.interrupted = True
                            summary.stopped_reason = "因中斷而停止 (KeyboardInterrupt)"
                            logger.warning("360 上傳 - 暫停等待期間收到 KeyboardInterrupt，優雅結束")
                            if in_flight:
                                settled = await asyncio.gather(*in_flight)
                                in_flight = set()
                                for inflight_res in settled:
                                    _record_upload_result(inflight_res)
                            break

                if stop_all and in_flight:
                    settled = await asyncio.gather(*in_flight)
                    in_flight = set()
                    for inflight_res in settled:
                        _record_upload_result(inflight_res)

        summary.remaining_unprocessed = max(0, total_planned - len(summary.results))

        # 序列結束唯讀方位角驗證（Task 3b）：僅於「沒有未完成記錄」的最後一批結束時執行，
        # 只讀、只報告、絕不 PATCH、不影響結束碼
        if self.verify_heading_at_end and not stop_all:
            source_batches = full_batches if full_batches is not None else batches
            all_records_by_seq: Dict[str, List[StandardImageRecord]] = {}
            for fb in source_batches:
                all_records_by_seq.setdefault(fb.sequence_id, []).extend(fb.records)

            verified_seqs: set[str] = set()
            for batch in batches:
                seq_key = batch.sequence_id
                if seq_key in verified_seqs or seq_key in summary.failed_sequences:
                    continue
                seq_all_records = all_records_by_seq.get(seq_key, list(batch.records))
                if not seq_all_records:
                    continue
                if not all(self._is_record_fully_done(r) for r in seq_all_records):
                    continue
                seq_cid = self.state_store.get_collection_id(seq_key)
                if not seq_cid:
                    continue
                verified_seqs.add(seq_key)
                ver = await self._verify_sequence_headings_readonly(seq_key, seq_cid, seq_all_records)
                summary.heading_verifications.append(ver)

        return summary
