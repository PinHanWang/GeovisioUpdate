"""
360 全景影像中繼資料寫入（EXIF / XMP-GPano）與標準 JSONL 輸出模組（第二批 Task 2 / P4 前半）

行為：
1. 複製 `--frames` 內原圖至 `--out` 並改名為 `{keyname}.jpg`（絕不修改原檔；重跑時清除舊輸出不累積）
2. 以 `exiftool` argfile 批次寫入 UTC 時間、GPS、方位角（heading 空值不寫）與 3 個指定 XMP-GPano 標籤
3. 寫入後以 `exiftool` 批次讀回驗證全部標籤與未重新壓縮檢查，任一張不符立即中止
4. 輸出標準公定格式 `records.jsonl`（嚴格限定 7 欄位，heading 空值時省略該鍵）

用法：
    python -m src.video.embed_metadata --geo F:\\pano_prep\\geo\\geo.csv --frames F:\\pano_prep\\frames --out F:\\pano_prep\\pano_out [--sequence-id <字串>]
"""

from __future__ import annotations

import argparse
import csv
from dataclasses import dataclass
import json
import math
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple

from src.config.settings import Settings
from src.video.geo_align import circular_diff_deg
from src.video.telemetry import format_utc_ms, parse_utc_timestamp, validate_output_dir

LAT_LON_TOLERANCE_DEG = 1e-6
ALTITUDE_TOLERANCE_M = 0.01
HEADING_TOLERANCE_DEG = 0.01
MAX_METADATA_SIZE_DELTA_BYTES = 65536  # 純插入 EXIF/XMP 合理大小上限（64 KB）

_INSV_TS_RE = re.compile(r"(\d{8})_(\d{6})")


class MetadataVerificationError(RuntimeError):
    """寫入後讀回比對任一欄位或未壓縮檢查失敗時拋出並中止。"""

    def __init__(self, errors: Sequence[str]):
        self.errors = list(errors)
        msg = "中繼資料讀回驗證失敗，已中止：\n" + "\n".join(f"  - {e}" for e in self.errors[:20])
        if len(self.errors) > 20:
            msg += f"\n  ...（共 {len(self.errors)} 項錯誤）"
        super().__init__(msg)


@dataclass(frozen=True)
class GeoInputRow:
    """來自 `geo.csv` 的單張影格資料"""

    filename: str
    seq: int
    utc_iso: str
    lat: float
    lon: float
    altitude_m: Optional[float]
    speed_kmh: Optional[float]
    heading_deg: Optional[float]
    heading_source: str


@dataclass(frozen=True)
class EmbedTarget:
    """單張待寫入複本與對應鍵值"""

    row: GeoInputRow
    keyname: str
    src_path: Path
    dst_path: Path
    before_size_bytes: int
    expected_dt_exif: str  # YYYY:MM:DD HH:MM:SS
    expected_subsec: str   # MMM（3 碼毫秒）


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


def build_keyname(utc_iso: str, seq: int) -> str:
    """
    產生 360 照片 `keyname`：`YYYYMMDDHHMMSSMMM_NNNNNNNNN`。

    時間部分一律採用該張影格的 UTC 擷取時間（毫秒），後段為 9 位補零影格序號。
    """
    if seq < 0:
        raise ValueError(f"序號不可為負數: {seq}")
    dt = parse_utc_timestamp(utc_iso)
    norm_iso = format_utc_ms(dt)
    # norm_iso 格式固定為 YYYY-MM-DDTHH:MM:SS.mmmZ
    ts_part = (
        norm_iso[0:4]
        + norm_iso[5:7]
        + norm_iso[8:10]
        + norm_iso[11:13]
        + norm_iso[14:16]
        + norm_iso[17:19]
        + norm_iso[20:23]
    )
    return f"{ts_part}_{seq:09d}"


