"""
360 全景影片抽幀模組（Task 3 / P2）

從 Insta360 Studio 匯出的全景 `.mp4`，先執行四項規格前置檢查（解析度、影格率、總長度、timecode），
任一不符即中止報錯；檢查通過後以 `ffmpeg` 輸入端 `-ss` 定位抽取指定張數的全景 JPG（`-q:v 2`），
並依精確影格時間公式 `起點 + n × 1001 / 30000` 產出 `manifest.csv`。

本模組不處理 GPS、heading、EXIF、XMP（屬第二批）。

用法：
    python -m src.video.extract --mp4 <路徑> --start-json <start_time.json> --out <資料夾> --count 60
    python -m src.video.extract --mp4 <路徑> --start-json <start_time.json> --out <資料夾> --frame-numbers-file <影格編號檔>
"""

from __future__ import annotations

import argparse
import csv
import datetime
from dataclasses import dataclass
from fractions import Fraction
import hashlib
import json
import os
from pathlib import Path
import statistics
import subprocess
import sys
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple

from src.config.settings import Settings
from src.video.telemetry import format_utc_ms, parse_utc_timestamp, validate_output_dir

DEFAULT_EXPECTED_DURATION_SEC = 2347.76
DEFAULT_DURATION_TOLERANCE_SEC = 1.0
DEFAULT_EXPECTED_TIMECODE = "09:05:56:21"
DEFAULT_PER_FRAME_TIMEOUT_SEC = 60.0
# 由軌跡推算預期長度時的容許誤差：mp4 長度與 GPS 時間跨度只會差幾秒（頭尾沒有 GPS 定位），
# 但拿錯影片會差很多（分鐘以上），所以取 max(30 秒, 跨度的 1%)
TRACK_TOLERANCE_MIN_SEC = 30.0
TRACK_TOLERANCE_RATIO = 0.01

# 續跑用的完成紀錄：每張抽完追加一行（檔名＋簽名）。簽名變了（換影片、偏移、起點、抽幀參數）就視為未完成
RESUME_LOG_NAME = ".extract_done.jsonl"
# 抽幀暫存檔前綴：先寫暫存檔再改名，避免被強制中斷時留下寫到一半的 JPG
PARTIAL_PREFIX = ".partial_"
# 抽幀參數版本：改了 ffmpeg 品質等參數時要遞增，讓舊紀錄失效
FRAME_PARAMS_VERSION = "q2-v1"


class Mp4ValidationError(ValueError):
    """抽幀前影片規格檢查失敗時拋出之例外（中止抽幀，不得靜默繼續）。"""

    def __init__(self, errors: Sequence[str]):
        self.errors = list(errors)
        msg = "抽幀前影片檢查失敗，已中止：\n" + "\n".join(f"  - {e}" for e in self.errors)
        super().__init__(msg)


@dataclass(frozen=True)
class VideoProbeInfo:
    """ffprobe 讀取到的影片關鍵中繼資料"""

    width: int
    height: int
    r_frame_rate: str
    avg_frame_rate: str
    duration_sec: float
    nb_frames: Optional[int]
    timecode: Optional[str]


@dataclass(frozen=True)
class FrameSpec:
    """單張抽幀計畫與清單記錄"""

    seq: int
    filename: str
    frame_index: int
    offset_sec: float
    utc_dt: datetime.datetime
    utc_iso: str
    start_time_source: str
    start_time_utc: str
    validation_overrides: str


def parse_fraction(rate_str: str) -> Fraction:
    """將 ffprobe 的分數影格率字串（如 '30000/1001'）解析為 Fraction。"""
    text = (rate_str or "").strip()
    if not text:
        raise ValueError("空白影格率字串")
    if "/" in text:
        num_s, den_s = text.split("/", 1)
        num, den = int(num_s), int(den_s)
        if den <= 0 or num <= 0:
            raise ValueError(f"無效影格率分數: {text}")
        return Fraction(num, den)
    val = Fraction(text)
    if val <= 0:
        raise ValueError(f"無效影格率數值: {text}")
    return val


