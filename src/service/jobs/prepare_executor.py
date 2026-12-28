"""360 前處理（`pano_prepare`）的執行函式。

以子行程執行既有的 `python -m src.video.prepare`（與 360 上傳同樣的理由：邏輯只有 CLI 一份，行為與人工執行
完全相同；取消時終止整個行程群組）。服務只負責：

1. 把請求參數轉成 CLI 引數（一律 `--key=value` 單一引數，值不會被當成選項）；
2. 真正執行前的安全檢查：未凍結、輸入與參數指紋、剩餘空間、工具；
3. 抽幀進度：`extract` 每抽好一張，`frames/` 就多一個檔案，總數在 `frame_numbers.txt`，背景輪詢後回報；
4. 把結束碼對應成結果：0 → ok（已凍結）、3 → 停在方向確認閘門（任務仍是 succeeded）、其他 → CLI_FAILED。

輸出位置由專案名稱決定（`output/prepare/<專案>/`），請求無法指定，取代「不得放 D 槽或專案資料夾」的磁碟機代號判斷。
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import math
import os
import re
import sys
from pathlib import Path
from typing import Any, Optional, Sequence

from src.service import prepare
from src.service.errors import VALIDATION_ERROR, ServiceError
from src.service.jobs.executors import _child_env, _reject_unknown, run_cli
from src.service.jobs.manager import Executor
from src.service.jobs.models import Job
from src.service.jobs.progress import ProgressSink
from src.service.jobs.store import JobStore
from src.service.volume import VolumeLayout

logger = logging.getLogger(__name__)

PREPARE_PARAMS = frozenset({
    "project", "insv", "mp4", "gpx", "sequence_id", "sequence_title",
    "interval_sec", "min_move_m", "expected_duration_sec", "duration_tolerance_sec", "expected_timecode",
    "dry_run", "direction_confirmed",
})
TIMECODE = re.compile(r"^\d{2}:\d{2}:\d{2}[:;]\d{2}$")
# 前處理步驟的順序（與 src/video/prepare.py 一致）；用來整理「已完成的步驟」
STEP_ORDER = ("telemetry", "select_frames", "extract", "geo_align", "embed_metadata", "convert_detections")
SEQUENCE_ID = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]{0,63}$")  # 不可以 - 開頭
EXIT_OK, EXIT_GATE = 0, 3  # 與 src/video/prepare.py 的結束碼一致
PROGRESS_POLL_SECONDS = 5.0
OUTCOME_OK = "ok"
OUTCOME_GATE = "awaiting_direction_confirmation"
OUTCOME_DRY_RUN = "dry_run"


# ---------------------------------------------------------------- 引數

def _number(params: dict[str, Any], key: str, *, minimum: float, maximum: Optional[float] = None, exclusive: bool = False) -> Optional[float]:
    value = params.get(key)
    if value is None:
        return None
    ok = isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)
    if ok:
        ok = value > minimum if exclusive else value >= minimum
        ok = ok and (maximum is None or value <= maximum)
    if not ok:
        bound = f"大於 {minimum}" if exclusive else f"不小於 {minimum}"
        raise ServiceError(VALIDATION_ERROR, f"{key} 必須是{bound}" + (f"且不大於 {maximum}" if maximum is not None else "") + "的數字", http_status=422)
    return float(value)


def resolve_params(params: dict[str, Any], volume: VolumeLayout) -> prepare.PrepareInputs:
    """再解析一次輸入檔（執行時才看到的實際檔案；接續任務時檔案可能已變）。"""
    _reject_unknown(params, PREPARE_PARAMS)
    insv = params.get("insv")
    if not isinstance(insv, list) or not all(isinstance(x, str) for x in insv):
        raise ServiceError(VALIDATION_ERROR, "insv 必須是檔名清單", http_status=422)
    return prepare.resolve_inputs(volume, params.get("project"), insv, params.get("mp4"), params.get("gpx"))  # type: ignore[arg-type]


def normalized_params(params: dict[str, Any]) -> dict[str, Any]:
    """檢查並整理會影響輸出的參數（請求模型已檢查過；這裡是執行層的第二道，避免被繞過）。"""
    sequence_id = params.get("sequence_id")
    if not isinstance(sequence_id, str) or SEQUENCE_ID.fullmatch(sequence_id) is None:
        raise ServiceError(VALIDATION_ERROR, "sequence_id 只能含英數、底線、`.`、`-`，長度 1 到 64，且不能以 `.` 或 `-` 開頭", http_status=422)
    title = params.get("sequence_title")
    if (
        not isinstance(title, str) or not title.strip() or len(title) > 200
        or any(ord(c) < 32 for c in title) or title.startswith("-")
    ):
        raise ServiceError(
            VALIDATION_ERROR, "sequence_title 必須是 1 到 200 字、不含控制字元，且不能以 - 開頭", http_status=422
        )
    interval = _number(params, "interval_sec", minimum=0, maximum=60, exclusive=True)
    timecode = params.get("expected_timecode")
    if timecode is not None and (not isinstance(timecode, str) or TIMECODE.fullmatch(timecode) is None):
        raise ServiceError(VALIDATION_ERROR, "expected_timecode 必須是 HH:MM:SS:FF 格式", http_status=422)
    return {
        "sequence_id": sequence_id,
        "sequence_title": title,
        "interval_sec": 1.0 if interval is None else interval,
        "min_move_m": _number(params, "min_move_m", minimum=0),
        "expected_duration_sec": _number(params, "expected_duration_sec", minimum=0, maximum=86400, exclusive=True),
        "duration_tolerance_sec": _number(params, "duration_tolerance_sec", minimum=0, maximum=3600, exclusive=True),
        "expected_timecode": timecode,
    }


def build_prepare_argv(
    job: Job, cli_prefix: Sequence[str], inputs: prepare.PrepareInputs, normalized: dict[str, Any]
) -> list[str]:
    """CLI 引數清單（不經過 shell；字串值一律用 `--key=value` 單一引數）。"""
    params = job.params
    argv = [*cli_prefix]
    argv += [f"--insv={p}" for p in inputs.insv]
    argv += [
        f"--mp4={inputs.mp4}",
        f"--out={inputs.out_dir}",
        f"--sequence-id={normalized['sequence_id']}",
        f"--sequence-title={normalized['sequence_title']}",
        f"--interval-sec={normalized['interval_sec']}",
    ]
    if inputs.gpx:
        argv.append(f"--gpx={inputs.gpx}")
    if normalized["min_move_m"] is not None:
        argv.append(f"--min-move-m={normalized['min_move_m']}")
    if normalized.get("expected_duration_sec") is not None:
        argv.append(f"--expected-duration={normalized['expected_duration_sec']}")
    if normalized.get("duration_tolerance_sec") is not None:
        argv.append(f"--duration-tolerance={normalized['duration_tolerance_sec']}")
    if normalized.get("expected_timecode") is not None:
        argv.append(f"--expected-timecode={normalized['expected_timecode']}")
    if params.get("direction_confirmed"):
        argv.append("--direction-confirmed")
    if params.get("dry_run", True):
        argv.append("--dry-run")
    return argv


# ---------------------------------------------------------------- 進度與結果

def _count_frame_numbers(path: Path) -> Optional[int]:
    """`frame_numbers.txt`：每行一個整數，空行與 `#` 開頭忽略。"""
    if not path.is_file():
        return None
    count = 0
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        text = line.strip()
        if text and not text.startswith("#") and text.lstrip("-").isdigit():
            count += 1
    return count


def _count_frames(frames: Path) -> int:
    """已抽出的影格數（單次 `scandir`；不含 `.partial_` 暫存檔）。"""
    if not frames.is_dir():
        return 0
    with os.scandir(frames) as entries:
        return sum(1 for e in entries if e.name.startswith("pano_") and e.name.endswith(".jpg"))


def _file_signature(path: Path) -> Optional[tuple[int, int]]:
    try:
        st = path.stat()
    except OSError:
        return None
    return st.st_size, st.st_mtime_ns


async def watch_frames(out_dir: Path, sink: ProgressSink, poll_seconds: float = PROGRESS_POLL_SECONDS) -> None:
    """輪詢抽幀進度：已抽出的張數 / 預定張數。取消時直接結束。

    預定張數來自 `frame_numbers.txt`，寫好之後不會再變，所以只在檔案的大小或修改時間變了才重新解析，
    每輪只剩一次 `stat` 與一次 `scandir`（掛載資料夾上有數千張影格時，glob 加解析每輪要數百毫秒）。
    """
    numbers_path = out_dir / "frame_numbers.txt"
    seen_signature: Optional[tuple[int, int]] = None
    total: Optional[int] = None
    last: Optional[tuple[int, int]] = None
    while True:
        await asyncio.sleep(poll_seconds)
        try:
            signature = await asyncio.to_thread(_file_signature, numbers_path)
            if signature is not None and signature != seen_signature:
                total = await asyncio.to_thread(_count_frame_numbers, numbers_path)
                seen_signature = signature
            done = await asyncio.to_thread(_count_frames, out_dir / "frames")
        except OSError:
            continue  # 檔案正好被寫入或整理，下一輪再看
        if total and (done, total) != last:
            try:
                sink.event("pictures_progress", done=done, total=total)
            except Exception as exc:  # noqa: BLE001 - 進度只是參考；寫事件失敗（磁碟滿等）不能讓監看器死掉或影響前處理
                logger.warning("抽幀進度事件寫入失敗: %s", exc)
                continue
            last = (done, total)


def _plan_lines(log_path: Path) -> list[str]:
    """預演時 CLI 印出的「將執行」與「略過」行，原樣整理給使用者看。"""
    if not log_path.is_file():
        return []
    lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()
    return [line for line in lines if line.startswith(("[預覽]", "[略過]"))]


def _completed_steps(out_dir: Path) -> list[str]:
    marker_dir = out_dir / ".prepare_done"
    done = {p.name for p in marker_dir.glob("*")} if marker_dir.is_dir() else set()
    return [step for step in STEP_ORDER if step in done]


def _log_steps(out_dir: Path) -> list[dict[str, Any]]:
    """`prepare_log.json` 內每一步的狀態與耗時（不含指令全文）。"""
    path = out_dir / "prepare_log.json"
    if not path.is_file():
        return []
    try:
        steps = json.loads(path.read_text(encoding="utf-8")).get("steps", [])
    except (OSError, ValueError, AttributeError):
        return []
    keep = ("step", "status", "exit_code", "seconds")
    return [{k: s[k] for k in keep if k in s} for s in steps if isinstance(s, dict)]


def build_result(project: str, out_dir: Path, exit_code: int, output: dict[str, Any]) -> dict[str, Any]:
    result: dict[str, Any] = {
        "project": project,
        "output_dir": str(out_dir),
        "completed_steps": _completed_steps(out_dir),
        "steps": _log_steps(out_dir),
        "exit_code": exit_code,
        "tail": output["tail"],
        "output_log": output["output_log"],
    }
    if exit_code == EXIT_GATE:
        result.update({
            "outcome": OUTCOME_GATE,
            "direction_check": {
                "list": f"/pano/prepare/{project}/direction-check",
                "file": f"/pano/prepare/{project}/direction-check/{{name}}",
            },
            "next": (
                "請打開方向檢查圖，確認『畫面中央是車頭』（前進時前方物體變大、向兩側擴張）。"
                "確認無誤後呼叫 POST /pano/prepare/{job_id}/continue；方向不對通常是 Studio 匯出時開了方向鎖定，"
                "要關閉後重新匯出，並改用新的專案名稱。"
            ),
        })
    else:
        pano_out = out_dir / "pano_out"
        jpg_count = 0
        if pano_out.is_dir():
            with os.scandir(pano_out) as entries:
                jpg_count = sum(1 for e in entries if e.name.endswith(".jpg"))
        result.update({
            "outcome": OUTCOME_OK,
            "frozen": prepare.is_frozen(out_dir),
            "pano_out": {
                "jpg_count": jpg_count,
                "records": "pano_out/records.jsonl",
            },
            "upload_batch": project,
            "next": f"可以用 POST /batches/validate 與 POST /pano/uploads，batch 填 {project}（先預演）。",
        })
    return result


# ---------------------------------------------------------------- 執行函式

def make_prepare_executor(
    volume: VolumeLayout,
    store: JobStore,
    cli_prefix: Sequence[str] = (sys.executable, "-m", "src.video.prepare"),
    *,
    min_free_gib: float = 15.0,
    poll_seconds: float = PROGRESS_POLL_SECONDS,
) -> Executor:
    async def execute(job: Job, sink: ProgressSink) -> dict:
        params = job.params
        dry_run = bool(params.get("dry_run", True))

        def prepare_context():
            """解析輸入檔（列資料夾、stat）與指紋、建立產出資料夾：阻塞的檔案工作，放在執行緒內。"""
            inputs = resolve_params(params, volume)
            normalized = normalized_params(params)
            fingerprint = prepare.request_fingerprint(inputs, normalized)
            argv = build_prepare_argv(job, cli_prefix, inputs, normalized)
            return inputs, normalized, fingerprint, argv, store.artifacts_dir(job.id) / "prepare_cli_output.log"

        inputs, normalized, fingerprint, argv, output_log = await asyncio.to_thread(prepare_context)
        env = _child_env(volume)

        if dry_run:
            # 真實 CLI 的預覽也會在方向確認閘門停下，並以結束碼 3 結束（與真正執行一樣），所以 0 與 3 都是正常的預覽
            output = await run_cli(
                argv, env=env, sink=sink, output_log=output_log,
                ok_exit_codes=(EXIT_OK, EXIT_GATE), own_process_group=True,
            )
            steps, preflight = await asyncio.to_thread(
                lambda: (_plan_lines(output_log), prepare.preflight(volume, inputs, fingerprint, min_free_gib))
            )
            return {
                "outcome": OUTCOME_DRY_RUN,
                "dry_run": True,
                "project": inputs.project,
                "will_stop_at_direction_check": output["exit_code"] == EXIT_GATE,
                "steps": steps,
                "preflight": preflight,
                "tail": output["tail"],
                "output_log": output["output_log"],
            }

        def guard_and_record() -> None:
            # 真正執行前的檢查（請求提交時已檢查過一次；這裡再看一次，因為排隊期間狀況可能已變）
            prepare.check_not_frozen(inputs.out_dir)
            prepare.check_request_matches(inputs.out_dir, fingerprint)
            if params.get("direction_confirmed"):
                # 含 `POST /jobs/{id}/resume` 接續一個已確認的任務：資料夾若已被清掉重建，就不能帶著舊的確認跑下去
                prepare.check_ready_to_continue(inputs.out_dir, fingerprint)
            prepare.check_disk_space(volume.prepare_root, min_free_gib)
            prepare.check_tools()
            prepare.write_request(inputs.out_dir, fingerprint, {
                "project": inputs.project,
                "insv": [p.name for p in inputs.insv],
                "mp4": inputs.mp4.name,
                "gpx": inputs.gpx.name if inputs.gpx else None,
                "sequence_id": normalized["sequence_id"],
            })

        await asyncio.to_thread(guard_and_record)

        watcher = asyncio.create_task(watch_frames(inputs.out_dir, sink, poll_seconds))
        try:
            output = await run_cli(
                argv, env=env, sink=sink, output_log=output_log,
                ok_exit_codes=(EXIT_OK, EXIT_GATE), own_process_group=True,
            )
        finally:
            watcher.cancel()
            # 只是進度監看：它若因任何原因結束，都不能蓋掉 CLI 的結果（CLI 成功並已凍結時變成失敗，會誤導使用者）
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await watcher
        return await asyncio.to_thread(build_result, inputs.project, inputs.out_dir, output["exit_code"], output)

    return execute
