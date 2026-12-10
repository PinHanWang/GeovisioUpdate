"""
360 全景辨識結果轉換模組（第四批 Task 3）

將外部 360 交通標誌偵測結果（`detections.jsonl`）透過 `manifest.csv` 與
`traffic_sign_map.csv` 轉換為 GeoVisio 標準格式 `annotations`，寫入複製後的
`records_annotated.jsonl`（欄位與順序與輸入 `records.jsonl` 完全一致，無偵測
的影格省略 `annotations`），並產出品質檢查報告 `convert_report.md`。

規則摘要：
- 影格對應：`target_frame_index = frame_idx + frame_offset` → `manifest.csv` 的 `frame_index`
  → 以 `embed_metadata.build_keyname(utc_iso, seq)` 對應 `records.jsonl` 的 `keyname`。
- 多邊形保留 `corners_px` 原始 4 角點順序（不轉外接矩形），四捨五入為整數像素並首尾閉合（5 點）。
- `class_id` 查不到或 `corners_px` 缺失或找不到影格比例超過 10% 時，整批中止報錯。
- 寬度超過影像寬度一半（疑似跨全景左右邊緣）的框不寫入、不拆分，僅記錄於報告清單。
- `segments_px` 非空僅記錄於報告，不處理。

用法：
    python -m src.video.convert_detections \\
        --detections H:\\DCIM\\Camera01\\output\\detections.jsonl \\
        --class-map D:\\MyProject\\TwoStageTrafficSignDetection\\configs\\traffic_sign_map.csv \\
        --manifest F:\\pano_prep\\ann_test\\frames\\manifest.csv \\
        --frame-offset 18934 \\
        --records F:\\pano_prep\\ann_test\\pano_out\\records.jsonl \\
        --model-name YoloTraffic-test \\
        --out F:\\pano_prep\\ann_test\\pano_out\\records_annotated.jsonl
"""

from __future__ import annotations

import argparse
from collections import Counter
import csv
from dataclasses import dataclass
import json
import math
from pathlib import Path
import sys
from typing import Any, Dict, List, Optional, Sequence, Tuple

from src.config.settings import Settings
from src.video.embed_metadata import build_keyname
from src.video.telemetry import validate_output_dir

DEFAULT_LABEL_KEY = "detection_label"
UNMATCHED_FRAME_RATIO_LIMIT = 0.10


class DetectionConversionError(ValueError):
    """辨識結果轉換過程中觸發致命條件（應整批中止）之基底例外。"""


class UnknownClassIdError(DetectionConversionError):
    """偵測結果的 `cls` 在對照表中查無對應名稱時拋出。"""


class MissingCornersError(DetectionConversionError):
    """偵測結果缺少有效 `corners_px`（4 個二維座標點）時拋出。"""


class UnmatchedFramesError(DetectionConversionError):
    """對應不到的不重複影格比例超過上限（10%）時拋出。"""


@dataclass(frozen=True)
class ManifestIndexEntry:
    """manifest.csv 單列索引資訊"""

    frame_index: int
    seq: int
    filename: str
    utc_iso: str
    keyname: str


@dataclass(frozen=True)
class CrossEdgeBoxRecord:
    """寬度超過影像寬度一半（疑似跨左右邊緣）而未寫入的偵測框資訊"""

    line_no: int
    frame_idx: int
    target_frame_index: int
    class_id: int
    label_value: str
    confidence: float
    min_x: float
    max_x: float
    width_px: float


@dataclass(frozen=True)
class NonEmptySegmentsRecord:
    """`segments_px` 非空之偵測紀錄（僅回報、不處理）"""

    line_no: int
    frame_idx: int
    class_id: int
    segments_len: int


