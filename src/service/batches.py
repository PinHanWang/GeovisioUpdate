"""批次預檢：在上傳前檢查輸入與影像是否齊全，不寫入任何東西。

檢查項目（規格第八節）：副檔名與種類相符、輸入可解析、keyname 與影像對得上、
影像資料夾內有無子資料夾、檔案大小在數秒內沒有變動（避免複製到一半就開始）。
"""

from __future__ import annotations

import asyncio
import csv
import os
import io
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from src.service.errors import FILES_CHANGING, VALIDATION_ERROR, WRONG_FILE_TYPE
from src.service.volume import ALL_DATA_EXTENSIONS, DATA_EXTENSIONS, ResolvedBatch, VolumeLayout

IMAGE_EXTENSIONS = (".jpg", ".jpeg")
MAX_LISTED = 20  # 錯誤訊息中最多列出幾個檔名


@dataclass
class PreflightReport:
    ok: bool = True
    errors: list[dict] = field(default_factory=list)
    warnings: list[dict] = field(default_factory=list)
    input_files: list[str] = field(default_factory=list)
    record_count: Optional[int] = None
    image_count: Optional[int] = None
    missing_images: list[str] = field(default_factory=list)

    def add_error(self, code: str, message: str, **details) -> None:
        self.errors.append({"code": code, "message": message, **details})
        self.ok = False

    def add_warning(self, code: str, message: str, **details) -> None:
        self.warnings.append({"code": code, "message": message, **details})

    def to_dict(self) -> dict:
        return {
            "ok": self.ok,
            "errors": self.errors,
            "warnings": self.warnings,
            "input_files": self.input_files,
            "record_count": self.record_count,
            "image_count": self.image_count,
            "missing_images": self.missing_images,
        }


def collect_data_files(resolved: ResolvedBatch) -> tuple[list[Path], list[Path]]:
    """回傳（種類相符的資料檔, 種類不符的資料檔）。資料夾不遞迴；其他副檔名的檔案忽略。"""
    allowed = DATA_EXTENSIONS[resolved.kind]
    path = resolved.input_path
    files = [path] if path.is_file() else sorted(p for p in path.iterdir() if p.is_file())
    right, wrong = [], []
    for file in files:
        suffix = file.suffix.lower()
        if suffix in allowed:
            right.append(file)
        elif suffix in ALL_DATA_EXTENSIONS:
            wrong.append(file)
    return right, wrong