def probe_mp4_metadata(mp4_path: Path, ffprobe_path: Optional[str] = None) -> VideoProbeInfo:
    """以 ffprobe 讀取 mp4 的解析度、影格率、總長度與第一個 timecode。"""
    if not mp4_path.is_file():
        raise FileNotFoundError(f"找不到 mp4 檔案: {mp4_path}")

    exe = ffprobe_path or Settings.FFPROBE_PATH
    cmd = [
        exe,
        "-v",
        "quiet",
        "-print_format",
        "json",
        "-show_format",
        "-show_streams",
        str(mp4_path),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", check=True)
    data = json.loads(proc.stdout or "{}")
    return parse_ffprobe_json(data)


def parse_ffprobe_json(data: Dict[str, Any]) -> VideoProbeInfo:
    """從 ffprobe JSON 結果解析 VideoProbeInfo。"""
    streams = data.get("streams") or []
    fmt = data.get("format") or {}

    video_stream: Optional[Dict[str, Any]] = None
    tmcd_timecode: Optional[str] = None

    for st in streams:
        ctype = st.get("codec_type")
        if ctype == "video" and video_stream is None:
            video_stream = st
        elif ctype == "data" and st.get("codec_tag_string") == "tmcd" and tmcd_timecode is None:
            tc = (st.get("tags") or {}).get("timecode")
            if tc:
                tmcd_timecode = str(tc).strip()

    if video_stream is None:
        raise Mp4ValidationError(["檔案中找不到任何視訊串流 (video stream)"])

    width = int(video_stream.get("width") or 0)
    height = int(video_stream.get("height") or 0)
    r_frame_rate = str(video_stream.get("r_frame_rate") or "").strip()
    avg_frame_rate = str(video_stream.get("avg_frame_rate") or "").strip()

    dur_raw = fmt.get("duration") or video_stream.get("duration")
    if dur_raw is None:
        raise Mp4ValidationError(["無法從 ffprobe 取得影片總長度 (duration)"])
    duration_sec = float(dur_raw)

    nb_frames_raw = video_stream.get("nb_frames")
    nb_frames = int(nb_frames_raw) if nb_frames_raw is not None and str(nb_frames_raw).isdigit() else None

    video_tc = (video_stream.get("tags") or {}).get("timecode")
    fmt_tc = (fmt.get("tags") or {}).get("timecode")
    timecode = str(video_tc).strip() if video_tc else (tmcd_timecode or (str(fmt_tc).strip() if fmt_tc else None))

    return VideoProbeInfo(
        width=width,
        height=height,
        r_frame_rate=r_frame_rate,
        avg_frame_rate=avg_frame_rate,
        duration_sec=duration_sec,
        nb_frames=nb_frames,
        timecode=timecode,
    )


def track_duration_sec(track_csv: Path) -> float:
    """軌跡（telemetry 的 track.csv）的時間跨度（秒）：最晚與最早 utc_time 的差。

    預期長度不再寫死某一支範例影片的數字，改由這批資料自己的軌跡推算；
    拿錯影片（長度差很多）仍會被擋下。讀不到至少兩筆有效時間就拋 ValueError。
    """
    stamps: List[datetime.datetime] = []
    with open(track_csv, "r", encoding="utf-8-sig", newline="") as handle:
        for row in csv.DictReader(handle):
            raw = (row.get("utc_time") or "").strip()
            if raw:
                stamps.append(parse_utc_timestamp(raw))
    if len(stamps) < 2:
        raise ValueError(f"軌跡檔少於兩筆有效時間，無法推算影片長度: {track_csv}")
    return (max(stamps) - min(stamps)).total_seconds()


def validate_mp4_before_extract(
    probe: VideoProbeInfo,
    expected_width: Optional[int] = None,
    expected_height: Optional[int] = None,
    frame_rate_num: Optional[int] = None,
    frame_rate_den: Optional[int] = None,
    expected_duration_sec: float = DEFAULT_EXPECTED_DURATION_SEC,
    duration_tolerance_sec: float = DEFAULT_DURATION_TOLERANCE_SEC,
    check_timecode: Optional[bool] = None,
    expected_timecode: str = DEFAULT_EXPECTED_TIMECODE,
) -> None:
    """
    抽幀前四項強制檢查，任一不符立即拋出 Mp4ValidationError：
    1. 解析度等於 expected_width × expected_height
    2. 影格率等於 frame_rate_num / frame_rate_den
    3. 總長度在 expected_duration_sec ± duration_tolerance_sec 內
    4. check_timecode 為 True 時，第一個 timecode 等於 expected_timecode
    """
    exp_w = expected_width if expected_width is not None else Settings.VIDEO_PREP_EXPECTED_WIDTH
    exp_h = expected_height if expected_height is not None else Settings.VIDEO_PREP_EXPECTED_HEIGHT
    fps_num = frame_rate_num if frame_rate_num is not None else Settings.VIDEO_PREP_FRAME_RATE_NUM
    fps_den = frame_rate_den if frame_rate_den is not None else Settings.VIDEO_PREP_FRAME_RATE_DEN
    do_tc_check = check_timecode if check_timecode is not None else Settings.VIDEO_PREP_EXPECTED_TIMECODE_CHECK

    errors: List[str] = []

    # 1. 解析度檢查
    if probe.width != exp_w or probe.height != exp_h:
        errors.append(f"解析度不符：實測 {probe.width}x{probe.height}，預期 {exp_w}x{exp_h}")

    # 2. 影格率檢查（使用精確分數比對，避免誤用 30 fps）
    expected_fps = Fraction(fps_num, fps_den)
    rate_text = probe.r_frame_rate or probe.avg_frame_rate
    try:
        actual_fps = parse_fraction(rate_text)
        if actual_fps != expected_fps:
            errors.append(f"影格率不符：實測 {rate_text} ({float(actual_fps):.6f})，預期 {fps_num}/{fps_den}")
    except ValueError as exc:
        errors.append(f"影格率無法解析：{rate_text!r} ({exc})")

    # 3. 總長度檢查
    if abs(probe.duration_sec - expected_duration_sec) > duration_tolerance_sec:
        errors.append(
            f"總長度不符：實測 {probe.duration_sec:.6f} 秒，預期 {expected_duration_sec:.2f} ± {duration_tolerance_sec:.2f} 秒"
        )

    # 4. Timecode 檢查
    if do_tc_check:
        if not probe.timecode:
            errors.append(f"找不到起始 timecode（預期 {expected_timecode}）")
        elif probe.timecode != expected_timecode:
            errors.append(f"起始 timecode 不符：實測 {probe.timecode!r}，預期 {expected_timecode!r}")

    if errors:
        raise Mp4ValidationError(errors)


def load_start_time(start_json_path: Path) -> Tuple[datetime.datetime, str, str]:
    """
    從 Task 2 產出的 `start_time.json` 讀取 `creation_time` 作為起點（不校正）。

    Returns:
        `(start_dt, start_iso, source_label)`
    """
    if not start_json_path.is_file():
        raise FileNotFoundError(f"找不到 start_time.json: {start_json_path}")

    data = json.loads(start_json_path.read_text(encoding="utf-8"))
    creation_time = data.get("creation_time")
    if not creation_time:
        raise ValueError(f"start_time.json 缺少 creation_time 欄位: {start_json_path}")

    start_dt = parse_utc_timestamp(str(creation_time))
    start_iso = format_utc_ms(start_dt)
    source_insv = data.get("source_insv")
    source_label = f"{start_json_path.name}:creation_time" + (f"({source_insv})" if source_insv else "")
    return start_dt, start_iso, source_label


def compute_frame_index(
    k: int,
    interval_sec: float = 1.0,
    frame_rate_num: int = 30000,
    frame_rate_den: int = 1001,
) -> int:
    """計算第 k 張（0-based）的目標影格編號 n = round(k × interval_sec × frame_rate_num / frame_rate_den)。"""
    exact = Fraction(k) * Fraction(str(interval_sec)) * Fraction(frame_rate_num, frame_rate_den)
    return int(round(exact))


def compute_frame_offset_sec(
    frame_index: int,
    frame_rate_num: int = 30000,
    frame_rate_den: int = 1001,
) -> Fraction:
    """精確計算影格時間偏移：offset = n × frame_rate_den / frame_rate_num（秒）。"""
    return Fraction(frame_index * frame_rate_den, frame_rate_num)


def compute_frame_utc(
    start_dt: datetime.datetime,
    frame_index: int,
    frame_rate_num: int = 30000,
    frame_rate_den: int = 1001,
) -> Tuple[datetime.datetime, float]:
    """
    依公式計算影格 UTC 時間：起點 + n × 1001 / 30000。

    Returns:
        `(frame_utc_dt, offset_sec_float)`
    """
    offset_frac = compute_frame_offset_sec(frame_index, frame_rate_num, frame_rate_den)
    offset_us = int(round(offset_frac * 1_000_000))
    frame_dt = start_dt.astimezone(datetime.timezone.utc) + datetime.timedelta(microseconds=offset_us)
    return frame_dt, float(offset_frac)


def load_frame_numbers_file(frame_numbers_path: Path) -> List[int]:
    """
    讀取指定影格編號檔（每行一個新 mp4 的非負整數影格編號；空行與 `#` 開頭行忽略）。

    保留檔案內的原始順序，不自行排序或去重，讓 manifest 的 `seq` 依檔案順序從 1 連續編號。
    """
    if not frame_numbers_path.is_file():
        raise FileNotFoundError(f"找不到影格編號檔: {frame_numbers_path}")

    numbers: List[int] = []
    for line_no, raw_line in enumerate(
        frame_numbers_path.read_text(encoding="utf-8-sig").splitlines(), start=1
    ):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        try:
            frame_idx = int(line)
        except ValueError as exc:
            raise ValueError(
                f"影格編號檔第 {line_no} 行不是有效整數: {line!r} ({frame_numbers_path})"
            ) from exc
        if frame_idx < 0:
            raise ValueError(
                f"影格編號檔第 {line_no} 行影格編號不可為負數: {frame_idx} ({frame_numbers_path})"
            )
        numbers.append(frame_idx)

    if not numbers:
        raise ValueError(f"影格編號檔中沒有任何有效影格編號: {frame_numbers_path}")
    return numbers


def build_frame_plan_from_numbers(
    frame_numbers: Sequence[int],
    start_dt: datetime.datetime,
    start_iso: str,
    start_source: str,
    frame_rate_num: Optional[int] = None,
    frame_rate_den: Optional[int] = None,
    validation_overrides: str = "",
    seq_start: int = 1,
) -> List[FrameSpec]:
    """依指定的影格編號清單建立抽幀計畫（`seq` 依輸入順序從 `seq_start` 連續編號，預設 1）。"""
    if not frame_numbers:
        raise ValueError("影格編號清單不可為空")
    if seq_start < 1:
        raise ValueError(f"--seq-start 必須為正整數 (>= 1)，目前為: {seq_start}")

    fps_num = frame_rate_num if frame_rate_num is not None else Settings.VIDEO_PREP_FRAME_RATE_NUM
    fps_den = frame_rate_den if frame_rate_den is not None else Settings.VIDEO_PREP_FRAME_RATE_DEN

    specs: List[FrameSpec] = []
    for seq, frame_index in enumerate(frame_numbers, start=seq_start):
        if frame_index < 0:
            raise ValueError(f"影格編號不可為負數: {frame_index}")
        frame_dt, offset_sec = compute_frame_utc(
            start_dt, frame_index, frame_rate_num=fps_num, frame_rate_den=fps_den
        )
        specs.append(
            FrameSpec(
                seq=seq,
                filename=f"pano_{seq:06d}.jpg",
                frame_index=frame_index,
                offset_sec=offset_sec,
                utc_dt=frame_dt,
                utc_iso=format_utc_ms(frame_dt),
                start_time_source=start_source,
                start_time_utc=start_iso,
                validation_overrides=validation_overrides,
            )
        )
    return specs


def build_frame_plan(
    count: int,
    start_dt: datetime.datetime,
    start_iso: str,
    start_source: str,
    interval_sec: Optional[float] = None,
    frame_rate_num: Optional[int] = None,
    frame_rate_den: Optional[int] = None,
    validation_overrides: str = "",
    seq_start: int = 1,
) -> List[FrameSpec]:
    """建立前 count 張的抽幀清單規格（seq 從 seq_start 起算，預設 1..count 對應 k=0..count-1）。"""
    if count <= 0:
        raise ValueError(f"--count 必須為正整數，目前為: {count}")
    if seq_start < 1:
        raise ValueError(f"--seq-start 必須為正整數 (>= 1)，目前為: {seq_start}")

    iv = interval_sec if interval_sec is not None else Settings.VIDEO_PREP_EXTRACT_INTERVAL_SEC
    fps_num = frame_rate_num if frame_rate_num is not None else Settings.VIDEO_PREP_FRAME_RATE_NUM
    fps_den = frame_rate_den if frame_rate_den is not None else Settings.VIDEO_PREP_FRAME_RATE_DEN

    specs: List[FrameSpec] = []
    for k in range(count):
        seq = seq_start + k
        n = compute_frame_index(k, interval_sec=iv, frame_rate_num=fps_num, frame_rate_den=fps_den)
        frame_dt, offset_sec = compute_frame_utc(start_dt, n, frame_rate_num=fps_num, frame_rate_den=fps_den)
        specs.append(
            FrameSpec(
                seq=seq,
                filename=f"pano_{seq:06d}.jpg",
                frame_index=n,
                offset_sec=offset_sec,
                utc_dt=frame_dt,
                utc_iso=format_utc_ms(frame_dt),
                start_time_source=start_source,
                start_time_utc=start_iso,
                validation_overrides=validation_overrides,
            )
        )
    return specs


def extract_single_frame(
    mp4_path: Path,
    offset_sec: float,
    out_jpg: Path,
    ffmpeg_path: Optional[str] = None,
    timeout_sec: float = DEFAULT_PER_FRAME_TIMEOUT_SEC,
) -> float:
    """
    使用 ffmpeg 輸入端 `-ss` 定位抽取單張 JPG（品質 `-q:v 2`），回傳單張耗時（秒）。

    不得把整支 mp4 解碼成連續影格；單張超過 timeout_sec 立即中止並拋出例外。
    """
    exe = ffmpeg_path or Settings.FFMPEG_PATH
    # 先寫成暫存檔（副檔名仍是 .jpg，ffmpeg 才認得格式），成功後原子改名；失敗或中斷不會留下半張圖
    partial = out_jpg.with_name(f"{PARTIAL_PREFIX}{out_jpg.name}")
    cmd = [
        exe,
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-ss",
        f"{offset_sec:.6f}",
        "-i",
        str(mp4_path),
        "-frames:v",
        "1",
        "-q:v",
        "2",
        "-update",
        "1",
        str(partial),
    ]
    t0 = time.perf_counter()
    try:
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
        if elapsed > timeout_sec:
            raise TimeoutError(f"單張抽幀耗時 {elapsed:.2f} 秒超過上限 {timeout_sec:.0f} 秒: {out_jpg.name}")
        if proc.returncode != 0:
            raise RuntimeError(
                f"ffmpeg 抽幀失敗 ({out_jpg.name}, exit={proc.returncode}): {proc.stderr.strip()}"
            )
        if not partial.is_file() or partial.stat().st_size == 0:
            raise RuntimeError(f"ffmpeg 執行結束但未產出有效檔案: {out_jpg}")
        os.replace(partial, out_jpg)
    finally:
        partial.unlink(missing_ok=True)  # 成功時已改名，這裡什麼都不做；失敗時清掉暫存檔
    return elapsed


def mp4_identity(mp4_path: Path) -> str:
    """影片的身分：檔名、大小、修改時間。不雜湊整支 mp4（數十 GB）。整次執行只量一次。"""
    st = mp4_path.stat()
    return f"{mp4_path.name}|{st.st_size}|{st.st_mtime_ns}"


def frame_signature(identity: str, spec: "FrameSpec") -> str:
    """
    單張抽幀的簽名：影片身分、偏移、起點與抽幀參數版本。

    為什麼要簽名：檔名只由序號決定，換了影片、間隔或起點重跑時，舊檔會被誤認為已完成。
    簽名不符就重抽，不會把別的影格悄悄混進來。
    """
    raw = f"{identity}|{spec.offset_sec:.6f}|{spec.start_time_utc}|{FRAME_PARAMS_VERSION}"
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()


def load_done_signatures(log_path: Path) -> Dict[str, str]:
    """讀完成紀錄；同一檔名以最後一筆為準。被中斷而殘缺的最後一行直接略過。"""
    done: Dict[str, str] = {}
    if not log_path.is_file():
        return done
    with log_path.open("r", encoding="utf-8", errors="replace") as f:
        for line in f:
            try:
                rec = json.loads(line)
                done[rec["file"]] = rec["sig"]
            except (ValueError, KeyError, TypeError):
                continue
    return done


def is_valid_frame(jpg: Path, size: Optional[int] = None) -> bool:
    """已存在的抽幀檔是否可信：大小大於 0 且以 JPEG 檔頭（FFD8）開頭。

    呼叫端已經從目錄列表拿到大小時傳 `size`，就不再另外 `stat`（掛載資料夾上每次約 6 毫秒）。
    """
    try:
        if size is None:
            if not jpg.is_file():
                return False
            size = jpg.stat().st_size
        if size == 0:
            return False
        with jpg.open("rb") as f:
            return f.read(2) == b"\xff\xd8"
    except OSError:
        return False


def existing_frame_sizes(folder: Path) -> Dict[str, int]:
    """輸出資料夾內已有的影格（檔名 → 大小）。單次 `scandir`，不含暫存檔。"""
    sizes: Dict[str, int] = {}
    with os.scandir(folder) as entries:
        for entry in entries:
            if entry.name.endswith(".jpg") and not entry.name.startswith(PARTIAL_PREFIX) and entry.is_file():
                sizes[entry.name] = entry.stat().st_size
    return sizes


def write_manifest_csv(manifest_path: Path, specs: Sequence[FrameSpec]) -> None:
    """寫出 `manifest.csv`。"""
    with manifest_path.open("w", encoding="utf-8", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(
            [
                "filename",
                "seq",
                "frame_index",
                "utc_time",
                "offset_sec",
                "start_time_source",
                "start_time_utc",
                "validation_overrides",
            ]
        )
        for sp in specs:
            writer.writerow(
                [
                    sp.filename,
                    sp.seq,
                    sp.frame_index,
                    sp.utc_iso,
                    f"{sp.offset_sec:.6f}",
                    sp.start_time_source,
                    sp.start_time_utc,
                    sp.validation_overrides,
                ]
            )


def run_extract_pipeline(
    mp4_path: Path,
    start_json_path: Path,
    out_dir: Path,
    count: Optional[int] = 60,
    interval_sec: Optional[float] = None,
    expected_duration_sec: float = DEFAULT_EXPECTED_DURATION_SEC,
    duration_tolerance_sec: float = DEFAULT_DURATION_TOLERANCE_SEC,
    check_timecode: Optional[bool] = None,
    expected_timecode: str = DEFAULT_EXPECTED_TIMECODE,
    per_frame_timeout_sec: float = DEFAULT_PER_FRAME_TIMEOUT_SEC,
    ffmpeg_path: Optional[str] = None,
    ffprobe_path: Optional[str] = None,
    duration_overridden: bool = False,
    timecode_overridden: bool = False,
    frame_numbers_file: Optional[Path] = None,
    seq_start: int = 1,
    resume: bool = True,
) -> Dict[str, Any]:
    """
    執行完整抽幀流程：檢查路徑安全 → 驗證 mp4 → 計算影格計畫 → 逐張抽幀 → 寫出 manifest.csv。

    resume=True（預設）時，輸出資料夾內「檔案有效且完成紀錄的簽名相符」的影格會略過，中斷後重跑只補剩下的。
    簽名不符（換影片、偏移或起點）或沒有紀錄的影格一律重抽。resume=False 忽略並清除既有紀錄，全部重抽。
    """
    safe_out = validate_output_dir(out_dir)

    probe = probe_mp4_metadata(mp4_path, ffprobe_path=ffprobe_path)
    validate_mp4_before_extract(
        probe=probe,
        expected_duration_sec=expected_duration_sec,
        duration_tolerance_sec=duration_tolerance_sec,
        check_timecode=check_timecode,
        expected_timecode=expected_timecode,
    )

    start_dt, start_iso, start_source = load_start_time(start_json_path)

    override_notes: List[str] = []
    if duration_overridden:
        override_notes.append(f"expected_duration_sec={expected_duration_sec}±{duration_tolerance_sec}")
    if timecode_overridden:
        do_tc = check_timecode if check_timecode is not None else Settings.VIDEO_PREP_EXPECTED_TIMECODE_CHECK
        override_notes.append(f"timecode_check={do_tc},expected_timecode={expected_timecode}")
    overrides_str = ";".join(override_notes)

    if frame_numbers_file is not None:
        frame_numbers = load_frame_numbers_file(frame_numbers_file)
        specs = build_frame_plan_from_numbers(
            frame_numbers=frame_numbers,
            start_dt=start_dt,
            start_iso=start_iso,
            start_source=start_source,
            validation_overrides=overrides_str,
            seq_start=seq_start,
        )
        # 檢查所有指定影格編號皆位於影片總影格數與總長度範圍內
        range_errors: List[str] = []
        if probe.nb_frames is not None:
            out_of_frames = [sp.frame_index for sp in specs if sp.frame_index >= probe.nb_frames]
            if out_of_frames:
                preview = ", ".join(str(x) for x in out_of_frames[:10])
                suffix = f" ...（共 {len(out_of_frames)} 個）" if len(out_of_frames) > 10 else ""
                range_errors.append(
                    f"影格編號超出影片總影格數（nb_frames={probe.nb_frames}，有效範圍 0..{probe.nb_frames - 1}）：{preview}{suffix}"
                )
        out_of_duration = [sp for sp in specs if sp.offset_sec > probe.duration_sec]
        if out_of_duration:
            worst = max(out_of_duration, key=lambda s: s.offset_sec)
            range_errors.append(
                f"指定影格偏移超出影片總長度：影格 {worst.frame_index} 偏移 {worst.offset_sec:.3f} 秒 > 影片長度 {probe.duration_sec:.3f} 秒"
            )
        if range_errors:
            raise Mp4ValidationError(range_errors)
    else:
        effective_count = 60 if count is None else count
        specs = build_frame_plan(
            count=effective_count,
            start_dt=start_dt,
            start_iso=start_iso,
            start_source=start_source,
            interval_sec=interval_sec,
            validation_overrides=overrides_str,
            seq_start=seq_start,
        )

        # 檢查最後一張不得超過影片總長度
        if specs[-1].offset_sec > probe.duration_sec:
            raise Mp4ValidationError(
                [
                    f"抽幀範圍超出影片總長度：最後一張偏移 {specs[-1].offset_sec:.3f} 秒 > 影片長度 {probe.duration_sec:.3f} 秒"
                ]
            )

    safe_out.mkdir(parents=True, exist_ok=True)
    # 上次被強制中斷時殘留的暫存檔一律清掉（它們不可信，也不應被後續步驟當成影格）
    for stale in safe_out.glob(f"{PARTIAL_PREFIX}*.jpg"):
        stale.unlink(missing_ok=True)

    log_path = safe_out / RESUME_LOG_NAME
    if not resume:
        log_path.unlink(missing_ok=True)
    done = load_done_signatures(log_path) if resume else {}
    identity = mp4_identity(mp4_path)  # 整次執行只量一次
    existing = existing_frame_sizes(safe_out) if done else {}  # 單次 scandir，不逐張 stat

    t_all = time.perf_counter()
    per_frame_elapsed: List[float] = []
    file_sizes: List[int] = []
    skipped = 0

    with log_path.open("a", encoding="utf-8") as log:
        for sp in specs:
            jpg_path = safe_out / sp.filename
            sig = frame_signature(identity, sp)
            if done.get(sp.filename) == sig and sp.filename in existing and is_valid_frame(jpg_path, existing[sp.filename]):
                skipped += 1
                file_sizes.append(existing[sp.filename])
                continue
            dt = extract_single_frame(
                mp4_path=mp4_path,
                offset_sec=sp.offset_sec,
                out_jpg=jpg_path,
                ffmpeg_path=ffmpeg_path,
                timeout_sec=per_frame_timeout_sec,
            )
            per_frame_elapsed.append(dt)
            file_sizes.append(jpg_path.stat().st_size)
            # 圖已就位才記一筆；中斷在兩者之間只會造成多抽一次，不會誤判為完成
            log.write(json.dumps({"file": sp.filename, "sig": sig}) + "\n")
            log.flush()

    manifest_path = safe_out / "manifest.csv"
    write_manifest_csv(manifest_path, specs)
    total_elapsed = time.perf_counter() - t_all

    deltas = [
        (specs[i].utc_dt - specs[i - 1].utc_dt).total_seconds()
        for i in range(1, len(specs))
    ]

    return {
        "out_dir": safe_out,
        "manifest_csv": manifest_path,
        "probe": probe,
        "count": len(specs),
        "extracted_count": len(specs) - skipped,
        "skipped_count": skipped,
        "specs": specs,
        "total_elapsed_sec": total_elapsed,
        "per_frame_elapsed_sec": per_frame_elapsed,
        "file_sizes_bytes": file_sizes,
        "delta_sec_min": round(min(deltas), 6) if deltas else None,
        "delta_sec_max": round(max(deltas), 6) if deltas else None,
        "delta_sec_mean": round(statistics.mean(deltas), 6) if deltas else None,
    }


def parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="從全景 mp4 依 29.97 fps 精確影格公式抽幀並產出 manifest.csv"
    )
    parser.add_argument("--mp4", required=True, help="Studio 匯出的全景 .mp4 檔案路徑")
    parser.add_argument("--start-json", required=True, help="Task 2 產出的 start_time.json 路徑")
    parser.add_argument(
        "--out",
        default=None,
        help="輸出資料夾（預設為 Settings.VIDEO_PREP_OUTPUT_DIR/frames，不得位於 repo 內或 D 槽）",
    )
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument(
        "--count",
        type=int,
        default=None,
        help="抽取張數（預設 60，與 --frame-numbers-file 互斥）",
    )
    mode_group.add_argument(
        "--frame-numbers-file",
        default=None,
        help="指定要抽取的新 mp4 影格編號檔（每行一個整數，空行與 # 開頭行忽略；與 --count 互斥）",
    )
    parser.add_argument(
        "--interval",
        type=float,
        default=None,
        help="抽幀間隔秒數（預設使用 Settings.VIDEO_PREP_EXTRACT_INTERVAL_SEC）",
    )
    parser.add_argument(
        "--expected-duration",
        type=float,
        default=None,
        help=f"覆蓋預期影片長度秒數（預設 {DEFAULT_EXPECTED_DURATION_SEC} 秒，覆蓋會記錄於清單）",
    )
    parser.add_argument(
        "--expected-duration-from-track",
        default=None,
        metavar="TRACK_CSV",
        help=(
            "用軌跡檔（telemetry 的 track.csv）的時間跨度當預期影片長度，不使用寫死的範例值；"
            f"未指定 --duration-tolerance 時容許誤差取 max({TRACK_TOLERANCE_MIN_SEC:.0f} 秒, 跨度的 "
            f"{TRACK_TOLERANCE_RATIO * 100:.0f}%%)。不能與 --expected-duration 並用"
        ),
    )
    parser.add_argument(
        "--duration-tolerance",
        type=float,
        default=None,
        help=f"總長度允許誤差秒數（預設 ±{DEFAULT_DURATION_TOLERANCE_SEC} 秒；搭配 --expected-duration-from-track 時見該參數說明）",
    )
    parser.add_argument(
        "--expected-timecode",
        default=None,
        help=f"覆蓋預期起始 timecode（預設 {DEFAULT_EXPECTED_TIMECODE}，覆蓋會記錄於清單）",
    )
    parser.add_argument(
        "--no-timecode-check",
        action="store_true",
        help="覆蓋設定以跳過起始 timecode 檢查（覆蓋會記錄於清單）",
    )
    parser.add_argument(
        "--per-frame-timeout",
        type=float,
        default=DEFAULT_PER_FRAME_TIMEOUT_SEC,
        help=f"單張 ffmpeg 抽幀逾時秒數（預設 {DEFAULT_PER_FRAME_TIMEOUT_SEC:.0f} 秒）",
    )
    parser.add_argument(
        "--seq-start",
        type=int,
        default=1,
        help="輸出檔名 pano_{seq:06d}.jpg 與 manifest.csv 的 seq 起始序號（預設 1，分段抽幀用）",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="忽略並清除既有的完成紀錄，全部重抽（預設會略過已抽好且簽名相符的影格，供中斷後續跑）",
    )
    args = parser.parse_args(argv)
    if args.frame_numbers_file is None and args.count is None:
        args.count = 60
    return args


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = parse_args(argv)
    if args.out:
        out_dir = Path(args.out)
    elif Settings.VIDEO_PREP_OUTPUT_DIR:
        out_dir = Path(Settings.VIDEO_PREP_OUTPUT_DIR) / "frames"
    else:
        print("錯誤: 未指定 --out 且 Settings.VIDEO_PREP_OUTPUT_DIR 為空", file=sys.stderr)
        return 2

    if args.expected_duration is not None and args.expected_duration_from_track:
        print("錯誤: --expected-duration 與 --expected-duration-from-track 不能並用", file=sys.stderr)
        return 2
    duration_overridden = args.expected_duration is not None
    expected_duration = args.expected_duration if duration_overridden else DEFAULT_EXPECTED_DURATION_SEC
    duration_tolerance = args.duration_tolerance if args.duration_tolerance is not None else DEFAULT_DURATION_TOLERANCE_SEC
    if args.expected_duration_from_track:
        try:
            expected_duration = track_duration_sec(Path(args.expected_duration_from_track))
        except (OSError, ValueError) as exc:
            print(f"錯誤: 無法由軌跡推算預期影片長度: {exc}", file=sys.stderr)
            return 2
        duration_overridden = True
        if args.duration_tolerance is None:
            duration_tolerance = max(TRACK_TOLERANCE_MIN_SEC, expected_duration * TRACK_TOLERANCE_RATIO)
        print(f"預期影片長度由軌跡推算: {expected_duration:.2f} ± {duration_tolerance:.2f} 秒")

    timecode_overridden = (args.expected_timecode is not None) or bool(args.no_timecode_check)
    expected_timecode = args.expected_timecode if args.expected_timecode is not None else DEFAULT_EXPECTED_TIMECODE
    check_tc = False if args.no_timecode_check else None

    frame_numbers_file = Path(args.frame_numbers_file) if args.frame_numbers_file else None

    try:
        res = run_extract_pipeline(
            mp4_path=Path(args.mp4),
            start_json_path=Path(args.start_json),
            out_dir=out_dir,
            count=args.count,
            interval_sec=args.interval,
            expected_duration_sec=expected_duration,
            duration_tolerance_sec=duration_tolerance,
            check_timecode=check_tc,
            expected_timecode=expected_timecode,
            per_frame_timeout_sec=args.per_frame_timeout,
            duration_overridden=duration_overridden,
            timecode_overridden=timecode_overridden,
            frame_numbers_file=frame_numbers_file,
            seq_start=args.seq_start,
            resume=not args.force,
        )
    except Mp4ValidationError as exc:
        print(f"錯誤: {exc}", file=sys.stderr)
        return 2
    except (subprocess.TimeoutExpired, TimeoutError) as exc:
        print(f"錯誤: ffmpeg 單張抽幀逾時（超過 {args.per_frame_timeout:.0f} 秒），已中止: {exc}", file=sys.stderr)
        return 3
    except Exception as exc:
        print(f"錯誤: {exc}", file=sys.stderr)
        return 1

    sizes = res["file_sizes_bytes"]
    print(f"完成！共 {res['count']} 張，總耗時 {res['total_elapsed_sec']:.2f} 秒")
    if res["skipped_count"]:
        print(f"  續跑：略過已完成的 {res['skipped_count']} 張，本次新抽 {res['extracted_count']} 張")
    print(
        f"  檔案大小範圍: {min(sizes):,} ~ {max(sizes):,} bytes "
        f"({min(sizes)/1024/1024:.2f} ~ {max(sizes)/1024/1024:.2f} MB)"
    )
    elapsed = res["per_frame_elapsed_sec"]
    if elapsed:  # 全部略過時沒有本次耗時可統計
        print(
            f"  單張耗時範圍: {min(elapsed):.2f} ~ {max(elapsed):.2f} 秒 "
            f"(平均 {statistics.mean(elapsed):.2f} 秒)"
        )
    print(
        f"  相鄰張時間差: min={res['delta_sec_min']} s, max={res['delta_sec_max']} s, mean={res['delta_sec_mean']} s"
    )
    print(f"  清單: {res['manifest_csv']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
