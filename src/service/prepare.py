"""360 前處理（影片 → 照片）的服務層純函式。

不碰任務與 HTTP：路由與執行函式都呼叫這裡，所以可以單獨測試。

volume 內的位置：

    video/<專案>/          原始 .insv、Studio 匯出的 .mp4、選用 .gpx（唯讀，由主機另外掛載）
    output/prepare/<專案>/ 前處理的全部輸出（可寫；位置由專案名稱決定，請求無法指定）
        prepare_request.json   本服務寫的輸入與參數指紋（見 `request_fingerprint`）
        geo/direction_check/   方向檢查圖（人工確認「畫面中央是車頭」用）
        pano_out/              JPG 與 records.jsonl
        SHA256SUMS.txt         凍結：前處理最後一步寫的雜湊；有它才可上傳

兩個容易被忽略的安全點：
1. `prepare` 的完成標記只記「這一步做過」，不記用了哪個影片與參數。同一個專案名稱換了影片再送，
   前面的步驟會被當成已完成而略過，悄悄混用舊資料。所以另外存指紋，不符就拒絕。
2. 方向檢查圖只服務白名單檔名（`pair<n>_<a|b>_<front|full>.jpg`），且路徑必須在檢查圖資料夾內。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional, Sequence

from src.service.errors import (
    BATCH_NOT_FOUND,
    INSUFFICIENT_DISK_SPACE,
    PATH_NOT_ALLOWED,
    PREPARE_OUTPUT_FROZEN,
    PREPARE_PARAMS_MISMATCH,
    PREPARE_TOOLS_MISSING,
    VALIDATION_ERROR,
    WRONG_FILE_TYPE,
    ServiceError,
)
from src.service.volume import PREPARED_FROZEN_FILE, VolumeLayout, _is_name, _is_within

# 專案名稱：第一個字是文字（中文、英數、底線），其後可含 `.`、`-`；不含路徑分隔、不以點開頭
PROJECT_PATTERN = re.compile(r"^[\w][\w.-]{0,63}$")
# `geo_align` 產生的方向檢查圖檔名：第 n 組、a／b（同組兩個相隔約 3 秒的影格）、front（中央裁切）／full（整張縮圖）
DIRECTION_FILE = re.compile(r"^pair(\d+)_(a|b)_(front|full)\.jpg$")

FROZEN_FILE = PREPARED_FROZEN_FILE
REQUEST_FILE = "prepare_request.json"
REQUIRED_TOOLS = ("ffmpeg", "ffprobe", "exiftool")
MAX_INSV = 8
GIB = 1024 ** 3
NO_VIDEO_HINT = (
    "video/ 內沒有任何專案。影片若在抽取式磁碟（例如相機記憶卡）上，Docker 無法掛載，"
    "請先複製到固定磁碟，再用 HOST_VIDEO_DIR 掛進容器"
)


@dataclass(frozen=True)
class PrepareInputs:
    project: str
    project_dir: Path
    insv: tuple[Path, ...]
    mp4: Path
    gpx: Optional[Path]
    out_dir: Path


# ---------------------------------------------------------------- 專案與輸入檔

def check_project_name(name: Any) -> str:
    if not isinstance(name, str) or PROJECT_PATTERN.fullmatch(name) is None:
        raise ServiceError(
            VALIDATION_ERROR,
            "專案名稱只能含文字、數字、底線、`.` 與 `-`，長度 1 到 64，且不能以 `.` 開頭",
            http_status=422,
        )
    return name


def video_projects(volume: VolumeLayout) -> list[str]:
    base = volume.video_root
    if not base.is_dir():
        return []
    return sorted(p.name for p in base.iterdir() if p.is_dir())


def _project_video_dir(volume: VolumeLayout, project: str) -> Path:
    available = video_projects(volume)
    if project not in available:
        message = f"找不到影片專案: {project}"
        if not available:
            message += f"。{NO_VIDEO_HINT}"
        raise ServiceError(BATCH_NOT_FOUND, message, http_status=404, details={"available": available})
    resolved = (volume.video_root / project).resolve()
    if not _is_within(resolved, volume.video_root.resolve()):
        raise ServiceError(PATH_NOT_ALLOWED, f"影片專案 {project} 指向 video/ 以外的位置，不允許", http_status=403)
    return resolved


def _resolve_file(project_dir: Path, name: Any, extension: str, label: str) -> Path:
    """只收檔名（不含路徑）；必須是專案資料夾內、副檔名正確的一般檔案，符號連結不得逃出專案資料夾。"""
    if not isinstance(name, str) or not name or not _is_name(name) or name in (".", "..") or name.startswith("."):
        raise ServiceError(VALIDATION_ERROR, f"{label} 只能填檔名（不含路徑）: {name!r}", http_status=422)
    if not name.lower().endswith(extension):
        raise ServiceError(WRONG_FILE_TYPE, f"{label} 必須是 {extension} 檔: {name}", http_status=422)
    path = project_dir / name
    if not path.is_file():
        available = sorted(p.name for p in project_dir.iterdir() if p.is_file() and p.name.lower().endswith(extension))
        raise ServiceError(BATCH_NOT_FOUND, f"找不到 {label}: {name}", http_status=404, details={"available": available})
    resolved = path.resolve()
    if not _is_within(resolved, project_dir):
        raise ServiceError(PATH_NOT_ALLOWED, f"{label} {name} 指向專案資料夾以外的位置，不允許", http_status=403)
    return resolved


def resolve_inputs(
    volume: VolumeLayout,
    project: str,
    insv: Sequence[str],
    mp4: str,
    gpx: Optional[str] = None,
) -> PrepareInputs:
    check_project_name(project)
    if not 1 <= len(insv) <= MAX_INSV:
        raise ServiceError(VALIDATION_ERROR, f"insv 需要 1 到 {MAX_INSV} 個檔案（依時間順序）", http_status=422)
    if len(set(insv)) != len(insv):
        raise ServiceError(VALIDATION_ERROR, "insv 不可重複", http_status=422)
    project_dir = _project_video_dir(volume, project)
    return PrepareInputs(
        project=project,
        project_dir=project_dir,
        insv=tuple(_resolve_file(project_dir, name, ".insv", "insv") for name in insv),  # 保持給定的順序
        mp4=_resolve_file(project_dir, mp4, ".mp4", "mp4"),
        gpx=_resolve_file(project_dir, gpx, ".gpx", "gpx") if gpx else None,
        out_dir=volume.prepare_root / project,
    )


# ---------------------------------------------------------------- 指紋、凍結與環境檢查

def _file_id(path: Path) -> list[Any]:
    stat = path.stat()
    return [path.name, stat.st_size, stat.st_mtime_ns]


def request_fingerprint(inputs: PrepareInputs, params: dict[str, Any]) -> str:
    """輸入檔（名稱、大小、修改時間）與會影響輸出的參數的指紋；不含時間戳與 `dry_run`。"""
    payload = {
        "insv": [_file_id(p) for p in inputs.insv],
        "mp4": _file_id(inputs.mp4),
        "gpx": _file_id(inputs.gpx) if inputs.gpx else None,
        "sequence_id": params.get("sequence_id"),
        "sequence_title": params.get("sequence_title"),
        "interval_sec": params.get("interval_sec"),
        "min_move_m": params.get("min_move_m"),
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()


def is_frozen(out_dir: Path) -> bool:
    return (out_dir / FROZEN_FILE).is_file()


def check_not_frozen(out_dir: Path) -> None:
    if is_frozen(out_dir):
        raise ServiceError(
            PREPARE_OUTPUT_FROZEN,
            f"專案 {out_dir.name} 的前處理輸出已凍結（有 {FROZEN_FILE}），不能重做。"
            "開始上傳後不得重產 JSONL 或 JPG；需要重做請改用新的專案名稱",
            http_status=409,
            details={"project": out_dir.name},
        )


def request_status(out_dir: Path, fingerprint: str) -> str:
    """`new`（沒有紀錄）、`match`（與先前相同）或 `mismatch`（不同或紀錄損毀）。"""
    path = out_dir / REQUEST_FILE
    if not path.is_file():
        return "new"
    try:
        stored = json.loads(path.read_text(encoding="utf-8")).get("fingerprint")
    except (OSError, ValueError, AttributeError):
        return "mismatch"
    return "match" if stored == fingerprint else "mismatch"


def check_request_matches(out_dir: Path, fingerprint: str) -> None:
    if request_status(out_dir, fingerprint) == "mismatch":
        raise ServiceError(
            PREPARE_PARAMS_MISMATCH,
            f"專案 {out_dir.name} 的輸出資料夾是用不同的輸入檔或參數產生的。"
            "前處理的完成標記不記錄參數，直接續跑會混用舊資料；請改用新的專案名稱",
            http_status=409,
            details={"project": out_dir.name},
        )


def write_request(out_dir: Path, fingerprint: str, summary: dict[str, Any]) -> None:
    """寫入指紋（先寫暫存檔再改名，不留半個檔案）。"""
    out_dir.mkdir(parents=True, exist_ok=True)
    body = {"fingerprint": fingerprint, "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "summary": summary}
    tmp = out_dir / f".{REQUEST_FILE}.tmp"
    tmp.write_text(json.dumps(body, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, out_dir / REQUEST_FILE)


def free_gib(path: Path) -> float:
    """路徑所在磁碟的剩餘空間（GiB）；路徑尚未建立時看最近的上層。"""
    probe = path
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    return shutil.disk_usage(probe).free / GIB


def check_disk_space(path: Path, min_free_gib: float) -> None:
    free = free_gib(path)
    if free < min_free_gib:
        raise ServiceError(
            INSUFFICIENT_DISK_SPACE,
            f"輸出位置剩餘 {free:.1f} GiB，低於需要的 {min_free_gib:.1f} GiB（前處理輸出約 7 GB）",
            http_status=507,
            details={"free_gib": round(free, 1), "required_gib": min_free_gib},
        )


def tool_status() -> dict[str, bool]:
    return {tool: shutil.which(tool) is not None for tool in REQUIRED_TOOLS}


def check_tools() -> None:
    missing = [tool for tool, found in tool_status().items() if not found]
    if missing:
        raise ServiceError(
            PREPARE_TOOLS_MISSING,
            "找不到前處理需要的工具: " + "、".join(missing),
            http_status=503,
            details={"missing": missing},
        )


def preflight(volume: VolumeLayout, inputs: PrepareInputs, fingerprint: str, min_free_gib: float) -> dict[str, Any]:
    """預演的結果：不執行也不寫檔，只回報正式執行前會被檢查的每一項。"""
    free = free_gib(volume.prepare_root)
    return {
        "tools": tool_status(),
        "inputs": {
            "project": inputs.project,
            "insv": [{"name": p.name, "size_bytes": p.stat().st_size} for p in inputs.insv],
            "mp4": {"name": inputs.mp4.name, "size_bytes": inputs.mp4.stat().st_size},
            "gpx": {"name": inputs.gpx.name, "size_bytes": inputs.gpx.stat().st_size} if inputs.gpx else None,
        },
        "output_dir": str(inputs.out_dir),
        "frozen": is_frozen(inputs.out_dir),
        "request": request_status(inputs.out_dir, fingerprint),
        "free_gib": round(free, 1),
        "required_gib": min_free_gib,
        "enough_space": free >= min_free_gib,
    }


def host_path(label: str, *parts: str) -> Optional[str]:
    """主機端的完整路徑（給人看），分隔符號跟著 volume 標籤的風格；沒設標籤時回 None。"""
    if not label:
        return None
    windows = "\\" in label or re.match(r"^[A-Za-z]:", label) is not None
    sep = "\\" if windows else "/"
    return label.rstrip("/\\") + sep + sep.join(parts)


# ---------------------------------------------------------------- 方向檢查圖

def _direction_dir(volume: VolumeLayout, project: str) -> Path:
    check_project_name(project)
    project_dir = volume.prepare_root / project
    directory = (project_dir / "geo" / "direction_check").resolve()
    if not _is_within(directory, volume.prepare_root.resolve()):
        raise ServiceError(PATH_NOT_ALLOWED, "方向檢查圖的位置不在 output/prepare/ 之下，不允許", http_status=403)
    if not directory.is_dir():
        raise ServiceError(
            BATCH_NOT_FOUND,
            f"專案 {project} 還沒有方向檢查圖（前處理尚未跑到方向確認這一步，或專案不存在）",
            http_status=404,
            details={"project": project},
        )
    return directory


def list_direction_checks(volume: VolumeLayout, project: str) -> list[dict[str, Any]]:
    directory = _direction_dir(volume, project)
    items = []
    for path in directory.iterdir():
        match = DIRECTION_FILE.fullmatch(path.name)
        if match is None or not path.is_file():
            continue  # 白名單以外的檔案一律不列出
        items.append({
            "name": path.name,
            "pair": int(match.group(1)),
            "role": match.group(2),
            "variant": match.group(3),
            "size_bytes": path.stat().st_size,
        })
    return sorted(items, key=lambda i: (i["pair"], i["role"], i["variant"]))


def direction_check_file(volume: VolumeLayout, project: str, name: str) -> Path:
    directory = _direction_dir(volume, project)
    if DIRECTION_FILE.fullmatch(name) is None:
        raise ServiceError(
            VALIDATION_ERROR, "檔名格式不符；請用 GET .../direction-check 列出的檔名", http_status=422
        )
    resolved = (directory / name).resolve()
    if not _is_within(resolved, directory):
        raise ServiceError(PATH_NOT_ALLOWED, "檢查圖指向資料夾以外的位置，不允許", http_status=403)
    if not resolved.is_file():
        raise ServiceError(BATCH_NOT_FOUND, f"找不到檢查圖: {name}", http_status=404, details={"project": project})
    return resolved
