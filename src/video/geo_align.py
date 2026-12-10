"""
360 影格位置內插、方位角計算與方向驗證素材產出模組（第二批 Task 1 / P3）

輸入：
- `track.csv`（第一批 Task 2 產出之 1 Hz 內嵌 GPS 軌跡）
- `manifest.csv`（第一批 Task 3 產出之抽幀清單，起點不校正）
- `frames/`（唯讀原圖，預設位於 `manifest.csv` 同資料夾）

輸出（一律寫入 `--out`，不得位於 repo 或 D 槽）：
- `geo.csv`：`filename, seq, utc_time, lat, lon, altitude_m, speed_kmh, heading_deg, heading_source`
- `geo_report.md`：與 `track.csv` 原生航向之圓周差統計、大角度轉向清單、`held` 統計與方向驗證素材索引
- `direction_check/`：速度最高 3 組相隔 3 秒影格的中央裁切（1/4 寬全高）與縮圖（1920×960）

用法：
    python -m src.video.geo_align --track F:\\pano_prep\\track.csv --manifest F:\\pano_prep\\frames\\manifest.csv --out F:\\pano_prep\\geo
"""

from __future__ import annotations

import argparse
from bisect import bisect_right
import csv
from dataclasses import dataclass
import datetime
import math
from pathlib import Path
import statistics
import subprocess
import sys
from typing import Any, Dict, List, Optional, Sequence, Tuple

from src.config.settings import Settings
from src.video.telemetry import haversine_m, parse_utc_timestamp, validate_output_dir

HEADING_JUMP_THRESHOLD_DEG = 45.0
HEADING_JUMP_MIN_SPEED_KMH = 10.0
DIRECTION_PAIR_TARGET_DELTA_SEC = 3.0
DIRECTION_PAIR_TOLERANCE_SEC = 0.25
MIN_DISPLACEMENT_FOR_BEARING_M = 0.01


class OutOfTrackRangeError(ValueError):
    """影格時間落在軌跡時間範圍外時拋出（嚴禁外插）。"""


@dataclass(frozen=True)
class TrackSample:
    """軌跡 CSV 單點資料"""

    utc_dt: datetime.datetime
    ts: float
    lat: float
    lon: float
    altitude_m: Optional[float]
    speed_kmh: Optional[float]
    heading_deg: Optional[float]


@dataclass(frozen=True)
class ManifestFrame:
    """抽幀清單單張資料"""

    filename: str
    seq: int
    utc_dt: datetime.datetime
    utc_iso: str
    ts: float


@dataclass(frozen=True)
class GeoAlignedRow:
    """單張影格完成位置內插與方位角計算後的記錄"""

    filename: str
    seq: int
    utc_iso: str
    utc_dt: datetime.datetime
    ts: float
    lat: float
    lon: float
    altitude_m: Optional[float]
    speed_kmh: Optional[float]
    heading_deg: Optional[float]
    heading_source: str  # "computed" | "held" | ""
    track_heading_deg: Optional[float]


@dataclass(frozen=True)
class DirectionPair:
    """速度最高且相隔約 3 秒的一組驗證影格"""

    pair_index: int
    frame_a: GeoAlignedRow
    frame_b: GeoAlignedRow
    dt_sec: float
    min_speed_kmh: float
    mean_speed_kmh: float


def _parse_opt_float(raw: Optional[str]) -> Optional[float]:
    if raw is None:
        return None
    text = raw.strip()
    if not text:
        return None
    val = float(text)
    if not math.isfinite(val):
        return None
    return val


def normalize_heading_deg(deg: float) -> float:
    """將任意角度正規化至 [0.0, 360.0)。"""
    norm = deg % 360.0
    if norm >= 360.0 or math.isclose(norm, 360.0, abs_tol=1e-12):
        norm = 0.0
    return norm


def circular_diff_deg(a: float, b: float) -> float:
    """計算兩個方位角（度）之間的最小無號圓周差，範圍 [0.0, 180.0]。"""
    return abs(((a - b + 180.0) % 360.0) - 180.0)


def signed_circular_diff_deg(a: float, b: float) -> float:
    """計算有號圓周差 `a - b`，範圍 [-180.0, 180.0)。"""
    return ((a - b + 180.0) % 360.0) - 180.0


