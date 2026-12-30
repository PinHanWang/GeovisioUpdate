"""
360 一鍵前處理：把六個前處理模組依序串起來

為什麼需要：手冊的前處理是六個獨立指令手動串接，每個都要重打一長串參數，容易接錯檔案。
本工具只負責「依序呼叫既有模組並接好它們的輸入輸出」，不改變各模組的行為。

流程（與 docs/guides/360影像上傳操作手冊.md 第三節一致）：
    1 telemetry          讀 insv 內嵌 GPS      → track.csv、start_time.json
    2 select_frames      選取影格（跳過靜止）  → frame_numbers.txt
    3 extract            抽幀                  → frames/（含 manifest.csv）
    4 geo_align          位置與方位角          → geo/（含 direction_check/）
    ── 閘門：人工確認方向 ──
    5 embed_metadata     寫入 EXIF/XMP         → pano_out/（含 records.jsonl）
    6 convert_detections （選用）辨識結果轉換  → pano_out/records_annotated.jsonl
    7 凍結               記錄雜湊              → SHA256SUMS.txt

人工確認閘門：geo_align 之後預設停下來（結束碼 3）。請打開 geo/direction_check/ 的圖，確認「畫面中央是車頭」
（前進時前方物體變大、向兩側擴張）。若不是，通常是 Studio 匯出時開了方向鎖定，要重匯出，不可繼續。
確認無誤後，用同一組參數加上 --direction-confirmed 續跑。為什麼不跳過：方向錯的照片會被寫進檔內中繼資料並上傳。

可續跑：每個步驟成功後寫標記檔（<out>/.prepare_done/），重跑會跳過已完成的步驟（抽幀與讀 insv 都很耗時）。
--force 忽略標記，全部重做。Studio 匯出仍需手動，不在本工具範圍。

事前檢查（花時間的步驟開始前就失敗）：輸出位置（不得在專案資料夾或 D 槽）、輸入檔是否存在、ffmpeg／ffprobe／exiftool。

結束碼：0 全部完成；1 某步驟失敗；2 參數或事前檢查失敗；3 停在方向確認閘門。
輸出 <out>/prepare_log.json 記錄每步的指令、結束碼與耗時。

用法：
    python -m src.video.prepare --insv A.insv --insv B.insv --mp4 X.mp4 --out F:\\pano_prep\\專案名 `
        --sequence-id pano_專案名 --sequence-title "標題" [--gpx X.gpx] [--dry-run]
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence

from src.video.telemetry import validate_output_dir

EXIT_OK, EXIT_STEP_FAILED, EXIT_BAD_ARGS, EXIT_GATE = 0, 1, 2, 3
REQUIRED_TOOLS = ("ffmpeg", "ffprobe", "exiftool")
MARKER_DIR = ".prepare_done"

Runner = Callable[[List[str], Dict[str, str]], int]


@dataclass
class Step:
    name: str
    args: List[str]            # 傳給 python 的參數（不含直譯器）
    outputs: List[str] = field(default_factory=list)  # 說明用：這一步產出的主要檔案
    gate_after: bool = False   # 完成後要停下來等人工確認


def _s(p: Path) -> str:
    return str(p)


def build_steps(args: argparse.Namespace) -> List[Step]:
    """依參數組出各步驟的指令。純函式，不執行任何東西，方便測試與 --dry-run。"""
    out = Path(args.out)
    steps: List[Step] = []

    tele = ["-m", "src.video.telemetry", "--insv", *args.insv, "--out", _s(out)]
    if args.gpx:
        tele += ["--gpx", args.gpx]
    steps.append(Step("telemetry", tele, ["track.csv", "start_time.json", "track_report.md"]))

    sel = [
        "-m", "src.video.select_frames",
        "--track", _s(out / "track.csv"), "--start-json", _s(out / "start_time.json"),
        "--interval-sec", str(args.interval_sec), "--out", _s(out / "frame_numbers.txt"),
    ]
    if args.min_move_m is not None:
        sel += ["--min-move-m", str(args.min_move_m)]
    if args.mandatory_frames_file:
        sel += ["--mandatory-frames-file", args.mandatory_frames_file]
    steps.append(Step("select_frames", sel, ["frame_numbers.txt"]))

    ext = [
        "-m", "src.video.extract",
        "--mp4", args.mp4, "--start-json", _s(out / "start_time.json"),
        "--frame-numbers-file", _s(out / "frame_numbers.txt"), "--out", _s(out / "frames"),
    ]
    # 影片檢查的預期值：沒指定長度就用這批軌跡自己的時間跨度（不使用 extract 寫死的範例值）；
    # timecode 無法由軌跡推算，沒指定就不檢查（覆蓋會記在 manifest 的 validation_overrides）
    if args.expected_duration is not None:
        ext += ["--expected-duration", str(args.expected_duration)]
    else:
        ext += ["--expected-duration-from-track", _s(out / "track.csv")]
    if args.duration_tolerance is not None:
        ext += ["--duration-tolerance", str(args.duration_tolerance)]
    if args.expected_timecode:
        ext += ["--expected-timecode", args.expected_timecode]
    else:
        ext.append("--no-timecode-check")
    if args.seq_start is not None:
        ext += ["--seq-start", str(args.seq_start)]
    if args.force:
        ext.append("--force")  # 抽幀預設會續跑；--force 要全部重做時也得讓抽幀忽略既有紀錄
    steps.append(Step("extract", ext, ["frames/manifest.csv"]))

    steps.append(Step(
        "geo_align",
        ["-m", "src.video.geo_align", "--track", _s(out / "track.csv"),
         "--manifest", _s(out / "frames" / "manifest.csv"), "--out", _s(out / "geo")],
        ["geo/geo.csv", "geo/geo_report.md", "geo/direction_check/"],
        gate_after=True,
    ))

    steps.append(Step(
        "embed_metadata",
        ["-m", "src.video.embed_metadata", "--geo", _s(out / "geo" / "geo.csv"),
         "--frames", _s(out / "frames"), "--out", _s(out / "pano_out"),
         "--sequence-id", args.sequence_id, "--sequence-title", args.sequence_title],
        ["pano_out/records.jsonl"],
    ))

    if args.detections:
        steps.append(Step(
            "convert_detections",
            ["-m", "src.video.convert_detections", "--detections", args.detections,
             "--class-map", args.class_map, "--manifest", _s(out / "frames" / "manifest.csv"),
             "--frame-offset", str(args.frame_offset), "--records", _s(out / "pano_out" / "records.jsonl"),
             "--model-name", args.model_name, "--out", _s(out / "pano_out" / "records_annotated.jsonl")],
            ["pano_out/records_annotated.jsonl"],
        ))
    return steps


def validate_args(args: argparse.Namespace) -> List[str]:
    """回傳問題清單；空清單代表通過。只檢查檔案存在與參數組合，不啟動任何處理。"""
    problems: List[str] = []
    try:
        validate_output_dir(Path(args.out))
    except Exception as exc:  # 模組自己的規則（不得在專案資料夾或 D 槽）
        problems.append(f"輸出位置不合規: {exc}")
    for p in args.insv:
        if not Path(p).is_file():
            problems.append(f"找不到 insv: {p}")
    if not Path(args.mp4).is_file():
        problems.append(f"找不到 mp4: {args.mp4}")
    for label, p in (("gpx", args.gpx), ("mandatory-frames-file", args.mandatory_frames_file),
                     ("detections", args.detections), ("class-map", args.class_map)):
        if p and not Path(p).is_file():
            problems.append(f"找不到 {label}: {p}")
    det_group = {"--detections": args.detections, "--class-map": args.class_map,
                 "--frame-offset": args.frame_offset, "--model-name": args.model_name}
    if any(v is not None for v in det_group.values()):
        missing = [k for k, v in det_group.items() if v is None]
        if missing:
            problems.append("轉換辨識結果需要四個參數一起給，缺少: " + "、".join(missing))
    return problems


def missing_tools() -> List[str]:
    return [t for t in REQUIRED_TOOLS if shutil.which(t) is None]


def file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def freeze(out: Path) -> Path:
    """記錄 JSONL 與 pano_out 內全部 JPG 的 SHA-256。開始上傳後不得再重產這些檔案。"""
    pano = out / "pano_out"
    files = sorted(p for p in pano.iterdir() if p.suffix.lower() in (".jpg", ".jsonl"))
    if not any(p.suffix.lower() == ".jsonl" for p in files):
        raise FileNotFoundError(f"{pano} 內沒有 JSONL，無法凍結")
    sums = out / "SHA256SUMS.txt"
    # 先寫暫存檔、全部雜湊完再改名：SHA256SUMS.txt 的「存在」就是「已凍結」的唯一訊號，
    # 雜湊要花一分鐘以上，中途被終止不能留下寫到一半的檔案（否則整個專案會被永久視為已凍結）
    partial = out / ".SHA256SUMS.txt.partial"
    with open(partial, "w", encoding="utf-8", newline="\n") as f:
        for p in files:
            f.write(f"{file_sha256(p)}  pano_out/{p.name}\n")
    os.replace(partial, sums)
    return sums


def default_runner(cmd: List[str], env: Dict[str, str]) -> int:
    """子行程直接繼承標準輸出入，讓使用者看得到各模組的進度。"""
    return subprocess.run(cmd, env=env).returncode


def run_pipeline(
    args: argparse.Namespace,
    runner: Runner = default_runner,
    now: Callable[[], float] = time.monotonic,
) -> int:
    out = Path(args.out)
    steps = build_steps(args)
    marker_dir = out / MARKER_DIR
    log: List[Dict[str, object]] = []

    def write_log() -> None:
        if not args.dry_run:
            out.mkdir(parents=True, exist_ok=True)
            (out / "prepare_log.json").write_text(
                json.dumps({"steps": log}, ensure_ascii=False, indent=2), encoding="utf-8"
            )

    env = {**os.environ, "VIDEO_PREP_OUTPUT_DIR": str(out)}
    gate_blocked = False      # 已經過閘門步驟，但還沒人工確認方向
    stopped_at_gate = False   # 閘門之後還有步驟要做，因而被擋下
    for st in steps:
        marker = marker_dir / st.name
        if marker.exists() and not args.force:
            print(f"[略過] {st.name}（已完成；要重做請加 --force）")
            log.append({"step": st.name, "status": "skipped"})
            if st.gate_after and not args.direction_confirmed:
                gate_blocked = True
            continue
        if gate_blocked:
            stopped_at_gate = True  # 只有「還有事要做」才擋；全部完成後重跑不該被擋
            break
        cmd = [sys.executable, *st.args]
        if args.dry_run:
            print(f"[預覽] {st.name}: {' '.join(cmd)}")
            if st.gate_after and not args.direction_confirmed:
                gate_blocked = True
            continue
        print(f"[執行] {st.name}")
        t0 = now()
        code = runner(cmd, env)
        log.append({"step": st.name, "status": "ok" if code == 0 else "failed",
                    "exit_code": code, "seconds": round(now() - t0, 1), "command": cmd})
        write_log()
        if code != 0:
            print(f"步驟 {st.name} 失敗（結束碼 {code}），已停止。修正後重跑同一指令會從這一步繼續。", file=sys.stderr)
            return EXIT_STEP_FAILED
        marker_dir.mkdir(parents=True, exist_ok=True)
        marker.write_text("ok", encoding="utf-8")
        if st.gate_after and not args.direction_confirmed:
            gate_blocked = True

    if stopped_at_gate:
        print(
            f"\n已停在方向確認閘門。請打開 {out / 'geo' / 'direction_check'} 的圖，確認『畫面中央是車頭』。\n"
            "確認無誤後，用同一組參數加上 --direction-confirmed 續跑。若方向不對，請重新匯出 Studio（關閉方向鎖定）。"
        )
        return EXIT_GATE

    if args.dry_run:
        print("[預覽] 凍結：記錄 pano_out 內 JSONL 與 JPG 的 SHA-256 → SHA256SUMS.txt")
        return EXIT_OK

    sums = freeze(out)
    log.append({"step": "freeze", "status": "ok", "file": str(sums)})
    write_log()
    print(f"完成。已凍結：{sums}\n開始上傳後不得再重產 JSONL 或 JPG；需要重產請用新的 --sequence-id。")
    return EXIT_OK


def parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(description="360 一鍵前處理（依序呼叫六個模組，含人工確認閘門）")
    ap.add_argument("--insv", action="append", required=True, help="原始 .insv（依時間順序，可重複給）")
    ap.add_argument("--mp4", required=True, help="Studio 匯出的整段全景 mp4")
    ap.add_argument("--out", required=True, help="輸出資料夾（F 槽，不得在專案資料夾或 D 槽）")
    ap.add_argument("--sequence-id", required=True)
    ap.add_argument("--sequence-title", required=True)
    ap.add_argument("--gpx", help="選用：外部 gpx，只做比對")
    ap.add_argument("--interval-sec", type=float, default=1.0, help="選幀間隔秒數，預設 1.0")
    ap.add_argument("--min-move-m", type=float, help="距離上一張不足此公尺數就跳過；未指定用模組預設")
    ap.add_argument("--mandatory-frames-file", help="必須納入的影格編號檔（每行一個）")
    ap.add_argument("--seq-start", type=int, help="抽幀檔名的起始序號（分段抽幀時用）")
    ap.add_argument("--expected-duration", type=float, help="預期 mp4 長度（秒）；不給就用軌跡的時間跨度推算")
    ap.add_argument("--duration-tolerance", type=float, help="長度允許誤差（秒）；不給用 max(30 秒, 長度的 1%%)")
    ap.add_argument("--expected-timecode", help="預期 mp4 起始 timecode（HH:MM:SS:FF）；不給就不檢查")
    ap.add_argument("--detections", help="選用：辨識結果 JSONL；需與 --class-map、--frame-offset、--model-name 一起給")
    ap.add_argument("--class-map")
    ap.add_argument("--frame-offset", type=int)
    ap.add_argument("--model-name", help="請用正式模型名稱，測試用名稱不應留在正式資料")
    ap.add_argument("--direction-confirmed", action="store_true", help="已人工確認方向，通過閘門繼續")
    ap.add_argument("--force", action="store_true", help="忽略已完成標記，全部重做")
    ap.add_argument("--dry-run", action="store_true", help="只列出會執行的指令，不執行也不寫檔")
    return ap.parse_args(argv)


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = parse_args(argv)
    problems = validate_args(args)
    if not args.dry_run:
        gone = missing_tools()
        if gone:
            problems.append("PATH 中找不到: " + "、".join(gone))
    if problems:
        print("事前檢查失敗：", file=sys.stderr)
        for p in problems:
            print(f"  - {p}", file=sys.stderr)
        return EXIT_BAD_ARGS
    return run_pipeline(args)


if __name__ == "__main__":
    sys.exit(main())