def _read_text(path: Path) -> str:
    """交工 CSV 可能是 UTF-8 或 Big5（cp950）；依序嘗試。"""
    raw = path.read_bytes()
    for encoding in ("utf-8-sig", "cp950"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    raise ValueError("無法以 UTF-8 或 Big5 解碼")


def extract_keynames(kind: str, files: list[Path]) -> tuple[list[str], list[tuple[Path, str]]]:
    """從輸入檔取出 keyname（含重複）；回傳（keynames, 無法解析的 (檔案, 原因)）。"""
    keynames: list[str] = []
    failures: list[tuple[Path, str]] = []
    for file in files:
        try:
            text = _read_text(file)
            if kind == "tms":
                reader = csv.DictReader(io.StringIO(text))
                if not reader.fieldnames or "KeyName" not in reader.fieldnames:
                    raise ValueError("缺少 KeyName 欄位")
                keynames.extend(row["KeyName"] for row in reader if row.get("KeyName"))
            elif file.suffix.lower() == ".jsonl":
                for number, line in enumerate(text.splitlines(), 1):
                    if not line.strip():
                        continue
                    try:
                        keynames.append(json.loads(line)["keyname"])
                    except (json.JSONDecodeError, KeyError, TypeError) as exc:
                        raise ValueError(f"第 {number} 行無法解析: {exc}") from exc
            else:
                data = json.loads(text)
                records = data if isinstance(data, list) else data.get("records", [])
                keynames.extend(r["keyname"] for r in records)
        except (ValueError, KeyError, TypeError, AttributeError, OSError) as exc:
            failures.append((file, str(exc)))
    return keynames, failures


def scan_images(images_dir: Path) -> tuple[list[str], list[str]]:
    """單次 `scandir` 掃影像資料夾，回傳（影像檔名清單, 子資料夾名稱）。

    用目錄項目的型別資訊判斷檔案或資料夾，**不對每個檔案另外 `stat`**。
    實測：Windows 掛載資料夾上每次 `stat` 約 6 毫秒，1000 張影像逐檔 `stat` 多次會慢到十幾秒。
    """
    images, subdirs = [], []
    with os.scandir(images_dir) as entries:
        for entry in entries:
            if entry.is_dir():
                subdirs.append(entry.name)
            elif entry.is_file() and os.path.splitext(entry.name)[1].lower() in IMAGE_EXTENSIONS:
                images.append(entry.name)
    return sorted(images), sorted(subdirs)


SAMPLE_SIZE = 50  # 穩定檢查時抽樣量測大小的影像張數


def _snapshot(files: list[Path], images_dir: Optional[Path]) -> dict:
    """判斷檔案是否仍在複製的快照。

    內容：輸入檔大小、影像數量、影像資料夾的修改時間、均勻抽樣 `SAMPLE_SIZE` 張影像的大小。
    不逐張量測：複製中的資料夾在幾秒內一定會有新檔案出現（數量與資料夾修改時間改變），
    逐張 `stat` 在掛載資料夾上太慢（見 `scan_images`）。
    """
    snap: dict = {str(f): f.stat().st_size for f in files}
    if images_dir is not None and images_dir.is_dir():
        images, _ = scan_images(images_dir)
        step = max(1, len(images) // SAMPLE_SIZE)
        sampled = images[::step][:SAMPLE_SIZE]
        snap["<images>"] = {
            "count": len(images),
            "dir_mtime_ns": images_dir.stat().st_mtime_ns,
            "sample": {name: (images_dir / name).stat().st_size for name in sampled},
        }
    return snap


def _iso(timestamp: float) -> str:
    from datetime import datetime, timezone

    return datetime.fromtimestamp(timestamp, timezone.utc).isoformat(timespec="seconds")


def summarize_batch(volume: VolumeLayout, kind: str, name: str, *, detailed: bool = False) -> dict:
    """單一批次的摘要：有無輸入檔、影像張數、大小、最後修改時間。

    列表（`detailed=False`）只量測輸入檔與影像資料夾本身，不逐張影像 `stat`，大批次也很快；
    詳情（`detailed=True`）才加上影像總大小（逐張量測，較慢）。
    """
    input_path = volume.find_input(kind, name)
    images_dir = volume.find_images(kind, name)
    files: list[Path] = []
    if input_path is not None:
        if input_path.is_file():
            files = [input_path]
        else:
            with os.scandir(input_path) as entries:
                files = sorted(Path(e.path) for e in entries if e.is_file())
    data_files = [f for f in files if f.suffix.lower() in ALL_DATA_EXTENSIONS]
    image_names = scan_images(images_dir)[0] if images_dir is not None else []
    data_stats = [f.stat() for f in data_files]  # 每個資料檔只量一次，大小與修改時間共用
    measured = data_stats + ([images_dir.stat()] if images_dir is not None else [])
    summary = {
        "kind": kind,
        "name": name,
        "has_input": input_path is not None and bool(data_files),
        "input_files": [f.name for f in data_files],
        "has_images": images_dir is not None,
        "image_count": len(image_names),
        "input_size_bytes": sum(st.st_size for st in data_stats),
        "modified": _iso(max(st.st_mtime for st in measured)) if measured else None,
    }
    if detailed:
        summary["images_size_bytes"] = _images_size(images_dir) if images_dir else 0
    return summary


def _images_size(images_dir: Path) -> int:
    """影像總大小。用 scandir 的項目取大小（Windows 上來自目錄列表，不必逐檔另外 `stat`）。"""
    total = 0
    with os.scandir(images_dir) as entries:
        for entry in entries:
            if entry.is_file() and os.path.splitext(entry.name)[1].lower() in IMAGE_EXTENSIONS:
                total += entry.stat().st_size
    return total


def list_directory(path: Path, limit: int = 1000) -> dict:
    """唯讀列出一個資料夾（不遞迴）。

    先用單次 `scandir` 的類型資訊排序（資料夾在前、再依名稱），只對**要回傳的那些**項目取大小與時間；
    不在排序時逐項 `stat`（一個有兩萬張影像的資料夾會多出兩萬次 `stat`，掛載資料夾上要數分鐘）。
    """
    with os.scandir(path) as scanned:
        listing = sorted(scanned, key=lambda e: (not e.is_dir(), e.name.casefold()))
    entries = []
    for entry in listing[:limit]:
        is_dir = entry.is_dir()
        stat = entry.stat()
        entries.append({
            "name": entry.name,
            "type": "dir" if is_dir else "file",
            "size": None if is_dir else stat.st_size,
            "modified": _iso(stat.st_mtime),
        })
    return {"entries": entries, "truncated": len(listing) > limit}


def _inspect(resolved: ResolvedBatch) -> tuple[PreflightReport, list[Path]]:
    """預檢的同步部分（讀檔與掃描資料夾；在執行緒內執行）。回傳（報告, 種類相符的資料檔）。"""
    report = PreflightReport()
    right, wrong = collect_data_files(resolved)

    for file in wrong:
        report.add_error(
            WRONG_FILE_TYPE,
            f"{resolved.kind} 批次不收 {file.suffix} 檔: {file.name}",
            file=file.name,
        )
    if not right:
        report.add_error(
            VALIDATION_ERROR,
            f"找不到可用的資料檔（{resolved.kind} 需要 {'、'.join(DATA_EXTENSIONS[resolved.kind])}）",
        )
        return report, []
    report.input_files = [f.name for f in right]

    keynames, failures = extract_keynames(resolved.kind, right)
    for file, reason in failures:
        report.add_error(VALIDATION_ERROR, f"無法解析 {file.name}: {reason}", file=file.name)
    report.record_count = len(keynames)

    if resolved.images_dir is not None:
        images_dir = resolved.images_dir
        image_names, subdirs = scan_images(images_dir)
        if subdirs:
            report.add_warning(
                "SUBDIRECTORY_IGNORED",
                "影像資料夾內有子資料夾，不會遞迴讀取（影像必須放在同一層）",
                folders=subdirs[:MAX_LISTED],
            )
        stems = {os.path.splitext(name)[0] for name in image_names}
        report.image_count = len(stems)
        if not failures:
            missing = sorted(set(keynames) - stems)
            report.missing_images = missing[:MAX_LISTED]
            if missing:
                report.add_error(
                    VALIDATION_ERROR,
                    f"{len(missing)} 筆資料找不到對應影像（{{keyname}}.jpg）",
                    count=len(missing),
                    examples=missing[:MAX_LISTED],
                )

    return report, right


async def validate_batch(
    resolved: ResolvedBatch,
    *,
    stable_seconds: float = 0.0,
) -> PreflightReport:
    """預檢一個批次。`resolved.images_dir` 為 None 時不檢查影像（例如回填）。

    讀檔與掃描資料夾在執行緒內執行（掛載資料夾上很慢，不能卡住事件迴圈）。
    """
    report, right = await asyncio.to_thread(_inspect, resolved)
    if stable_seconds > 0 and right:
        before = await asyncio.to_thread(_snapshot, right, resolved.images_dir)
        await asyncio.sleep(stable_seconds)
        if await asyncio.to_thread(_snapshot, right, resolved.images_dir) != before:
            report.add_error(FILES_CHANGING, f"檔案在 {stable_seconds} 秒內仍有變動，可能還在複製，請稍後再試")
    return report