def interpolate_angle_deg(a: float, b: float, ratio: float) -> float:
    """以最短圓周路徑在兩個方位角之間線性內插。"""
    delta = signed_circular_diff_deg(b, a)
    return normalize_heading_deg(a + ratio * delta)


def compute_bearing_deg(lat1: float, lon1: float, lat2: float, lon2: float) -> Optional[float]:
    """
    計算從 (lat1, lon1) 到 (lat2, lon2) 的前向大圓方位角（0～360°，正北 0° 順時針）。

    若兩點距離小於 MIN_DISPLACEMENT_FOR_BEARING_M（幾乎重疊），回傳 None。
    """
    if haversine_m(lat1, lon1, lat2, lon2) < MIN_DISPLACEMENT_FOR_BEARING_M:
        return None
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    dlam = math.radians(lon2 - lon1)
    x = math.sin(dlam) * math.cos(phi2)
    y = math.cos(phi1) * math.sin(phi2) - math.sin(phi1) * math.cos(phi2) * math.cos(dlam)
    return normalize_heading_deg(math.degrees(math.atan2(x, y)))


def load_track_csv(track_path: Path) -> List[TrackSample]:
    """讀取 Task 2 產出的 `track.csv` 並確認時間嚴格遞增。"""
    if not track_path.is_file():
        raise FileNotFoundError(f"找不到軌跡檔: {track_path}")

    samples: List[TrackSample] = []
    with track_path.open("r", encoding="utf-8", newline="") as f:
        reader = csv.DictReader(f)
        for idx, row in enumerate(reader, start=2):
            utc_raw = (row.get("utc_time") or "").strip()
            lat = _parse_opt_float(row.get("latitude"))
            lon = _parse_opt_float(row.get("longitude"))
            if not utc_raw or lat is None or lon is None:
                raise ValueError(f"track.csv 第 {idx} 行缺少有效時間或經緯度")
            dt = parse_utc_timestamp(utc_raw)
            samples.append(
                TrackSample(
                    utc_dt=dt,
                    ts=dt.timestamp(),
                    lat=lat,
                    lon=lon,
                    altitude_m=_parse_opt_float(row.get("altitude_m")),
                    speed_kmh=_parse_opt_float(row.get("speed_kmh")),
                    heading_deg=_parse_opt_float(row.get("heading_deg")),
                )
            )

    if len(samples) < 2:
        raise ValueError(f"track.csv 至少需要 2 個點才能內插，目前僅 {len(samples)} 點")

    for i in range(1, len(samples)):
        if samples[i].ts <= samples[i - 1].ts:
            raise ValueError(
                f"track.csv 時間未嚴格遞增（索引 {i}: {samples[i - 1].utc_dt.isoformat()} -> {samples[i].utc_dt.isoformat()}）"
            )
    return samples


def load_manifest_csv(manifest_path: Path) -> List[ManifestFrame]:
    """讀取 Task 3 產出的 `manifest.csv`。"""
    if not manifest_path.is_file():
        raise FileNotFoundError(f"找不到清單檔: {manifest_path}")

    frames: List[ManifestFrame] = []
    with manifest_path.open("r", encoding="utf-8", newline="") as f:
        reader = csv.DictReader(f)
        for idx, row in enumerate(reader, start=2):
            fn = (row.get("filename") or "").strip()
            seq_s = (row.get("seq") or "").strip()
            utc_raw = (row.get("utc_time") or "").strip()
            if not fn or not seq_s or not utc_raw:
                raise ValueError(f"manifest.csv 第 {idx} 行缺少 filename / seq / utc_time")
            dt = parse_utc_timestamp(utc_raw)
            frames.append(
                ManifestFrame(
                    filename=fn,
                    seq=int(seq_s),
                    utc_dt=dt,
                    utc_iso=utc_raw,
                    ts=dt.timestamp(),
                )
            )

    if not frames:
        raise ValueError("manifest.csv 沒有任何影格資料")
    return frames


