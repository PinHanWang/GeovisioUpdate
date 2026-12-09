"""
360 影片內嵌 GPS 與遙測資料讀取模組（Task 2 / P1）

從 Insta360 X4 `.insv` 透過 `exiftool -ee` 讀取內嵌 GPS 與 IMU（陀螺儀／加速度計）統計，
透過 `ffprobe` 讀取檔案 `creation_time` 與長度，並產出：
1. `track.csv`：以 UTC 毫秒時間去重後的 GPS 軌跡
2. `track_report.md`：軌跡品質檢查報告（單調性、空洞、跳點、多檔銜接、選用 GPX 比對、IMU 統計）
3. `start_time.json`：`creation_time` 與第一筆內嵌 GPS UTC 之差值紀錄（不自行校正起點）

用法：
    python -m src.video.telemetry --insv <路徑> [--insv <路徑> ...] [--gpx <路徑>] --out <資料夾>
"""

from __future__ import annotations

import argparse
import csv
import datetime
import json
import math
import re
import statistics
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from src.config.settings import Settings

_REPO_ROOT = Path(__file__).resolve().parent.parent.parent

# 品質檢查門檻常數
GAP_THRESHOLD_SEC = 2.0
JUMP_SPEED_KMH = 150.0
GPX_MATCH_MAX_TIME_DIFF_SEC = 1.0
GPX_MEAN_DIFF_WARN_M = 50.0
DEFAULT_EXIFTOOL_TIMEOUT_SEC = 900  # 15 分鐘停止條件

_EXIF_LINE_RE = re.compile(r"^(?:\[([^\]]+)\]\s+)?([A-Za-z0-9_]+)\s*:\s*(.*)$")


@dataclass(frozen=True)
class GpsPoint:
    """單筆內嵌 GPS 記錄"""

    utc_dt: datetime.datetime
    utc_iso: str
    lat: float
    lon: float
    altitude_m: Optional[float]
    speed_kmh: Optional[float]
    heading_deg: Optional[float]
    source_file: str


@dataclass(frozen=True)
class GpxPoint:
    """單筆外部 GPX 軌跡點（只供比對，不參與計算）"""

    utc_dt: datetime.datetime
    lat: float
    lon: float
    ele_m: Optional[float]


@dataclass
class InsvTelemetry:
    """單一 .insv 檔的遙測擷取結果"""

    path: Path
    creation_time_raw: Optional[str]
    creation_time_dt: Optional[datetime.datetime]
    duration_sec: Optional[float]
    raw_gps_count: int
    dedup_gps_points: List[GpsPoint]
    angular_velocity_count: int
    accelerometer_count: int
    exiftool_warnings: List[str]
    elapsed_sec: float


def format_utc_ms(dt: datetime.datetime) -> str:
    """將帶時區 datetime 轉為標準 UTC 毫秒 ISO 8601 字串（YYYY-MM-DDTHH:MM:SS.mmmZ）。"""
    utc_dt = dt.astimezone(datetime.timezone.utc)
    ms = int(round(utc_dt.microsecond / 1000.0))
    if ms >= 1000:
        utc_dt = utc_dt.replace(microsecond=0) + datetime.timedelta(seconds=1)
        ms = 0
    return utc_dt.strftime("%Y-%m-%dT%H:%M:%S") + f".{ms:03d}Z"


def parse_utc_timestamp(raw: str) -> datetime.datetime:
    """
    解析 ExifTool / ffprobe / GPX 的 UTC 時間字串為 timezone-aware datetime (UTC)。

    支援格式：
    - `2025:05:27 02:46:49.998Z`（ExifTool GPSDateTime）
    - `2025-05-27T02:50:15.000000Z`（ffprobe creation_time）
    - `2025-05-27T02:50:15Z`（GPX time）
    - 帶 `+00:00` 或 `±HH:MM` 偏移的 ISO 8601
    """
    text = raw.strip()
    if not text:
        raise ValueError("空白時間字串")

    # ExifTool 常用冒號分隔日期：YYYY:MM:DD HH:MM:SS(.fff)(Z)
    if len(text) >= 10 and text[4] == ":" and text[7] == ":":
        text = f"{text[0:4]}-{text[5:7]}-{text[8:]}"
    if " " in text and "T" not in text:
        text = text.replace(" ", "T", 1)
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"

    dt = datetime.datetime.fromisoformat(text)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    return dt.astimezone(datetime.timezone.utc)


def haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """計算兩 WGS84 座標點之間的大圓距離（公尺）。"""
    r = 6371000.0
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlambda = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2.0) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlambda / 2.0) ** 2
    a = min(1.0, max(0.0, a))
    return 2.0 * r * math.atan2(math.sqrt(a), math.sqrt(1.0 - a))


def _safe_float(val: Optional[str]) -> Optional[float]:
    if val is None:
        return None
    text = val.strip()
    if not text:
        return None
    try:
        f = float(text)
        return f if math.isfinite(f) else None
    except ValueError:
        return None


