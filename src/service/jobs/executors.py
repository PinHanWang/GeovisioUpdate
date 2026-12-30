"""十種任務類型的執行函式。

- 平面（`tms_*`、`standard_*`）：同一行程內以 asyncio 執行 `GeoVisioUploadPipeline`，
  用 `AppConfig.with_overrides` 組出該任務專用的設定，不改寫全域的 `Settings`。
- 360 前處理（`pano_prepare`）：見 `prepare_executor.py`（同樣以子行程執行既有的 `src.video.prepare`）。
- 360（`pano_*`）與驗證（`pano_verify`）：開子行程執行既有的 CLI（`python -m src.pano`、
  `python -m src.tools.verify_pano_sequence`）。原因：360 的護欄邏輯只有 CLI 一份，
  行為與人工執行完全相同；取消時直接終止子行程，最可靠。
  續傳狀態資料夾由服務以環境變數 `PANO_STATE_DIR` 固定為 `<volume>/state/pano`，
  請求參數無法指定（結構性保證，取代「不得放 D 槽」的磁碟機代號判斷）。

執行函式的簽名：`async def execute(job, sink) -> dict`，回傳值存進 `job.result`。
"""

from __future__ import annotations

import asyncio
import csv
import json
import os
import re
import signal
import sys
from collections import deque
from pathlib import Path
from typing import Any, Callable, Optional, Sequence

from src.config.app_config import AppConfig
from src.service.errors import BATCH_NOT_FOUND, GUARD_REJECTED, VALIDATION_ERROR, ServiceError
from src.service.jobs.manager import Executor
from src.service.jobs.models import Job
from src.service.jobs.progress import ProgressSink
from src.service.jobs.store import JobStore
from src.service.volume import VolumeLayout
from src.upload_pipeline import GeoVisioUploadPipeline

REPO_ROOT = Path(__file__).resolve().parents[3]

# 平面任務類型 → (轉接器名稱, 管線模式)
FLAT_TYPES: dict[str, tuple[str, str]] = {
    "tms_upload": ("tms_csv", "upload"),
    "tms_backfill": ("tms_csv", "backfill"),
    "standard_upload": ("standard", "upload"),
    "standard_backfill": ("standard", "backfill"),
}
FLAT_PARAMS = frozenset({
    "batch", "input", "images", "dry_run", "vehicle_type", "project_name",
    "specified_dates", "cutoff_date", "use_upload_set", "features",
})
# `features` 只接受白名單內的布林（規格第九節）
FEATURE_FLAGS = frozenset({
    "enable_semantics_upload", "enable_annotations_upload", "enable_keyname_semantic",
    "enable_ai_percentage_semantic", "enable_heading_calculation", "enable_collection_semantics_upload",
    "overwrite_existing_semantics", "overwrite_existing_annotations",
})
VEHICLE_TYPES = ("CAR", "MOTORCYCLE")

# 360 任務類型 → CLI 的 --mode
PANO_MODES: dict[str, str] = {
    "pano_upload": "upload",
    "pano_annotate": "annotate",
    "pano_heading": "heading",
    "pano_visibility": "visibility",
}
PANO_PARAMS = frozenset({
    "batch", "input", "images", "dry_run", "confirm_target", "title_prefix", "limit",
    "concurrency", "collection_id", "visible", "confirm_publish",
})
VERIFY_PARAMS = frozenset({"batch", "input", "collection_id", "heading_tol", "tile_sample", "seed", "concurrency"})

_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_UUID = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
_PICTURE_PROGRESS = re.compile(r"進度:\s*(\d+)/(\d+)\s*張")
TAIL_LINES = 30


def _reject_unknown(params: dict[str, Any], allowed: frozenset[str]) -> None:
    if "state_dir" in params:
        raise ServiceError(
            GUARD_REJECTED, "續傳狀態資料夾由服務固定，不可由請求指定（state_dir）", http_status=403
        )
    unknown = sorted(set(params) - allowed)
    if unknown:
        raise ServiceError(VALIDATION_ERROR, f"不支援的參數: {', '.join(unknown)}", http_status=422)


def _positive_int(params: dict[str, Any], key: str) -> Optional[int]:
    if key not in params or params[key] is None:
        return None
    value = params[key]
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ServiceError(VALIDATION_ERROR, f"{key} 必須是正整數", http_status=422)
    return value


# ---------------------------------------------------------------- 平面