def interpolate_track_at(
    track: Sequence[TrackSample],
    track_ts: Sequence[float],
    target_ts: float,
) -> Tuple[float, float, Optional[float], Optional[float], Optional[float]]:
    """
    在軌跡時間範圍內線性內插 (lat, lon, altitude_m, speed_kmh, track_heading_deg)。

    若 `target_ts` 落在 `[track_ts[0], track_ts[-1]]` 之外，立即拋出 OutOfTrackRangeError，絕不外插。
    """
    if target_ts < track_ts[0] or target_ts > track_ts[-1]:
        t_iso = datetime.datetime.fromtimestamp(target_ts, tz=datetime.timezone.utc).isoformat()
        lo_iso = track[0].utc_dt.isoformat()
        hi_iso = track[-1].utc_dt.isoformat()
        raise OutOfTrackRangeError(
            f"影格時間 {t_iso} 落在軌跡時間範圍 [{lo_iso}, {hi_iso}] 之外，中止（不得外插）"
        )

    pos = bisect_right(track_ts, target_ts)
    if pos == 0:
        p0 = track[0]
        return p0.lat, p0.lon, p0.altitude_m, p0.speed_kmh, p0.heading_deg
    if pos >= len(track):
        p_last = track[-1]
        return p_last.lat, p_last.lon, p_last.altitude_m, p_last.speed_kmh, p_last.heading_deg

    p0 = track[pos - 1]
    p1 = track[pos]
    span = p1.ts - p0.ts
    ratio = (target_ts - p0.ts) / span if span > 0 else 0.0

    lat = p0.lat + (p1.lat - p0.lat) * ratio
    lon = p0.lon + (p1.lon - p0.lon) * ratio

    alt: Optional[float] = None
    if p0.altitude_m is not None and p1.altitude_m is not None:
        alt = p0.altitude_m + (p1.altitude_m - p0.altitude_m) * ratio
    elif p0.altitude_m is not None:
        alt = p0.altitude_m
    elif p1.altitude_m is not None:
        alt = p1.altitude_m

    spd: Optional[float] = None
    if p0.speed_kmh is not None and p1.speed_kmh is not None:
        spd = p0.speed_kmh + (p1.speed_kmh - p0.speed_kmh) * ratio
    elif p0.speed_kmh is not None:
        spd = p0.speed_kmh
    elif p1.speed_kmh is not None:
        spd = p1.speed_kmh

    trk_h: Optional[float] = None
    if p0.heading_deg is not None and p1.heading_deg is not None:
        trk_h = interpolate_angle_deg(p0.heading_deg, p1.heading_deg, ratio)
    elif p0.heading_deg is not None:
        trk_h = normalize_heading_deg(p0.heading_deg)
    elif p1.heading_deg is not None:
        trk_h = normalize_heading_deg(p1.heading_deg)

    return lat, lon, alt, spd, trk_h