def validate_output_dir(out_dir: Path) -> Path:
    """
    檢查輸出資料夾不得位於專案 repo 內或 D 槽（依專案安全限制）。

    允許路徑例如 F 槽（`F:\\pano_prep`）或單元測試用之系統暫存目錄。
    """
    resolved = out_dir.resolve()
    drive = resolved.drive.upper()
    if drive == "D:":
        raise ValueError(f"安全限制：輸出資料夾不得位於 D 槽: {resolved}")
    try:
        resolved.relative_to(_REPO_ROOT)
    except ValueError:
        pass
    else:
        raise ValueError(f"安全限制：輸出資料夾不得位於 repo 專案內: {resolved}")
    return resolved


def probe_insv_format(insv_path: Path, ffprobe_path: Optional[str] = None) -> Tuple[Optional[str], Optional[float]]:
    """以 ffprobe 取得 `.insv` 的 `creation_time` 與總長度（秒）。"""
    exe = ffprobe_path or Settings.FFPROBE_PATH
    cmd = [
        exe,
        "-v",
        "quiet",
        "-print_format",
        "json",
        "-show_format",
        str(insv_path),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", check=True)
    data = json.loads(proc.stdout or "{}")
    fmt = data.get("format") or {}
    tags = fmt.get("tags") or {}
    creation_time = tags.get("creation_time")
    duration = _safe_float(str(fmt["duration"])) if "duration" in fmt and fmt["duration"] is not None else None
    return creation_time, duration


def parse_exiftool_output(
    stdout_text: str,
    source_file: str,
) -> Tuple[List[GpsPoint], int, int, List[str]]:
    """
    解析 `exiftool -ee -n -api LargeFileSupport=1 -G3 -s ...` 輸出文字。

    Returns:
        `(raw_gps_points, angular_velocity_count, accelerometer_count, warnings)`
    """
    doc_records: Dict[str, Dict[str, str]] = {}
    doc_order: List[str] = []
    angular_count = 0
    accel_count = 0
    warnings: List[str] = []

    for line in stdout_text.splitlines():
        line_s = line.strip()
        if not line_s:
            continue
        m = _EXIF_LINE_RE.match(line_s)
        if not m:
            continue
        doc_id = m.group(1) or "Main"
        tag = m.group(2)
        val = m.group(3).strip()

        if tag == "AngularVelocity":
            angular_count += 1
            continue
        if tag == "Accelerometer":
            accel_count += 1
            continue
        if tag == "Warning":
            warnings.append(val)
            continue

        if tag in ("GPSDateTime", "GPSLatitude", "GPSLongitude", "GPSAltitude", "GPSSpeed", "GPSTrack"):
            if doc_id not in doc_records:
                doc_records[doc_id] = {}
                doc_order.append(doc_id)
            doc_records[doc_id][tag] = val

    raw_points: List[GpsPoint] = []
    for doc_id in doc_order:
        rec = doc_records[doc_id]
        raw_time = rec.get("GPSDateTime")
        lat = _safe_float(rec.get("GPSLatitude"))
        lon = _safe_float(rec.get("GPSLongitude"))
        if not raw_time or lat is None or lon is None:
            continue
        try:
            dt = parse_utc_timestamp(raw_time)
        except ValueError:
            continue
        raw_points.append(
            GpsPoint(
                utc_dt=dt,
                utc_iso=format_utc_ms(dt),
                lat=lat,
                lon=lon,
                altitude_m=_safe_float(rec.get("GPSAltitude")),
                speed_kmh=_safe_float(rec.get("GPSSpeed")),
                heading_deg=_safe_float(rec.get("GPSTrack")),
                source_file=source_file,
            )
        )

    return raw_points, angular_count, accel_count, warnings


def deduplicate_gps_points(points: Sequence[GpsPoint]) -> List[GpsPoint]:
    """以 UTC 毫秒時間去重，保留各時間首次出現的記錄與原始順序。"""
    seen: set[str] = set()
    result: List[GpsPoint] = []
    for pt in points:
        if pt.utc_iso in seen:
            continue
        seen.add(pt.utc_iso)
        result.append(pt)
    return result


def extract_insv_telemetry(
    insv_path: Path,
    exiftool_path: Optional[str] = None,
    ffprobe_path: Optional[str] = None,
    timeout_sec: int = DEFAULT_EXIFTOOL_TIMEOUT_SEC,
) -> InsvTelemetry:
    """從單一 `.insv` 擷取內嵌 GPS、IMU 計數、creation_time 與耗時。"""
    if not insv_path.is_file():
        raise FileNotFoundError(f"找不到 insv 檔案: {insv_path}")

    creation_raw, duration_sec = probe_insv_format(insv_path, ffprobe_path=ffprobe_path)
    creation_dt = parse_utc_timestamp(creation_raw) if creation_raw else None

    exe = exiftool_path or Settings.EXIFTOOL_PATH
    cmd = [
        exe,
        "-ee",
        "-n",
        "-api",
        "LargeFileSupport=1",
        "-G3",
        "-s",
        "-GPSDateTime",
        "-GPSLatitude",
        "-GPSLongitude",
        "-GPSAltitude",
        "-GPSSpeed",
        "-GPSTrack",
        "-AngularVelocity",
        "-Accelerometer",
        "-Warning",
        str(insv_path),
    ]

    t0 = time.perf_counter()
    proc = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout_sec,
        check=False,
    )
    elapsed = time.perf_counter() - t0

    if proc.returncode != 0:
        raise RuntimeError(
            f"exiftool 執行失敗 (exit={proc.returncode}, 耗時={elapsed:.2f}s): {proc.stderr.strip()}"
        )

    raw_points, ang_cnt, acc_cnt, warnings = parse_exiftool_output(proc.stdout, source_file=insv_path.name)
    dedup_points = deduplicate_gps_points(raw_points)

    return InsvTelemetry(
        path=insv_path,
        creation_time_raw=creation_raw,
        creation_time_dt=creation_dt,
        duration_sec=duration_sec,
        raw_gps_count=len(raw_points),
        dedup_gps_points=dedup_points,
        angular_velocity_count=ang_cnt,
        accelerometer_count=acc_cnt,
        exiftool_warnings=warnings,
        elapsed_sec=elapsed,
    )