def split_utc_exif_parts(utc_iso: str) -> Tuple[str, str, str]:
    """
    將 UTC 時間字串拆為 `(exif_datetime, subsec_ms, canonical_iso_z)`。

    例如 `2025-05-27T02:50:16.001Z` → `("2025:05:27 02:50:16", "001", "2025-05-27T02:50:16.001Z")`。
    """
    dt = parse_utc_timestamp(utc_iso)
    norm = format_utc_ms(dt)
    exif_dt = f"{norm[0:4]}:{norm[5:7]}:{norm[8:10]} {norm[11:19]}"
    subsec = norm[20:23]
    return exif_dt, subsec, norm


def load_geo_csv(geo_csv_path: Path) -> List[GeoInputRow]:
    """讀取 Task 1 產出的 `geo.csv`。"""
    if not geo_csv_path.is_file():
        raise FileNotFoundError(f"找不到 geo.csv: {geo_csv_path}")

    rows: List[GeoInputRow] = []
    with geo_csv_path.open("r", encoding="utf-8", newline="") as f:
        reader = csv.DictReader(f)
        for idx, r in enumerate(reader, start=2):
            fn = (r.get("filename") or "").strip()
            seq_s = (r.get("seq") or "").strip()
            utc_s = (r.get("utc_time") or "").strip()
            lat = _parse_opt_float(r.get("lat"))
            lon = _parse_opt_float(r.get("lon"))
            if not fn or not seq_s or not utc_s or lat is None or lon is None:
                raise ValueError(f"geo.csv 第 {idx} 行缺少必填欄位 (filename/seq/utc_time/lat/lon)")
            rows.append(
                GeoInputRow(
                    filename=fn,
                    seq=int(seq_s),
                    utc_iso=utc_s,
                    lat=lat,
                    lon=lon,
                    altitude_m=_parse_opt_float(r.get("altitude_m")),
                    speed_kmh=_parse_opt_float(r.get("speed_kmh")),
                    heading_deg=_parse_opt_float(r.get("heading_deg")),
                    heading_source=(r.get("heading_source") or "").strip(),
                )
            )
    if not rows:
        raise ValueError("geo.csv 沒有任何記錄")
    return rows


def derive_default_sequence_id(
    rows: Sequence[GeoInputRow],
    geo_csv_path: Optional[Path] = None,
    start_json_path: Optional[Path] = None,
) -> str:
    """
    推算預設 `sequence_id`：`pano_{起始日期}_{insv 檔名時間}`（例如 `pano_20250527_105015`）。

    優先從 `start_time.json` 的 `source_insv` 擷取日期與檔名時間；
    找不到時退回第一張影格的 UTC 起始日期與時間。
    """
    candidates: List[Path] = []
    if start_json_path is not None:
        candidates.append(start_json_path)
    elif geo_csv_path is not None:
        candidates.append(geo_csv_path.parent.parent / "start_time.json")
        candidates.append(geo_csv_path.parent / "start_time.json")

    for cand in candidates:
        if cand.is_file():
            try:
                data = json.loads(cand.read_text(encoding="utf-8"))
                src_insv = str(data.get("source_insv") or "")
                m = _INSV_TS_RE.search(src_insv)
                if m:
                    return f"pano_{m.group(1)}_{m.group(2)}"
            except Exception:
                pass

    dt = parse_utc_timestamp(rows[0].utc_iso)
    return dt.strftime("pano_%Y%m%d_%H%M%S")


def build_jsonl_record(
    row: GeoInputRow,
    keyname: str,
    sequence_id: str,
    sequence_title: Optional[str] = None,
) -> Dict[str, Any]:
    """
    建立單行標準 JSONL 字典。

    嚴格限定欄位與順序：`keyname, capture_time, lon, lat, [heading], sequence_id, [sequence_title], semantics`。
    - `heading` 取小數 1 位；空值時**省略該欄位**，不寫 `null`。
    - `sequence_title` 僅於給定時加入；不給時省略該欄位，輸出與舊版逐字相同。
    - `semantics` 含 `speed`（取整數字串 km/h）。
    - 不得有其他欄位。
    """
    _, _, canonical_iso = split_utc_exif_parts(row.utc_iso)
    rec: Dict[str, Any] = {
        "keyname": keyname,
        "capture_time": canonical_iso,
        "lon": round(row.lon, 8),
        "lat": round(row.lat, 8),
    }
    if row.heading_deg is not None:
        hdg = round(row.heading_deg, 1) % 360.0
        if hdg == 0.0:
            hdg = 0.0  # 避免 -0.0
        rec["heading"] = hdg
    rec["sequence_id"] = sequence_id
    if sequence_title is not None:
        cleaned_title = sequence_title.strip()
        if not cleaned_title:
            raise ValueError("--sequence-title 不可為空白字串")
        rec["sequence_title"] = cleaned_title
    semantics: List[Dict[str, str]] = []
    if row.speed_kmh is not None:
        semantics.append({"key": "speed", "value": str(int(round(row.speed_kmh)))})
    rec["semantics"] = semantics
    return rec