def align_frames_to_track(
    track: Sequence[TrackSample],
    frames: Sequence[ManifestFrame],
    heading_window_sec: Optional[float] = None,
    heading_offset_deg: Optional[float] = None,
    min_speed_kmh: Optional[float] = None,
) -> List[GeoAlignedRow]:
    """
    對所有影格執行位置內插與前進方位角計算，含邊界視窗縮短與停車沿用邏輯。

    規則：
    - 速度 < min_speed_kmh 時沿用前一個有效 heading（heading_source="held"）
    - 開頭即低速時，沿用之後第一個有效 heading（heading_source="held"）
    - 全段皆低速時，heading_deg 為 None、heading_source 為 ""
    """
    win = heading_window_sec if heading_window_sec is not None else Settings.VIDEO_PREP_HEADING_WINDOW_SEC
    offset = heading_offset_deg if heading_offset_deg is not None else Settings.VIDEO_PREP_HEADING_OFFSET_DEG
    min_spd = min_speed_kmh if min_speed_kmh is not None else Settings.VIDEO_PREP_HEADING_MIN_SPEED_KMH

    track_ts = [p.ts for p in track]
    t_min = track_ts[0]
    t_max = track_ts[-1]

    prelim: List[Dict[str, Any]] = []
    for fr in frames:
        lat, lon, alt, spd, trk_h = interpolate_track_at(track, track_ts, fr.ts)
        if not (math.isfinite(lat) and math.isfinite(lon)):
            raise ValueError(f"影格 {fr.filename} 內插得到無效經緯度: ({lat}, {lon})")

        # 視窗 [t - W, t + W]，軌跡邊界不足 W 時自動縮到邊界
        t_back = max(t_min, fr.ts - win)
        t_fwd = min(t_max, fr.ts + win)

        raw_heading: Optional[float] = None
        if spd is None or spd >= min_spd:
            if t_fwd > t_back:
                lat_b, lon_b, _, _, _ = interpolate_track_at(track, track_ts, t_back)
                lat_f, lon_f, _, _, _ = interpolate_track_at(track, track_ts, t_fwd)
                bearing = compute_bearing_deg(lat_b, lon_b, lat_f, lon_f)
                if bearing is not None:
                    raw_heading = normalize_heading_deg(bearing + offset)

        prelim.append(
            {
                "frame": fr,
                "lat": lat,
                "lon": lon,
                "alt": alt,
                "spd": spd,
                "trk_h": trk_h,
                "computed_heading": raw_heading,
            }
        )

    # 找出第一個有效 heading（供開頭低速回填）
    first_valid_heading: Optional[float] = next(
        (item["computed_heading"] for item in prelim if item["computed_heading"] is not None),
        None,
    )

    rows: List[GeoAlignedRow] = []
    last_valid_heading: Optional[float] = None

    for item in prelim:
        comp_h: Optional[float] = item["computed_heading"]
        if comp_h is not None:
            final_h: Optional[float] = comp_h
            source = "computed"
            last_valid_heading = comp_h
        elif last_valid_heading is not None:
            final_h = last_valid_heading
            source = "held"
        elif first_valid_heading is not None:
            final_h = first_valid_heading
            source = "held"
        else:
            final_h = None
            source = ""

        fr: ManifestFrame = item["frame"]
        rows.append(
            GeoAlignedRow(
                filename=fr.filename,
                seq=fr.seq,
                utc_iso=fr.utc_iso,
                utc_dt=fr.utc_dt,
                ts=fr.ts,
                lat=item["lat"],
                lon=item["lon"],
                altitude_m=item["alt"],
                speed_kmh=item["spd"],
                heading_deg=final_h,
                heading_source=source,
                track_heading_deg=item["trk_h"],
            )
        )
    return rows


def analyze_geo_alignment(rows: Sequence[GeoAlignedRow]) -> Dict[str, Any]:
    """產生方位角比對統計（與 track.csv 圓周差、大角度變化清單、held 張數）。"""
    computed_count = sum(1 for r in rows if r.heading_source == "computed")
    held_count = sum(1 for r in rows if r.heading_source == "held")
    empty_heading_count = sum(1 for r in rows if r.heading_deg is None)

    abs_diffs: List[float] = []
    signed_diffs: List[float] = []
    max_diff_info: Optional[Dict[str, Any]] = None

    for r in rows:
        if r.heading_deg is None or r.track_heading_deg is None:
            continue
        ad = circular_diff_deg(r.heading_deg, r.track_heading_deg)
        sd = signed_circular_diff_deg(r.heading_deg, r.track_heading_deg)
        abs_diffs.append(ad)
        signed_diffs.append(sd)
        if max_diff_info is None or ad > max_diff_info["abs_diff_deg"]:
            max_diff_info = {
                "filename": r.filename,
                "seq": r.seq,
                "utc_time": r.utc_iso,
                "speed_kmh": round(r.speed_kmh, 2) if r.speed_kmh is not None else None,
                "computed_heading_deg": round(r.heading_deg, 2),
                "track_heading_deg": round(r.track_heading_deg, 2),
                "abs_diff_deg": round(ad, 2),
            }

    sharp_turns: List[Dict[str, Any]] = []
    for i in range(1, len(rows)):
        prev = rows[i - 1]
        curr = rows[i]
        if prev.heading_deg is None or curr.heading_deg is None:
            continue
        spd = curr.speed_kmh if curr.speed_kmh is not None else 0.0
        delta = circular_diff_deg(curr.heading_deg, prev.heading_deg)
        if delta > HEADING_JUMP_THRESHOLD_DEG and spd > HEADING_JUMP_MIN_SPEED_KMH:
            sharp_turns.append(
                {
                    "prev_filename": prev.filename,
                    "curr_filename": curr.filename,
                    "prev_seq": prev.seq,
                    "curr_seq": curr.seq,
                    "curr_utc": curr.utc_iso,
                    "speed_kmh": round(spd, 2),
                    "prev_heading_deg": round(prev.heading_deg, 2),
                    "curr_heading_deg": round(curr.heading_deg, 2),
                    "delta_deg": round(delta, 2),
                }
            )

    return {
        "total_frames": len(rows),
        "computed_count": computed_count,
        "held_count": held_count,
        "empty_heading_count": empty_heading_count,
        "all_low_speed": empty_heading_count == len(rows) and len(rows) > 0,
        "compared_count": len(abs_diffs),
        "circular_diff_mean_deg": round(statistics.mean(abs_diffs), 3) if abs_diffs else None,
        "circular_diff_median_deg": round(statistics.median(abs_diffs), 3) if abs_diffs else None,
        "circular_diff_max_deg": round(max(abs_diffs), 3) if abs_diffs else None,
        "signed_diff_mean_deg": round(statistics.mean(signed_diffs), 3) if signed_diffs else None,
        "max_diff_info": max_diff_info,
        "sharp_turns": sharp_turns,
    }


