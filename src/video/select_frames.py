"""
360 全景影格靜止過濾與選取模組（第四批 Task 2）

依 `track.csv` 與 `start_time.json` 產出候選影格時間，引用 `src/video/geo_align.py`
的公開內插函式取得每個候選影格的 GPS 位置，以大圓距離跳過「與上一張保留影格移動不到
`min_move_m`（預設 2.0 公尺）」的靜止影格，輸出：
- 影格編號檔（可直接餵給 `python -m src.video.extract --frame-numbers-file`）
- `select_report.md`（候選／保留／跳過張數與比例、相鄰保留距離統計、最長連續跳過秒數）

本模組不執行抽幀，也不改動 `geo_align.py`；軌跡範圍外的候選影格一律中止報錯，絕不外插。

用法：
    python -m src.video.select_frames \\
        --track F:\\pano_prep\\track.csv \\
        --start-json F:\\pano_prep\\start_time.json \\
        --interval-sec 1.0 \\
        --out F:\\pano_prep\\ann_test\\frame_numbers_moving.txt \\
        [--max-seconds N]
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import datetime
from pathlib import Path
import statistics
import sys
from typing import Any, Dict, List, Optional, Sequence

from src.config.settings import Settings
from src.video.extract import compute_frame_index, compute_frame_utc, load_frame_numbers_file, load_start_time
from src.video.geo_align import (
    OutOfTrackRangeError,
    TrackSample,
    interpolate_track_at,
    load_track_csv,
)
from src.video.telemetry import format_utc_ms, haversine_m, validate_output_dir


@dataclass(frozen=True)
class CandidateFrame:
    """單一候選影格之編號、時間與內插位置"""

    k: int
    frame_index: int
    offset_sec: float
    utc_dt: datetime.datetime
    utc_iso: str
    lat: float
    lon: float


@dataclass(frozen=True)
class SkipRun:
    """一段連續被跳過的靜止區間"""

    count: int
    duration_sec: float
    prev_kept_frame_index: int
    prev_kept_utc_iso: str
    last_skipped_frame_index: int
    last_skipped_utc_iso: str


@dataclass(frozen=True)
class SelectFramesResult:
    """靜止影格篩選結果與統計"""

    candidates: List[CandidateFrame]
    kept: List[CandidateFrame]
    skipped_count: int
    skip_ratio: float
    kept_distances_m: List[float]
    distance_min_m: Optional[float]
    distance_median_m: Optional[float]
    distance_max_m: Optional[float]
    longest_skip_run: Optional[SkipRun]
    interval_sec: float
    min_move_m: float
    max_seconds: Optional[float]
    track_start_iso: str
    track_end_iso: str
    mandatory_count: int = 0
    dropped_near_mandatory_count: int = 0
    mandatory_exclusion_sec: float = 0.0
    has_mandatory_frames: bool = False


def select_moving_frames(
    track: Sequence[TrackSample],
    start_dt: datetime.datetime,
    interval_sec: Optional[float] = None,
    min_move_m: Optional[float] = None,
    max_seconds: Optional[float] = None,
    frame_rate_num: Optional[int] = None,
    frame_rate_den: Optional[int] = None,
    mandatory_frames: Optional[Sequence[int]] = None,
    mandatory_exclusion_sec: Optional[float] = None,
) -> SelectFramesResult:
    """
    以 `interval_sec` 產生候選影格並跳過與上一張保留影格距離小於 `min_move_m` 的靜止影格。

    - 不帶 `mandatory_frames` 時行為與輸出與舊版完全相同：第一張候選影格（k=0）一律保留。
    - 帶 `mandatory_frames` 時（Task 5）：
      1. 必留影格一律保留（不受 `min_move_m` 約束）；
      2. 一般候選影格若與任一必留影格的時間差嚴格小於 `mandatory_exclusion_sec`（預設 0.5 秒）即丟棄；
      3. 其餘一般影格依「距離前一張實際保留影格（含必留）不足 `min_move_m` 就跳過」規則篩選；
      4. 輸出依 `frame_index` 嚴格遞增排序且無重複。
    - 任一候選或必留影格落在軌跡時間範圍外時，由 `interpolate_track_at` 拋出 `OutOfTrackRangeError` 立即中止。
    """
    if len(track) < 2:
        raise ValueError(f"軌跡點數不足，至少需要 2 點（目前 {len(track)} 點）")

    iv = interval_sec if interval_sec is not None else Settings.VIDEO_PREP_EXTRACT_INTERVAL_SEC
    if iv <= 0:
        raise ValueError(f"interval_sec 必須為正數，目前為: {iv}")

    threshold_m = min_move_m if min_move_m is not None else Settings.VIDEO_PREP_MIN_MOVE_M
    if threshold_m < 0:
        raise ValueError(f"min_move_m 不可為負數，目前為: {threshold_m}")

    if max_seconds is not None and max_seconds < 0:
        raise ValueError(f"max_seconds 不可為負數，目前為: {max_seconds}")

    fps_num = frame_rate_num if frame_rate_num is not None else Settings.VIDEO_PREP_FRAME_RATE_NUM
    fps_den = frame_rate_den if frame_rate_den is not None else Settings.VIDEO_PREP_FRAME_RATE_DEN

    track_ts: List[float] = [sample.ts for sample in track]
    track_end_ts = track_ts[-1]

    candidates: List[CandidateFrame] = []
    k = 0
    while True:
        if max_seconds is not None and k > 0 and (k * iv) > (max_seconds + 1e-9):
            break

        frame_index = compute_frame_index(k, interval_sec=iv, frame_rate_num=fps_num, frame_rate_den=fps_den)
        frame_dt, offset_sec = compute_frame_utc(
            start_dt, frame_index, frame_rate_num=fps_num, frame_rate_den=fps_den
        )
        frame_ts = frame_dt.timestamp()

        if max_seconds is None and k > 0 and frame_ts > track_end_ts:
            break

        # 嚴格透過 geo_align.interpolate_track_at 內插，範圍外立即拋 OutOfTrackRangeError（絕不外插）
        lat, lon, _alt, _spd, _hdg = interpolate_track_at(track, track_ts, frame_ts)
        candidates.append(
            CandidateFrame(
                k=k,
                frame_index=frame_index,
                offset_sec=offset_sec,
                utc_dt=frame_dt,
                utc_iso=format_utc_ms(frame_dt),
                lat=lat,
                lon=lon,
            )
        )
        k += 1

    if mandatory_frames is None:
        # 從第一張開始篩選；第一張一律保留（與舊版完全相同）
        kept: List[CandidateFrame] = [candidates[0]]
        kept_distances_m: List[float] = []
        skip_runs: List[SkipRun] = []

        last_kept = candidates[0]
        current_skip_count = 0
        current_last_skipped: Optional[CandidateFrame] = None

        for cand in candidates[1:]:
            dist_m = haversine_m(last_kept.lat, last_kept.lon, cand.lat, cand.lon)
            if dist_m >= threshold_m:
                if current_skip_count > 0 and current_last_skipped is not None:
                    skip_runs.append(
                        SkipRun(
                            count=current_skip_count,
                            duration_sec=current_last_skipped.offset_sec - last_kept.offset_sec,
                            prev_kept_frame_index=last_kept.frame_index,
                            prev_kept_utc_iso=last_kept.utc_iso,
                            last_skipped_frame_index=current_last_skipped.frame_index,
                            last_skipped_utc_iso=current_last_skipped.utc_iso,
                        )
                    )
                    current_skip_count = 0
                    current_last_skipped = None

                kept.append(cand)
                kept_distances_m.append(dist_m)
                last_kept = cand
            else:
                current_skip_count += 1
                current_last_skipped = cand

        # 尾端若仍有未結算的連續跳過區間，一併納入統計
        if current_skip_count > 0 and current_last_skipped is not None:
            skip_runs.append(
                SkipRun(
                    count=current_skip_count,
                    duration_sec=current_last_skipped.offset_sec - last_kept.offset_sec,
                    prev_kept_frame_index=last_kept.frame_index,
                    prev_kept_utc_iso=last_kept.utc_iso,
                    last_skipped_frame_index=current_last_skipped.frame_index,
                    last_skipped_utc_iso=current_last_skipped.utc_iso,
                )
            )

        skipped_count = len(candidates) - len(kept)
        skip_ratio = skipped_count / len(candidates) if candidates else 0.0
        longest_skip = max(skip_runs, key=lambda r: (r.duration_sec, r.count)) if skip_runs else None

        return SelectFramesResult(
            candidates=candidates,
            kept=kept,
            skipped_count=skipped_count,
            skip_ratio=skip_ratio,
            kept_distances_m=kept_distances_m,
            distance_min_m=min(kept_distances_m) if kept_distances_m else None,
            distance_median_m=statistics.median(kept_distances_m) if kept_distances_m else None,
            distance_max_m=max(kept_distances_m) if kept_distances_m else None,
            longest_skip_run=longest_skip,
            interval_sec=iv,
            min_move_m=threshold_m,
            max_seconds=max_seconds,
            track_start_iso=format_utc_ms(track[0].utc_dt),
            track_end_iso=format_utc_ms(track[-1].utc_dt),
        )

    # Task 5：含必留影格之篩選路徑
    excl_sec = (
        mandatory_exclusion_sec
        if mandatory_exclusion_sec is not None
        else Settings.VIDEO_PREP_MANDATORY_EXCLUSION_SEC
    )
    if excl_sec < 0:
        raise ValueError(f"mandatory_exclusion_sec 不可為負數，目前為: {excl_sec}")

    mandatory_unique: List[int] = sorted(set(int(n) for n in mandatory_frames))
    mandatory_items: List[CandidateFrame] = []
    for m_idx in mandatory_unique:
        if m_idx < 0:
            raise ValueError(f"必留影格編號不可為負數: {m_idx}")
        m_dt, m_offset_sec = compute_frame_utc(
            start_dt, m_idx, frame_rate_num=fps_num, frame_rate_den=fps_den
        )
        m_lat, m_lon, _alt, _spd, _hdg = interpolate_track_at(track, track_ts, m_dt.timestamp())
        mandatory_items.append(
            CandidateFrame(
                k=-1,
                frame_index=m_idx,
                offset_sec=m_offset_sec,
                utc_dt=m_dt,
                utc_iso=format_utc_ms(m_dt),
                lat=m_lat,
                lon=m_lon,
            )
        )

    mandatory_set = set(mandatory_unique)
    mandatory_offsets = [m.offset_sec for m in mandatory_items]

    surviving_regular: List[CandidateFrame] = []
    dropped_near_mandatory_count = 0
    for cand in candidates:
        if cand.frame_index in mandatory_set:
            continue
        if any(abs(cand.offset_sec - m_off) < excl_sec for m_off in mandatory_offsets):
            dropped_near_mandatory_count += 1
            continue
        surviving_regular.append(cand)

    merged: List[tuple[CandidateFrame, bool]] = (
        [(item, True) for item in mandatory_items]
        + [(item, False) for item in surviving_regular]
    )
    merged.sort(key=lambda pair: pair[0].frame_index)

    kept = []
    kept_distances_m = []
    skip_runs = []
    last_kept_opt: Optional[CandidateFrame] = None
    current_skip_count = 0
    current_last_skipped = None
    motion_skipped_count = 0

    for item, is_mandatory in merged:
        if is_mandatory:
            if last_kept_opt is not None:
                if current_skip_count > 0 and current_last_skipped is not None:
                    skip_runs.append(
                        SkipRun(
                            count=current_skip_count,
                            duration_sec=current_last_skipped.offset_sec - last_kept_opt.offset_sec,
                            prev_kept_frame_index=last_kept_opt.frame_index,
                            prev_kept_utc_iso=last_kept_opt.utc_iso,
                            last_skipped_frame_index=current_last_skipped.frame_index,
                            last_skipped_utc_iso=current_last_skipped.utc_iso,
                        )
                    )
                    current_skip_count = 0
                    current_last_skipped = None
                kept_distances_m.append(haversine_m(last_kept_opt.lat, last_kept_opt.lon, item.lat, item.lon))
            kept.append(item)
            last_kept_opt = item
        else:
            if last_kept_opt is None:
                kept.append(item)
                last_kept_opt = item
            else:
                dist_m = haversine_m(last_kept_opt.lat, last_kept_opt.lon, item.lat, item.lon)
                if dist_m >= threshold_m:
                    if current_skip_count > 0 and current_last_skipped is not None:
                        skip_runs.append(
                            SkipRun(
                                count=current_skip_count,
                                duration_sec=current_last_skipped.offset_sec - last_kept_opt.offset_sec,
                                prev_kept_frame_index=last_kept_opt.frame_index,
                                prev_kept_utc_iso=last_kept_opt.utc_iso,
                                last_skipped_frame_index=current_last_skipped.frame_index,
                                last_skipped_utc_iso=current_last_skipped.utc_iso,
                            )
                        )
                        current_skip_count = 0
                        current_last_skipped = None
                    kept.append(item)
                    kept_distances_m.append(dist_m)
                    last_kept_opt = item
                else:
                    current_skip_count += 1
                    current_last_skipped = item
                    motion_skipped_count += 1

    if current_skip_count > 0 and current_last_skipped is not None and last_kept_opt is not None:
        skip_runs.append(
            SkipRun(
                count=current_skip_count,
                duration_sec=current_last_skipped.offset_sec - last_kept_opt.offset_sec,
                prev_kept_frame_index=last_kept_opt.frame_index,
                prev_kept_utc_iso=last_kept_opt.utc_iso,
                last_skipped_frame_index=current_last_skipped.frame_index,
                last_skipped_utc_iso=current_last_skipped.utc_iso,
            )
        )

    skip_ratio = motion_skipped_count / len(candidates) if candidates else 0.0
    longest_skip = max(skip_runs, key=lambda r: (r.duration_sec, r.count)) if skip_runs else None

    return SelectFramesResult(
        candidates=candidates,
        kept=kept,
        skipped_count=motion_skipped_count,
        skip_ratio=skip_ratio,
        kept_distances_m=kept_distances_m,
        distance_min_m=min(kept_distances_m) if kept_distances_m else None,
        distance_median_m=statistics.median(kept_distances_m) if kept_distances_m else None,
        distance_max_m=max(kept_distances_m) if kept_distances_m else None,
        longest_skip_run=longest_skip,
        interval_sec=iv,
        min_move_m=threshold_m,
        max_seconds=max_seconds,
        track_start_iso=format_utc_ms(track[0].utc_dt),
        track_end_iso=format_utc_ms(track[-1].utc_dt),
        mandatory_count=len(mandatory_items),
        dropped_near_mandatory_count=dropped_near_mandatory_count,
        mandatory_exclusion_sec=excl_sec,
        has_mandatory_frames=True,
    )


def write_frame_numbers_file(
    out_path: Path,
    result: SelectFramesResult,
    track_path: Path,
    start_json_path: Path,
) -> None:
    """輸出影格編號檔（可直接餵給 `src.video.extract --frame-numbers-file`）。"""
    summary_header = (
        f"# interval_sec={result.interval_sec} min_move_m={result.min_move_m} "
        f"candidates={len(result.candidates)} kept={len(result.kept)} skipped={result.skipped_count}"
    )
    if result.has_mandatory_frames:
        summary_header += (
            f" mandatory={result.mandatory_count} "
            f"dropped_near_mandatory={result.dropped_near_mandatory_count} "
            f"mandatory_exclusion_sec={result.mandatory_exclusion_sec}"
        )
    lines: List[str] = [
        f"# source_track: {track_path}",
        f"# source_start_json: {start_json_path}",
        summary_header,
    ]
    lines.extend(str(item.frame_index) for item in result.kept)
    out_path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def render_select_report_md(
    result: SelectFramesResult,
    track_path: Path,
    start_json_path: Path,
    out_path: Path,
    start_iso: str,
    start_source: str,
    mandatory_frames_path: Optional[Path] = None,
) -> str:
    """產生 `select_report.md` Markdown 報告文字。"""
    total = len(result.candidates)
    kept_n = len(result.kept)
    skipped_n = result.skipped_count
    skip_pct = result.skip_ratio * 100.0

    def _fmt_m(val: Optional[float]) -> str:
        return f"{val:.3f} m" if val is not None else "N/A（保留張數不足 2 張）"

    if result.longest_skip_run is not None:
        lr = result.longest_skip_run
        longest_skip_str = (
            f"{lr.duration_sec:.3f} 秒（連續跳過 {lr.count} 張；"
            f"自保留影格 {lr.prev_kept_frame_index} [{lr.prev_kept_utc_iso}] "
            f"至跳過末影格 {lr.last_skipped_frame_index} [{lr.last_skipped_utc_iso}]）"
        )
    else:
        longest_skip_str = "0.000 秒（無跳過影格）"

    max_sec_label = f"{result.max_seconds} 秒" if result.max_seconds is not None else "未限制（軌跡涵蓋之影片全長）"

    lines = [
        "# 360 靜止影格篩選報告（select_frames）",
        "",
        "## 輸入與參數",
        "",
        f"- 軌跡檔：`{track_path}`（範圍 `{result.track_start_iso}` ～ `{result.track_end_iso}`）",
        f"- 起點檔：`{start_json_path}`（`{start_iso}`，來源 `{start_source}`，未校正）",
        f"- 輸出影格編號檔：`{out_path}`",
        f"- 候選間隔 `interval_sec`：`{result.interval_sec}` 秒",
        f"- 最小移動距離 `min_move_m`：`{result.min_move_m}` 公尺",
        f"- 上限 `max_seconds`：{max_sec_label}",
    ]
    if result.has_mandatory_frames:
        if mandatory_frames_path is not None:
            lines.append(f"- 必留影格檔：`{mandatory_frames_path}`")
        lines.append(f"- 必留影格排除視窗 `mandatory_exclusion_sec`：`{result.mandatory_exclusion_sec}` 秒")
    lines.extend(
        [
            (
                f"- 候選影格範圍：`frame_index` {result.candidates[0].frame_index} "
                f"({result.candidates[0].utc_iso}) ～ {result.candidates[-1].frame_index} "
                f"({result.candidates[-1].utc_iso})"
            ),
            "",
            "## 篩選統計摘要",
            "",
            "| 項目 | 數值 |",
            "|---|---|",
            f"| 候選張數 | {total} |",
            f"| 保留張數 | {kept_n} |",
            f"| 跳過張數 | {skipped_n} |",
            f"| 跳過比例 | {skip_pct:.2f}% |",
        ]
    )
    if result.has_mandatory_frames:
        lines.extend(
            [
                f"| 必留張數 | {result.mandatory_count} |",
                f"| 因靠近必留影格而丟棄的張數 | {result.dropped_near_mandatory_count} |",
            ]
        )
    lines.extend(
        [
            f"| 保留影格相鄰距離 — 最小 | {_fmt_m(result.distance_min_m)} |",
            f"| 保留影格相鄰距離 — 中位 | {_fmt_m(result.distance_median_m)} |",
            f"| 保留影格相鄰距離 — 最大 | {_fmt_m(result.distance_max_m)} |",
            f"| 連續跳過最長秒數 | {longest_skip_str} |",
            "",
        ]
    )
    return "\n".join(lines)


def run_select_frames_pipeline(
    track_path: Path,
    start_json_path: Path,
    out_path: Path,
    interval_sec: Optional[float] = None,
    min_move_m: Optional[float] = None,
    max_seconds: Optional[float] = None,
    report_path: Optional[Path] = None,
    mandatory_frames_file: Optional[Path] = None,
    mandatory_exclusion_sec: Optional[float] = None,
) -> Dict[str, Any]:
    """執行完整靜止影格篩選流程並寫出影格編號檔與 `select_report.md`。"""
    safe_out_dir = validate_output_dir(out_path.parent)
    safe_out_file = safe_out_dir / out_path.name
    actual_report_path = report_path if report_path is not None else (safe_out_dir / "select_report.md")
    safe_report_dir = validate_output_dir(actual_report_path.parent)
    safe_report_file = safe_report_dir / actual_report_path.name

    track = load_track_csv(track_path)
    start_dt, start_iso, start_source = load_start_time(start_json_path)
    mandatory_frames = load_frame_numbers_file(mandatory_frames_file) if mandatory_frames_file is not None else None

    result = select_moving_frames(
        track=track,
        start_dt=start_dt,
        interval_sec=interval_sec,
        min_move_m=min_move_m,
        max_seconds=max_seconds,
        mandatory_frames=mandatory_frames,
        mandatory_exclusion_sec=mandatory_exclusion_sec,
    )

    safe_out_dir.mkdir(parents=True, exist_ok=True)
    safe_report_dir.mkdir(parents=True, exist_ok=True)

    write_frame_numbers_file(safe_out_file, result, track_path, start_json_path)
    report_md = render_select_report_md(
        result=result,
        track_path=track_path,
        start_json_path=start_json_path,
        out_path=safe_out_file,
        start_iso=start_iso,
        start_source=start_source,
        mandatory_frames_path=mandatory_frames_file,
    )
    safe_report_file.write_text(report_md, encoding="utf-8")

    return {
        "out_file": safe_out_file,
        "report_file": safe_report_file,
        "report_md": report_md,
        "result": result,
    }


def parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="依 GPS 軌跡跳過靜止影格，產出可餵給 extract --frame-numbers-file 的影格編號檔與報告"
    )
    parser.add_argument("--track", required=True, help="track.csv 路徑")
    parser.add_argument("--start-json", required=True, help="start_time.json 路徑")
    parser.add_argument(
        "--interval-sec",
        type=float,
        default=None,
        help="候選影格時間間隔（秒，預設使用 Settings.VIDEO_PREP_EXTRACT_INTERVAL_SEC）",
    )
    parser.add_argument(
        "--min-move-m",
        type=float,
        default=None,
        help="最小移動距離閾值（公尺，預設使用 Settings.VIDEO_PREP_MIN_MOVE_M）",
    )
    parser.add_argument(
        "--out",
        required=True,
        help="輸出影格編號檔路徑（不得位於 repo 內或 D 槽）",
    )
    parser.add_argument(
        "--report",
        default=None,
        help="select_report.md 輸出路徑（預設為 --out 同資料夾下的 select_report.md）",
    )
    parser.add_argument(
        "--max-seconds",
        type=float,
        default=None,
        help="選填：候選最大秒數（未提供則使用軌跡涵蓋之影片全長；超出軌跡範圍時中止報錯）",
    )
    parser.add_argument(
        "--mandatory-frames-file",
        default=None,
        help="選填：必留影格編號檔（每行一個新 mp4 影格編號，一律保留不受 min_move_m 約束）",
    )
    parser.add_argument(
        "--mandatory-exclusion-sec",
        type=float,
        default=None,
        help="選填：與必留影格時間差小於此秒數的一般候選影格予以丟棄（預設 Settings.VIDEO_PREP_MANDATORY_EXCLUSION_SEC）",
    )
    return parser.parse_args(argv)


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = parse_args(argv)
    try:
        res = run_select_frames_pipeline(
            track_path=Path(args.track),
            start_json_path=Path(args.start_json),
            out_path=Path(args.out),
            interval_sec=args.interval_sec,
            min_move_m=args.min_move_m,
            max_seconds=args.max_seconds,
            report_path=Path(args.report) if args.report else None,
            mandatory_frames_file=Path(args.mandatory_frames_file) if args.mandatory_frames_file else None,
            mandatory_exclusion_sec=args.mandatory_exclusion_sec,
        )
    except OutOfTrackRangeError as exc:
        print(f"錯誤: {exc}", file=sys.stderr)
        return 2
    except Exception as exc:
        print(f"錯誤: {exc}", file=sys.stderr)
        return 1

    r: SelectFramesResult = res["result"]
    print(
        f"完成！候選 {len(r.candidates)} 張，保留 {len(r.kept)} 張，"
        f"跳過 {r.skipped_count} 張（{r.skip_ratio * 100:.2f}%）"
    )
    print(f"  影格編號檔: {res['out_file']}")
    print(f"  報告檔案: {res['report_file']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