def build_exiftool_write_argfile_lines(
    targets: Sequence[EmbedTarget],
    full_pano_width: Optional[int] = None,
    full_pano_height: Optional[int] = None,
) -> List[str]:
    """
    產生 `exiftool -@ argfile` 批次寫入內容（每張以 `-execute` 分隔）。

    只寫入規定標籤，不寫任何其他 GPano 欄位，亦不寫 `PoseHeadingDegrees`。
    """
    pano_w = full_pano_width if full_pano_width is not None else Settings.VIDEO_PREP_EXPECTED_WIDTH
    pano_h = full_pano_height if full_pano_height is not None else Settings.VIDEO_PREP_EXPECTED_HEIGHT

    lines: List[str] = []
    for t in targets:
        r = t.row
        lat_ref = "N" if r.lat >= 0 else "S"
        lon_ref = "E" if r.lon >= 0 else "W"

        lines.append("-overwrite_original")
        lines.append(f"-DateTimeOriginal={t.expected_dt_exif}")
        lines.append(f"-SubSecTimeOriginal={t.expected_subsec}")
        lines.append("-OffsetTimeOriginal=+00:00")
        lines.append(f"-GPSLatitude={abs(r.lat):.8f}")
        lines.append(f"-GPSLatitudeRef={lat_ref}")
        lines.append(f"-GPSLongitude={abs(r.lon):.8f}")
        lines.append(f"-GPSLongitudeRef={lon_ref}")

        if r.altitude_m is not None:
            alt_ref = 0 if r.altitude_m >= 0 else 1
            lines.append(f"-GPSAltitude={abs(r.altitude_m):.4f}")
            lines.append(f"-GPSAltitudeRef#={alt_ref}")

        if r.heading_deg is not None:
            lines.append(f"-GPSImgDirection={r.heading_deg:.4f}")
            lines.append("-GPSImgDirectionRef=T")

        lines.append("-XMP-GPano:ProjectionType=equirectangular")
        lines.append(f"-XMP-GPano:FullPanoWidthPixels={pano_w}")
        lines.append(f"-XMP-GPano:FullPanoHeightPixels={pano_h}")
        lines.append(str(t.dst_path))
        lines.append("-execute")
    return lines


def run_exiftool_batch_write(
    targets: Sequence[EmbedTarget],
    exiftool_path: Optional[str] = None,
    full_pano_width: Optional[int] = None,
    full_pano_height: Optional[int] = None,
) -> None:
    """透過暫存 argfile 單次啟動 exiftool 批次寫入所有複本的中繼資料。"""
    exe = exiftool_path or Settings.EXIFTOOL_PATH
    arg_lines = build_exiftool_write_argfile_lines(
        targets,
        full_pano_width=full_pano_width,
        full_pano_height=full_pano_height,
    )
    with tempfile.TemporaryDirectory() as tmp:
        argfile = Path(tmp) / "write.args"
        argfile.write_text("\n".join(arg_lines) + "\n", encoding="utf-8")
        cmd = [exe, "-charset", "filename=utf8", "-@", str(argfile)]
        proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", check=False)
        if proc.returncode != 0:
            raise RuntimeError(f"exiftool 批次寫入失敗 (exit={proc.returncode}): {proc.stderr.strip()}")