def parse_gpx_file(gpx_path: Path) -> List[GpxPoint]:
    """解析 GPX 檔案的 `<trkpt>` 序列（僅供比對）。"""
    if not gpx_path.is_file():
        raise FileNotFoundError(f"找不到 GPX 檔案: {gpx_path}")

    tree = ET.parse(gpx_path)
    root = tree.getroot()
    points: List[GpxPoint] = []

    for elem in root.iter():
        if not elem.tag.endswith("trkpt"):
            continue
        lat = _safe_float(elem.attrib.get("lat"))
        lon = _safe_float(elem.attrib.get("lon"))
        if lat is None or lon is None:
            continue
        time_text: Optional[str] = None
        ele_val: Optional[float] = None
        for child in elem:
            if child.tag.endswith("time") and child.text:
                time_text = child.text.strip()
            elif child.tag.endswith("ele") and child.text:
                ele_val = _safe_float(child.text)
        if not time_text:
            continue
        try:
            dt = parse_utc_timestamp(time_text)
        except ValueError:
            continue
        points.append(GpxPoint(utc_dt=dt, lat=lat, lon=lon, ele_m=ele_val))

    points.sort(key=lambda p: p.utc_dt)
    return points


def _percentile(sorted_vals: Sequence[float], pct: float) -> float:
    if not sorted_vals:
        return 0.0
    if len(sorted_vals) == 1:
        return sorted_vals[0]
    k = (len(sorted_vals) - 1) * (pct / 100.0)
    lo = int(math.floor(k))
    hi = int(math.ceil(k))
    if lo == hi:
        return sorted_vals[lo]
    return sorted_vals[lo] + (sorted_vals[hi] - sorted_vals[lo]) * (k - lo)