def select_direction_check_pairs(
    rows: Sequence[GeoAlignedRow],
    num_pairs: int = 3,
    target_delta_sec: float = DIRECTION_PAIR_TARGET_DELTA_SEC,
    tolerance_sec: float = DIRECTION_PAIR_TOLERANCE_SEC,
) -> List[DirectionPair]:
    """
    挑出速度最高的 `num_pairs` 組相隔約 3 秒的影格 `(a, b)`。

    優先選取時間區間不重疊的高速組，使每組代表不同路段／時刻。
    """
    candidates: List[Tuple[float, float, int, int, float]] = []
    n = len(rows)
    for i in range(n):
        a = rows[i]
        spd_a = a.speed_kmh if a.speed_kmh is not None else -1.0
        best_j: Optional[int] = None
        best_err = float("inf")
        best_dt = 0.0
        for j in range(i + 1, n):
            dt = rows[j].ts - a.ts
            if dt > target_delta_sec + tolerance_sec:
                break
            err = abs(dt - target_delta_sec)
            if err <= tolerance_sec and err < best_err:
                best_err = err
                best_j = j
                best_dt = dt
        if best_j is not None:
            b = rows[best_j]
            spd_b = b.speed_kmh if b.speed_kmh is not None else -1.0
            min_spd = min(spd_a, spd_b)
            mean_spd = (spd_a + spd_b) / 2.0
            candidates.append((min_spd, mean_spd, i, best_j, best_dt))

    candidates.sort(key=lambda c: (c[0], c[1]), reverse=True)

    chosen: List[Tuple[float, float, int, int, float]] = []
    used_intervals: List[Tuple[int, int]] = []

    # 第一輪：優先選取區間完全不重疊的組
    for cand in candidates:
        _, _, i, j, _ = cand
        if any(not (j < u_i or i > u_j) for u_i, u_j in used_intervals):
            continue
        chosen.append(cand)
        used_intervals.append((i, j))
        if len(chosen) >= num_pairs:
            break

    # 若資料太短導致不重疊組數不足，補選未重複影格的候選組
    if len(chosen) < num_pairs:
        used_indices = {idx for _, _, i, j, _ in chosen for idx in (i, j)}
        for cand in candidates:
            if cand in chosen:
                continue
            _, _, i, j, _ = cand
            if i in used_indices or j in used_indices:
                continue
            chosen.append(cand)
            used_indices.add(i)
            used_indices.add(j)
            if len(chosen) >= num_pairs:
                break

    pairs: List[DirectionPair] = []
    for p_idx, (min_spd, mean_spd, i, j, dt) in enumerate(chosen, start=1):
        pairs.append(
            DirectionPair(
                pair_index=p_idx,
                frame_a=rows[i],
                frame_b=rows[j],
                dt_sec=dt,
                min_speed_kmh=min_spd,
                mean_speed_kmh=mean_spd,
            )
        )
    return pairs