def run_exiftool_batch_readback(
    targets: Sequence[EmbedTarget],
    exiftool_path: Optional[str] = None,
) -> Dict[str, Dict[str, Any]]:
    """批次讀回所有目標檔的關鍵 EXIF / XMP / 尺寸欄位，回傳 `{檔名: tag_dict}`。"""
    exe = exiftool_path or Settings.EXIFTOOL_PATH
    tags = [
        "-j",
        "-n",
        "-s",
        "-DateTimeOriginal",
        "-SubSecTimeOriginal",
        "-OffsetTimeOriginal",
        "-GPSLatitude",
        "-GPSLatitudeRef",
        "-GPSLongitude",
        "-GPSLongitudeRef",
        "-GPSAltitude",
        "-GPSAltitudeRef",
        "-GPSImgDirection",
        "-GPSImgDirectionRef",
        "-XMP-GPano:ProjectionType",
        "-XMP-GPano:FullPanoWidthPixels",
        "-XMP-GPano:FullPanoHeightPixels",
        "-XMP-GPano:PoseHeadingDegrees",
        "-ImageWidth",
        "-ImageHeight",
    ]
    with tempfile.TemporaryDirectory() as tmp:
        argfile = Path(tmp) / "read.args"
        argfile.write_text("\n".join(tags + [str(t.dst_path) for t in targets]) + "\n", encoding="utf-8")
        cmd = [exe, "-charset", "filename=utf8", "-@", str(argfile)]
        proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", check=False)
        if proc.returncode != 0:
            raise RuntimeError(f"exiftool 讀回驗證執行失敗 (exit={proc.returncode}): {proc.stderr.strip()}")
        entries = json.loads(proc.stdout or "[]")

    result: Dict[str, Dict[str, Any]] = {}
    for entry in entries:
        src = str(entry.get("SourceFile") or "")
        result[Path(src).name] = entry
    return result