def build_flat_config(job: Job, base: Optional[AppConfig] = None) -> AppConfig:
    """依任務參數與解析結果，組出該任務專用的設定（不改寫 `Settings`）。"""
    adapter, mode = FLAT_TYPES[job.type]
    _reject_unknown(job.params, FLAT_PARAMS)
    params, resolved = job.params, job.resolved
    input_path = Path(resolved["input"])
    dry_run = bool(params.get("dry_run", True))

    environment = {
        "csv_folder_path": str(input_path) if input_path.is_dir() else "",
        "csv_file_path": "" if input_path.is_dir() else str(input_path),
        "image_base_path": resolved.get("images"),
    }
    upload: dict[str, Any] = {"pipeline_mode": mode, "input_adapter": adapter}
    adapter_overrides: dict[str, Any] = {}
    if params.get("vehicle_type") is not None:
        if adapter != "tms_csv":
            raise ServiceError(VALIDATION_ERROR, "vehicle_type 只適用於交工（tms）", http_status=422)
        if params["vehicle_type"] not in VEHICLE_TYPES:
            raise ServiceError(VALIDATION_ERROR, f"vehicle_type 必須是 {' 或 '.join(VEHICLE_TYPES)}", http_status=422)
        upload["vehicle_type"] = params["vehicle_type"]
    if params.get("project_name"):
        if adapter == "tms_csv":
            upload["project_name"] = str(params["project_name"])
        else:
            adapter_overrides["project_name"] = str(params["project_name"])
    # 日期篩選一律明確設定：請求沒給就清空，不繼承容器 .env 裡 CLI 遺留的 SPECIFIED_DATES／CUTOFF_DATE
    dates = params.get("specified_dates") or []
    bad = [d for d in dates if not _DATE.match(str(d))]
    if bad:
        raise ServiceError(VALIDATION_ERROR, f"日期格式必須是 YYYY-MM-DD: {bad}", http_status=422)
    upload["specified_dates"] = ",".join(str(d) for d in dates)
    cutoff = params.get("cutoff_date")
    if cutoff and not _DATE.match(str(cutoff)):
        raise ServiceError(VALIDATION_ERROR, "cutoff_date 格式必須是 YYYY-MM-DD", http_status=422)
    upload["cutoff_date"] = str(cutoff) if cutoff else ""
    features: dict[str, Any] = {"backfill_dry_run": dry_run if mode == "backfill" else False}
    if params.get("use_upload_set") is not None:
        features["use_upload_set_api"] = bool(params["use_upload_set"])
    for flag, value in (params.get("features") or {}).items():
        if flag not in FEATURE_FLAGS or not isinstance(value, bool):
            raise ServiceError(VALIDATION_ERROR, f"features.{flag} 不在白名單內或不是布林", http_status=422)
        features[flag] = value

    overrides: dict[str, Any] = {"environment": environment, "upload": upload, "features": features}
    if adapter_overrides:
        overrides["adapter"] = adapter_overrides
    return (base or AppConfig.default()).with_overrides(**overrides)


def _effective(config: AppConfig) -> dict[str, Any]:
    """實際生效的設定（有些值來自容器的 .env，請求沒給時會繼承；寫進結果讓使用者看得到）。"""
    return {
        "pipeline_mode": config.upload.pipeline_mode,
        "input_adapter": config.upload.input_adapter,
        "project_name": config.upload.project_name,
        "vehicle_type": config.upload.vehicle_type,
        "specified_dates": config.upload.specified_dates,
        "cutoff_date": config.upload.cutoff_date,
        "use_upload_set_api": config.features.use_upload_set_api,
        "backfill_dry_run": config.features.backfill_dry_run,
    }