def analyze_track_quality(
    merged_points: Sequence[GpsPoint],
    per_file: Sequence[InsvTelemetry],
    gap_threshold_sec: float = GAP_THRESHOLD_SEC,
    jump_speed_kmh: float = JUMP_SPEED_KMH,
) -> Dict[str, Any]:
    """執行軌跡品質檢查：時間單調性、間隔分布與空洞、隱含速度跳點、跨檔銜接。"""
    regressions: List[Dict[str, Any]] = []
    intervals_sec: List[float] = []
    gaps: List[Dict[str, Any]] = []
    implied_speeds_kmh: List[float] = []
    jumps: List[Dict[str, Any]] = []

    for i in range(1, len(merged_points)):
        prev = merged_points[i - 1]
        curr = merged_points[i]
        dt_sec = (curr.utc_dt - prev.utc_dt).total_seconds()
        dist_m = haversine_m(prev.lat, prev.lon, curr.lat, curr.lon)
        cross_file = prev.source_file != curr.source_file

        if dt_sec <= 0.0:
            regressions.append(
                {
                    "index": i,
                    "prev_utc": prev.utc_iso,
                    "curr_utc": curr.utc_iso,
                    "dt_sec": round(dt_sec, 6),
                    "prev_file": prev.source_file,
                    "curr_file": curr.source_file,
                }
            )
            continue

        intervals_sec.append(dt_sec)
        speed_kmh = (dist_m / dt_sec) * 3.6
        implied_speeds_kmh.append(speed_kmh)

        if dt_sec > gap_threshold_sec:
            gaps.append(
                {
                    "index": i,
                    "prev_utc": prev.utc_iso,
                    "curr_utc": curr.utc_iso,
                    "dt_sec": round(dt_sec, 3),
                    "dist_m": round(dist_m, 2),
                    "cross_file": cross_file,
                }
            )

        if speed_kmh > jump_speed_kmh:
            jumps.append(
                {
                    "index": i,
                    "prev_utc": prev.utc_iso,
                    "curr_utc": curr.utc_iso,
                    "dt_sec": round(dt_sec, 3),
                    "dist_m": round(dist_m, 2),
                    "implied_speed_kmh": round(speed_kmh, 2),
                    "cross_file": cross_file,
                }
            )

    sorted_iv = sorted(intervals_sec)
    sorted_sp = sorted(implied_speeds_kmh)

    span_sec = 0.0
    effective_hz = 0.0
    if len(merged_points) >= 2:
        span_sec = (merged_points[-1].utc_dt - merged_points[0].utc_dt).total_seconds()
        if span_sec > 0:
            effective_hz = (len(merged_points) - 1) / span_sec

    # 多檔銜接檢查
    transitions: List[Dict[str, Any]] = []
    for a, b in zip(per_file[:-1], per_file[1:]):
        if not a.dedup_gps_points or not b.dedup_gps_points:
            transitions.append(
                {
                    "from_file": a.path.name,
                    "to_file": b.path.name,
                    "contiguous": False,
                    "reason": "其中一個檔案沒有 GPS 資料",
                }
            )
            continue
        last_a = a.dedup_gps_points[-1]
        first_b = b.dedup_gps_points[0]
        dt_sec = (first_b.utc_dt - last_a.utc_dt).total_seconds()
        dist_m = haversine_m(last_a.lat, last_a.lon, first_b.lat, first_b.lon)
        implied_kmh = (dist_m / dt_sec) * 3.6 if dt_sec > 0 else None
        # 允許 0 < dt_sec <= 2.5 秒（約 1 Hz 正常銜接），或極小重疊 0 秒視為銜接，倒退或大於 2.5 秒視為不銜接
        contiguous = 0.0 <= dt_sec <= 2.5
        transitions.append(
            {
                "from_file": a.path.name,
                "to_file": b.path.name,
                "from_last_utc": last_a.utc_iso,
                "to_first_utc": first_b.utc_iso,
                "dt_sec": round(dt_sec, 3),
                "dist_m": round(dist_m, 2),
                "implied_speed_kmh": round(implied_kmh, 2) if implied_kmh is not None else None,
                "contiguous": contiguous,
            }
        )

    return {
        "point_count": len(merged_points),
        "span_sec": round(span_sec, 3),
        "effective_hz": round(effective_hz, 4),
        "is_strictly_monotonic": len(regressions) == 0,
        "regression_count": len(regressions),
        "regressions": regressions,
        "interval_stats": {
            "min": round(sorted_iv[0], 4) if sorted_iv else None,
            "median": round(statistics.median(sorted_iv), 4) if sorted_iv else None,
            "mean": round(statistics.mean(sorted_iv), 4) if sorted_iv else None,
            "p95": round(_percentile(sorted_iv, 95.0), 4) if sorted_iv else None,
            "max": round(sorted_iv[-1], 4) if sorted_iv else None,
        },
        "gap_threshold_sec": gap_threshold_sec,
        "gap_count": len(gaps),
        "gaps": gaps,
        "speed_stats_kmh": {
            "min": round(sorted_sp[0], 2) if sorted_sp else None,
            "median": round(statistics.median(sorted_sp), 2) if sorted_sp else None,
            "mean": round(statistics.mean(sorted_sp), 2) if sorted_sp else None,
            "p95": round(_percentile(sorted_sp, 95.0), 2) if sorted_sp else None,
            "max": round(sorted_sp[-1], 2) if sorted_sp else None,
        },
        "jump_threshold_kmh": jump_speed_kmh,
        "jump_count": len(jumps),
        "jumps": jumps,
        "transitions": transitions,
    }