def verify_readback_metadata(
    targets: Sequence[EmbedTarget],
    readback_by_name: Dict[str, Dict[str, Any]],
    expected_width: Optional[int] = None,
    expected_height: Optional[int] = None,
    actual_sizes_by_name: Optional[Dict[str, int]] = None,
) -> Dict[str, Any]:
    """
    逐張比對讀回的中繼資料與未重新壓縮指標，任一項不符拋出 MetadataVerificationError。

    比對條件：
    - `DateTimeOriginal`、`SubSecTimeOriginal`（毫秒一致）、`OffsetTimeOriginal == "+00:00"`
    - `GPSLatitude` / `GPSLongitude` 容差 1e-6，且 Ref 一致
    - `GPSAltitude` 容差 0.01，且 Ref 一致
    - `GPSImgDirection` 容差 0.01 且 Ref == "T"；heading 空值時兩標籤皆不得存在
    - `XMP-GPano`: ProjectionType / FullPanoWidthPixels / FullPanoHeightPixels 精確吻合，且無 PoseHeadingDegrees
    - 影像尺寸等於預期寬高，且檔案大小變化量落在 `(0, MAX_METADATA_SIZE_DELTA_BYTES]`（確認未重壓縮）
    """
    exp_w = expected_width if expected_width is not None else Settings.VIDEO_PREP_EXPECTED_WIDTH
    exp_h = expected_height if expected_height is not None else Settings.VIDEO_PREP_EXPECTED_HEIGHT

    errors: List[str] = []
    size_deltas: List[int] = []

    for t in targets:
        fname = t.dst_path.name
        r = t.row
        meta = readback_by_name.get(fname)
        if meta is None:
            errors.append(f"{fname}: 讀回結果中缺少此檔案")
            continue

        # 1. 時間檢查（UTC 精確到毫秒）
        if str(meta.get("DateTimeOriginal", "")) != t.expected_dt_exif:
            errors.append(
                f"{fname}: DateTimeOriginal 不符 (實測={meta.get('DateTimeOriginal')!r}, 預期={t.expected_dt_exif!r})"
            )
        raw_subsec = meta.get("SubSecTimeOriginal")
        subsec_str = f"{raw_subsec:03d}" if isinstance(raw_subsec, int) else str(raw_subsec or "")
        if subsec_str != t.expected_subsec:
            errors.append(
                f"{fname}: SubSecTimeOriginal 不符 (實測={raw_subsec!r}, 預期={t.expected_subsec!r})"
            )
        if str(meta.get("OffsetTimeOriginal", "")) != "+00:00":
            errors.append(
                f"{fname}: OffsetTimeOriginal 不符 (實測={meta.get('OffsetTimeOriginal')!r}, 預期='+00:00')"
            )

        # 2. GPS 經緯度檢查（容差 1e-6）
        exp_lat_ref = "N" if r.lat >= 0 else "S"
        exp_lon_ref = "E" if r.lon >= 0 else "W"
        actual_lat = meta.get("GPSLatitude")
        actual_lon = meta.get("GPSLongitude")
        if actual_lat is None or abs(float(actual_lat) - r.lat) > LAT_LON_TOLERANCE_DEG:
            errors.append(f"{fname}: GPSLatitude 超出容差 (實測={actual_lat}, 預期={r.lat})")
        if str(meta.get("GPSLatitudeRef", "")) != exp_lat_ref:
            errors.append(f"{fname}: GPSLatitudeRef 不符 (實測={meta.get('GPSLatitudeRef')!r}, 預期={exp_lat_ref!r})")
        if actual_lon is None or abs(float(actual_lon) - r.lon) > LAT_LON_TOLERANCE_DEG:
            errors.append(f"{fname}: GPSLongitude 超出容差 (實測={actual_lon}, 預期={r.lon})")
        if str(meta.get("GPSLongitudeRef", "")) != exp_lon_ref:
            errors.append(f"{fname}: GPSLongitudeRef 不符 (實測={meta.get('GPSLongitudeRef')!r}, 預期={exp_lon_ref!r})")

        # 3. 高度檢查
        if r.altitude_m is not None:
            actual_alt = meta.get("GPSAltitude")
            exp_alt_ref = 0 if r.altitude_m >= 0 else 1
            if actual_alt is None or abs(abs(float(actual_alt)) - abs(r.altitude_m)) > ALTITUDE_TOLERANCE_M:
                errors.append(f"{fname}: GPSAltitude 超出容差 (實測={actual_alt}, 預期={r.altitude_m})")
            if meta.get("GPSAltitudeRef") != exp_alt_ref:
                errors.append(f"{fname}: GPSAltitudeRef 不符 (實測={meta.get('GPSAltitudeRef')!r}, 預期={exp_alt_ref})")

        # 4. 方位角檢查（heading 為空時必須完全不存在）
        if r.heading_deg is not None:
            actual_dir = meta.get("GPSImgDirection")
            if actual_dir is None or circular_diff_deg(float(actual_dir), r.heading_deg) > HEADING_TOLERANCE_DEG:
                errors.append(f"{fname}: GPSImgDirection 超出容差 (實測={actual_dir}, 預期={r.heading_deg})")
            if str(meta.get("GPSImgDirectionRef", "")) != "T":
                errors.append(f"{fname}: GPSImgDirectionRef 不符 (實測={meta.get('GPSImgDirectionRef')!r}, 預期='T')")
        else:
            if "GPSImgDirection" in meta or "GPSImgDirectionRef" in meta:
                errors.append(f"{fname}: heading 為空但檔案仍寫入了 GPSImgDirection/Ref")

        # 5. XMP-GPano 檢查（禁止 PoseHeadingDegrees）
        if str(meta.get("ProjectionType", "")) != "equirectangular":
            errors.append(f"{fname}: ProjectionType 不符 (實測={meta.get('ProjectionType')!r})")
        if meta.get("FullPanoWidthPixels") != exp_w:
            errors.append(f"{fname}: FullPanoWidthPixels 不符 (實測={meta.get('FullPanoWidthPixels')!r}, 預期={exp_w})")
        if meta.get("FullPanoHeightPixels") != exp_h:
            errors.append(f"{fname}: FullPanoHeightPixels 不符 (實測={meta.get('FullPanoHeightPixels')!r}, 預期={exp_h})")
        if "PoseHeadingDegrees" in meta:
            errors.append(f"{fname}: 不應寫入 PoseHeadingDegrees (實測={meta.get('PoseHeadingDegrees')!r})")

        # 6. 未重新壓縮檢查（影像尺寸 + 檔案大小變化量合理性）
        if meta.get("ImageWidth") != exp_w or meta.get("ImageHeight") != exp_h:
            errors.append(
                f"{fname}: 影像尺寸異常 (實測={meta.get('ImageWidth')}x{meta.get('ImageHeight')}, 預期={exp_w}x{exp_h})"
            )
        after_sz = (
            actual_sizes_by_name[fname]
            if actual_sizes_by_name is not None and fname in actual_sizes_by_name
            else t.dst_path.stat().st_size
        )
        delta = after_sz - t.before_size_bytes
        size_deltas.append(delta)
        if not (0 < delta <= MAX_METADATA_SIZE_DELTA_BYTES):
            errors.append(
                f"{fname}: 寫入前後檔案大小變化異常（可能已重新壓縮）：{t.before_size_bytes} -> {after_sz} (delta={delta} bytes)"
            )

    if errors:
        raise MetadataVerificationError(errors)

    return {
        "verified_count": len(targets),
        "size_delta_min_bytes": min(size_deltas) if size_deltas else 0,
        "size_delta_max_bytes": max(size_deltas) if size_deltas else 0,
    }