def _write_flat_artifacts(store: JobStore, job: Job, result: dict[str, Any], pipeline: GeoVisioUploadPipeline) -> None:
    """把處理結果與失敗清單寫進該任務的 artifacts/（不再只落在共用、以時間命名的 logs/）。"""
    folder = store.artifacts_dir(job.id)
    names = ["result.json"]
    if pipeline.plan_only:
        (folder / "plan.json").write_text(
            json.dumps(pipeline.plan, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8", newline="\n"
        )
        names.append("plan.json")
    failures = list(getattr(pipeline.failure_tracker, "upload_failures", None) or [])
    if failures:
        columns = list(dict.fromkeys(key for row in failures for key in row))
        with (folder / "upload_failures.csv").open("w", encoding="utf-8-sig", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=columns)
            writer.writeheader()
            writer.writerows(failures)
        names.append("upload_failures.csv")
    result["artifacts"] = names
    (folder / "result.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8", newline="\n"
    )


def make_flat_executor(job_type: str, store: Optional[JobStore] = None) -> Executor:
    adapter, mode = FLAT_TYPES[job_type]

    async def execute(job: Job, sink: ProgressSink) -> dict:
        config = build_flat_config(job)
        if not config.validate():
            raise ServiceError(VALIDATION_ERROR, "設定驗證失敗，請查看任務日誌", http_status=422)
        dry_run = bool(job.params.get("dry_run", True))
        plan_only = mode == "upload" and dry_run
        pipeline = GeoVisioUploadPipeline(
            mode=mode,
            adapter_name=adapter,
            # 明確傳入：真正執行時一定是 False，不受環境變數 BACKFILL_DRY_RUN 影響
            dry_run=dry_run if mode == "backfill" else False,
            config=config,
            progress=sink,
            plan_only=plan_only,
        )
        await pipeline.run()

        stats = {k: v for k, v in pipeline.stats.items() if k not in ("start_time", "end_time")}
        if stats.get("total_csv", 0) == 0:
            raise ServiceError(BATCH_NOT_FOUND, "找不到可處理的輸入檔案", http_status=404)

        succeeded, failed = stats.get("successful_sequences", 0), stats.get("failed_sequences", 0)
        warnings: list[dict[str, Any]] = []
        result: dict[str, Any] = {"dry_run": dry_run, "stats": stats, "effective": _effective(config), "warnings": warnings}
        if plan_only:
            result["plan"] = pipeline.plan
            result["plan_summary"] = {
                action: sum(1 for p in pipeline.plan if p["action"] == action)
                for action in ("create", "resume", "skip")
            }
            if any(not p.get("dedup_checked") for p in pipeline.plan):
                warnings.append({
                    "code": "DEDUP_NOT_CHECKED",
                    "message": "沒有連到資料庫，查不到已上傳的照片：這份計畫把所有照片都當成新的，實際執行時可能有許多會被略過或續傳",
                })
        if mode == "backfill":
            result["backfill_summary"] = dict(pipeline.backfill_summary)
        if pipeline.collection_semantics_failures:
            result["collection_semantics_failures"] = list(pipeline.collection_semantics_failures)

        # outcome：ok＝全部成功；partial＝有成功也有失敗（任務仍是 succeeded，重新送出同一個請求即可補齊）；failed＝至少一個序列且全部失敗
        if failed and not succeeded:
            outcome = "failed"
        elif failed:
            outcome = "partial"
        else:
            outcome = "ok"
        result["outcome"] = outcome
        if failed:
            warnings.append({"code": "SEQUENCES_FAILED", "message": f"{failed} 個序列失敗，詳見 events 與日誌；排除原因後重新送出同一個請求即可補齊（已上傳的不會重傳）"})

        if store is not None:
            _write_flat_artifacts(store, job, result, pipeline)
        if outcome == "failed":
            raise ServiceError(
                "ALL_SEQUENCES_FAILED",
                f"所有序列（{failed} 個）都失敗了，沒有任何序列完成",
                http_status=500,
                details={"stats": stats},
                result=result,
            )
        return result

    return execute


# ---------------------------------------------------------------- 360 與驗證（子行程）

def _pick_pano_input(path: Path, mode: str) -> Path:
    """360 CLI 的 --input 必須是單一 JSONL 檔；給資料夾時依模式挑預設檔名。"""
    if path.is_file():
        return path
    wanted = "records_annotated.jsonl" if mode == "annotate" else "records.jsonl"
    candidate = path / wanted
    if candidate.is_file():
        return candidate
    found = sorted(p.name for p in path.glob("*.jsonl"))
    raise ServiceError(
        VALIDATION_ERROR,
        f"輸入資料夾內找不到 {wanted}，請改用 input 指定單一檔案",
        http_status=422,
        details={"jsonl_files": found},
    )


def build_pano_argv(job: Job, cli_prefix: Sequence[str]) -> list[str]:
    """把任務參數轉成 360 CLI 的引數清單（不經過 shell；字串值一律用 `--key=value` 單一引數）。"""
    mode = PANO_MODES[job.type]
    params, resolved = job.params, job.resolved
    _reject_unknown(params, PANO_PARAMS)
    dry_run = bool(params.get("dry_run", True))

    argv = [*cli_prefix, "--mode", mode, "--input", str(_pick_pano_input(Path(resolved["input"]), mode))]
    if resolved.get("images"):
        argv += ["--images", str(resolved["images"])]
    if dry_run:
        argv.append("--dry-run")
    else:
        target = params.get("confirm_target")
        if not isinstance(target, str) or not target.strip():
            raise ServiceError(GUARD_REJECTED, "非預演執行必須提供 confirm_target", http_status=403)
        argv.append(f"--confirm-target={target}")
    if params.get("title_prefix") is not None:
        argv.append(f"--title-prefix={params['title_prefix']}")
    for key, flag in (("limit", "--limit"), ("concurrency", "--concurrency")):
        value = _positive_int(params, key)
        if value is not None:
            argv.append(f"{flag}={value}")
    if params.get("collection_id") is not None:
        if not _UUID.match(str(params["collection_id"])):
            raise ServiceError(VALIDATION_ERROR, "collection_id 必須是 UUID", http_status=422)
        argv.append(f"--collection-id={params['collection_id']}")
    if params.get("visible") is not None:
        if params["visible"] not in ("true", "false"):
            raise ServiceError(VALIDATION_ERROR, "visible 必須是 'true' 或 'false'", http_status=422)
        argv.append(f"--visible={params['visible']}")
    if params.get("confirm_publish"):
        argv.append("--confirm-publish")
    return argv


def build_verify_argv(job: Job, cli_prefix: Sequence[str], report_path: Path) -> list[str]:
    params, resolved = job.params, job.resolved
    _reject_unknown(params, VERIFY_PARAMS)
    collection_id = params.get("collection_id")
    if not collection_id or not _UUID.match(str(collection_id)):
        raise ServiceError(VALIDATION_ERROR, "collection_id 必須是 UUID", http_status=422)
    jsonl = _pick_pano_input(Path(resolved["input"]), "verify")
    argv = [*cli_prefix, f"--collection-id={collection_id}", "--jsonl", str(jsonl), "--report", str(report_path)]
    for key, flag in (("tile_sample", "--tile-sample"), ("seed", "--seed"), ("concurrency", "--concurrency")):
        if params.get(key) is not None:
            if isinstance(params[key], bool) or not isinstance(params[key], int) or params[key] < 0:
                raise ServiceError(VALIDATION_ERROR, f"{key} 必須是非負整數", http_status=422)
            argv.append(f"{flag}={params[key]}")
    if params.get("heading_tol") is not None:
        tol = params["heading_tol"]
        if isinstance(tol, bool) or not isinstance(tol, (int, float)) or tol < 0:
            raise ServiceError(VALIDATION_ERROR, "heading_tol 必須是非負數", http_status=422)
        argv.append(f"--heading-tol={tol}")
    return argv


async def run_cli(
    argv: Sequence[str],
    *,
    env: dict[str, str],
    sink: ProgressSink,
    output_log: Path,
    ok_exit_codes: Sequence[int] = (0,),
    on_line: Optional[Callable[[str], None]] = None,
    own_process_group: bool = False,
) -> dict[str, Any]:
    """執行子行程，逐行寫進輸出檔、解析進度行；取消時終止子行程。

    `on_line`：每讀到一行就呼叫（給呼叫端解析自己的進度）。
    `own_process_group`：子行程自成行程群組，取消時整組終止。前處理會再開 `ffmpeg` 等孫行程，
    只終止直接的子行程會留下孤兒；只在 POSIX 有效（Windows 退回只終止子行程）。
    """
    group = own_process_group and sys.platform != "win32"
    proc = await asyncio.create_subprocess_exec(
        *argv,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
        env=env,
        cwd=str(REPO_ROOT),
        limit=1 << 20,
        start_new_session=group,
    )
    tail: deque[str] = deque(maxlen=TAIL_LINES)
    try:
        with output_log.open("w", encoding="utf-8", newline="\n") as handle:
            assert proc.stdout is not None
            async for raw in _read_lines(proc.stdout):
                line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
                handle.write(line + "\n")
                handle.flush()
                tail.append(line)
                match = _PICTURE_PROGRESS.search(line)
                if match:
                    sink.event("pictures_progress", done=int(match.group(1)), total=int(match.group(2)))
                if on_line is not None:
                    on_line(line)
        exit_code = await proc.wait()
    except BaseException:
        # 取消，或任何讀取、寫檔、回呼的例外：一律終止子行程再往上拋。
        # 否則子行程的輸出沒人讀，管線（約 64 KB）一滿它就卡住，變成還在耗 CPU 與磁碟的孤兒行程
        _stop(proc, signal.SIGTERM, group)
        try:
            await asyncio.wait_for(proc.wait(), timeout=10)
        except asyncio.TimeoutError:
            _stop(proc, signal.SIGKILL if hasattr(signal, "SIGKILL") else signal.SIGTERM, group)
            await proc.wait()
        raise
    if exit_code not in ok_exit_codes:
        raise _cli_failed(exit_code, list(tail))
    return {"exit_code": exit_code, "tail": list(tail), "output_log": str(output_log)}


MAX_LINE_BYTES = 1 << 20  # 單行上限；子行程印出超長行（例如沒有換行的進度條）時，每滿這麼多就切成一行


async def _read_lines(stream: "asyncio.StreamReader"):
    """逐行讀取子行程輸出。

    不用 `async for line in stream`：它遇到超過緩衝上限的行會拋 `ValueError`，讀取迴圈中斷、子行程失去讀者。
    這裡分塊讀取自己切行，超長行以 `MAX_LINE_BYTES` 為單位切開。
    """
    buffer = bytearray()
    while True:
        chunk = await stream.read(1 << 16)
        if not chunk:
            break
        buffer += chunk
        start = 0
        while True:
            newline = buffer.find(b"\n", start)
            if newline == -1:
                break
            yield bytes(buffer[start:newline + 1])
            start = newline + 1
        del buffer[:start]
        if len(buffer) >= MAX_LINE_BYTES:
            yield bytes(buffer)
            buffer.clear()
    if buffer:
        yield bytes(buffer)


def _stop(proc: "asyncio.subprocess.Process", sig: int, group: bool) -> None:
    """終止子行程；`group` 為真時整個行程群組一起終止（含孫行程）。行程已結束就什麼都不做。"""
    try:
        if group:
            os.killpg(proc.pid, sig)
        elif sig == signal.SIGTERM or not hasattr(signal, "SIGKILL"):
            proc.terminate()
        else:
            proc.kill()
    except ProcessLookupError:
        pass


def _cli_failed(exit_code: int, tail: list[str]) -> ServiceError:
    return ServiceError(
        "CLI_FAILED",
        f"子行程以結束碼 {exit_code} 結束",
        http_status=500,
        details={"exit_code": exit_code, "tail": tail},
    )


def _child_env(volume: VolumeLayout) -> dict[str, str]:
    """子行程的環境：繼承目前環境（GeoVisio 網址、token 等），並固定 360 狀態資料夾。"""
    env = dict(os.environ)
    env["PANO_STATE_DIR"] = str(volume.pano_state_dir)  # 呼叫端無法指定
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUNBUFFERED"] = "1"
    return env


def make_pano_executor(
    job_type: str,
    volume: VolumeLayout,
    store: JobStore,
    cli_prefix: Sequence[str] = (sys.executable, "-m", "src.pano"),
) -> Executor:
    async def execute(job: Job, sink: ProgressSink) -> dict:
        argv = build_pano_argv(job, cli_prefix)
        volume.pano_state_dir.mkdir(parents=True, exist_ok=True)
        output = await run_cli(
            argv, env=_child_env(volume), sink=sink,
            output_log=store.artifacts_dir(job.id) / "pano_cli_output.log",
        )
        return {"dry_run": bool(job.params.get("dry_run", True)), **output}

    return execute


def make_verify_executor(
    volume: VolumeLayout,
    store: JobStore,
    cli_prefix: Sequence[str] = (sys.executable, "-m", "src.tools.verify_pano_sequence"),
) -> Executor:
    async def execute(job: Job, sink: ProgressSink) -> dict:
        artifacts = store.artifacts_dir(job.id)
        report_path = artifacts / "verify_report.json"
        argv = build_verify_argv(job, cli_prefix, report_path)
        # 驗證工具：結束碼 0＝全部通過；1＝驗證完成但有項目未通過（會寫出報告）；其他＝崩潰
        output = await run_cli(
            argv, env=_child_env(volume), sink=sink, output_log=artifacts / "verify_cli_output.log",
            ok_exit_codes=(0, 1),
        )
        report = json.loads(report_path.read_text(encoding="utf-8")) if report_path.is_file() else None
        if output["exit_code"] != 0 and report is None:
            raise _cli_failed(output["exit_code"], output["tail"])  # 結束碼 1 卻沒有報告：不是正常的「驗證未通過」
        output["passed"] = output["exit_code"] == 0
        output["outcome"] = "ok" if output["passed"] else "verification_failed"
        if report is not None:
            output["report"] = report
        return output

    return execute


def build_executors(volume: VolumeLayout, store: JobStore, prepare_min_free_gib: float = 15.0) -> dict[str, Executor]:
    """十種任務類型對應的執行函式。"""
    from src.service.jobs.prepare_executor import make_prepare_executor  # 該模組要用到本模組的 run_cli，延遲匯入避免循環

    executors: dict[str, Executor] = {t: make_flat_executor(t, store) for t in FLAT_TYPES}
    executors.update({t: make_pano_executor(t, volume, store) for t in PANO_MODES})
    executors["pano_verify"] = make_verify_executor(volume, store)
    executors["pano_prepare"] = make_prepare_executor(volume, store, min_free_gib=prepare_min_free_gib)
    return executors
