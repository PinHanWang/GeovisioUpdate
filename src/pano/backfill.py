"""
360 全景上傳後補模式（`--mode annotate` / `heading` / `visibility`）模組（第五批 Task 2）

設計原則（嚴格遵守第五批定案規格）：
- 絕不修改 `src/api/*`（含 `GeoVisioAPIClient`），絕不匯入或呼叫 `ImageUploader`
- `GET /api/collections/{cid}`、`GET /api/collections/{cid}/items`、`PATCH /api/collections/{cid}`
  一律使用注入的 `ClientSession` 與已驗證 `verified_base_url` 自組請求，token 取自
  `await api_client.get_token()`，日誌與例外訊息絕不輸出 token
- 絕不使用 `GeoVisioAPIClient.get_collection_by_id`（避免寫檔到 repo `output/`）
- 所有非 `upload` 模式於寫入任何資料前，必須完成「完整預期標題」比對（fail-closed）：
  `actual_title == f"{title_prefix}{batch.title}"`，任一不符即整批中止
- 寫入單張照片前確認伺服器回應的 `keyname` 語意與 JSONL 一致，不符即略過並記錄
- `annotate` / `heading` 絕不呼叫任何上傳端點（不重傳圖片、不建序列）
- 隱藏／公開序列的 PATCH body 必須是字串 `"false"` / `"true"`（非布林）
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import logging
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple
from urllib.parse import parse_qs, urlparse

import aiohttp
from aiohttp import ClientTimeout

from src.api.geovisio_api_client import GeoVisioAPIClient
from src.config.app_config import AppConfig
from src.config.settings import Settings
from src.models.schema import SequenceBatch, StandardImageRecord
from src.pano.guards import (
    CollectionRegistryGuardError,
    get_protected_collection_ids,
    validate_not_protected_collection,
)
from src.pano.jpeg_size import InvalidJpegError, read_jpeg_dimensions
from src.pano.registry import PanoCollectionRegistry
from src.pano.uploader import (
    ItemNotReadyError,
    ItemState,
    ItemStateFetchError,
    PanoImageUploader,
    PanoUploadStateStore,
    fetch_item_state,
)

logger = logging.getLogger(__name__)

DEFAULT_HEADING_TOLERANCE_DEG: float = 1.0


class CollectionOperationError(RuntimeError):
    """查詢或更新 GeoVisio 序列失敗時拋出。"""


class SequenceTitleMismatchError(CollectionOperationError):
    """序列實際標題與預期完整標題不符時拋出（fail-closed，整批中止）。"""


def circular_heading_diff_deg(a: float, b: float) -> float:
    """計算兩個方位角（度）的最小無號圓周差，範圍 `[0.0, 180.0]`（Task 2 與 Task 3b 共用）。"""
    d = abs(float(a) - float(b)) % 360.0
    return min(d, 360.0 - d)


def is_heading_within_tolerance(
    server_azimuth: Optional[float],
    expected_heading: float,
    tolerance_deg: float = DEFAULT_HEADING_TOLERANCE_DEG,
) -> bool:
    """判斷伺服器讀回的 `view:azimuth` 與預期方位角圓周差是否在容差內。"""
    if server_azimuth is None:
        return False
    return circular_heading_diff_deg(server_azimuth, expected_heading) <= float(tolerance_deg)


def extract_keyname_from_semantics(semantics: Sequence[Dict[str, str]]) -> Optional[str]:
    """從伺服器照片 `semantics` 陣列中取得 `key == 'keyname'` 之值。"""
    for item in semantics:
        if isinstance(item, dict) and str(item.get("key") or "").strip() == "keyname":
            val = str(item.get("value") or "").strip()
            if val:
                return val
    return None


async def _build_auth_headers(api_client: Optional[GeoVisioAPIClient]) -> Dict[str, str]:
    headers: Dict[str, str] = {}
    if api_client is not None and getattr(api_client, "auth_config", None):
        token = await api_client.get_token()
        if token:
            headers["Authorization"] = f"Bearer {token}"
    return headers


async def fetch_collection_info(
    session: aiohttp.ClientSession,
    verified_base_url: str,
    collection_id: str,
    *,
    api_client: Optional[GeoVisioAPIClient] = None,
    timeout_sec: Optional[int] = None,
    config: Optional[AppConfig] = None,
) -> Dict[str, Any]:
    """
    自組 `GET {verified_base_url}/api/collections/{collection_id}` 讀取序列中繼資料。

    不使用 `GeoVisioAPIClient.get_collection_by_id`（避免寫入 `output/geovisio`）。
    """
    cfg = config or AppConfig.default()
    base = verified_base_url.strip().rstrip("/")
    url = f"{base}/api/collections/{collection_id}"
    headers = await _build_auth_headers(api_client)
    timeout = ClientTimeout(total=timeout_sec if timeout_sec is not None else cfg.upload.upload_timeout)

    try:
        async with session.get(url, headers=headers, timeout=timeout) as resp:
            if resp.status != 200:
                body = ""
                try:
                    body = (await resp.text())[:200]
                except Exception:
                    pass
                raise CollectionOperationError(
                    f"查詢序列失敗 (HTTP {resp.status}): collection_id={collection_id}, body={body}"
                )
            try:
                data = await resp.json()
            except Exception as exc:
                raise CollectionOperationError(
                    f"查詢序列 JSON 解析失敗: collection_id={collection_id}"
                ) from exc
    except CollectionOperationError:
        raise
    except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as exc:
        raise CollectionOperationError(
            f"查詢序列發生網路例外 ({type(exc).__name__}): collection_id={collection_id}"
        ) from exc

    if not isinstance(data, dict):
        raise CollectionOperationError(f"查詢序列回應非 JSON 物件: collection_id={collection_id}")
    return data


async def verify_collections_full_titles(
    session: aiohttp.ClientSession,
    verified_base_url: str,
    collection_expected_titles: Sequence[Tuple[str, str]],
    *,
    api_client: Optional[GeoVisioAPIClient] = None,
    timeout_sec: Optional[int] = None,
    config: Optional[AppConfig] = None,
) -> Dict[str, Dict[str, Any]]:
    """
    序列保護（fail-closed）：對每個待處理序列 `GET /api/collections/{cid}`，
    驗證實際標題必須與「完整預期標題」完全相等；任一不符或查詢失敗即整批中止。
    """
    checked: Dict[str, Dict[str, Any]] = {}
    mismatches: List[str] = []

    for cid, expected_title in collection_expected_titles:
        if cid in checked:
            actual_prev = str(checked[cid].get("title") or "")
            if actual_prev != expected_title:
                mismatches.append(
                    f"collection_id={cid}（實際標題={actual_prev!r} != 預期完整標題={expected_title!r}）"
                )
            continue

        info = await fetch_collection_info(
            session=session,
            verified_base_url=verified_base_url,
            collection_id=cid,
            api_client=api_client,
            timeout_sec=timeout_sec,
            config=config,
        )
        checked[cid] = info
        actual_title = str(info.get("title") or "")
        if actual_title != expected_title:
            mismatches.append(
                f"collection_id={cid}（實際標題={actual_title!r} != 預期完整標題={expected_title!r}）"
            )

    if mismatches:
        raise SequenceTitleMismatchError(
            "序列標題保護中止：以下序列標題與預期完整標題不符，拒絕寫入：\n"
            + "\n".join(f"  - {m}" for m in mismatches)
        )
    return checked


async def fetch_collection_keyname_map(
    session: aiohttp.ClientSession,
    verified_base_url: str,
    collection_id: str,
    *,
    api_client: Optional[GeoVisioAPIClient] = None,
    timeout_sec: Optional[int] = None,
    page_limit: int = 1000,
    max_pages: int = 200,
    config: Optional[AppConfig] = None,
) -> Dict[str, str]:
    """
    分頁走完 `GET {verified_base_url}/api/collections/{cid}/items`，
    建立「照片 `keyname` 語意 -> `picture_id`」對照表。
    """
    cfg = config or AppConfig.default()
    base = verified_base_url.strip().rstrip("/")
    items_url = f"{base}/api/collections/{collection_id}/items"
    headers = await _build_auth_headers(api_client)
    timeout = ClientTimeout(total=timeout_sec if timeout_sec is not None else cfg.upload.upload_timeout)

    params: Dict[str, str] = {"limit": str(page_limit)}
    seen_param_sigs: set[Tuple[Tuple[str, str], ...]] = set()
    keyname_to_pid: Dict[str, str] = {}

    for _page in range(max_pages):
        sig = tuple(sorted(params.items()))
        if sig in seen_param_sigs:
            break
        seen_param_sigs.add(sig)

        try:
            async with session.get(items_url, params=params, headers=headers, timeout=timeout) as resp:
                if resp.status != 200:
                    body = ""
                    try:
                        body = (await resp.text())[:200]
                    except Exception:
                        pass
                    raise CollectionOperationError(
                        f"查詢序列照片清單失敗 (HTTP {resp.status}): collection_id={collection_id}, body={body}"
                    )
                data = await resp.json()
        except CollectionOperationError:
            raise
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError, ValueError) as exc:
            raise CollectionOperationError(
                f"查詢序列照片清單失敗 ({type(exc).__name__}): collection_id={collection_id}"
            ) from exc

        if not isinstance(data, dict):
            raise CollectionOperationError(f"序列照片清單回應非 JSON 物件: collection_id={collection_id}")

        for feat in data.get("features") or []:
            if not isinstance(feat, dict):
                continue
            pid = str(feat.get("id") or "").strip()
            props = feat.get("properties") if isinstance(feat.get("properties"), dict) else {}
            kn = extract_keyname_from_semantics(props.get("semantics") or [])
            if kn and pid:
                keyname_to_pid[kn] = pid

        links = data.get("links") or []
        next_link = next(
            (lk for lk in links if isinstance(lk, dict) and lk.get("rel") == "next" and lk.get("href")),
            None,
        )
        if not next_link:
            break
        parsed_next = urlparse(str(next_link["href"]))
        next_qs = {k: vals[0] for k, vals in parse_qs(parsed_next.query).items() if vals}
        if not next_qs:
            break
        params = next_qs

    return keyname_to_pid


def _collection_is_visible(info: Dict[str, Any]) -> Optional[bool]:
    """從 `GET /api/collections/{cid}` 回應判斷可見度（無法判斷時回傳 None）。"""
    if "visible" in info and info["visible"] is not None:
        v = info["visible"]
        if isinstance(v, bool):
            return v
        sv = str(v).strip().lower()
        if sv == "true":
            return True
        if sv == "false":
            return False

    status_raw = info.get("geovisio:status")
    if status_raw is not None:
        st = str(status_raw).strip().lower()
        if st == "hidden":
            return False
        if st in ("ready", "waiting-for-process", "preparing"):
            return True
    return None


async def patch_collection_visibility(
    session: aiohttp.ClientSession,
    verified_base_url: str,
    collection_id: str,
    *,
    visible: bool,
    api_client: Optional[GeoVisioAPIClient] = None,
    timeout_sec: Optional[int] = None,
    config: Optional[AppConfig] = None,
) -> Tuple[bool, str]:
    """
    送出 `PATCH /api/collections/{cid}` 設定可見度（body 必為字串 `"true"` / `"false"`），
    並於送出後以 `GET /api/collections/{cid}` 讀回確認。
    """
    cfg = config or AppConfig.default()
    base = verified_base_url.strip().rstrip("/")
    url = f"{base}/api/collections/{collection_id}"
    headers = await _build_auth_headers(api_client)
    headers["Content-Type"] = "application/json"
    visible_str = "true" if visible else "false"
    payload = {"visible": visible_str}
    timeout = ClientTimeout(total=timeout_sec if timeout_sec is not None else cfg.upload.upload_timeout)

    try:
        async with session.patch(url, json=payload, headers=headers, timeout=timeout) as resp:
            if resp.status not in (200, 204):
                body = ""
                try:
                    body = (await resp.text())[:200]
                except Exception:
                    pass
                return False, f"PATCH visible={visible_str!r} 失敗 (HTTP {resp.status}): {body}"
    except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as exc:
        return False, f"PATCH visible={visible_str!r} 發生網路例外 ({type(exc).__name__})"

    # 送出後以 GET 確認狀態
    try:
        after_info = await fetch_collection_info(
            session=session,
            verified_base_url=verified_base_url,
            collection_id=collection_id,
            api_client=api_client,
            timeout_sec=timeout_sec,
            config=config,
        )
    except CollectionOperationError as exc:
        return False, f"PATCH 後 GET 確認失敗: {exc}"

    observed = _collection_is_visible(after_info)
    if observed is not None and observed != visible:
        return False, f"GET 確認可見度不符：預期 visible={visible_str}，伺服器讀回 visible={observed}"

    return True, f"已設定 visible={visible_str} 並 GET 確認"


@dataclass
class BackfillAnnotateSummary:
    """`--mode annotate` 彙總統計"""

    total_targets: int = 0
    annotations_written: int = 0
    annotations_skipped_existing: int = 0
    failed_pictures: int = 0
    not_found: int = 0
    keyname_mismatch: int = 0
    annotations_unwritten: List[Tuple[str, Tuple[int, ...]]] = field(default_factory=list)


@dataclass
class BackfillHeadingSummary:
    """`--mode heading` 彙總統計"""

    total_targets: int = 0
    patched: int = 0
    unchanged: int = 0
    failed: int = 0
    no_heading: int = 0
    not_found: int = 0
    keyname_mismatch: int = 0


@dataclass
class VisibilityItemResult:
    """單一序列 `--mode visibility` 執行結果"""

    sequence_id: str
    collection_id: Optional[str]
    expected_title: str
    ok: bool
    detail: str


@dataclass
class BackfillVisibilitySummary:
    """`--mode visibility` 彙總統計"""

    target_visible: bool
    succeeded: int = 0
    failed: int = 0
    not_found: int = 0
    items: List[VisibilityItemResult] = field(default_factory=list)


async def _fetch_ready_item_state_with_poll(
    *,
    session: aiohttp.ClientSession,
    verified_base_url: str,
    api_client: GeoVisioAPIClient,
    collection_id: str,
    picture_id: str,
    item_ready_timeout: int,
    upload_timeout: int,
) -> ItemState:
    """取得單張照片 ItemState；遇 ItemNotReadyError 或非 ready 狀態時先用 wait_item_ready 輪詢再重查。"""
    try:
        state = await fetch_item_state(
            session=session,
            verified_base_url=verified_base_url,
            collection_id=collection_id,
            picture_id=picture_id,
            api_client=api_client,
            timeout_sec=upload_timeout,
        )
    except ItemNotReadyError:
        ready = await api_client.wait_item_ready(collection_id, picture_id, timeout=item_ready_timeout)
        if not ready:
            raise ItemNotReadyError(
                f"wait_item_ready 逾時仍未就緒: collection_id={collection_id}, picture_id={picture_id}"
            )
        state = await fetch_item_state(
            session=session,
            verified_base_url=verified_base_url,
            collection_id=collection_id,
            picture_id=picture_id,
            api_client=api_client,
            timeout_sec=upload_timeout,
        )

    if state.status is not None and state.status != "ready":
        ready = await api_client.wait_item_ready(collection_id, picture_id, timeout=item_ready_timeout)
        if not ready:
            raise ItemNotReadyError(
                f"照片狀態為 {state.status!r} 且輪詢後仍未 ready: collection_id={collection_id}, picture_id={picture_id}"
            )
        state = await fetch_item_state(
            session=session,
            verified_base_url=verified_base_url,
            collection_id=collection_id,
            picture_id=picture_id,
            api_client=api_client,
            timeout_sec=upload_timeout,
        )
    return state


def verify_backfill_collection_protection(
    *,
    mode: str,
    batches: Sequence[SequenceBatch],
    state_store: PanoUploadStateStore,
    collection_registry: PanoCollectionRegistry,
    fallback_collection_id: Optional[str] = None,
    record_predicate=None,
    config: Optional[AppConfig] = None,
) -> Dict[str, Optional[str]]:
    """
    後補模式本機保護檢查（Task 2b，fail-closed，零網路請求）：

    1. 受保護清單：任何出現在 `Settings.PANO_PROTECTED_COLLECTION_IDS`（含 None 回退預設）的序列 ID
       一律拋出 `ProtectedCollectionGuardError` 中止，無覆蓋旗標。
    2. `--collection-id` 備援路徑：必須存在於本機序列註冊表 `pano_collections.jsonl` 且非受保護，
       否則拋出 `CollectionRegistryGuardError` / `ProtectedCollectionGuardError` 中止。
    3. 標題之外再比對序列 ID：每個待處理 `batch` 的目標 `collection_id` 必須與
       「JSONL `sequence_id` → 狀態檔或註冊表記錄的 `collection_id`」一致，不一致立即中止。

    Returns:
        `{sequence_id: resolved_collection_id_or_None}` 供摘要／護欄顯示使用。
    """
    fallback_cid = (fallback_collection_id or "").strip() or None
    if fallback_cid:
        fallback_kwargs: Dict[str, Any] = {"mode": mode}
        if config is not None:
            fallback_kwargs["protected_ids"] = get_protected_collection_ids(config=config)
        collection_registry.validate_fallback_collection_id(
            fallback_cid,
            **fallback_kwargs,
        )

    resolved_by_seq: Dict[str, Optional[str]] = {}
    unique_batches: List[SequenceBatch] = []
    seen_seqs: set[str] = set()
    for b in batches:
        if b.sequence_id not in seen_seqs:
            seen_seqs.add(b.sequence_id)
            unique_batches.append(b)

    for b in batches:
        seq_id = b.sequence_id
        state_seq_cid = state_store.get_collection_id(seq_id)
        reg_seq_cid = collection_registry.get_collection_id_for_sequence(seq_id)

        validate_not_protected_collection(state_seq_cid, mode=mode, sequence_id=seq_id, config=config)
        for all_reg_cid in collection_registry.get_all_collection_ids_for_sequence(seq_id):
            validate_not_protected_collection(all_reg_cid, mode=mode, sequence_id=seq_id, config=config)

        if state_seq_cid and reg_seq_cid and state_seq_cid.strip().lower() != reg_seq_cid.strip().lower():
            raise CollectionRegistryGuardError(
                f"sequence_id={seq_id!r} 在狀態檔對應 collection_id={state_seq_cid}，"
                f"但序列註冊表對應 collection_id={reg_seq_cid}，兩者不一致，已中止"
            )

        candidate_cids: List[str] = []
        if mode == "visibility":
            cid = state_seq_cid
            if not cid and fallback_cid and len(unique_batches) == 1:
                cid = fallback_cid
            if cid:
                candidate_cids.append(cid)
        else:
            for rec in b.records:
                if record_predicate is not None and not record_predicate(rec):
                    continue
                entry = state_store.get_entry(rec.keyname) or {}
                entry_cid = str(entry.get("collection_id") or "").strip()
                entry_pid = str(entry.get("picture_id") or "").strip()
                if entry_cid and entry_pid:
                    candidate_cids.append(entry_cid)
                elif fallback_cid:
                    candidate_cids.append(fallback_cid)

        for target_cid in candidate_cids:
            validate_not_protected_collection(target_cid, mode=mode, sequence_id=seq_id, config=config)
            norm_target = target_cid.strip().lower()

            if state_seq_cid and state_seq_cid.strip().lower() != norm_target:
                raise CollectionRegistryGuardError(
                    f"sequence_id={seq_id!r} 在狀態檔對應 collection_id={state_seq_cid}，"
                    f"與實際目標 collection_id={target_cid} 不一致，已中止"
                )
            if reg_seq_cid and reg_seq_cid.strip().lower() != norm_target:
                raise CollectionRegistryGuardError(
                    f"sequence_id={seq_id!r} 在序列註冊表對應 collection_id={reg_seq_cid}，"
                    f"與實際目標 collection_id={target_cid} 不一致，已中止"
                )

            reg_entry = collection_registry.get_entry(target_cid)
            if reg_entry is not None:
                reg_entry_seq = str(reg_entry.get("sequence_id") or "").strip()
                if reg_entry_seq and reg_entry_seq != seq_id:
                    raise CollectionRegistryGuardError(
                        f"目標 collection_id={target_cid} 在序列註冊表屬於 sequence_id={reg_entry_seq!r}，"
                        f"與 JSONL 的 sequence_id={seq_id!r} 不一致，已中止"
                    )
            elif not state_seq_cid and not reg_seq_cid:
                raise CollectionRegistryGuardError(
                    f"目標 collection_id={target_cid} 與 sequence_id={seq_id!r} "
                    f"在狀態檔與序列註冊表皆無對應紀錄，已中止"
                )

        if seq_id not in resolved_by_seq or resolved_by_seq[seq_id] is None:
            resolved_by_seq[seq_id] = candidate_cids[0] if candidate_cids else (state_seq_cid or reg_seq_cid)

    return resolved_by_seq


async def _locate_records_for_backfill(
    *,
    mode: str,
    batches: Sequence[SequenceBatch],
    state_store: PanoUploadStateStore,
    collection_registry: PanoCollectionRegistry,
    session: aiohttp.ClientSession,
    verified_base_url: str,
    api_client: GeoVisioAPIClient,
    title_prefix: str,
    fallback_collection_id: Optional[str],
    record_predicate,
    config: Optional[AppConfig] = None,
) -> Tuple[List[Tuple[SequenceBatch, StandardImageRecord, str, str]], int]:
    """
    為後補模式定位照片並完成寫入前的多層序列保護（受保護清單、註冊表、sequence_id 一致性、完整標題）。

    順序：
    1. 本機保護檢查（受保護清單、--collection-id 註冊表、sequence_id ↔ collection_id 一致性，零網路請求）。
    2. 在任何寫入或分頁查詢前，對所有涉及序列呼叫 `verify_collections_full_titles`（完整標題比對，fail-closed）。
    3. 優先以狀態檔查詢 `(collection_id, picture_id)`；找不到的記錄若有 `--collection-id`，
       分頁讀取該序列的 `keyname -> picture_id` 對照表。
    """
    verify_backfill_collection_protection(
        mode=mode,
        batches=batches,
        state_store=state_store,
        collection_registry=collection_registry,
        fallback_collection_id=fallback_collection_id,
        record_predicate=record_predicate,
        config=config,
    )

    selected: List[Tuple[SequenceBatch, StandardImageRecord]] = [
        (b, r) for b in batches for r in b.records if record_predicate(r)
    ]

    # 先確認是否需要透過 fallback_collection_id 向伺服器查詢 keyname 對照
    need_fallback = False
    for _b, rec in selected:
        entry = state_store.get_entry(rec.keyname) or {}
        if not (str(entry.get("collection_id") or "").strip() and str(entry.get("picture_id") or "").strip()):
            need_fallback = True
            break

    # 若將使用 fallback_collection_id，先驗證該序列與對應 batch 的完整預期標題（fail-closed）
    fallback_keyname_map: Dict[str, str] = {}
    fallback_cid = (fallback_collection_id or "").strip() or None

    located_raw: List[Tuple[SequenceBatch, StandardImageRecord, str, str]] = []
    not_found = 0

    # 先收集狀態檔已定位的 (cid, expected_title)，以及可能需要 fallback 的 batch
    precheck_pairs: List[Tuple[str, str]] = []
    fallback_batches: List[SequenceBatch] = []

    for b, rec in selected:
        entry = state_store.get_entry(rec.keyname) or {}
        cid = str(entry.get("collection_id") or "").strip()
        pid = str(entry.get("picture_id") or "").strip()
        if cid and pid:
            precheck_pairs.append((cid, f"{title_prefix}{b.title}"))
        elif fallback_cid:
            fallback_batches.append(b)
            precheck_pairs.append((fallback_cid, f"{title_prefix}{b.title}"))

    # 寫入（甚至拉分頁）前即執行完整標題保護
    if precheck_pairs:
        await verify_collections_full_titles(
            session=session,
            verified_base_url=verified_base_url,
            collection_expected_titles=precheck_pairs,
            api_client=api_client,
            config=config,
        )

    if need_fallback and fallback_cid:
        fallback_keyname_map = await fetch_collection_keyname_map(
            session=session,
            verified_base_url=verified_base_url,
            collection_id=fallback_cid,
            api_client=api_client,
            config=config,
        )

    for b, rec in selected:
        entry = state_store.get_entry(rec.keyname) or {}
        cid = str(entry.get("collection_id") or "").strip()
        pid = str(entry.get("picture_id") or "").strip()
        if cid and pid:
            located_raw.append((b, rec, cid, pid))
        elif fallback_cid and rec.keyname in fallback_keyname_map:
            located_raw.append((b, rec, fallback_cid, fallback_keyname_map[rec.keyname]))
        else:
            not_found += 1

    return located_raw, not_found


async def run_backfill_annotate(
    *,
    batches: Sequence[SequenceBatch],
    state_store: PanoUploadStateStore,
    uploader: PanoImageUploader,
    api_client: GeoVisioAPIClient,
    session: aiohttp.ClientSession,
    verified_base_url: str,
    title_prefix: str,
    images_dir: Optional[Path] = None,
    fallback_collection_id: Optional[str] = None,
    collection_registry: Optional[PanoCollectionRegistry] = None,
    max_concurrent: int = 1,
    config: Optional[AppConfig] = None,
) -> BackfillAnnotateSummary:
    """執行 `--mode annotate`：不重傳照片，對已存在伺服器上的照片進行辨識框冪等補寫。"""
    registry = collection_registry if collection_registry is not None else PanoCollectionRegistry(state_store.state_dir)
    verify_backfill_collection_protection(
        mode="annotate",
        batches=batches,
        state_store=state_store,
        collection_registry=registry,
        fallback_collection_id=fallback_collection_id,
        record_predicate=lambda r: bool(r.annotations),
        config=config,
    )

    summary = BackfillAnnotateSummary()
    summary.total_targets = sum(1 for b in batches for r in b.records if r.annotations)
    if summary.total_targets == 0:
        return summary

    located, not_found = await _locate_records_for_backfill(
        mode="annotate",
        batches=batches,
        state_store=state_store,
        collection_registry=registry,
        session=session,
        verified_base_url=verified_base_url,
        api_client=api_client,
        title_prefix=title_prefix,
        fallback_collection_id=fallback_collection_id,
        record_predicate=lambda r: bool(r.annotations),
        config=config,
    )
    summary.not_found = not_found
    sem = asyncio.Semaphore(max(1, max_concurrent))

    async def _process_one(batch: SequenceBatch, rec: StandardImageRecord, cid: str, pid: str) -> None:
        async with sem:
            try:
                item_state = await _fetch_ready_item_state_with_poll(
                    session=session,
                    verified_base_url=verified_base_url,
                    api_client=api_client,
                    collection_id=cid,
                    picture_id=pid,
                    item_ready_timeout=uploader.item_ready_timeout,
                    upload_timeout=uploader.upload_timeout,
                )
            except (ItemNotReadyError, ItemStateFetchError) as exc:
                logger.warning(
                    "360 後補辨識框 - 無法取得就緒照片狀態，略過: keyname=%s, pic_id=%s, 錯誤=%s",
                    rec.keyname,
                    pid,
                    type(exc).__name__,
                )
                planned = min(len(rec.annotations), max(0, uploader.max_annotations_per_picture))
                summary.failed_pictures += 1
                summary.annotations_unwritten.append((rec.keyname, tuple(range(1, planned + 1))))
                return

            remote_kn = extract_keyname_from_semantics(item_state.semantics)
            if remote_kn != rec.keyname:
                logger.warning(
                    "360 後補辨識框 - 伺服器照片 keyname 語意不符，拒絕寫入並略過: "
                    "預期=%s, 實得=%r, pic_id=%s",
                    rec.keyname,
                    remote_kn,
                    pid,
                )
                summary.keyname_mismatch += 1
                return

            width = Settings.VIDEO_PREP_EXPECTED_WIDTH
            height = Settings.VIDEO_PREP_EXPECTED_HEIGHT
            if images_dir is not None:
                img_path = images_dir / f"{rec.keyname}.jpg"
                if img_path.is_file():
                    try:
                        width, height = read_jpeg_dimensions(img_path)
                    except (InvalidJpegError, OSError):
                        pass

            ann_res = await uploader.write_annotations_for_picture(
                collection_id=cid,
                picture_id=pid,
                record=rec,
                img_width=width,
                img_height=height,
            )
            summary.annotations_written += ann_res.written
            summary.annotations_skipped_existing += ann_res.skipped_existing
            if not ann_res.annotations_done:
                summary.failed_pictures += 1
                if ann_res.failed_indices:
                    summary.annotations_unwritten.append((rec.keyname, ann_res.failed_indices))
            elif state_store.has_uploaded(rec.keyname) and not state_store.is_annotations_done(rec.keyname):
                state_store.record_uploaded(
                    keyname=rec.keyname,
                    collection_id=cid,
                    picture_id=pid,
                    sequence_id=batch.sequence_id,
                    annotations_done=True,
                )

    await asyncio.gather(*(_process_one(b, r, cid, pid) for b, r, cid, pid in located))
    return summary


async def run_backfill_heading(
    *,
    batches: Sequence[SequenceBatch],
    state_store: PanoUploadStateStore,
    api_client: GeoVisioAPIClient,
    session: aiohttp.ClientSession,
    verified_base_url: str,
    title_prefix: str,
    fallback_collection_id: Optional[str] = None,
    collection_registry: Optional[PanoCollectionRegistry] = None,
    tolerance_deg: float = DEFAULT_HEADING_TOLERANCE_DEG,
    max_concurrent: int = 1,
    item_ready_timeout: Optional[int] = None,
    upload_timeout: Optional[int] = None,
    config: Optional[AppConfig] = None,
) -> BackfillHeadingSummary:
    """執行 `--mode heading`：不重傳照片，對圓周差超過容差之照片送 PATCH heading 修正。"""
    cfg = config or AppConfig.default()
    registry = collection_registry if collection_registry is not None else PanoCollectionRegistry(state_store.state_dir)
    verify_backfill_collection_protection(
        mode="heading",
        batches=batches,
        state_store=state_store,
        collection_registry=registry,
        fallback_collection_id=fallback_collection_id,
        record_predicate=lambda r: r.normalized_heading is not None,
        config=config,
    )

    summary = BackfillHeadingSummary()
    all_records = [(b, r) for b in batches for r in b.records]
    summary.no_heading = sum(1 for _b, r in all_records if r.normalized_heading is None)
    summary.total_targets = len(all_records) - summary.no_heading
    if summary.total_targets == 0:
        return summary

    located, not_found = await _locate_records_for_backfill(
        mode="heading",
        batches=batches,
        state_store=state_store,
        collection_registry=registry,
        session=session,
        verified_base_url=verified_base_url,
        api_client=api_client,
        title_prefix=title_prefix,
        fallback_collection_id=fallback_collection_id,
        record_predicate=lambda r: r.normalized_heading is not None,
        config=config,
    )
    summary.not_found = not_found
    sem = asyncio.Semaphore(max(1, max_concurrent))
    ready_to = cfg.upload.item_ready_timeout if item_ready_timeout is None else item_ready_timeout
    req_to = cfg.upload.upload_timeout if upload_timeout is None else upload_timeout

    async def _process_one(_batch: SequenceBatch, rec: StandardImageRecord, cid: str, pid: str) -> None:
        async with sem:
            desired_heading = rec.normalized_heading
            assert desired_heading is not None
            try:
                item_state = await _fetch_ready_item_state_with_poll(
                    session=session,
                    verified_base_url=verified_base_url,
                    api_client=api_client,
                    collection_id=cid,
                    picture_id=pid,
                    item_ready_timeout=ready_to,
                    upload_timeout=req_to,
                )
            except (ItemNotReadyError, ItemStateFetchError) as exc:
                logger.warning(
                    "360 後補方位角 - 無法取得照片狀態，略過: keyname=%s, pic_id=%s, 錯誤=%s",
                    rec.keyname,
                    pid,
                    type(exc).__name__,
                )
                summary.failed += 1
                return

            remote_kn = extract_keyname_from_semantics(item_state.semantics)
            if remote_kn != rec.keyname:
                logger.warning(
                    "360 後補方位角 - 伺服器照片 keyname 語意不符，拒絕寫入並略過: "
                    "預期=%s, 實得=%r, pic_id=%s",
                    rec.keyname,
                    remote_kn,
                    pid,
                )
                summary.keyname_mismatch += 1
                return

            if is_heading_within_tolerance(item_state.view_azimuth, float(desired_heading), tolerance_deg):
                summary.unchanged += 1
                return

            ok = await api_client.update_item_metadata(
                collection_id=cid,
                item_id=pid,
                heading=desired_heading,
            )
            if ok:
                summary.patched += 1
            else:
                logger.warning(
                    "360 後補方位角 - PATCH heading 失敗: keyname=%s, pic_id=%s, heading=%d",
                    rec.keyname,
                    pid,
                    desired_heading,
                )
                summary.failed += 1

    await asyncio.gather(*(_process_one(b, r, cid, pid) for b, r, cid, pid in located))
    return summary


async def run_backfill_visibility(
    *,
    batches: Sequence[SequenceBatch],
    state_store: PanoUploadStateStore,
    api_client: GeoVisioAPIClient,
    session: aiohttp.ClientSession,
    verified_base_url: str,
    title_prefix: str,
    visible: bool,
    fallback_collection_id: Optional[str] = None,
    collection_registry: Optional[PanoCollectionRegistry] = None,
    config: Optional[AppConfig] = None,
) -> BackfillVisibilitySummary:
    """執行 `--mode visibility`：經受保護清單、註冊表、sequence_id 與完整標題保護後以字串送出 PATCH visible 並 GET 確認。"""
    registry = collection_registry if collection_registry is not None else PanoCollectionRegistry(state_store.state_dir)
    verify_backfill_collection_protection(
        mode="visibility",
        batches=batches,
        state_store=state_store,
        collection_registry=registry,
        fallback_collection_id=fallback_collection_id,
        config=config,
    )

    summary = BackfillVisibilitySummary(target_visible=visible)
    seen_seq_ids: set[str] = set()
    unique_batches: List[SequenceBatch] = []
    for b in batches:
        if b.sequence_id not in seen_seq_ids:
            seen_seq_ids.add(b.sequence_id)
            unique_batches.append(b)

    fallback_cid = (fallback_collection_id or "").strip() or None
    targets: List[Tuple[SequenceBatch, str, str]] = []

    for b in unique_batches:
        expected_title = f"{title_prefix}{b.title}"
        cid = state_store.get_collection_id(b.sequence_id)
        if not cid and fallback_cid and len(unique_batches) == 1:
            cid = fallback_cid
        if not cid:
            summary.not_found += 1
            summary.items.append(
                VisibilityItemResult(
                    sequence_id=b.sequence_id,
                    collection_id=None,
                    expected_title=expected_title,
                    ok=False,
                    detail="狀態檔找不到對應 collection_id",
                )
            )
            continue
        targets.append((b, cid, expected_title))

    if not targets:
        return summary

    # 寫入前強制驗證所有目標序列的完整預期標題（fail-closed）
    await verify_collections_full_titles(
        session=session,
        verified_base_url=verified_base_url,
        collection_expected_titles=[(cid, expected_title) for _b, cid, expected_title in targets],
        api_client=api_client,
        config=config,
    )

    for b, cid, expected_title in targets:
        ok, detail = await patch_collection_visibility(
            session=session,
            verified_base_url=verified_base_url,
            collection_id=cid,
            visible=visible,
            api_client=api_client,
            config=config,
        )
        if ok:
            summary.succeeded += 1
        else:
            summary.failed += 1
        summary.items.append(
            VisibilityItemResult(
                sequence_id=b.sequence_id,
                collection_id=cid,
                expected_title=expected_title,
                ok=ok,
                detail=detail,
            )
        )

    return summary