def _clean_previous_outputs(out_dir: Path) -> None:
    """重跑時清除輸出資料夾內舊有的 .jpg 與 records.jsonl，避免累積殘留。"""
    if not out_dir.exists():
        return
    for jpg in out_dir.glob("*.jpg"):
        if jpg.is_file():
            jpg.unlink()
    jsonl = out_dir / "records.jsonl"
    if jsonl.is_file():
        jsonl.unlink()


def run_embed_metadata_pipeline(
    geo_csv_path: Path,
    frames_dir: Path,
    out_dir: Path,
    sequence_id: Optional[str] = None,
    start_json_path: Optional[Path] = None,
    exiftool_path: Optional[str] = None,
    sequence_title: Optional[str] = None,
) -> Dict[str, Any]:
    """執行完整複製、批次寫入 EXIF/XMP、讀回驗證與輸出 records.jsonl 流程。"""
    safe_out = validate_output_dir(out_dir)
    if not frames_dir.is_dir():
        raise FileNotFoundError(f"找不到原始抽幀資料夾: {frames_dir}")
    if safe_out == frames_dir.resolve():
        raise ValueError("安全限制：--out 不可與唯讀 --frames 指向同一資料夾")

    t0 = time.perf_counter()
    rows = load_geo_csv(geo_csv_path)
    seq_id = sequence_id or derive_default_sequence_id(rows, geo_csv_path=geo_csv_path, start_json_path=start_json_path)

    # 檢查 keyname 唯一性與來源檔存在
    seen_keynames: set[str] = set()
    planned: List[Tuple[GeoInputRow, str, Path, str, str]] = []
    for r in rows:
        kn = build_keyname(r.utc_iso, r.seq)
        if kn in seen_keynames:
            raise ValueError(f"產生重複 keyname: {kn}")
        seen_keynames.add(kn)
        src = frames_dir / r.filename
        if not src.is_file():
            raise FileNotFoundError(f"找不到來源影格檔: {src}")
        exif_dt, subsec, _ = split_utc_exif_parts(r.utc_iso)
        planned.append((r, kn, src, exif_dt, subsec))

    safe_out.mkdir(parents=True, exist_ok=True)
    _clean_previous_outputs(safe_out)

    # 1. 複製原檔至 --out 並改名為 {keyname}.jpg（絕不修改原檔）
    targets: List[EmbedTarget] = []
    for r, kn, src, exif_dt, subsec in planned:
        dst = safe_out / f"{kn}.jpg"
        shutil.copy2(src, dst)
        targets.append(
            EmbedTarget(
                row=r,
                keyname=kn,
                src_path=src,
                dst_path=dst,
                before_size_bytes=dst.stat().st_size,
                expected_dt_exif=exif_dt,
                expected_subsec=subsec,
            )
        )

    # 2. 批次寫入 EXIF + XMP-GPano
    run_exiftool_batch_write(targets, exiftool_path=exiftool_path)

    # 3. 寫入後讀回驗證（任一張不符即中止）
    readback = run_exiftool_batch_readback(targets, exiftool_path=exiftool_path)
    verify_stats = verify_readback_metadata(targets, readback)

    # 4. 輸出標準 JSONL
    jsonl_path = safe_out / "records.jsonl"
    with jsonl_path.open("w", encoding="utf-8", newline="\n") as f:
        for t in targets:
            rec = build_jsonl_record(t.row, t.keyname, seq_id, sequence_title=sequence_title)
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")

    total_elapsed = time.perf_counter() - t0
    total_bytes = sum(p.stat().st_size for p in safe_out.iterdir() if p.is_file())

    return {
        "out_dir": safe_out,
        "jsonl_path": jsonl_path,
        "sequence_id": seq_id,
        "count": len(targets),
        "targets": targets,
        "verify_stats": verify_stats,
        "total_size_bytes": total_bytes,
        "total_elapsed_sec": total_elapsed,
    }


def parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="將 geo.csv 的時間、GPS、方位角與 XMP-GPano 寫入全景 JPG 複本並輸出標準 records.jsonl"
    )
    parser.add_argument("--geo", required=True, help="Task 1 產出的 geo.csv 路徑")
    parser.add_argument("--frames", required=True, help="唯讀原始抽幀資料夾（不修改原檔）")
    parser.add_argument(
        "--out",
        default=None,
        help="輸出資料夾（預設為 Settings.VIDEO_PREP_OUTPUT_DIR/pano_out，不得位於 repo 內或 D 槽）",
    )
    parser.add_argument(
        "--sequence-id",
        default=None,
        help="覆蓋預設 sequence_id（預設 pano_{起始日期}_{insv 檔名時間}）",
    )
    parser.add_argument(
        "--sequence-title",
        default=None,
        help="選填：為每筆 JSONL 記錄加上標準格式選填欄位 sequence_title（StandardSchemaAdapter 優先採用）",
    )
    parser.add_argument(
        "--start-json",
        default=None,
        help="選用：指定 start_time.json 路徑以推算預設 sequence_id",
    )
    return parser.parse_args(argv)


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = parse_args(argv)
    if args.out:
        out_dir = Path(args.out)
    elif Settings.VIDEO_PREP_OUTPUT_DIR:
        out_dir = Path(Settings.VIDEO_PREP_OUTPUT_DIR) / "pano_out"
    else:
        print("錯誤: 未指定 --out 且 Settings.VIDEO_PREP_OUTPUT_DIR 為空", file=sys.stderr)
        return 2

    try:
        res = run_embed_metadata_pipeline(
            geo_csv_path=Path(args.geo),
            frames_dir=Path(args.frames),
            out_dir=out_dir,
            sequence_id=args.sequence_id,
            start_json_path=Path(args.start_json) if args.start_json else None,
            sequence_title=args.sequence_title,
        )
    except MetadataVerificationError as exc:
        print(f"錯誤: {exc}", file=sys.stderr)
        return 2
    except Exception as exc:
        print(f"錯誤: {exc}", file=sys.stderr)
        return 1

    vs = res["verify_stats"]
    print(f"完成！共處理並驗證 {res['count']} 張，總耗時 {res['total_elapsed_sec']:.2f} 秒")
    print(f"  sequence_id: {res['sequence_id']}")
    print(f"  中繼資料大小增幅: +{vs['size_delta_min_bytes']} ~ +{vs['size_delta_max_bytes']} bytes（確認未重新壓縮）")
    print(f"  輸出資料夾總大小: {res['total_size_bytes']:,} bytes ({res['total_size_bytes']/1024/1024:.2f} MB)")
    print(f"  JSONL: {res['jsonl_path']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
