"""Volume 結構與路徑解析。

單一掛載點 `root`（容器內為 `/volume`）：

    input/{tms,standard,pano}/   輸入檔（只讀）
    images/{tms,standard,pano}/  影像（只讀）
    state/jobs/                  任務資料夾（可寫）
    state/pano/                  360 續傳狀態（可寫，位置固定，呼叫端不能指定）
    output/reports/              報告（可寫）
    logs/                        日誌（可寫）

所有外部給的路徑都先 `resolve()`（跟隨符號連結）再檢查是否在允許的根目錄之下。
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from src.service.errors import (
    AMBIGUOUS_NAME,
    BATCH_NOT_FOUND,
    PATH_NOT_ALLOWED,
    VALIDATION_ERROR,
    VOLUME_NOT_MOUNTED,
    ServiceError,
)

KINDS = ("tms", "standard", "pano")

# 各種類的資料檔副檔名（小寫）。平面交工只收 CSV，標準與 360 收 JSONL／JSON。
DATA_EXTENSIONS: dict[str, tuple[str, ...]] = {
    "tms": (".csv",),
    "standard": (".jsonl", ".json"),
    "pano": (".jsonl", ".json"),
}

# 所有「看起來像資料檔」的副檔名；放進錯誤種類的資料夾時用來報 WRONG_FILE_TYPE
ALL_DATA_EXTENSIONS = (".csv", ".jsonl", ".json")


@dataclass(frozen=True)
class ResolvedBatch:
    """解析後的實際位置，寫入任務的 `resolved` 欄位供使用者確認。"""

    kind: str
    batch: Optional[str]
    input_path: Path
    images_dir: Optional[Path]

    def to_dict(self) -> dict:
        return {
            "kind": self.kind,
            "batch": self.batch,
            "input": str(self.input_path),
            "images": str(self.images_dir) if self.images_dir is not None else None,
        }


def _is_within(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def _is_name(value: str) -> bool:
    """不含 `/` 或 `\\` 視為名稱；否則視為路徑。"""
    return "/" not in value and "\\" not in value


class VolumeLayout:
    def __init__(self, root: Path) -> None:
        self.root = Path(root).resolve()
        self.input_root = self.root / "input"
        self.images_root = self.root / "images"
        self.state_root = self.root / "state"
        self.jobs_dir = self.state_root / "jobs"
        self.pano_state_dir = self.state_root / "pano"
        self.reports_dir = self.root / "output" / "reports"
        self.logs_dir = self.root / "logs"

    # ---- 結構 ----

    @property
    def writable_dirs(self) -> tuple[Path, ...]:
        return (self.jobs_dir, self.pano_state_dir, self.reports_dir, self.logs_dir)

    def check_mount(self) -> None:
        """`root` 必須是掛載點，否則狀態會寫進容器暫存層，容器移除後遺失。"""
        if not os.path.ismount(self.root):
            raise ServiceError(
                VOLUME_NOT_MOUNTED,
                f"{self.root} 不是掛載點，拒絕啟動（請確認 compose 的 volume 設定）",
                http_status=503,
            )

    def ensure_structure(self) -> None:
        """冪等建立可寫的資料夾。`input/`、`images/` 由使用者放檔案，服務不建立內容。"""
        for directory in self.writable_dirs:
            directory.mkdir(parents=True, exist_ok=True)

    def expected_structure(self) -> list[dict]:
        """期望結構與實際是否存在（給 `GET /mounts`）。"""
        entries: list[tuple[Path, bool]] = []
        for kind in KINDS:
            entries.append((self.input_root / kind, False))
            entries.append((self.images_root / kind, False))
        entries.extend((d, True) for d in self.writable_dirs)
        return [
            {
                "path": path.relative_to(self.root).as_posix(),
                "exists": path.is_dir(),
                "writable_by_service": writable,
            }
            for path, writable in entries
        ]

    def assert_writable_path(self, path: Path) -> Path:
        """服務只允許寫入 `state/`、`output/`、`logs/`。"""
        resolved = Path(path).resolve()
        allowed = (self.state_root, self.root / "output", self.logs_dir)
        if not any(_is_within(resolved, root) for root in allowed):
            raise ServiceError(PATH_NOT_ALLOWED, f"不允許寫入此位置: {path}", http_status=403)
        return resolved

    # ---- 路徑 ----

    def resolve_path(self, value: str, allowed_root: Path) -> Path:
        """把外部給的路徑解析成實際路徑，並確認在 `allowed_root` 之下。

        相對路徑視為相對於 volume 根目錄；拒絕含 `..` 的路徑與逃出根目錄的符號連結。
        """
        raw = Path(value)
        if ".." in raw.parts:
            raise ServiceError(PATH_NOT_ALLOWED, f"路徑不可含 '..': {value}", http_status=403)
        candidate = raw if raw.is_absolute() else self.root / raw
        resolved = candidate.resolve()
        if not _is_within(resolved, allowed_root):
            raise ServiceError(
                PATH_NOT_ALLOWED,
                f"路徑必須在 {allowed_root.relative_to(self.root).as_posix()}/ 之下: {value}",
                http_status=403,
            )
        return resolved

    # ---- 批次 ----

    def list_batches(self, kind: str) -> dict[str, list[str]]:
        self._check_kind(kind)
        return {"input": self._input_names(kind), "images": self._image_names(kind)}

    def resolve_batch(
        self,
        kind: str,
        *,
        batch: Optional[str] = None,
        input: Optional[str] = None,  # noqa: A002 - 與 API 參數同名
        images: Optional[str] = None,
        need_images: bool = True,
    ) -> ResolvedBatch:
        """依規格第八節的規則，把 `batch`／`input`／`images` 解析成實際位置。"""
        self._check_kind(kind)
        if batch is None and input is None:
            raise ServiceError(VALIDATION_ERROR, "至少要給 batch 或 input", http_status=422)
        if need_images and batch is None and images is None:
            raise ServiceError(VALIDATION_ERROR, "至少要給 batch 或 images", http_status=422)

        input_ref = input if input is not None else batch
        input_path = self._resolve_input(kind, input_ref)

        images_dir: Optional[Path] = None
        if need_images:
            images_ref = images if images is not None else batch
            images_dir = self._resolve_images(kind, images_ref)
        return ResolvedBatch(kind=kind, batch=batch, input_path=input_path, images_dir=images_dir)

    # ---- 內部 ----

    @staticmethod
    def _check_kind(kind: str) -> None:
        if kind not in KINDS:
            raise ServiceError(VALIDATION_ERROR, f"未知的種類: {kind}（可用: {', '.join(KINDS)}）", http_status=422)

    def _input_names(self, kind: str) -> list[str]:
        base = self.input_root / kind
        if not base.is_dir():
            return []
        exts = DATA_EXTENSIONS[kind]
        names = set()
        for entry in base.iterdir():
            if entry.is_dir():
                names.add(entry.name)
            elif entry.is_file() and entry.suffix.lower() in exts:
                names.add(entry.stem)
        return sorted(names)

    def _image_names(self, kind: str) -> list[str]:
        base = self.images_root / kind
        if not base.is_dir():
            return []
        return sorted(entry.name for entry in base.iterdir() if entry.is_dir())

    def _resolve_input(self, kind: str, ref: str) -> Path:
        if not _is_name(ref):
            path = self.resolve_path(ref, self.input_root)
            if not path.exists():
                raise ServiceError(BATCH_NOT_FOUND, f"找不到輸入: {ref}", http_status=404)
            return path

        base = self.input_root / kind
        exts = DATA_EXTENSIONS[kind]
        entries = list(base.iterdir()) if base.is_dir() else []

        # 候選：資料夾，或副檔名符合該種類的資料檔；比對名稱時資料夾用全名、檔案用不含副檔名的名稱
        candidates = [e for e in entries if e.is_dir() or (e.is_file() and e.suffix.lower() in exts)]

        def name_of(entry: Path) -> str:
            return entry.name if entry.is_dir() else entry.stem

        found = [e for e in candidates if name_of(e) == ref]
        if not found:
            found = [e for e in candidates if name_of(e).casefold() == ref.casefold()]
        return self._pick_one(found, ref, self._input_names(kind), "輸入")

    def _resolve_images(self, kind: str, ref: str) -> Path:
        if not _is_name(ref):
            path = self.resolve_path(ref, self.images_root)
            if not path.is_dir():
                raise ServiceError(BATCH_NOT_FOUND, f"找不到影像資料夾: {ref}", http_status=404)
            return path

        base = self.images_root / kind
        dirs = [e for e in base.iterdir() if e.is_dir()] if base.is_dir() else []
        found = [d for d in dirs if d.name == ref]
        if not found:
            found = [d for d in dirs if d.name.casefold() == ref.casefold()]
        return self._pick_one(found, ref, self._image_names(kind), "影像資料夾")

    @staticmethod
    def _pick_one(found: list[Path], ref: str, available: list[str], what: str) -> Path:
        if not found:
            raise ServiceError(
                BATCH_NOT_FOUND,
                f"找不到{what}: {ref}",
                http_status=404,
                details={"available": available},
            )
        if len(found) > 1:
            raise ServiceError(
                AMBIGUOUS_NAME,
                f"{what}名稱 {ref} 對應到多個項目，請改用路徑指定",
                http_status=409,
                details={"candidates": sorted(str(p.name) for p in found)},
            )
        return found[0].resolve()