@dataclass(frozen=True)
class ConvertDetectionsSummary:
    """辨識結果轉換彙總統計"""

    total_detections: int
    matched_detections: int
    written_annotations: int
    skipped_unmatched_detections: int
    total_detection_frames: int
    unmatched_frame_indices: List[int]
    unmatched_target_frame_indices: List[int]
    unmatched_frame_ratio: float
    total_records: int
    annotated_records: int
    class_counts: Dict[str, int]
    class_id_to_name_used: Dict[int, str]
    out_of_bounds_count: int
    cross_edge_boxes: List[CrossEdgeBoxRecord]
    non_empty_segments: List[NonEmptySegmentsRecord]
    img_width: int
    img_height: int
    frame_offset: int
    model_name: str


def load_class_map(class_map_path: Path) -> Dict[int, str]:
    """以 `utf-8-sig` 讀取交通標誌類別對照表（`class_id -> zh_name`）。"""
    if not class_map_path.is_file():
        raise FileNotFoundError(f"找不到類別對照表: {class_map_path}")

    mapping: Dict[int, str] = {}
    with class_map_path.open("r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        if not reader.fieldnames or "class_id" not in reader.fieldnames or "zh_name" not in reader.fieldnames:
            raise ValueError(f"類別對照表缺少必要欄位 class_id / zh_name: {class_map_path}")
        for line_no, row in enumerate(reader, start=2):
            cid_raw = (row.get("class_id") or "").strip()
            zh_raw = (row.get("zh_name") or "").strip()
            if not cid_raw:
                raise ValueError(f"類別對照表第 {line_no} 行 class_id 為空: {class_map_path}")
            if not zh_raw:
                raise ValueError(f"類別對照表第 {line_no} 行 zh_name 為空 (class_id={cid_raw}): {class_map_path}")
            cid = int(cid_raw)
            mapping[cid] = zh_raw

    if not mapping:
        raise ValueError(f"類別對照表沒有任何有效類別: {class_map_path}")
    return mapping


def load_manifest_index(manifest_path: Path) -> Dict[int, ManifestIndexEntry]:
    """
    讀取 `manifest.csv`，建立 `frame_index -> ManifestIndexEntry` 索引。

    `keyname` 直接引用 `embed_metadata.build_keyname(utc_iso, seq)` 產生。
    """
    if not manifest_path.is_file():
        raise FileNotFoundError(f"找不到 manifest.csv: {manifest_path}")

    index: Dict[int, ManifestIndexEntry] = {}
    with manifest_path.open("r", encoding="utf-8", newline="") as f:
        reader = csv.DictReader(f)
        for line_no, row in enumerate(reader, start=2):
            fn = (row.get("filename") or "").strip()
            seq_s = (row.get("seq") or "").strip()
            fi_s = (row.get("frame_index") or "").strip()
            utc_s = (row.get("utc_time") or "").strip()
            if not fn or not seq_s or not fi_s or not utc_s:
                raise ValueError(f"manifest.csv 第 {line_no} 行缺少 filename / seq / frame_index / utc_time")
            seq = int(seq_s)
            frame_index = int(fi_s)
            if frame_index in index:
                raise ValueError(f"manifest.csv 出現重複 frame_index={frame_index}（第 {line_no} 行）")
            keyname = build_keyname(utc_s, seq)
            index[frame_index] = ManifestIndexEntry(
                frame_index=frame_index,
                seq=seq,
                filename=fn,
                utc_iso=utc_s,
                keyname=keyname,
            )

    if not index:
        raise ValueError(f"manifest.csv 沒有任何影格資料: {manifest_path}")
    return index


def load_records_jsonl(records_path: Path) -> List[Dict[str, Any]]:
    """讀取輸入 `records.jsonl` 並保留原本每筆記錄的順序與欄位順序。"""
    if not records_path.is_file():
        raise FileNotFoundError(f"找不到 records.jsonl: {records_path}")

    records: List[Dict[str, Any]] = []
    seen_keynames: set[str] = set()
    with records_path.open("r", encoding="utf-8") as f:
        for line_no, raw_line in enumerate(f, start=1):
            line = raw_line.strip()
            if not line:
                continue
            obj = json.loads(line)
            if not isinstance(obj, dict):
                raise ValueError(f"records.jsonl 第 {line_no} 行不是 JSON 物件")
            kn = obj.get("keyname")
            if not isinstance(kn, str) or not kn.strip():
                raise ValueError(f"records.jsonl 第 {line_no} 行缺少有效 keyname")
            if kn in seen_keynames:
                raise ValueError(f"records.jsonl 第 {line_no} 行出現重複 keyname: {kn}")
            seen_keynames.add(kn)
            records.append(obj)

    if not records:
        raise ValueError(f"records.jsonl 沒有任何記錄: {records_path}")
    return records


def load_detections_jsonl(detections_path: Path) -> List[Tuple[int, Dict[str, Any]]]:
    """讀取 `detections.jsonl`，回傳 `(line_no, record_dict)` 清單。"""
    if not detections_path.is_file():
        raise FileNotFoundError(f"找不到 detections.jsonl: {detections_path}")

    rows: List[Tuple[int, Dict[str, Any]]] = []
    with detections_path.open("r", encoding="utf-8") as f:
        for line_no, raw_line in enumerate(f, start=1):
            line = raw_line.strip()
            if not line:
                continue
            obj = json.loads(line)
            if not isinstance(obj, dict):
                raise ValueError(f"detections.jsonl 第 {line_no} 行不是 JSON 物件")
            rows.append((line_no, obj))
    return rows


def _validate_and_extract_corners(
    det: Dict[str, Any],
    line_no: int,
) -> List[Tuple[float, float]]:
    """驗證並取出 4 個角點座標，缺失或格式不符時拋出 MissingCornersError。"""
    corners = det.get("corners_px")
    if not isinstance(corners, list) or len(corners) != 4:
        raise MissingCornersError(
            f"detections.jsonl 第 {line_no} 行缺少有效的 4 角點 corners_px（實得: {corners!r}）"
        )
    pts: List[Tuple[float, float]] = []
    for idx, pt in enumerate(corners):
        if not isinstance(pt, (list, tuple)) or len(pt) != 2:
            raise MissingCornersError(
                f"detections.jsonl 第 {line_no} 行 corners_px[{idx}] 不是二維座標: {pt!r}"
            )
        try:
            x = float(pt[0])
            y = float(pt[1])
        except (TypeError, ValueError) as exc:
            raise MissingCornersError(
                f"detections.jsonl 第 {line_no} 行 corners_px[{idx}] 包含非數值: {pt!r}"
            ) from exc
        if not (math.isfinite(x) and math.isfinite(y)):
            raise MissingCornersError(
                f"detections.jsonl 第 {line_no} 行 corners_px[{idx}] 包含無效浮點數: {pt!r}"
            )
        pts.append((x, y))
    return pts


def build_polygon_shape_px(corners_xy: Sequence[Tuple[float, float]]) -> Dict[str, Any]:
    """
    將 4 個角點保留原始順序四捨五入為整數像素，並組成首尾閉合（5 點）之 GeoJSON Polygon。
    """
    ring: List[List[int]] = [[int(round(x)), int(round(y))] for x, y in corners_xy]
    ring.append([ring[0][0], ring[0][1]])
    return {
        "type": "Polygon",
        "coordinates": [ring],
    }


def convert_detections(
    detections: Sequence[Tuple[int, Dict[str, Any]]],
    class_map: Dict[int, str],
    manifest_index: Dict[int, ManifestIndexEntry],
    records: Sequence[Dict[str, Any]],
    frame_offset: int,
    model_name: str,
    img_width: Optional[int] = None,
    img_height: Optional[int] = None,
    unmatched_ratio_limit: float = UNMATCHED_FRAME_RATIO_LIMIT,
) -> Tuple[List[Dict[str, Any]], ConvertDetectionsSummary]:
    """
    將偵測結果轉換並掛載到對應的標準記錄上（純記憶體運算，不讀寫檔案）。

    - 保留輸入 `records` 的順序、所有既有欄位與欄位順序，不刪除任何記錄。
    - 沒有偵測（或全被跨邊緣剔除）的影格省略 `annotations` 欄位。
    - 觸發停止條件（查無類別、`corners_px` 缺失、找不到影格比例 > 10%）立即拋出例外。
    """
    clean_model = (model_name or "").strip()
    if not clean_model:
        raise ValueError("--model-name 不可為空字串")

    width = img_width if img_width is not None else Settings.VIDEO_PREP_EXPECTED_WIDTH
    height = img_height if img_height is not None else Settings.VIDEO_PREP_EXPECTED_HEIGHT
    half_width = width / 2.0

    record_keynames = {str(r["keyname"]) for r in records}
    annotations_by_keyname: Dict[str, List[Dict[str, Any]]] = {}

    all_det_frames: set[int] = set()
    unmatched_frames: set[int] = set()
    unmatched_target_frames: set[int] = set()

    matched_detections = 0
    written_annotations = 0
    skipped_unmatched_detections = 0
    out_of_bounds_count = 0
    class_counter: Counter[str] = Counter()
    class_id_to_name_used: Dict[int, str] = {}
    cross_edge_boxes: List[CrossEdgeBoxRecord] = []
    non_empty_segments: List[NonEmptySegmentsRecord] = []

    for line_no, det in detections:
        if "frame_idx" not in det or det["frame_idx"] is None:
            raise DetectionConversionError(f"detections.jsonl 第 {line_no} 行缺少 frame_idx")
        frame_idx = int(det["frame_idx"])
        target_frame_index = frame_idx + frame_offset
        all_det_frames.add(frame_idx)

        # 類別對照檢查：查不到立即整批中止，絕不略過或猜名稱
        if "cls" not in det or det["cls"] is None:
            raise UnknownClassIdError(f"detections.jsonl 第 {line_no} 行缺少 cls 欄位")
        class_id = int(det["cls"])
        if class_id not in class_map:
            raise UnknownClassIdError(
                f"detections.jsonl 第 {line_no} 行的 class_id={class_id} 在類別對照表中查無對應名稱，整批中止"
            )
        zh_name = class_map[class_id]

        # 角點檢查：缺失或格式不符立即整批中止
        corners_xy = _validate_and_extract_corners(det, line_no)

        # 信心度檢查
        if "conf" not in det or det["conf"] is None:
            raise DetectionConversionError(f"detections.jsonl 第 {line_no} 行缺少 conf 欄位")
        conf = float(det["conf"])
        if not math.isfinite(conf):
            raise DetectionConversionError(f"detections.jsonl 第 {line_no} 行 conf 非有限數值: {det['conf']!r}")

        # segments_px 非空只回報、不處理
        seg = det.get("segments_px")
        if seg:
            seg_len = len(seg) if isinstance(seg, (list, tuple, dict, str)) else 1
            non_empty_segments.append(
                NonEmptySegmentsRecord(
                    line_no=line_no,
                    frame_idx=frame_idx,
                    class_id=class_id,
                    segments_len=seg_len,
                )
            )

        # 影格對應：manifest -> keyname -> records
        manifest_entry = manifest_index.get(target_frame_index)
        if manifest_entry is None or manifest_entry.keyname not in record_keynames:
            skipped_unmatched_detections += 1
            unmatched_frames.add(frame_idx)
            unmatched_target_frames.add(target_frame_index)
            continue

        matched_detections += 1
        class_counter[zh_name] += 1
        class_id_to_name_used[class_id] = zh_name

        # 檢查是否超出 [0, width] x [0, height]
        if any(x < 0.0 or x > float(width) or y < 0.0 or y > float(height) for x, y in corners_xy):
            out_of_bounds_count += 1

        # 檢查寬度是否超過影像一半（疑似跨越左右邊緣）：只回報、不寫入、不拆分
        xs = [x for x, _y in corners_xy]
        min_x = min(xs)
        max_x = max(xs)
        box_width = max_x - min_x
        if box_width > half_width:
            cross_edge_boxes.append(
                CrossEdgeBoxRecord(
                    line_no=line_no,
                    frame_idx=frame_idx,
                    target_frame_index=target_frame_index,
                    class_id=class_id,
                    label_value=zh_name,
                    confidence=conf,
                    min_x=min_x,
                    max_x=max_x,
                    width_px=box_width,
                )
            )
            continue

        shape_px = build_polygon_shape_px(corners_xy)
        annotation_dict: Dict[str, Any] = {
            "shape_px": shape_px,
            "label_key": DEFAULT_LABEL_KEY,
            "label_value": zh_name,
            "confidence": conf,
            "model_name": clean_model,
        }
        annotations_by_keyname.setdefault(manifest_entry.keyname, []).append(annotation_dict)
        written_annotations += 1

    # 停止條件：對應不到的影格比例超過 10%
    total_det_frames = len(all_det_frames)
    unmatched_ratio = (len(unmatched_frames) / total_det_frames) if total_det_frames > 0 else 0.0
    if unmatched_ratio > unmatched_ratio_limit:
        sorted_missing = sorted(unmatched_frames)
        raise UnmatchedFramesError(
            f"找不到對應影格的比例過高：{len(unmatched_frames)}/{total_det_frames} "
            f"({unmatched_ratio * 100:.2f}% > {unmatched_ratio_limit * 100:.0f}%)，"
            f"缺失 frame_idx: {sorted_missing[:15]}"
        )

    # 組裝輸出記錄：完全保留原本順序與欄位順序，無偵測影格省略 annotations
    output_records: List[Dict[str, Any]] = []
    annotated_records = 0
    for orig in records:
        rec_out = dict(orig)
        kn = str(rec_out["keyname"])
        anns = annotations_by_keyname.get(kn)
        if anns:
            rec_out["annotations"] = anns
            annotated_records += 1
        else:
            rec_out.pop("annotations", None)
        output_records.append(rec_out)

    summary = ConvertDetectionsSummary(
        total_detections=len(detections),
        matched_detections=matched_detections,
        written_annotations=written_annotations,
        skipped_unmatched_detections=skipped_unmatched_detections,
        total_detection_frames=total_det_frames,
        unmatched_frame_indices=sorted(unmatched_frames),
        unmatched_target_frame_indices=sorted(unmatched_target_frames),
        unmatched_frame_ratio=unmatched_ratio,
        total_records=len(output_records),
        annotated_records=annotated_records,
        class_counts=dict(class_counter.most_common()),
        class_id_to_name_used=dict(sorted(class_id_to_name_used.items())),
        out_of_bounds_count=out_of_bounds_count,
        cross_edge_boxes=cross_edge_boxes,
        non_empty_segments=non_empty_segments,
        img_width=width,
        img_height=height,
        frame_offset=frame_offset,
        model_name=clean_model,
    )
    return output_records, summary


def render_convert_report_md(
    summary: ConvertDetectionsSummary,
    detections_path: Path,
    class_map_path: Path,
    manifest_path: Path,
    records_path: Path,
    out_path: Path,
) -> str:
    """產生 `convert_report.md` 品質檢查報告。"""
    lines: List[str] = [
        "# 360 辨識結果轉換報告（convert_detections）",
        "",
        "## 輸入與參數",
        "",
        f"- 偵測結果檔：`{detections_path}`",
        f"- 類別對照表：`{class_map_path}`",
        f"- 抽幀清單：`{manifest_path}`",
        f"- 輸入標準記錄：`{records_path}`",
        f"- 輸出標準記錄：`{out_path}`",
        f"- 影格位移 `frame_offset`：`{summary.frame_offset}`",
        f"- 模型名稱 `model_name`：`{summary.model_name}`",
        f"- 預期影像尺寸：`{summary.img_width}×{summary.img_height}`（跨邊緣寬度閾值 `> {summary.img_width / 2:.1f}` px）",
        "",
        "## 轉換與品質檢查摘要",
        "",
        "| 項目 | 數值 |",
        "|---|---|",
        f"| 偵測總數 | {summary.total_detections} |",
        f"| 成功對應影格的偵測數 | {summary.matched_detections} |",
        f"| 實際寫入的辨識框數 | {summary.written_annotations} |",
        f"| 因找不到影格而跳過的偵測數 | {summary.skipped_unmatched_detections} |",
        f"| 偵測不重複影格數 / 找不到影格數（比例） | {summary.total_detection_frames} / {len(summary.unmatched_frame_indices)}（{summary.unmatched_frame_ratio * 100:.2f}%） |",
        f"| 輸出記錄總數 / 含辨識框的記錄數 | {summary.total_records} / {summary.annotated_records} |",
        f"| 框座標超出 `[0,{summary.img_width}]×[0,{summary.img_height}]` 的數量 | {summary.out_of_bounds_count} |",
        f"| 寬度超過影像一半（跨邊緣、未寫入）的框數量 | {len(summary.cross_edge_boxes)} |",
        f"| `segments_px` 非空的數量（只回報、不處理） | {len(summary.non_empty_segments)} |",
        "",
    ]

    lines.append("## 因找不到影格而跳過的影格編號")
    lines.append("")
    if summary.unmatched_frame_indices:
        pairs = [
            f"`frame_idx={fi}` → `target={fi + summary.frame_offset}`"
            for fi in summary.unmatched_frame_indices
        ]
        lines.append("- " + "、".join(pairs))
    else:
        lines.append("- 無（所有偵測影格皆成功對應）")
    lines.append("")

    lines.append("## 各類別數量（成功對應之偵測）")
    lines.append("")
    if summary.class_counts:
        lines.append("| 類別名稱（zh_name） | 數量 |")
        lines.append("|---|---|")
        for name, cnt in summary.class_counts.items():
            lines.append(f"| {name} | {cnt} |")
    else:
        lines.append("- 無成功對應之類別")
    lines.append("")

    lines.append("## 寬度超過影像一半的跨邊緣框清單（未寫入、未拆分）")
    lines.append("")
    if summary.cross_edge_boxes:
        lines.append("| 偵測行號 | frame_idx | target_frame_index | 類別 | conf | min_x | max_x | 寬度 (px) |")
        lines.append("|---|---|---|---|---|---|---|---|")
        for b in summary.cross_edge_boxes:
            lines.append(
                f"| {b.line_no} | {b.frame_idx} | {b.target_frame_index} | "
                f"{b.label_value} (cls={b.class_id}) | {b.confidence:.4f} | "
                f"{b.min_x:.1f} | {b.max_x:.1f} | {b.width_px:.1f} |"
            )
    else:
        lines.append("- 無")
    lines.append("")

    lines.append("## `segments_px` 非空清單（僅回報、未處理）")
    lines.append("")
    if summary.non_empty_segments:
        lines.append("| 偵測行號 | frame_idx | class_id | segments_px 長度 |")
        lines.append("|---|---|---|---|")
        for s in summary.non_empty_segments:
            lines.append(f"| {s.line_no} | {s.frame_idx} | {s.class_id} | {s.segments_len} |")
    else:
        lines.append("- 無")
    lines.append("")

    return "\n".join(lines)


def run_convert_detections_pipeline(
    detections_path: Path,
    class_map_path: Path,
    manifest_path: Path,
    records_path: Path,
    out_path: Path,
    frame_offset: int,
    model_name: str,
    report_path: Optional[Path] = None,
    img_width: Optional[int] = None,
    img_height: Optional[int] = None,
) -> Dict[str, Any]:
    """執行完整辨識結果轉換流程，輸出 `records_annotated.jsonl` 與 `convert_report.md`。"""
    safe_out_dir = validate_output_dir(out_path.parent)
    safe_out_file = safe_out_dir / out_path.name
    actual_report = report_path if report_path is not None else (safe_out_dir / "convert_report.md")
    safe_report_dir = validate_output_dir(actual_report.parent)
    safe_report_file = safe_report_dir / actual_report.name

    class_map = load_class_map(class_map_path)
    manifest_index = load_manifest_index(manifest_path)
    records = load_records_jsonl(records_path)
    detections = load_detections_jsonl(detections_path)

    output_records, summary = convert_detections(
        detections=detections,
        class_map=class_map,
        manifest_index=manifest_index,
        records=records,
        frame_offset=frame_offset,
        model_name=model_name,
        img_width=img_width,
        img_height=img_height,
    )

    safe_out_dir.mkdir(parents=True, exist_ok=True)
    safe_report_dir.mkdir(parents=True, exist_ok=True)

    with safe_out_file.open("w", encoding="utf-8", newline="\n") as f:
        for rec in output_records:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")

    report_md = render_convert_report_md(
        summary=summary,
        detections_path=detections_path,
        class_map_path=class_map_path,
        manifest_path=manifest_path,
        records_path=records_path,
        out_path=safe_out_file,
    )
    safe_report_file.write_text(report_md, encoding="utf-8")

    return {
        "out_file": safe_out_file,
        "report_file": safe_report_file,
        "report_md": report_md,
        "summary": summary,
        "output_records": output_records,
    }


def parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="將 360 偵測結果 detections.jsonl 轉換為 GeoVisio 標準格式 annotations 並寫入 JSONL"
    )
    parser.add_argument("--detections", required=True, help="辨識結果 detections.jsonl 路徑（唯讀）")
    parser.add_argument("--class-map", required=True, help="交通標誌類別對照表 traffic_sign_map.csv 路徑（唯讀）")
    parser.add_argument("--manifest", required=True, help="抽幀清單 manifest.csv 路徑")
    parser.add_argument(
        "--frame-offset",
        type=int,
        default=0,
        help="新舊 mp4 影格編號位移量（新影格編號 = frame_idx + frame_offset，預設 0）",
    )
    parser.add_argument("--records", required=True, help="第二批 embed_metadata 產出的 records.jsonl 路徑")
    parser.add_argument("--model-name", required=True, help="辨識模型名稱（必填，寫入 annotations.model_name）")
    parser.add_argument(
        "--out",
        required=True,
        help="輸出 records_annotated.jsonl 路徑（不得位於 repo 內或 D 槽）",
    )
    parser.add_argument(
        "--report",
        default=None,
        help="convert_report.md 輸出路徑（預設為 --out 同資料夾下的 convert_report.md）",
    )
    return parser.parse_args(argv)


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = parse_args(argv)
    try:
        res = run_convert_detections_pipeline(
            detections_path=Path(args.detections),
            class_map_path=Path(args.class_map),
            manifest_path=Path(args.manifest),
            records_path=Path(args.records),
            out_path=Path(args.out),
            frame_offset=args.frame_offset,
            model_name=args.model_name,
            report_path=Path(args.report) if args.report else None,
        )
    except DetectionConversionError as exc:
        print(f"錯誤: {exc}", file=sys.stderr)
        return 2
    except Exception as exc:
        print(f"錯誤: {exc}", file=sys.stderr)
        return 1

    s: ConvertDetectionsSummary = res["summary"]
    print(
        f"完成！偵測 {s.total_detections} 筆，成功對應 {s.matched_detections} 筆，"
        f"寫入 {s.written_annotations} 個辨識框（跨邊緣未寫入 {len(s.cross_edge_boxes)} 個，"
        f"跳過未對應 {s.skipped_unmatched_detections} 筆，segments_px 非空 {len(s.non_empty_segments)} 筆）"
    )
    print(f"  輸出 JSONL: {res['out_file']}")
    print(f"  品質報告: {res['report_file']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
