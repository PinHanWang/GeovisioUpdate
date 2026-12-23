"""
360 全景照片獨立上傳程式入口（第三批 Task 3 / P5）

執行方式：
    python -m src.pano --input <records.jsonl> --images <資料夾> [--dry-run] [--limit N] [--confirm-target <URL>] [--title-prefix <字串>] [--concurrency N]

嚴格順序：
1. 防呆護欄檢查（埠白名單 fail-closed、禁用埠、confirm-target、標題前綴、並發、state_dir、認證）
2. 讀取 JSONL（`StandardSchemaAdapter().load_batches`，執行期暫設 `Settings.IMAGE_BASE_PATH` 為 `--images`）
3. 依 `--limit` 與張數上限截取待上傳記錄
4. `--dry-run`：絕不建立 `ClientSession` 與 `GeoVisioAPIClient`，僅輸出摘要、前 3 張表單欄位、實際尺寸與 2:1 檢查結果與護欄狀態
   非 dry-run：建立 `ClientSession` 與 `GeoVisioAPIClient(dry_run=False)` 並執行上傳（本程式在 P6 前僅允許 dry-run）
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
from pathlib import Path
import sys
from typing import Any, Dict, List, Optional, Sequence, Tuple

import aiohttp

from src.adapters.standard_adapter import StandardSchemaAdapter
from src.config.app_config import AppConfig
from src.models.schema import SequenceBatch, StandardImageRecord
from src.pano.backfill import (
    BackfillAnnotateSummary,
    BackfillHeadingSummary,
    BackfillVisibilitySummary,
    CollectionOperationError,
    DEFAULT_HEADING_TOLERANCE_DEG,
    SequenceTitleMismatchError,
    run_backfill_annotate,
    run_backfill_heading,
    run_backfill_visibility,
    verify_backfill_collection_protection,
)
from src.pano.guards import (
    HARD_MAX_PICTURES_PER_RUN,
    PanoGuardError,
    format_protected_collection_ids,
    get_effective_picture_limit,
    validate_concurrency,
    validate_confirm_target,
    validate_not_protected_collection,
    validate_picture_count,
    validate_state_dir,
    validate_target_url,
    validate_title_prefix,
)
from src.pano.jpeg_size import InvalidJpegError, is_equirectangular_2_to_1, read_jpeg_dimensions
from src.pano.registry import PanoCollectionRegistry
from src.pano.uploader import (
    PanoImageUploader,
    PanoUploadRunner,
    PanoUploadStateStore,
    PanoUploadSummary,
    PreflightCheckResult,
    build_form_fields,
    create_pano_api_client,
    preflight_check_images,
)

logger = logging.getLogger(__name__)


def _load_batches_with_images_dir(
    input_path: Path, images_dir: Optional[Path], config: Optional[AppConfig] = None
) -> List[SequenceBatch]:
    """讀取 JSONL；影像根目錄以參數傳入轉接器，不再暫時改寫全域的 Settings。"""
    cfg = (config or AppConfig.default()).with_overrides(
        environment={"image_base_path": str(images_dir) if images_dir is not None else None}
    )
    date_batches = StandardSchemaAdapter(config=cfg).load_batches(input_path)
    return [batch for _, batches in date_batches for batch in batches]


def _filter_batches(batches: Sequence[SequenceBatch], predicate) -> List[SequenceBatch]:
    """依條件篩選各 SequenceBatch 內的記錄，保留非空序列及其既有中繼資料。"""
    filtered: List[SequenceBatch] = []
    for b in batches:
        kept = [r for r in b.records if predicate(r)]
        if not kept:
            continue
        filtered.append(
            SequenceBatch(
                sequence_id=b.sequence_id,
                collection_date=b.collection_date,
                title=b.title,
                project_name=b.project_name,
                subproject_name=b.subproject_name,
                vehicle_type=b.vehicle_type,
                records=kept,
                extra_semantics=list(b.extra_semantics),
            )
        )
    return filtered


def _is_upload_record_completed(
    rec: StandardImageRecord,
    state_store: Optional[PanoUploadStateStore],
    *,
    write_annotations: bool,
) -> bool:
    """
    判斷一筆記錄於 upload 模式是否已完全完成（已上傳且辨識框亦已完成）。

    用於 Task 4 `--limit` 與 `max_pictures_per_run` 的新語意：
    先排除已完成記錄，僅以「尚未完成的待處理記錄」比對上限並往後推進。
    """
    if state_store is None or not state_store.has_uploaded(rec.keyname):
        return False
    if write_annotations and rec.annotations and not state_store.is_annotations_done(rec.keyname):
        return False
    return True


def _slice_batches(batches: Sequence[SequenceBatch], max_count: int) -> List[SequenceBatch]:
    """依序從 SequenceBatch 清單截取前 `max_count` 張記錄，保留原有序列歸屬與欄位。"""
    remaining = max_count
    sliced: List[SequenceBatch] = []
    for b in batches:
        if remaining <= 0:
            break
        take = b.records[:remaining]
        if not take:
            continue
        sliced.append(
            SequenceBatch(
                sequence_id=b.sequence_id,
                collection_date=b.collection_date,
                title=b.title,
                project_name=b.project_name,
                subproject_name=b.subproject_name,
                vehicle_type=b.vehicle_type,
                records=list(take),
                extra_semantics=list(b.extra_semantics),
            )
        )
        remaining -= len(take)
    return sliced


def _verify_upload_protected_collections(
    batches: Sequence[SequenceBatch],
    state_store: PanoUploadStateStore,
    collection_registry: PanoCollectionRegistry,
    config: Optional[AppConfig] = None,
) -> Dict[str, Optional[str]]:
    """upload 模式連線前受保護序列檢查（fail-closed，零網路請求）。"""
    resolved_by_seq: Dict[str, Optional[str]] = {}
    for batch in batches:
        seq_key = batch.sequence_id
        state_cid = state_store.get_collection_id(seq_key)
        validate_not_protected_collection(state_cid, mode="upload", sequence_id=seq_key, config=config)
        reg_cids = collection_registry.get_all_collection_ids_for_sequence(seq_key)
        for rc in reg_cids:
            validate_not_protected_collection(rc, mode="upload", sequence_id=seq_key, config=config)
        for rec in batch.records:
            entry = state_store.get_entry(rec.keyname)
            if entry:
                validate_not_protected_collection(
                    str(entry.get("collection_id") or "").strip() or None,
                    mode="upload",
                    sequence_id=seq_key,
                    config=config,
                )
        if seq_key not in resolved_by_seq:
            resolved_by_seq[seq_key] = state_cid or (reg_cids[-1] if reg_cids else None)
    return resolved_by_seq


def _evaluate_guards_for_dry_run(
    *,
    raw_url: str,
    confirm_target: Optional[str],
    title_prefix: str,
    total_pictures: int,
    limit: Optional[int],
    concurrency: int,
    state_dir: str,
    mode: str = "upload",
    batches: Sequence[SequenceBatch] = (),
    state_store: Optional[PanoUploadStateStore] = None,
    collection_registry: Optional[PanoCollectionRegistry] = None,
    fallback_collection_id: Optional[str] = None,
    config: Optional[AppConfig] = None,
) -> List[Tuple[str, bool, str]]:
    """逐項評估非 dry-run 護欄狀態，供 dry-run 報告清楚列出（不中止 dry-run）。"""
    checks: List[Tuple[str, bool, str]] = []

    verified_url: Optional[str] = None
    try:
        verified_url = validate_target_url(raw_url, config=config)
        checks.append(("目標 URL 與埠白名單／禁用埠", True, f"通過 ({verified_url})"))
    except PanoGuardError as exc:
        checks.append(("目標 URL 與埠白名單／禁用埠", False, str(exc)))

    if verified_url is not None:
        try:
            validate_confirm_target(verified_url, confirm_target)
            checks.append(("--confirm-target 確認", True, "通過"))
        except PanoGuardError as exc:
            checks.append(("--confirm-target 確認", False, str(exc)))
    else:
        checks.append(("--confirm-target 確認", False, "目標 URL 未通過護欄，無法完成比對"))

    try:
        validate_title_prefix(title_prefix, dry_run=False)
        checks.append(("序列標題前綴", True, f"通過 ({title_prefix!r})"))
    except PanoGuardError as exc:
        checks.append(("序列標題前綴", False, str(exc)))

    try:
        cap = get_effective_picture_limit(config=config)
        if total_pictures == 0:
            if limit is not None:
                validate_picture_count(limit, limit=limit, config=config)
            checks.append(("單次張數上限", True, f"通過（待處理 0 張，均已完成，上限 {cap}）"))
        else:
            eff = validate_picture_count(total_pictures, limit=limit, config=config)
            checks.append(("單次張數上限", True, f"通過（本次 {eff} 張 / 待處理共 {total_pictures} 張，上限 {cap}）"))
    except PanoGuardError as exc:
        checks.append(("單次張數上限", False, str(exc)))

    try:
        c = validate_concurrency(concurrency, config=config)
        checks.append(("並發數上限", True, f"通過 ({c})"))
    except PanoGuardError as exc:
        checks.append(("並發數上限", False, str(exc)))

    try:
        sd = validate_state_dir(state_dir)
        checks.append(("續傳狀態檔資料夾 (PANO_STATE_DIR)", True, f"通過 ({sd})"))
    except PanoGuardError as exc:
        checks.append(("續傳狀態檔資料夾 (PANO_STATE_DIR)", False, str(exc)))

    # 受保護序列清單（只顯示前 8 碼）、本次處理序列 ID 與註冊表命中狀態
    protected_preview = format_protected_collection_ids(config=config)
    if state_store is not None and collection_registry is not None:
        try:
            if mode == "upload":
                resolved = _verify_upload_protected_collections(batches, state_store, collection_registry, config=config)
            else:
                pred = (
                    (lambda r: bool(r.annotations))
                    if mode == "annotate"
                    else ((lambda r: r.normalized_heading is not None) if mode == "heading" else None)
                )
                resolved = verify_backfill_collection_protection(
                    mode=mode,
                    batches=batches,
                    state_store=state_store,
                    collection_registry=collection_registry,
                    fallback_collection_id=fallback_collection_id,
                    record_predicate=pred,
                    config=config,
                )
            seq_desc_parts: List[str] = []
            for seq_id, cid in resolved.items():
                if cid:
                    hit_str = "註冊表命中" if collection_registry.contains_collection(cid) else "註冊表未命中"
                    seq_desc_parts.append(f"{seq_id}->{cid} ({hit_str})")
                else:
                    seq_desc_parts.append(f"{seq_id}->(尚未建立/未定位)")
            seq_desc = ", ".join(seq_desc_parts) if seq_desc_parts else "(無待處理序列)"
            checks.append(
                (
                    "受保護序列與序列註冊表",
                    True,
                    f"通過 | 受保護清單(前8碼)={protected_preview} | 本次序列={seq_desc}",
                )
            )
        except PanoGuardError as exc:
            checks.append(
                (
                    "受保護序列與序列註冊表",
                    False,
                    f"受保護清單(前8碼)={protected_preview} | {exc}",
                )
            )
    else:
        # 尚未載入 state_dir 時，若提供 --collection-id 仍檢查是否落於受保護清單
        try:
            if fallback_collection_id:
                validate_not_protected_collection(fallback_collection_id, mode=mode, config=config)
            checks.append(
                (
                    "受保護序列與序列註冊表",
                    True,
                    f"受保護清單(前8碼)={protected_preview} | 本次序列=(未載入 PANO_STATE_DIR，無法查註冊表)",
                )
            )
        except PanoGuardError as exc:
            checks.append(
                (
                    "受保護序列與序列註冊表",
                    False,
                    f"受保護清單(前8碼)={protected_preview} | {exc}",
                )
            )

    return checks


def _render_dry_run_summary(
    *,
    raw_url: str,
    title_prefix: str,
    concurrency: int,
    send_gpano_overrides: bool,
    send_heading_override: bool = False,
    is_blurred: bool,
    write_annotations: bool = True,
    max_annotations_per_picture: int = 100,
    hide_new_sequences: bool = False,
    verify_heading_at_end: bool = True,
    heading_tolerance_deg: float = DEFAULT_HEADING_TOLERANCE_DEG,
    total_pictures: int,
    completed_pictures: int = 0,
    pending_pictures: Optional[int] = None,
    sliced_batches: Sequence[SequenceBatch],
    images_dir: Path,
    guard_checks: Sequence[Tuple[str, bool, str]],
    preflight_results: Optional[Dict[str, PreflightCheckResult]] = None,
    state_store: Optional[PanoUploadStateStore] = None,
    collection_registry: Optional[PanoCollectionRegistry] = None,
    config: Optional[AppConfig] = None,
) -> str:
    """產出 dry-run 完整摘要文字（不含檔案二進位內容、絕不含 token）。"""
    cfg = config or AppConfig.default()
    target_display = raw_url.strip().rstrip("/") if (raw_url and raw_url.strip()) else "(未設定 TMS_GEOVISIO_URL，dry-run 占位)"
    token_status = "已設定（已隱藏，dry-run 不使用）" if cfg.environment.api_token else "(未設定，dry-run 不需 token)"
    selected_count = sum(len(b.records) for b in sliced_batches)
    selected_records: List[StandardImageRecord] = [rec for b in sliced_batches for rec in b.records]
    total_selected_anns = sum(len(rec.annotations) for rec in selected_records)
    pf_map = preflight_results or {}
    pf_passed = sum(1 for r in selected_records if pf_map.get(r.keyname) and pf_map[r.keyname].ok)
    pf_failed = selected_count - pf_passed

    lines: List[str] = []
    lines.append("=" * 80)
    lines.append("360 全景上傳 DRY-RUN 預覽（絕不連線、不建立 ClientSession 與 GeoVisioAPIClient）")
    lines.append("=" * 80)
    pending_display = total_pictures - completed_pictures if pending_pictures is None else pending_pictures
    lines.append(f"目標 URL                    : {target_display}")
    lines.append(f"API Token 狀態              : {token_status}")
    lines.append(f"輸入總張數 / 已完成 / 待處理 / 本次張數 : {total_pictures} / {completed_pictures} / {pending_display} / {selected_count}")
    lines.append(f"本次辨識框總數              : {total_selected_anns}")
    lines.append(f"並發數                      : {concurrency}")
    lines.append(f"send_gpano_overrides        : {send_gpano_overrides}")
    lines.append(f"send_heading_override       : {send_heading_override}")
    lines.append(f"is_blurred                  : {is_blurred}")
    lines.append(f"write_annotations           : {write_annotations}")
    lines.append(f"max_annotations_per_picture : {max_annotations_per_picture}")
    lines.append(f"hide_new_sequences          : {hide_new_sequences}")
    if not hide_new_sequences:
        lines.append("                              提示：新序列建立後將直接公開")
    lines.append(f"verify_heading_at_end       : {verify_heading_at_end} (容差={heading_tolerance_deg}°)")
    lines.append(f"受保護序列清單 (前8碼)      : {format_protected_collection_ids(config=config)}")
    lines.append(f"上傳前中繼資料檢查          : 通過 {pf_passed} 張 / 拒絕 {pf_failed} 張")
    lines.append(f"標題前綴                    : {title_prefix!r}")
    lines.append("-" * 80)
    lines.append("序列清單（前綴後標題）：")
    for idx, b in enumerate(sliced_batches, start=1):
        seq_anns = sum(len(r.annotations) for r in b.records)
        seq_pass = sum(1 for r in b.records if pf_map.get(r.keyname) and pf_map[r.keyname].ok)
        seq_fail = len(b.records) - seq_pass
        seq_note = (
            "（全部未通過上傳前檢查，非 dry-run 不會呼叫 create_collection）"
            if seq_pass == 0 and len(b.records) > 0
            else f"（檢查通過 {seq_pass} / 拒絕 {seq_fail}）"
        )
        seq_cid = state_store.get_collection_id(b.sequence_id) if state_store is not None else None
        expected_full_title = f"{title_prefix}{b.title}"
        if seq_cid:
            reg_hit = (
                "命中" if (collection_registry is not None and collection_registry.contains_collection(seq_cid)) else "未命中"
            )
            cid_note = f" | collection_id={seq_cid} | 註冊表={reg_hit}"
        else:
            reg_cid = (
                collection_registry.get_collection_id_for_sequence(b.sequence_id)
                if collection_registry is not None
                else None
            )
            if reg_cid:
                reg_entry = collection_registry.get_entry(reg_cid) if collection_registry is not None else None
                reg_prefix8 = reg_cid[:8]
                protected_err: Optional[str] = None
                try:
                    validate_not_protected_collection(reg_cid, mode="upload", sequence_id=b.sequence_id, config=config)
                except PanoGuardError as exc:
                    protected_err = str(exc)

                if protected_err:
                    cid_note = f" | 無法重用，原因：註冊表序列 {reg_prefix8} 屬於受保護清單（{protected_err}）"
                else:
                    reg_title = str((reg_entry or {}).get("title") or "")
                    if reg_title and reg_title != expected_full_title:
                        cid_note = (
                            f" | 無法重用，原因：註冊表序列 {reg_prefix8} 紀錄標題 {reg_title!r} "
                            f"與預期 {expected_full_title!r} 不符（執行時會檢查並中止）"
                        )
                    else:
                        cid_note = (
                            f" | 將重用註冊表序列 {reg_prefix8}"
                            f"（執行時會檢查存在、標題、owner-only 與 count=0；完整 ID={reg_cid}）"
                        )
            else:
                cid_note = " | collection_id=(將新建並寫入註冊表)"
        lines.append(
            f"  {idx}. [{b.sequence_id}] {title_prefix}{b.title} "
            f"({len(b.records)} 張, 辨識框 {seq_anns} 個) {seq_note}{cid_note}"
        )

    lines.append("-" * 80)
    lines.append("防呆護欄狀態（若切為非 dry-run 之檢查結果）：")
    for name, ok, detail in guard_checks:
        tag = "[PASS]" if ok else "[BLOCK]"
        lines.append(f"  {tag:<7} {name}: {detail}")

    lines.append("-" * 80)
    lines.append("前 3 張預定上傳表單欄位、圖檔 2:1 尺寸檢查、上傳前中繼資料檢查與辨識框預覽（不含檔案內容與 token）：")
    preview_records: List[StandardImageRecord] = selected_records[:3]

    for idx, rec in enumerate(preview_records, start=1):
        img_path = images_dir / f"{rec.keyname}.jpg"
        ann_total = len(rec.annotations)
        pf = pf_map.get(rec.keyname)
        lines.append(f"  [{idx}] keyname={rec.keyname} ({img_path.name})")
        width: Optional[int] = None
        height: Optional[int] = None
        try:
            width, height = read_jpeg_dimensions(img_path)
            is_2to1 = is_equirectangular_2_to_1(width, height)
            lines.append(f"      圖檔實際尺寸: {width}x{height} | 2:1 檢查: {'通過' if is_2to1 else '不符（非 dry-run 將拒絕上傳）'}")
            if pf is not None:
                if pf.ok:
                    lines.append("      上傳前中繼資料檢查: 通過（EXIF GPS/時間/方向與 XMP-GPano 皆符合）")
                else:
                    lines.append(f"      上傳前中繼資料檢查: 拒絕上傳（原因: {'；'.join(pf.errors)}）")
            fields = build_form_fields(
                rec,
                img_path,
                width,
                height,
                send_gpano_overrides=send_gpano_overrides,
                is_blurred=is_blurred,
                send_heading_override=send_heading_override,
            )
            for fname, fval in fields:
                lines.append(f"      - {fname} = {fval}")
        except (FileNotFoundError, InvalidJpegError, OSError) as exc:
            lines.append(f"      圖檔尺寸讀取失敗: {exc}")
            if pf is not None and not pf.ok:
                lines.append(f"      上傳前中繼資料檢查: 拒絕上傳（原因: {'；'.join(pf.errors)}）")

        if not write_annotations:
            ann_note = "（write_annotations=False，非 dry-run 不寫入）"
        elif ann_total > max_annotations_per_picture:
            ann_note = f"（超過上限 {max_annotations_per_picture}，僅寫前 {max_annotations_per_picture} 個）"
        else:
            ann_note = ""
        lines.append(f"      辨識框數量: {ann_total} 個{ann_note}")

        if ann_total > 0:
            if width is None or height is None:
                lines.append("      前 2 個辨識框預覽: 無法讀取圖檔實際尺寸，略過 payload 展開")
            else:
                for a_idx, ann in enumerate(rec.annotations[:2], start=1):
                    payload = ann.to_api_payload(img_width=width, img_height=height)
                    if payload is None:
                        lines.append(f"      * 辨識框 #{a_idx}: (payload 為 None，非 dry-run 將記為失敗)")
                    else:
                        shape_json = json.dumps(payload["shape"], ensure_ascii=False)
                        sem_json = json.dumps(payload["semantics"], ensure_ascii=False)
                        lines.append(f"      * 辨識框 #{a_idx} shape    : {shape_json}")
                        lines.append(f"        辨識框 #{a_idx} semantics: {sem_json}")

    if len(selected_records) > 3:
        lines.append("  其餘預定處理照片的上傳前檢查與辨識框數量：")
        for idx, rec in enumerate(selected_records[3:], start=4):
            pf = pf_map.get(rec.keyname)
            pf_label = "通過" if (pf and pf.ok) else f"拒絕（{'；'.join(pf.errors) if pf else '未檢查'}）"
            lines.append(f"  [{idx}] keyname={rec.keyname} | 上傳前檢查: {pf_label} | 辨識框數量: {len(rec.annotations)} 個")

    lines.append("=" * 80)
    return "\n".join(lines)


def _render_backfill_dry_run_summary(
    *,
    mode: str,
    raw_url: str,
    title_prefix: str,
    concurrency: int,
    total_input_records: int,
    target_batches: Sequence[SequenceBatch],
    state_store: Optional[PanoUploadStateStore],
    collection_registry: Optional[PanoCollectionRegistry],
    guard_checks: Sequence[Tuple[str, bool, str]],
    fallback_collection_id: Optional[str] = None,
    visible_value: Optional[str] = None,
    confirm_publish: bool = False,
    config: Optional[AppConfig] = None,
) -> str:
    """產出後補模式（annotate / heading / visibility）之 dry-run 預覽（零網路請求、不建 ClientSession）。"""
    cfg = config or AppConfig.default()
    target_display = raw_url.strip().rstrip("/") if (raw_url and raw_url.strip()) else "(未設定 TMS_GEOVISIO_URL，dry-run 占位)"
    token_status = "已設定（已隱藏，dry-run 不使用）" if cfg.environment.api_token else "(未設定，dry-run 不需 token)"
    state_status = str(state_store.state_file) if state_store is not None else "(未載入 PANO_STATE_DIR)"

    lines: List[str] = []
    lines.append("=" * 80)
    lines.append(f"360 全景後補模式 DRY-RUN 預覽 [--mode {mode}]（絕不連線、不建立 ClientSession 與 GeoVisioAPIClient）")
    lines.append("=" * 80)
    lines.append(f"執行模式                    : {mode}")
    lines.append(f"目標 URL                    : {target_display}")
    lines.append(f"API Token 狀態              : {token_status}")
    lines.append(f"狀態檔                      : {state_status}")
    reg_status = str(collection_registry.registry_file) if collection_registry is not None else "(未載入 PANO_STATE_DIR)"
    lines.append(f"序列註冊表                  : {reg_status}")
    lines.append(f"受保護序列清單 (前8碼)      : {format_protected_collection_ids(config=config)}")
    lines.append(f"輸入 JSONL 總張數           : {total_input_records}")
    lines.append(f"並發數                      : {concurrency}")
    lines.append(f"標題前綴                    : {title_prefix!r}")
    if fallback_collection_id:
        lines.append(f"備援 --collection-id        : {fallback_collection_id}")
    if mode == "visibility":
        lines.append(f"目標可見度 (--visible)      : {visible_value!r}（字串）")
        lines.append(f"--confirm-publish           : {confirm_publish}")

    lines.append("-" * 80)
    lines.append("防呆護欄狀態（若切為非 dry-run 之檢查結果）：")
    for name, ok, detail in guard_checks:
        tag = "[PASS]" if ok else "[BLOCK]"
        lines.append(f"  {tag:<7} {name}: {detail}")

    lines.append("-" * 80)
    lines.append("序列清單與寫入前完整標題保護目標（非 dry-run 須與伺服器標題完全相符）：")
    seen_seqs: set[str] = set()
    seq_idx = 0
    for b in target_batches:
        if b.sequence_id in seen_seqs:
            continue
        seen_seqs.add(b.sequence_id)
        seq_idx += 1
        expected_title = f"{title_prefix}{b.title}"
        cid = state_store.get_collection_id(b.sequence_id) if state_store is not None else None
        eff_cid = cid or fallback_collection_id
        cid_display = cid or (f"(狀態檔未命中，備援 {fallback_collection_id})" if fallback_collection_id else "(狀態檔找不到)")
        reg_hit_str = (
            "命中"
            if (eff_cid and collection_registry is not None and collection_registry.contains_collection(eff_cid))
            else "未命中"
        )
        lines.append(
            f"  {seq_idx}. sequence_id={b.sequence_id} | 預期完整標題={expected_title!r} | "
            f"collection_id={cid_display} | 註冊表={reg_hit_str}"
        )

    lines.append("-" * 80)
    if mode == "visibility":
        lines.append(f"預定執行動作：對上述 {seq_idx} 個序列送 PATCH /api/collections/{{cid}} body={{'visible': {visible_value!r}}} 並 GET 確認")
    else:
        records = [r for b in target_batches for r in b.records]
        located_state = 0
        unlocated = 0
        for r in records:
            entry = state_store.get_entry(r.keyname) if state_store is not None else None
            if entry and entry.get("collection_id") and entry.get("picture_id"):
                located_state += 1
            else:
                unlocated += 1
        lines.append(
            f"本次待處理照片: {len(records)} 張 | 狀態檔已定位: {located_state} 張 | "
            f"狀態檔未命中: {unlocated} 張"
            + (f"（非 dry-run 將以 --collection-id={fallback_collection_id} 查詢 keyname 語意對照）" if unlocated and fallback_collection_id else "")
        )
        for idx, r in enumerate(records[:10], start=1):
            entry = state_store.get_entry(r.keyname) if state_store is not None else None
            cid = str(entry.get("collection_id") or "") if entry else ""
            pid = str(entry.get("picture_id") or "") if entry else ""
            loc_str = f"cid={cid}, pid={pid}" if (cid and pid) else "未於狀態檔定位"
            if mode == "annotate":
                ann_done_flag = state_store.is_annotations_done(r.keyname) if state_store is not None else False
                lines.append(
                    f"  [{idx}] keyname={r.keyname} | {loc_str} | 辨識框={len(r.annotations)} 個 | "
                    f"state.annotations_done={ann_done_flag}"
                )
            elif mode == "heading":
                tol = cfg.pano.heading_tolerance_deg
                lines.append(
                    f"  [{idx}] keyname={r.keyname} | {loc_str} | 目標 heading={r.normalized_heading} "
                    f"(原始={r.heading}, 容差={tol}°)"
                )
        if len(records) > 10:
            lines.append(f"  ... 其餘 {len(records) - 10} 張略")

    lines.append("=" * 80)
    return "\n".join(lines)


async def _run_live_backfill(
    *,
    mode: str,
    verified_base_url: str,
    verified_state_dir: Path,
    target_batches: Sequence[SequenceBatch],
    images_dir: Optional[Path],
    title_prefix: str,
    concurrency: int,
    write_annotations: bool,
    max_annotations_per_picture: int,
    fallback_collection_id: Optional[str],
    visible_value: Optional[str],
    auth_config: Optional[Dict[str, Any]],
    config: Optional[AppConfig] = None,
) -> Any:
    """非 dry-run 後補模式入口（使用唯一 ClientSession 與驗證過的 verified_base_url）。"""
    cfg = config or AppConfig.default()
    connector = aiohttp.TCPConnector(limit=cfg.connection.max_pool_size)
    async with aiohttp.ClientSession(connector=connector) as session:
        api_client = create_pano_api_client(
            verified_base_url=verified_base_url,
            session=session,
            auth_config=auth_config,
            config=config,
        )
        state_store = PanoUploadStateStore(verified_state_dir)
        collection_registry = PanoCollectionRegistry(verified_state_dir)
        if mode == "annotate":
            uploader = PanoImageUploader(
                api_client=api_client,
                session=session,
                verified_base_url=verified_base_url,
                write_annotations=write_annotations,
                max_annotations_per_picture=max_annotations_per_picture,
                config=config,
            )
            return await run_backfill_annotate(
                batches=target_batches,
                state_store=state_store,
                uploader=uploader,
                api_client=api_client,
                session=session,
                verified_base_url=verified_base_url,
                title_prefix=title_prefix,
                images_dir=images_dir,
                fallback_collection_id=fallback_collection_id,
                collection_registry=collection_registry,
                max_concurrent=concurrency,
                config=config,
            )
        if mode == "heading":
            return await run_backfill_heading(
                batches=target_batches,
                state_store=state_store,
                api_client=api_client,
                session=session,
                verified_base_url=verified_base_url,
                title_prefix=title_prefix,
                fallback_collection_id=fallback_collection_id,
                collection_registry=collection_registry,
                tolerance_deg=cfg.pano.heading_tolerance_deg,
                max_concurrent=concurrency,
                config=config,
            )
        if mode == "visibility":
            return await run_backfill_visibility(
                batches=target_batches,
                state_store=state_store,
                api_client=api_client,
                session=session,
                verified_base_url=verified_base_url,
                title_prefix=title_prefix,
                visible=(visible_value == "true"),
                fallback_collection_id=fallback_collection_id,
                collection_registry=collection_registry,
                config=config,
            )
        raise ValueError(f"不支援的後補模式: {mode}")


async def _run_live_upload(
    *,
    verified_base_url: str,
    verified_state_dir: Path,
    sliced_batches: Sequence[SequenceBatch],
    full_batches: Optional[Sequence[SequenceBatch]] = None,
    images_dir: Path,
    title_prefix: str,
    concurrency: int,
    send_gpano_overrides: bool,
    send_heading_override: bool,
    is_blurred: bool,
    write_annotations: bool,
    max_annotations_per_picture: int,
    hide_new_sequences: bool = False,
    verify_heading_at_end: Optional[bool] = None,
    heading_tolerance_deg: Optional[float] = None,
    inter_picture_delay_sec: Optional[float] = None,
    pause_every_n: Optional[int] = None,
    pause_sec: Optional[float] = None,
    max_consecutive_failures: Optional[int] = None,
    auth_config: Optional[Dict[str, Any]],
    config: Optional[AppConfig] = None,
) -> PanoUploadSummary:
    """
    非 dry-run 真實上傳路徑（由入口建立唯一 ClientSession 並注入）。

    注意：僅在所有護欄通過後才可進入此函式；本批測試僅以 mock 驗證，不得對真實伺服器執行。
    """
    cfg = config or AppConfig.default()
    connector = aiohttp.TCPConnector(limit=cfg.connection.max_pool_size)
    async with aiohttp.ClientSession(connector=connector) as session:
        api_client = create_pano_api_client(
            verified_base_url=verified_base_url,
            session=session,
            auth_config=auth_config,
            config=config,
        )
        uploader = PanoImageUploader(
            api_client=api_client,
            session=session,
            verified_base_url=verified_base_url,
            send_gpano_overrides=send_gpano_overrides,
            send_heading_override=send_heading_override,
            is_blurred=is_blurred,
            write_annotations=write_annotations,
            max_annotations_per_picture=max_annotations_per_picture,
            config=config,
        )
        state_store = PanoUploadStateStore(verified_state_dir)
        collection_registry = PanoCollectionRegistry(verified_state_dir)
        runner = PanoUploadRunner(
            api_client=api_client,
            uploader=uploader,
            state_store=state_store,
            title_prefix=title_prefix,
            max_concurrent=concurrency,
            hide_new_sequences=hide_new_sequences,
            collection_registry=collection_registry,
            inter_picture_delay_sec=inter_picture_delay_sec,
            pause_every_n=pause_every_n,
            pause_sec=pause_sec,
            max_consecutive_failures=max_consecutive_failures,
            verify_heading_at_end=verify_heading_at_end,
            heading_tolerance_deg=heading_tolerance_deg,
            progress_callback=print,
            config=config,
        )
        return await runner.run(sliced_batches, images_dir, full_batches=full_batches)


def parse_args(argv: Optional[Sequence[str]] = None, config: Optional[AppConfig] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="python -m src.pano",
        description="360 全景照片獨立上傳與後補程式（非 dry-run 受嚴格防呆護欄保護）",
    )
    parser.add_argument(
        "--mode",
        choices=("upload", "annotate", "heading", "visibility"),
        default="upload",
        help="執行模式：upload（預設上傳）、annotate（補寫辨識框）、heading（修正方位角）、visibility（設定序列可見度）",
    )
    parser.add_argument("--input", required=True, help="標準格式 JSONL 檔案路徑（例如 F:\\pano_prep\\pano_out\\records.jsonl）")
    parser.add_argument("--images", default=None, help="360 全景 JPG 所在資料夾路徑（upload 模式必填；後補模式選填）")
    parser.add_argument(
        "--collection-id",
        default=None,
        help="選填：後補模式於狀態檔找不到照片或序列時使用之備援序列 UUID（仍須通過完整預期標題保護）",
    )
    parser.add_argument(
        "--visible",
        choices=("true", "false"),
        default=None,
        help="--mode visibility 必填：目標可見度字串 'true'（公開，須同時帶 --confirm-publish）或 'false'（隱藏）",
    )
    parser.add_argument(
        "--confirm-publish",
        action="store_true",
        help="--mode visibility --visible true 必填：明確確認公開序列",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="預覽模式：絕不連線、不建立 ClientSession／GeoVisioAPIClient、不需要目標網址與 token",
    )
    try:
        effective_limit_hint = get_effective_picture_limit(config=config)
    except PanoGuardError:
        effective_limit_hint = HARD_MAX_PICTURES_PER_RUN
    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help=f"限制本次最多處理（尚未完成）的張數（不可超過單次上限 {effective_limit_hint}）",
    )
    parser.add_argument(
        "--confirm-target",
        default=None,
        help="非 dry-run 必填：須與目標 TMS_GEOVISIO_URL（去尾端 /）完全相符",
    )
    parser.add_argument(
        "--title-prefix",
        default=None,
        help="序列標題前綴（預設 Settings.PANO_TITLE_PREFIX；非 dry-run 不可為空）",
    )
    parser.add_argument(
        "--concurrency",
        type=int,
        default=None,
        help="上傳並發數（預設 Settings.PANO_MAX_CONCURRENT，硬上限 2）",
    )
    return parser.parse_args(argv)


def main(argv: Optional[Sequence[str]] = None, config: Optional[AppConfig] = None) -> int:
    cfg = config or AppConfig.default()
    args = parse_args(argv, config=config)

    mode = args.mode
    input_path = Path(args.input)
    images_dir = Path(args.images) if args.images else None
    title_prefix = cfg.pano.title_prefix if args.title_prefix is None else args.title_prefix
    concurrency_raw = cfg.pano.max_concurrent if args.concurrency is None else args.concurrency
    send_gpano = cfg.pano.send_gpano_overrides
    send_heading = cfg.pano.send_heading_override
    is_blurred = cfg.pano.is_blurred
    write_annotations = cfg.pano.write_annotations
    max_annotations_per_picture = cfg.pano.max_annotations_per_picture
    hide_new_sequences = cfg.pano.hide_new_sequences
    verify_heading_at_end = cfg.pano.verify_heading_at_end
    heading_tolerance_deg = cfg.pano.heading_tolerance_deg

    # ================================================================
    # 步驟 1：防呆護欄檢查（所有模式走同一組護欄，在讀檔與建立任何連線物件之前）
    # ================================================================
    if mode == "upload" and images_dir is None:
        print("護欄中止: --mode upload 必須指定 --images <影像資料夾>", file=sys.stderr)
        return 2

    if mode == "visibility":
        if args.visible not in ("true", "false"):
            print("護欄中止: --mode visibility 必須指定 --visible true 或 --visible false", file=sys.stderr)
            return 2
        if args.visible == "true" and not args.confirm_publish:
            print(
                "護欄中止: --mode visibility --visible true（公開序列）必須同時指定 --confirm-publish，已拒絕執行",
                file=sys.stderr,
            )
            return 2

    try:
        concurrency = validate_concurrency(concurrency_raw, config=config)
        title_prefix = validate_title_prefix(title_prefix, dry_run=args.dry_run)
        if args.limit is not None:
            # 預先驗證 --limit 合法性（1 <= limit <= cap），超過上限或 <= 0 立刻中止
            validate_picture_count(args.limit, limit=args.limit, config=config)
    except PanoGuardError as exc:
        print(f"護欄中止: {exc}", file=sys.stderr)
        return 2

    verified_base_url: Optional[str] = None
    verified_state_dir: Optional[Path] = None
    auth_config: Optional[Dict[str, Any]] = None

    if not args.dry_run:
        try:
            verified_base_url = validate_target_url(cfg.environment.geovisio_url, config=config)
            validate_confirm_target(verified_base_url, args.confirm_target)
            verified_state_dir = validate_state_dir(cfg.pano.state_dir)
        except PanoGuardError as exc:
            print(f"護欄中止: {exc}", file=sys.stderr)
            return 2

        if cfg.environment.enable_auth:
            auth_config = cfg.get_auth_config()
            if not auth_config:
                print("護欄中止: ENABLE_AUTH=true 但未設定 GEOVISIO_API_TOKEN，禁止執行非 dry-run 上傳", file=sys.stderr)
                return 2

    # ================================================================
    # 步驟 2：讀取標準 JSONL（使用既有 StandardSchemaAdapter）
    # ================================================================
    if not input_path.is_file():
        print(f"錯誤: 找不到輸入 JSONL 檔案: {input_path}", file=sys.stderr)
        return 1
    if images_dir is not None and not images_dir.is_dir():
        print(f"錯誤: 找不到影像資料夾: {images_dir}", file=sys.stderr)
        return 1

    try:
        batches = _load_batches_with_images_dir(input_path, images_dir, config=config)
    except Exception as exc:
        print(f"錯誤: 載入 JSONL 失敗: {exc}", file=sys.stderr)
        return 1

    total_pictures = sum(len(b.records) for b in batches)

    # ================================================================
    # 步驟 3：依模式計算待處理對象、張數上限檢查與 dry-run 預覽
    # ================================================================
    if mode != "upload":
        if mode == "annotate":
            filtered_batches = _filter_batches(batches, lambda r: bool(r.annotations))
            work_count = sum(len(b.records) for b in filtered_batches)
        elif mode == "heading":
            filtered_batches = _filter_batches(batches, lambda r: r.normalized_heading is not None)
            work_count = sum(len(b.records) for b in filtered_batches)
        else:  # visibility
            filtered_batches = list(batches)
            work_count = len({b.sequence_id for b in filtered_batches})

        if args.dry_run:
            dry_state_store: Optional[PanoUploadStateStore] = None
            dry_registry: Optional[PanoCollectionRegistry] = None
            if cfg.pano.state_dir:
                try:
                    sd = validate_state_dir(cfg.pano.state_dir)
                    dry_state_store = PanoUploadStateStore(sd)
                    dry_registry = PanoCollectionRegistry(sd)
                except Exception:
                    dry_state_store = None
                    dry_registry = None

            if mode in ("annotate", "heading"):
                cap = get_effective_picture_limit(config=config)
                eff_count = (
                    min(work_count, args.limit)
                    if args.limit is not None
                    else min(work_count, cap)
                )
                target_batches = _slice_batches(filtered_batches, eff_count) if eff_count > 0 else []
            else:
                target_batches = filtered_batches

            guard_checks = _evaluate_guards_for_dry_run(
                raw_url=cfg.environment.geovisio_url,
                confirm_target=args.confirm_target,
                title_prefix=title_prefix,
                total_pictures=work_count,
                limit=args.limit,
                concurrency=concurrency,
                state_dir=cfg.pano.state_dir,
                mode=mode,
                batches=target_batches,
                state_store=dry_state_store,
                collection_registry=dry_registry,
                fallback_collection_id=args.collection_id,
                config=config,
            )

            print(
                _render_backfill_dry_run_summary(
                    mode=mode,
                    raw_url=cfg.environment.geovisio_url,
                    title_prefix=title_prefix,
                    concurrency=concurrency,
                    total_input_records=total_pictures,
                    target_batches=target_batches,
                    state_store=dry_state_store,
                    collection_registry=dry_registry,
                    guard_checks=guard_checks,
                    fallback_collection_id=args.collection_id,
                    visible_value=args.visible,
                    confirm_publish=bool(args.confirm_publish),
                    config=config,
                )
            )
            return 0

        if work_count == 0:
            print(f"模式 {mode}: 輸入 JSONL 無符合條件之待處理項目，結束。")
            return 0

        try:
            eff_count = validate_picture_count(work_count, limit=args.limit, config=config)
        except PanoGuardError as exc:
            print(f"護欄中止: {exc}", file=sys.stderr)
            return 2

        target_batches = _slice_batches(filtered_batches, eff_count) if mode in ("annotate", "heading") else filtered_batches
        assert verified_base_url is not None and verified_state_dir is not None

        # 建立 ClientSession 前即完成受保護清單、註冊表與 sequence_id 一致性檢查（fail-closed）
        try:
            pre_state_store = PanoUploadStateStore(verified_state_dir)
            pre_registry = PanoCollectionRegistry(verified_state_dir)
            pred = (
                (lambda r: bool(r.annotations))
                if mode == "annotate"
                else ((lambda r: r.normalized_heading is not None) if mode == "heading" else None)
            )
            verify_backfill_collection_protection(
                mode=mode,
                batches=target_batches,
                state_store=pre_state_store,
                collection_registry=pre_registry,
                fallback_collection_id=args.collection_id,
                record_predicate=pred,
                config=config,
            )
        except PanoGuardError as exc:
            print(f"護欄中止: {exc}", file=sys.stderr)
            return 2

        try:
            res_summary = asyncio.run(
                _run_live_backfill(
                    mode=mode,
                    verified_base_url=verified_base_url,
                    verified_state_dir=verified_state_dir,
                    target_batches=target_batches,
                    images_dir=images_dir,
                    title_prefix=title_prefix,
                    concurrency=concurrency,
                    write_annotations=write_annotations,
                    max_annotations_per_picture=max_annotations_per_picture,
                    fallback_collection_id=args.collection_id,
                    visible_value=args.visible,
                    auth_config=auth_config,
                    config=config,
                )
            )
        except (PanoGuardError, SequenceTitleMismatchError, CollectionOperationError) as exc:
            print(f"護欄中止: {exc}", file=sys.stderr)
            return 2

        if isinstance(res_summary, BackfillAnnotateSummary):
            print(
                f"補寫辨識框完成: 待處理={res_summary.total_targets}, 新寫入={res_summary.annotations_written}, "
                f"已存在略過={res_summary.annotations_skipped_existing}, 失敗={res_summary.failed_pictures}, "
                f"找不到={res_summary.not_found}, keyname不符略過={res_summary.keyname_mismatch}"
            )
            if res_summary.annotations_unwritten:
                items_str = ", ".join(
                    f"{kn}#{','.join(str(i) for i in idxs)}" for kn, idxs in res_summary.annotations_unwritten
                )
                print(f"辨識框未寫入 ({len(res_summary.annotations_unwritten)} 張): [{items_str}]")
            return 0 if res_summary.failed_pictures == 0 else 1

        if isinstance(res_summary, BackfillHeadingSummary):
            print(
                f"後補方位角完成: 待處理={res_summary.total_targets}, 已修正={res_summary.patched}, "
                f"本來就相同={res_summary.unchanged}, 失敗={res_summary.failed}, "
                f"無heading={res_summary.no_heading}, 找不到={res_summary.not_found}, "
                f"keyname不符略過={res_summary.keyname_mismatch}"
            )
            return 0 if res_summary.failed == 0 else 1

        if isinstance(res_summary, BackfillVisibilitySummary):
            vis_str = "true" if res_summary.target_visible else "false"
            print(
                f"序列可見度設定完成 (visible={vis_str}): 成功={res_summary.succeeded}, "
                f"失敗={res_summary.failed}, 找不到={res_summary.not_found}"
            )
            for item in res_summary.items:
                tag = "[OK]" if item.ok else "[FAIL]"
                print(f"  {tag} seq={item.sequence_id} cid={item.collection_id} title={item.expected_title!r}: {item.detail}")
            return 0 if (res_summary.failed == 0 and res_summary.not_found == 0) else 1

        return 0

    if args.dry_run:
        assert images_dir is not None
        dry_state_store: Optional[PanoUploadStateStore] = None
        dry_registry: Optional[PanoCollectionRegistry] = None
        if cfg.pano.state_dir:
            try:
                sd = validate_state_dir(cfg.pano.state_dir)
                dry_state_store = PanoUploadStateStore(sd)
                dry_registry = PanoCollectionRegistry(sd)
            except Exception:
                dry_state_store = None
                dry_registry = None

        pending_batches = _filter_batches(
            batches,
            lambda r: not _is_upload_record_completed(
                r,
                dry_state_store,
                write_annotations=write_annotations,
            ),
        )
        pending_count = sum(len(b.records) for b in pending_batches)
        completed_count = total_pictures - pending_count
        try:
            cap = get_effective_picture_limit(config=config)
        except PanoGuardError:
            cap = HARD_MAX_PICTURES_PER_RUN
        eff_preview_count = (
            min(pending_count, args.limit) if args.limit is not None else min(pending_count, cap)
        )
        sliced_batches = _slice_batches(pending_batches, eff_preview_count) if eff_preview_count > 0 else []
        guard_checks = _evaluate_guards_for_dry_run(
            raw_url=cfg.environment.geovisio_url,
            confirm_target=args.confirm_target,
            title_prefix=title_prefix,
            total_pictures=pending_count,
            limit=args.limit,
            concurrency=concurrency,
            state_dir=cfg.pano.state_dir,
            mode="upload",
            batches=batches,
            state_store=dry_state_store,
            collection_registry=dry_registry,
            config=config,
        )
        selected_records = [rec for b in sliced_batches for rec in b.records]
        preflight_results = (
            asyncio.run(
                preflight_check_images(selected_records, images_dir, config=config)
                if config is not None
                else preflight_check_images(selected_records, images_dir)
            )
            if selected_records
            else {}
        )
        print(
            _render_dry_run_summary(
                raw_url=cfg.environment.geovisio_url,
                title_prefix=title_prefix,
                concurrency=concurrency,
                send_gpano_overrides=send_gpano,
                send_heading_override=send_heading,
                is_blurred=is_blurred,
                write_annotations=write_annotations,
                max_annotations_per_picture=max_annotations_per_picture,
                hide_new_sequences=hide_new_sequences,
                verify_heading_at_end=verify_heading_at_end,
                heading_tolerance_deg=heading_tolerance_deg,
                total_pictures=total_pictures,
                completed_pictures=completed_count,
                pending_pictures=pending_count,
                sliced_batches=sliced_batches,
                images_dir=images_dir,
                guard_checks=guard_checks,
                preflight_results=preflight_results,
                state_store=dry_state_store,
                collection_registry=dry_registry,
                config=config,
            )
        )
        return 0

    # ================================================================
    # 步驟 4：非 dry-run 上傳（先驗受保護序列，再依待處理張數檢核上限與截取）
    # ================================================================
    assert verified_base_url is not None and verified_state_dir is not None and images_dir is not None
    try:
        pre_state_store = PanoUploadStateStore(verified_state_dir)
        pre_registry = PanoCollectionRegistry(verified_state_dir)
        _verify_upload_protected_collections(batches, pre_state_store, pre_registry, config=config)
    except PanoGuardError as exc:
        print(f"護欄中止: {exc}", file=sys.stderr)
        return 2

    pending_batches = _filter_batches(
        batches,
        lambda r: not _is_upload_record_completed(
            r,
            pre_state_store,
            write_annotations=write_annotations,
        ),
    )
    pending_count = sum(len(b.records) for b in pending_batches)
    completed_count = total_pictures - pending_count
    if pending_count == 0:
        print(f"所有照片均已完成（總數={total_pictures}, 狀態檔已完成={completed_count}），無待處理記錄。")
        return 0

    try:
        eff_count = validate_picture_count(pending_count, limit=args.limit, config=config)
    except PanoGuardError as exc:
        print(f"護欄中止: {exc}", file=sys.stderr)
        return 2

    sliced_batches = _slice_batches(pending_batches, eff_count)

    try:
        summary = asyncio.run(
            _run_live_upload(
                verified_base_url=verified_base_url,
                verified_state_dir=verified_state_dir,
                sliced_batches=sliced_batches,
                full_batches=batches,
                images_dir=images_dir,
                title_prefix=title_prefix,
                concurrency=concurrency,
                send_gpano_overrides=send_gpano,
                send_heading_override=send_heading,
                is_blurred=is_blurred,
                write_annotations=write_annotations,
                max_annotations_per_picture=max_annotations_per_picture,
                hide_new_sequences=hide_new_sequences,
                verify_heading_at_end=verify_heading_at_end,
                heading_tolerance_deg=heading_tolerance_deg,
                auth_config=auth_config,
                config=config,
            )
        )
    except PanoGuardError as exc:
        print(f"護欄中止: {exc}", file=sys.stderr)
        return 2
    print(
        f"上傳完成: 成功={summary.uploaded}, 狀態檔跳過={summary.skipped_state + completed_count}, "
        f"HTTP 409 跳過={summary.skipped_409}, 失敗={summary.failed}, "
        f"辨識框已寫入={summary.annotations_written}, 辨識框已存在略過={summary.annotations_skipped_existing}"
    )
    if summary.stopped_reason:
        print(
            f"提前停止: {summary.stopped_reason} | 尚未處理張數={summary.remaining_unprocessed}",
            file=sys.stderr,
        )
    if summary.sequence_visibility:
        print("序列隱藏狀態:")
        for sv in summary.sequence_visibility:
            cid_part = f"collection_id={sv.collection_id}" if sv.collection_id else "collection_id=None"
            print(f"  - [{sv.status}] sequence_id={sv.sequence_id} | {cid_part} | {sv.detail}")
    if summary.heading_verifications:
        print("序列結束方位角唯讀驗證（只報告不 PATCH，不影響結束碼）:")
        for ver in summary.heading_verifications:
            print(
                f"  - sequence_id={ver.sequence_id} | collection_id={ver.collection_id} | "
                f"檢查={ver.total_checked}, 一致={ver.matched}, 不一致={len(ver.mismatched)}, 查詢失敗={len(ver.fetch_failed)}"
            )
            for mm in ver.mismatched:
                print(
                    f"      * [警示] keyname={mm.keyname} | 伺服器={mm.server_azimuth} | "
                    f"我們的值={mm.expected_heading} | {mm.detail}"
                )
            for fkn in ver.fetch_failed:
                print(f"      * [警示] keyname={fkn} | 查詢 view:azimuth 失敗")
    if summary.attributes_unwritten_keynames:
        print(f"屬性未寫入 ({len(summary.attributes_unwritten_keynames)} 張): {summary.attributes_unwritten_keynames}")
    if summary.annotations_unwritten:
        items_str = ", ".join(
            f"{kn}#{','.join(str(i) for i in idxs)}" for kn, idxs in summary.annotations_unwritten
        )
        print(f"辨識框未寫入 ({len(summary.annotations_unwritten)} 張): [{items_str}]")
    if summary.failed_sequences:
        if summary.failed_sequence_collection_ids:
            status_by_seq = {sv.sequence_id: sv.status for sv in summary.sequence_visibility}
            hide_failed_ids = [
                f"{seq}={cid}"
                for seq, cid in summary.failed_sequence_collection_ids.items()
                if status_by_seq.get(seq) == "hide_failed"
            ]
            other_failed_ids = [
                f"{seq}={cid}"
                for seq, cid in summary.failed_sequence_collection_ids.items()
                if status_by_seq.get(seq) != "hide_failed"
            ]
            parts: List[str] = []
            if hide_failed_ids:
                parts.append(f"殘留序列 ID，請手動清理: {', '.join(hide_failed_ids)}")
            if other_failed_ids:
                parts.append(f"受阻序列 ID（未變更可見度，請確認後決定）: {', '.join(other_failed_ids)}")
            print(f"失敗序列: {summary.failed_sequences} ({' | '.join(parts)})", file=sys.stderr)
        else:
            print(f"失敗序列: {summary.failed_sequences}", file=sys.stderr)
    if summary.interrupted:
        return 130
    return 0 if (summary.failed == 0 and not summary.failed_sequences and not summary.stopped_reason) else 1


if __name__ == "__main__":
    sys.exit(main())