def compare_with_gpx(
    gps_points: Sequence[GpsPoint],
    gpx_points: Sequence[GpxPoint],
    max_time_diff_sec: float = GPX_MATCH_MAX_TIME_DIFF_SEC,
) -> Dict[str, Any]:
    """
    將內嵌 GPS 與外部 GPX 以時間對齊並計算距離與時間偏差（僅供比對）。

    同時提供：
    1. 最近時間點配對（±max_time_diff_sec 內）的距離差與時間偏差（`insv_utc - gpx_utc`）
    2. 在 GPX 時間範圍內線性內插至內嵌 GPS 精確時刻後的距離差（排除毫秒截斷造成的位置偏移）
    """
    if not gps_points or not gpx_points:
        return {
            "gpx_point_count": len(gpx_points),
            "matched_count": 0,
            "unmatched_count": len(gps_points),
            "mean_dist_m": None,
            "median_dist_m": None,
            "p95_dist_m": None,
            "max_dist_m": None,
            "max_dist_utc": None,
            "time_offset_sec_mean": None,
            "time_offset_sec_min": None,
            "time_offset_sec_max": None,
            "interp_matched_count": 0,
            "interp_mean_dist_m": None,
            "interp_max_dist_m": None,
        }

    gpx_ts = [p.utc_dt.timestamp() for p in gpx_points]
    nearest_dists: List[float] = []
    time_offsets: List[float] = []
    max_dist_val = -1.0
    max_dist_utc: Optional[str] = None
    interp_dists: List[float] = []

    j = 0
    n_gpx = len(gpx_points)

    for pt in gps_points:
        t = pt.utc_dt.timestamp()
        while j + 1 < n_gpx and gpx_ts[j + 1] <= t:
            j += 1

        # 比較 gpx[j] 與 gpx[j+1] 找最近點
        cand_idx = j
        best_abs = abs(t - gpx_ts[j])
        if j + 1 < n_gpx:
            abs_next = abs(t - gpx_ts[j + 1])
            if abs_next < best_abs:
                cand_idx = j + 1
                best_abs = abs_next

        if best_abs <= max_time_diff_sec:
            g = gpx_points[cand_idx]
            d = haversine_m(pt.lat, pt.lon, g.lat, g.lon)
            nearest_dists.append(d)
            time_offsets.append(t - gpx_ts[cand_idx])
            if d > max_dist_val:
                max_dist_val = d
                max_dist_utc = pt.utc_iso

        # 若位於相鄰兩 GPX 點之間（且間隔 <= 5 秒），同步計算時間內插距離
        if j + 1 < n_gpx and gpx_ts[j] <= t <= gpx_ts[j + 1]:
            span = gpx_ts[j + 1] - gpx_ts[j]
            if 0.0 < span <= 5.0:
                ratio = (t - gpx_ts[j]) / span
                ilat = gpx_points[j].lat + (gpx_points[j + 1].lat - gpx_points[j].lat) * ratio
                ilon = gpx_points[j].lon + (gpx_points[j + 1].lon - gpx_points[j].lon) * ratio
                interp_dists.append(haversine_m(pt.lat, pt.lon, ilat, ilon))
            elif span == 0.0:
                interp_dists.append(haversine_m(pt.lat, pt.lon, gpx_points[j].lat, gpx_points[j].lon))

    sorted_d = sorted(nearest_dists)
    return {
        "gpx_point_count": n_gpx,
        "gpx_first_utc": format_utc_ms(gpx_points[0].utc_dt),
        "gpx_last_utc": format_utc_ms(gpx_points[-1].utc_dt),
        "matched_count": len(nearest_dists),
        "unmatched_count": len(gps_points) - len(nearest_dists),
        "mean_dist_m": round(statistics.mean(sorted_d), 3) if sorted_d else None,
        "median_dist_m": round(statistics.median(sorted_d), 3) if sorted_d else None,
        "p95_dist_m": round(_percentile(sorted_d, 95.0), 3) if sorted_d else None,
        "max_dist_m": round(sorted_d[-1], 3) if sorted_d else None,
        "max_dist_utc": max_dist_utc,
        "time_offset_sec_mean": round(statistics.mean(time_offsets), 4) if time_offsets else None,
        "time_offset_sec_median": round(statistics.median(time_offsets), 4) if time_offsets else None,
        "time_offset_sec_min": round(min(time_offsets), 4) if time_offsets else None,
        "time_offset_sec_max": round(max(time_offsets), 4) if time_offsets else None,
        "interp_matched_count": len(interp_dists),
        "interp_mean_dist_m": round(statistics.mean(interp_dists), 3) if interp_dists else None,
        "interp_max_dist_m": round(max(interp_dists), 3) if interp_dists else None,
    }


def build_start_time_payload(per_file: Sequence[InsvTelemetry]) -> Dict[str, Any]:
    """建立 `start_time.json` 結構（只回報差值，不自行校正起點）。"""
    if not per_file:
        raise ValueError("沒有任何 insv 遙測資料")

    first = per_file[0]
    creation_iso = format_utc_ms(first.creation_time_dt) if first.creation_time_dt else None
    first_gps = first.dedup_gps_points[0] if first.dedup_gps_points else None
    first_gps_iso = first_gps.utc_iso if first_gps else None
    diff_sec: Optional[float] = None
    if first.creation_time_dt is not None and first_gps is not None:
        diff_sec = round((first_gps.utc_dt - first.creation_time_dt).total_seconds(), 6)

    per_file_summary: List[Dict[str, Any]] = []
    for item in per_file:
        f_gps = item.dedup_gps_points[0] if item.dedup_gps_points else None
        l_gps = item.dedup_gps_points[-1] if item.dedup_gps_points else None
        f_diff = (
            round((f_gps.utc_dt - item.creation_time_dt).total_seconds(), 6)
            if (item.creation_time_dt is not None and f_gps is not None)
            else None
        )
        per_file_summary.append(
            {
                "filename": item.path.name,
                "creation_time": format_utc_ms(item.creation_time_dt) if item.creation_time_dt else None,
                "creation_time_raw": item.creation_time_raw,
                "duration_sec": round(item.duration_sec, 6) if item.duration_sec is not None else None,
                "first_gps_utc": f_gps.utc_iso if f_gps else None,
                "last_gps_utc": l_gps.utc_iso if l_gps else None,
                "gps_minus_creation_sec": f_diff,
            }
        )

    return {
        "source_insv": first.path.name,
        "creation_time": creation_iso,
        "creation_time_raw": first.creation_time_raw,
        "first_gps_utc": first_gps_iso,
        "gps_minus_creation_sec": diff_sec,
        "calibration_applied": False,
        "note": "未對起點進行校正，僅回報內嵌 GPS 第一筆與 creation_time 之差值；校正與否待審查決定。",
        "files": per_file_summary,
    }