def _run_ffmpeg_image_filter(
    src_jpg: Path,
    dst_jpg: Path,
    vf_expr: str,
    ffmpeg_path: Optional[str] = None,
) -> None:
    if not src_jpg.is_file():
        raise FileNotFoundError(f"找不到原始抽幀圖片: {src_jpg}")
    exe = ffmpeg_path or Settings.FFMPEG_PATH
    cmd = [
        exe,
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-i",
        str(src_jpg),
        "-vf",
        vf_expr,
        "-q:v",
        "2",
        "-update",
        "1",
        str(dst_jpg),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", check=False)
    if proc.returncode != 0:
        raise RuntimeError(f"ffmpeg 處理失敗 ({dst_jpg.name}, exit={proc.returncode}): {proc.stderr.strip()}")


def generate_direction_check_images(
    pairs: Sequence[DirectionPair],
    frames_dir: Path,
    direction_dir: Path,
    ffmpeg_path: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """
    對每組 (a, b) 產出：
    - `pair{n}_a_front.jpg` / `pair{n}_b_front.jpg`：中央 1/4 寬（x 從 3/8 到 5/8 寬）、全高
    - `pair{n}_a_full.jpg` / `pair{n}_b_full.jpg`：整張縮放至 1920×960
    """
    validate_output_dir(direction_dir)
    direction_dir.mkdir(parents=True, exist_ok=True)
    generated: List[Dict[str, Any]] = []

    for pair in pairs:
        n = pair.pair_index
        for label, row in (("a", pair.frame_a), ("b", pair.frame_b)):
            src = frames_dir / row.filename
            front_dst = direction_dir / f"pair{n}_{label}_front.jpg"
            full_dst = direction_dir / f"pair{n}_{label}_full.jpg"

            _run_ffmpeg_image_filter(src, front_dst, "crop=iw/4:ih:iw*3/8:0", ffmpeg_path=ffmpeg_path)
            _run_ffmpeg_image_filter(src, full_dst, "scale=1920:960", ffmpeg_path=ffmpeg_path)

            generated.append(
                {
                    "pair": n,
                    "role": label,
                    "source_filename": row.filename,
                    "seq": row.seq,
                    "utc_time": row.utc_iso,
                    "speed_kmh": row.speed_kmh,
                    "heading_deg": row.heading_deg,
                    "front_file": front_dst.name,
                    "front_size": front_dst.stat().st_size,
                    "full_file": full_dst.name,
                    "full_size": full_dst.stat().st_size,
                }
            )
    return generated


def write_geo_csv(geo_csv_path: Path, rows: Sequence[GeoAlignedRow]) -> None:
    """寫出 `geo.csv`。"""
    with geo_csv_path.open("w", encoding="utf-8", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(
            [
                "filename",
                "seq",
                "utc_time",
                "lat",
                "lon",
                "altitude_m",
                "speed_kmh",
                "heading_deg",
                "heading_source",
            ]
        )
        for r in rows:
            writer.writerow(
                [
                    r.filename,
                    r.seq,
                    r.utc_iso,
                    f"{r.lat:.8f}",
                    f"{r.lon:.8f}",
                    "" if r.altitude_m is None else f"{r.altitude_m:.4f}",
                    "" if r.speed_kmh is None else f"{r.speed_kmh:.4f}",
                    "" if r.heading_deg is None else f"{r.heading_deg:.4f}",
                    r.heading_source,
                ]
            )


def render_geo_report(
    stats: Dict[str, Any],
    pairs: Sequence[DirectionPair],
    direction_items: Sequence[Dict[str, Any]],
    heading_window_sec: float,
    heading_offset_deg: float,
    min_speed_kmh: float,
) -> str:
    """產生 `geo_report.md` Markdown 報告。"""
    lines: List[str] = []
    lines.append("# 360 影格位置對齊與方位角報告")
    lines.append("")
    lines.append("## 1. 參數與總覽")
    lines.append("")
    lines.append(f"- **影格總數**：{stats['total_frames']}")
    lines.append(f"- **方位角視窗 `W`**：`±{heading_window_sec}` 秒")
    lines.append(f"- **方位角偏移 `heading_offset_deg`**：`{heading_offset_deg}`°（未自行調整）")
    lines.append(f"- **停車低速門檻 `heading_min_speed_kmh`**：`{min_speed_kmh}` km/h")
    lines.append(f"- **`computed` 張數**：{stats['computed_count']}")
    lines.append(f"- **`held` 張數**：{stats['held_count']}")
    lines.append(f"- **空值 heading 張數**：{stats['empty_heading_count']}")
    if stats["all_low_speed"]:
        lines.append("- **警告**：全段影格皆低於停車速度門檻，所有影格 `heading_deg` 皆輸出為空值。")
    lines.append("")

    lines.append("## 2. 計算方位角與 `track.csv` 原生航向比對（只比對不修正）")
    lines.append("")
    lines.append(f"- **有效比對張數**：{stats['compared_count']}")
    lines.append(f"- **無號圓周差平均（0°～180°）**：`{stats['circular_diff_mean_deg']}`°")
    lines.append(f"- **無號圓周差中位數**：`{stats['circular_diff_median_deg']}`°")
    lines.append(f"- **無號圓周差最大值**：`{stats['circular_diff_max_deg']}`°")
    lines.append(f"- **有號圓周差平均（computed − track）**：`{stats['signed_diff_mean_deg']}`°")
    if stats["max_diff_info"] is not None:
        m = stats["max_diff_info"]
        lines.append(
            f"- **最大差發生位置**：`{m['filename']}` (seq={m['seq']}, `{m['utc_time']}`, "
            f"速度={m['speed_kmh']} km/h, computed=`{m['computed_heading_deg']}`°, track=`{m['track_heading_deg']}`°, 差=`{m['abs_diff_deg']}`°)"
        )
    lines.append("")

    lines.append(f"## 3. 相鄰影格方位角變化超過 {HEADING_JUMP_THRESHOLD_DEG:.0f}° 且速度超過 {HEADING_JUMP_MIN_SPEED_KMH:.0f} km/h 之位置")
    lines.append("")
    if not stats["sharp_turns"]:
        lines.append("- 無符合條件之位置（0 筆）。")
    else:
        lines.append("| 前張 | 當前張 | 當前時間 (UTC) | 速度 (km/h) | 前 heading (°) | 當前 heading (°) | 圓周變化 (°) |")
        lines.append("|---|---|---|---:|---:|---:|---:|")
        for t in stats["sharp_turns"]:
            lines.append(
                f"| `{t['prev_filename']}` (#{t['prev_seq']}) | `{t['curr_filename']}` (#{t['curr_seq']}) | "
                f"`{t['curr_utc']}` | {t['speed_kmh']} | {t['prev_heading_deg']} | {t['curr_heading_deg']} | {t['delta_deg']} |"
            )
    lines.append("")

    lines.append("## 4. 方向驗證素材（`direction_check/`，交由審查者目視判斷）")
    lines.append("")
    if not direction_items:
        lines.append("- 未產出方向驗證素材。")
    else:
        lines.append(f"共挑選速度最高之 {len(pairs)} 組相隔約 3 秒的影格（計 {len(direction_items)} 張原圖，各產出中央 1/4 寬裁切與 1920×960 縮圖）：")
        lines.append("")
        lines.append("| 組別 | 角色 | 原檔名 | 序號 | 時間 (UTC) | 速度 (km/h) | heading (°) | 中央裁切檔 | 縮圖檔 |")
        lines.append("|---|---|---|---:|---|---:|---:|---|---|")
        for it in direction_items:
            spd_s = f"{it['speed_kmh']:.2f}" if it["speed_kmh"] is not None else ""
            hdg_s = f"{it['heading_deg']:.2f}" if it["heading_deg"] is not None else ""
            lines.append(
                f"| pair{it['pair']} | {it['role']} | `{it['source_filename']}` | {it['seq']} | "
                f"`{it['utc_time']}` | {spd_s} | {hdg_s} | `{it['front_file']}` | `{it['full_file']}` |"
            )
    lines.append("")
    return "\n".join(lines)


def run_geo_align_pipeline(
    track_path: Path,
    manifest_path: Path,
    out_dir: Path,
    frames_dir: Optional[Path] = None,
    heading_window_sec: Optional[float] = None,
    heading_offset_deg: Optional[float] = None,
    min_speed_kmh: Optional[float] = None,
    generate_direction_images: bool = True,
    ffmpeg_path: Optional[str] = None,
) -> Dict[str, Any]:
    """執行完整位置內插、方位角計算與方向驗證素材產出流程。"""
    safe_out = validate_output_dir(out_dir)

    win = heading_window_sec if heading_window_sec is not None else Settings.VIDEO_PREP_HEADING_WINDOW_SEC
    offset = heading_offset_deg if heading_offset_deg is not None else Settings.VIDEO_PREP_HEADING_OFFSET_DEG
    min_spd = min_speed_kmh if min_speed_kmh is not None else Settings.VIDEO_PREP_HEADING_MIN_SPEED_KMH

    track = load_track_csv(track_path)
    frames = load_manifest_csv(manifest_path)
    rows = align_frames_to_track(
        track=track,
        frames=frames,
        heading_window_sec=win,
        heading_offset_deg=offset,
        min_speed_kmh=min_spd,
    )

    stats = analyze_geo_alignment(rows)
    pairs = select_direction_check_pairs(rows, num_pairs=3)

    safe_out.mkdir(parents=True, exist_ok=True)
    geo_csv_path = safe_out / "geo.csv"
    write_geo_csv(geo_csv_path, rows)

    direction_dir = safe_out / "direction_check"
    direction_items: List[Dict[str, Any]] = []
    if generate_direction_images and pairs:
        src_frames = frames_dir if frames_dir is not None else manifest_path.parent
        direction_items = generate_direction_check_images(
            pairs=pairs,
            frames_dir=src_frames,
            direction_dir=direction_dir,
            ffmpeg_path=ffmpeg_path,
        )

    report_md_path = safe_out / "geo_report.md"
    report_text = render_geo_report(
        stats=stats,
        pairs=pairs,
        direction_items=direction_items,
        heading_window_sec=win,
        heading_offset_deg=offset,
        min_speed_kmh=min_spd,
    )
    report_md_path.write_text(report_text, encoding="utf-8")

    return {
        "out_dir": safe_out,
        "geo_csv": geo_csv_path,
        "geo_report": report_md_path,
        "direction_dir": direction_dir,
        "rows": rows,
        "stats": stats,
        "pairs": pairs,
        "direction_items": direction_items,
    }


def parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="將 360 抽幀清單與軌跡對齊，內插經緯度與計算前進方位角並產出方向驗證素材"
    )
    parser.add_argument("--track", required=True, help="Task 2 產出的 track.csv 路徑")
    parser.add_argument("--manifest", required=True, help="Task 3 產出的 manifest.csv 路徑")
    parser.add_argument(
        "--out",
        default=None,
        help="輸出資料夾（預設為 Settings.VIDEO_PREP_OUTPUT_DIR/geo，不得位於 repo 內或 D 槽）",
    )
    parser.add_argument(
        "--frames",
        default=None,
        help="原始抽幀圖片資料夾（預設為 manifest.csv 所在資料夾，唯讀不修改）",
    )
    return parser.parse_args(argv)


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = parse_args(argv)
    if args.out:
        out_dir = Path(args.out)
    elif Settings.VIDEO_PREP_OUTPUT_DIR:
        out_dir = Path(Settings.VIDEO_PREP_OUTPUT_DIR) / "geo"
    else:
        print("錯誤: 未指定 --out 且 Settings.VIDEO_PREP_OUTPUT_DIR 為空", file=sys.stderr)
        return 2

    try:
        res = run_geo_align_pipeline(
            track_path=Path(args.track),
            manifest_path=Path(args.manifest),
            out_dir=out_dir,
            frames_dir=Path(args.frames) if args.frames else None,
        )
    except OutOfTrackRangeError as exc:
        print(f"錯誤: {exc}", file=sys.stderr)
        return 2
    except Exception as exc:
        print(f"錯誤: {exc}", file=sys.stderr)
        return 1

    st = res["stats"]
    print(f"完成！共對齊 {st['total_frames']} 張影格")
    print(f"  heading 來源: computed={st['computed_count']}, held={st['held_count']}, empty={st['empty_heading_count']}")
    print(
        f"  與 track.csv 航向圓周差: 平均={st['circular_diff_mean_deg']}°, "
        f"最大={st['circular_diff_max_deg']}° (比對 {st['compared_count']} 張)"
    )
    print(f"  大角度變化(>45° 且速度>10km/h): {len(st['sharp_turns'])} 筆")
    print(f"  方向驗證素材: {len(res['direction_items']) * 2} 張 ({res['direction_dir']})")
    print(f"  輸出: {res['geo_csv']}, {res['geo_report']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