def write_track_csv(out_path: Path, points: Sequence[GpsPoint]) -> None:
    """寫出 `track.csv`。"""
    with out_path.open("w", encoding="utf-8", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(["utc_time", "latitude", "longitude", "altitude_m", "speed_kmh", "heading_deg", "source_file"])
        for pt in points:
            writer.writerow(
                [
                    pt.utc_iso,
                    f"{pt.lat:.8f}",
                    f"{pt.lon:.8f}",
                    "" if pt.altitude_m is None else f"{pt.altitude_m:.4f}",
                    "" if pt.speed_kmh is None else f"{pt.speed_kmh:.4f}",
                    "" if pt.heading_deg is None else f"{pt.heading_deg:.4f}",
                    pt.source_file,
                ]
            )


def render_track_report(
    per_file: Sequence[InsvTelemetry],
    total_raw_gps: int,
    merged_points: Sequence[GpsPoint],
    quality: Dict[str, Any],
    start_payload: Dict[str, Any],
    gpx_stats: Optional[Dict[str, Any]],
    total_elapsed_sec: float,
) -> str:
    """產生 `track_report.md` Markdown 報告。"""
    lines: List[str] = []
    lines.append("# 360 影片內嵌 GPS 軌跡品質報告")
    lines.append("")
    lines.append("## 1. 摘要與讀取耗時")
    lines.append("")
    lines.append(f"- **輸入檔案數**：{len(per_file)}")
    lines.append(f"- **原始 GPS 筆數（去重前）**：{total_raw_gps}")
    lines.append(f"- **合併後 GPS 筆數（以時間去重後）**：{len(merged_points)}")
    if merged_points:
        lines.append(f"- **時間範圍（UTC）**：`{merged_points[0].utc_iso}` ～ `{merged_points[-1].utc_iso}`")
    lines.append(f"- **時間跨度**：{quality['span_sec']} 秒")
    lines.append(f"- **實際取樣率**：{quality['effective_hz']} Hz")
    lines.append(f"- **總耗時**：{total_elapsed_sec:.2f} 秒")
    lines.append("")
    lines.append("| 檔案 | 長度 (秒) | 去重前 GPS | 去重後 GPS | 實測取樣率 (Hz) | exiftool 耗時 (秒) |")
    lines.append("|---|---:|---:|---:|---:|---:|")
    for item in per_file:
        hz = 0.0
        if len(item.dedup_gps_points) >= 2:
            span = (item.dedup_gps_points[-1].utc_dt - item.dedup_gps_points[0].utc_dt).total_seconds()
            hz = (len(item.dedup_gps_points) - 1) / span if span > 0 else 0.0
        dur_str = f"{item.duration_sec:.3f}" if item.duration_sec is not None else "N/A"
        lines.append(
            f"| `{item.path.name}` | {dur_str} | {item.raw_gps_count} | {len(item.dedup_gps_points)} | {hz:.4f} | {item.elapsed_sec:.2f} |"
        )
    lines.append("")

    lines.append("## 2. 起點差值（未校正）")
    lines.append("")
    lines.append(f"- **來源檔**：`{start_payload['source_insv']}`")
    lines.append(f"- **`creation_time`**：`{start_payload['creation_time']}`（原始值：`{start_payload['creation_time_raw']}`）")
    lines.append(f"- **`first_gps_utc`**：`{start_payload['first_gps_utc']}`")
    lines.append(f"- **`gps_minus_creation_sec`**：`{start_payload['gps_minus_creation_sec']}` 秒")
    lines.append(f"- **備註**：{start_payload['note']}")
    lines.append("")

    lines.append("## 3. 品質檢查")
    lines.append("")
    lines.append("### 3.1 時間單調性")
    lines.append(f"- **是否嚴格遞增**：{'是' if quality['is_strictly_monotonic'] else '否'}")
    lines.append(f"- **倒退／非遞增筆數**：{quality['regression_count']}")
    if quality["regressions"]:
        lines.append("")
        lines.append("| 索引 | 前一點 UTC | 本點 UTC | 時間差 (秒) | 來源檔 |")
        lines.append("|---:|---|---|---:|---|")
        for r in quality["regressions"][:20]:
            lines.append(f"| {r['index']} | `{r['prev_utc']}` | `{r['curr_utc']}` | {r['dt_sec']} | `{r['prev_file']}` -> `{r['curr_file']}` |")
    lines.append("")

    iv = quality["interval_stats"]
    lines.append("### 3.2 相鄰點時間間隔分布與空洞（> 2.0 秒）")
    lines.append(
        f"- **間隔分布（秒）**：min=`{iv['min']}`, median=`{iv['median']}`, mean=`{iv['mean']}`, p95=`{iv['p95']}`, max=`{iv['max']}`"
    )
    lines.append(f"- **空洞筆數（> {quality['gap_threshold_sec']} 秒）**：{quality['gap_count']}")
    if quality["gaps"]:
        lines.append("")
        lines.append("| 索引 | 起點 UTC | 終點 UTC | 間隔 (秒) | 距離 (公尺) | 跨檔 |")
        lines.append("|---:|---|---|---:|---:|---|")
        for g in quality["gaps"][:50]:
            lines.append(
                f"| {g['index']} | `{g['prev_utc']}` | `{g['curr_utc']}` | {g['dt_sec']} | {g['dist_m']} | {'是' if g['cross_file'] else '否'} |"
            )
    lines.append("")

    sp = quality["speed_stats_kmh"]
    lines.append("### 3.3 相鄰點隱含速度與跳點（> 150.0 km/h）")
    lines.append(
        f"- **隱含速度分布（km/h）**：min=`{sp['min']}`, median=`{sp['median']}`, mean=`{sp['mean']}`, p95=`{sp['p95']}`, max=`{sp['max']}`"
    )
    lines.append(f"- **跳點筆數（> {quality['jump_threshold_kmh']} km/h）**：{quality['jump_count']}")
    if quality["jumps"]:
        lines.append("")
        lines.append("| 索引 | 起點 UTC | 終點 UTC | 間隔 (秒) | 距離 (公尺) | 隱含速度 (km/h) | 跨檔 |")
        lines.append("|---:|---|---|---:|---:|---:|---|")
        for jp in quality["jumps"][:50]:
            lines.append(
                f"| {jp['index']} | `{jp['prev_utc']}` | `{jp['curr_utc']}` | {jp['dt_sec']} | {jp['dist_m']} | {jp['implied_speed_kmh']} | {'是' if jp['cross_file'] else '否'} |"
            )
    lines.append("")

    lines.append("### 3.4 多檔軌跡銜接檢查")
    if not quality["transitions"]:
        lines.append("- 僅單一檔案，無跨檔銜接項目。")
    else:
        for tr in quality["transitions"]:
            if "reason" in tr:
                lines.append(f"- `{tr['from_file']}` -> `{tr['to_file']}`：**不銜接**（{tr['reason']}）")
            else:
                status = "銜接正常" if tr["contiguous"] else "異常（不銜接）"
                lines.append(
                    f"- `{tr['from_file']}` 末點 `{tr['from_last_utc']}` -> `{tr['to_file']}` 首點 `{tr['to_first_utc']}`："
                    f"時間差 `{tr['dt_sec']}` 秒、距離 `{tr['dist_m']}` 公尺、隱含速度 `{tr['implied_speed_kmh']}` km/h（**{status}**）"
                )
    lines.append("")

    lines.append("## 4. 外部 GPX 比對（只做比對，不參與計算）")
    lines.append("")
    if gpx_stats is None:
        lines.append("- 未提供 `--gpx`，略過比對。")
    else:
        lines.append(f"- **GPX 點數**：{gpx_stats['gpx_point_count']}（時間範圍 `{gpx_stats.get('gpx_first_utc')}` ～ `{gpx_stats.get('gpx_last_utc')}`）")
        lines.append(f"- **時間對齊配對點數（±{GPX_MATCH_MAX_TIME_DIFF_SEC} 秒內）**：{gpx_stats['matched_count']}（未配對：{gpx_stats['unmatched_count']}）")
        lines.append(
            f"- **最近時刻距離差（公尺）**：平均=`{gpx_stats['mean_dist_m']}`、中位數=`{gpx_stats['median_dist_m']}`、"
            f"P95=`{gpx_stats['p95_dist_m']}`、最大=`{gpx_stats['max_dist_m']}`（發生於 `{gpx_stats['max_dist_utc']}`）"
        )
        lines.append(
            f"- **時間偏差 `insv_utc - gpx_utc`（秒）**：平均=`{gpx_stats['time_offset_sec_mean']}`、"
            f"中位數=`{gpx_stats.get('time_offset_sec_median')}`、min=`{gpx_stats['time_offset_sec_min']}`、max=`{gpx_stats['time_offset_sec_max']}`"
        )
        lines.append(
            f"- **時間內插對齊距離差（公尺，排除毫秒差）**：配對={gpx_stats['interp_matched_count']}、"
            f"平均=`{gpx_stats['interp_mean_dist_m']}`、最大=`{gpx_stats['interp_max_dist_m']}`"
        )
    lines.append("")

    lines.append("## 5. 陀螺儀與加速度計統計（不做姿態計算）")
    lines.append("")
    lines.append("| 檔案 | 長度 (秒) | AngularVelocity 筆數 | AngularVelocity 實測率 (Hz) | Accelerometer 筆數 | Accelerometer 實測率 (Hz) |")
    lines.append("|---|---:|---:|---:|---:|---:|")
    for item in per_file:
        dur = item.duration_sec or 0.0
        ang_hz = (item.angular_velocity_count / dur) if dur > 0 else 0.0
        acc_hz = (item.accelerometer_count / dur) if dur > 0 else 0.0
        dur_str = f"{item.duration_sec:.3f}" if item.duration_sec is not None else "N/A"
        lines.append(
            f"| `{item.path.name}` | {dur_str} | {item.angular_velocity_count} | {ang_hz:.2f} | {item.accelerometer_count} | {acc_hz:.2f} |"
        )
    any_warn = False
    for item in per_file:
        for w in item.exiftool_warnings:
            if not any_warn:
                lines.append("")
                lines.append("**ExifTool 警告記錄：**")
                any_warn = True
            lines.append(f"- `{item.path.name}`: {w}")
    lines.append("")
    return "\n".join(lines)


def run_telemetry_pipeline(
    insv_paths: Sequence[Path],
    out_dir: Path,
    gpx_path: Optional[Path] = None,
    exiftool_path: Optional[str] = None,
    ffprobe_path: Optional[str] = None,
    timeout_sec: int = DEFAULT_EXIFTOOL_TIMEOUT_SEC,
) -> Dict[str, Any]:
    """執行完整遙測讀取與報表輸出流程。"""
    if not insv_paths:
        raise ValueError("必須至少指定一個 --insv 檔案")

    safe_out = validate_output_dir(out_dir)
    safe_out.mkdir(parents=True, exist_ok=True)

    t_all = time.perf_counter()
    per_file: List[InsvTelemetry] = []
    for p in insv_paths:
        per_file.append(
            extract_insv_telemetry(
                p,
                exiftool_path=exiftool_path,
                ffprobe_path=ffprobe_path,
                timeout_sec=timeout_sec,
            )
        )

    total_raw_gps = sum(item.raw_gps_count for item in per_file)
    all_points = [pt for item in per_file for pt in item.dedup_gps_points]
    merged_points = deduplicate_gps_points(all_points)

    quality = analyze_track_quality(merged_points, per_file)
    start_payload = build_start_time_payload(per_file)

    gpx_stats: Optional[Dict[str, Any]] = None
    if gpx_path is not None:
        gpx_points = parse_gpx_file(gpx_path)
        gpx_stats = compare_with_gpx(merged_points, gpx_points)

    total_elapsed = time.perf_counter() - t_all

    track_csv_path = safe_out / "track.csv"
    report_md_path = safe_out / "track_report.md"
    start_json_path = safe_out / "start_time.json"

    write_track_csv(track_csv_path, merged_points)
    start_json_path.write_text(json.dumps(start_payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    report_text = render_track_report(
        per_file=per_file,
        total_raw_gps=total_raw_gps,
        merged_points=merged_points,
        quality=quality,
        start_payload=start_payload,
        gpx_stats=gpx_stats,
        total_elapsed_sec=total_elapsed,
    )
    report_md_path.write_text(report_text, encoding="utf-8")

    return {
        "track_csv": track_csv_path,
        "track_report": report_md_path,
        "start_time_json": start_json_path,
        "total_raw_gps": total_raw_gps,
        "merged_gps_count": len(merged_points),
        "quality": quality,
        "start_time": start_payload,
        "gpx_stats": gpx_stats,
        "total_elapsed_sec": total_elapsed,
        "per_file": per_file,
    }


def parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="從 Insta360 .insv 讀取內嵌 GPS 與 IMU 統計，產出 track.csv、track_report.md 與 start_time.json"
    )
    parser.add_argument(
        "--insv",
        action="extend",
        nargs="+",
        required=True,
        help="輸入的 .insv 檔案路徑（可重複指定多個，依時間先後排序）",
    )
    parser.add_argument(
        "--gpx",
        default=None,
        help="選用的外部 .gpx 檔案路徑（只做比對，不參與計算）",
    )
    parser.add_argument(
        "--out",
        default=None,
        help="輸出資料夾（預設使用 Settings.VIDEO_PREP_OUTPUT_DIR，不得位於 repo 內或 D 槽）",
    )
    parser.add_argument(
        "--timeout",
        type=int,
        default=DEFAULT_EXIFTOOL_TIMEOUT_SEC,
        help=f"單檔 exiftool 執行逾時秒數（預設 {DEFAULT_EXIFTOOL_TIMEOUT_SEC} 秒 = 15 分鐘）",
    )
    return parser.parse_args(argv)


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = parse_args(argv)
    out_raw = args.out or Settings.VIDEO_PREP_OUTPUT_DIR
    if not out_raw:
        print("錯誤: 未指定 --out 且 Settings.VIDEO_PREP_OUTPUT_DIR 為空", file=sys.stderr)
        return 2

    insv_paths = [Path(p) for p in args.insv]
    gpx_path = Path(args.gpx) if args.gpx else None

    try:
        res = run_telemetry_pipeline(
            insv_paths=insv_paths,
            out_dir=Path(out_raw),
            gpx_path=gpx_path,
            timeout_sec=args.timeout,
        )
    except subprocess.TimeoutExpired as exc:
        print(f"錯誤: exiftool 執行逾時（超過 {args.timeout} 秒），已中止: {exc.cmd}", file=sys.stderr)
        return 3
    except Exception as exc:
        print(f"錯誤: {exc}", file=sys.stderr)
        return 1

    q = res["quality"]
    st = res["start_time"]
    print(f"完成！總耗時 {res['total_elapsed_sec']:.2f} 秒")
    print(f"  去重前 GPS: {res['total_raw_gps']} 筆 -> 去重後: {res['merged_gps_count']} 筆（實測 {q['effective_hz']} Hz）")
    print(f"  單調遞增: {q['is_strictly_monotonic']} | 空洞(>2s): {q['gap_count']} | 跳點(>150km/h): {q['jump_count']}")
    print(f"  起點: creation_time={st['creation_time']}, first_gps_utc={st['first_gps_utc']}, gps_minus_creation_sec={st['gps_minus_creation_sec']}")
    if res["gpx_stats"] is not None:
        gs = res["gpx_stats"]
        print(
            f"  GPX 比對: 配對={gs['matched_count']}, 平均距離={gs['mean_dist_m']} m, "
            f"最大距離={gs['max_dist_m']} m, 平均時間偏差={gs['time_offset_sec_mean']} s"
        )
    print(f"  輸出: {res['track_csv']}, {res['track_report']}, {res['start_time_json']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
