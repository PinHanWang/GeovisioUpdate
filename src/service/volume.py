"""Volume 結構與路徑解析。

單一掛載點 `root`（容器內為 `/volume`）：

    input/{tms,standard,pano}/   輸入檔（只讀）
    images/{tms,standard,pano}/  影像（只讀）
    video/<專案>/                360 前處理的原始影片與 .insv（只讀；由主機另外掛載）。
                                 不放在 input/ 之下：input/ 本身是唯讀掛載，容器引擎無法在唯讀的上層建立巢狀掛載點
    state/jobs/                  任務資料夾（可寫）
    state/pano/                  360 續傳狀態（可寫，位置固定，呼叫端不能指定）
    output/reports/              報告（可寫）
    output/prepare/<專案>/       360 前處理的輸出（可寫）；已凍結的 pano_out 也可當作 360 上傳的批次來源
    logs/                        日誌（可寫）

所有外部給的路徑都先 `resolve()`（跟隨符號連結）再檢查是否在允許的根目錄之下。
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

from src.service.errors import (
    AMBIGUOUS_NAME,
    BATCH_NOT_FOUND,
    PATH_NOT_ALLOWED,
    PREPARE_NOT_FROZEN,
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

# 360 前處理輸出：`pano_out/` 放 JPG 與 records.jsonl；`SHA256SUMS.txt` 是前處理最後一步（凍結）寫的。
# 上傳只認已凍結的輸出（上傳開始後不得重產 JSONL 或 JPG）
PREPARED_PANO_DIR = "pano_out"
PREPARED_FROZEN_FILE = "SHA256SUMS.txt"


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


def _reject_control_chars(value: str) -> None:
    """路徑含 NUL 等控制字元一律拒絕（否則 Path.resolve() 會拋 ValueError，變成 500）。"""
    if any(ord(ch) < 32 for ch in value):
        raise ServiceError(PATH_NOT_ALLOWED, "路徑不可含控制字元", http_status=403)


def _is_within(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def _scan(base: Path) -> list[tuple[Path, bool, bool]]:
    """單次 `scandir`：回傳（路徑, 是資料夾, 是檔案）。

    類型資訊來自目錄列表本身，**不對每個項目另外 `stat`**。實測 Windows 掛載資料夾每次 `stat` 約 6 毫秒，
    一個有 100 個批次的資料夾逐項 `stat` 一次就是 0.6 秒，而名稱解析每個批次要做好幾次。
    """
    if not base.is_dir():
        return []
    found = []
    with os.scandir(base) as entries:
        for entry in entries:
            try:
                found.append((Path(entry.path), entry.is_dir(), entry.is_file()))
            except OSError:
                continue  # 掃描當下被移走或無法存取的項目略過
    return found


def _is_name(value: str) -> bool:
    """不含 `/` 或 `\\` 視為名稱；否則視為路徑。"""
    return "/" not in value and "\\" not in value


class VolumeLayout:
    def __init__(self, root: Path) -> None:
        self.root = Path(root).resolve()
        self.input_root = self.root / "input"
        self.video_root = self.root / "video"
        self.images_root = self.root / "images"
        self.state_root = self.root / "state"
        self.jobs_dir = self.state_root / "jobs"
        self.pano_state_dir = self.state_root / "pano"
        self.reports_dir = self.root / "output" / "reports"
        self.prepare_root = self.root / "output" / "prepare"
        self.logs_dir = self.root / "logs"

    # ---- 結構 ----

    @property
    def writable_dirs(self) -> tuple[Path, ...]:
        return (self.jobs_dir, self.pano_state_dir, self.reports_dir, self.prepare_root, self.logs_dir)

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
        entries.append((self.video_root, False))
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
        _reject_control_chars(value)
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

    def _locate(self, value: str, allowed_root: Path, kind_root: Path, *, must_be_dir: bool) -> Optional[Path]:
        """解析路徑型的參數。

        絕對路徑只試它自己；相對路徑依序試（1）相對於 volume 根目錄（例如 `input/tms/b1`）、
        （2）相對於該種類的根目錄（例如 `b1/sub`，等同 `input/tms/b1/sub`），取第一個存在的。
        回傳 None 表示路徑都在允許範圍內但不存在；所有候選都逃出允許範圍則拒絕。
        """
        _reject_control_chars(value)
        raw = Path(value)
        if ".." in raw.parts:
            raise ServiceError(PATH_NOT_ALLOWED, f"路徑不可含 '..': {value}", http_status=403)
        candidates = [raw] if raw.is_absolute() else [self.root / raw, kind_root / raw]
        inside = [c.resolve() for c in candidates if _is_within(c.resolve(), allowed_root)]
        if not inside:
            raise ServiceError(
                PATH_NOT_ALLOWED,
                f"路徑必須在 {allowed_root.relative_to(self.root).as_posix()}/ 之下: {value}",
                http_status=403,
            )
        for path in inside:
            if (path.is_dir() if must_be_dir else path.exists()):
                return path
        # 允許範圍內都不存在，但路徑指向別處真實存在的東西（例如把影像資料夾填進 input）：
        # 明確拒絕，比回「找不到」更能讓使用者發現放錯位置
        if any(c.resolve().exists() and not _is_within(c.resolve(), allowed_root) for c in candidates):
            raise ServiceError(
                PATH_NOT_ALLOWED,
                f"路徑必須在 {allowed_root.relative_to(self.root).as_posix()}/ 之下: {value}",
                http_status=403,
            )
        return None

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

    def find_input(self, kind: str, name: str) -> Optional[Path]:
        """依名稱找輸入；找不到回 None（同名多個仍會拋 AMBIGUOUS_NAME）。"""
        self._check_kind(kind)
        try:
            return self._resolve_input(kind, name)
        except ServiceError as exc:
            if exc.code == BATCH_NOT_FOUND:
                return None
            raise

    def find_images(self, kind: str, name: str) -> Optional[Path]:
        """依名稱找影像資料夾；找不到回 None。"""
        self._check_kind(kind)
        try:
            return self._resolve_images(kind, name)
        except ServiceError as exc:
            if exc.code == BATCH_NOT_FOUND:
                return None
            raise

    # ---- 360 前處理輸出（當作 pano 批次的第三個來源）----

    @staticmethod
    def _is_frozen_prepare(project_dir: Path) -> bool:
        # 專案資料夾本身不能是符號連結：指向兄弟專案時，會把別的專案的輸出當成這個專案的
        return (
            not project_dir.is_symlink()
            and (project_dir / PREPARED_PANO_DIR).is_dir()
            and (project_dir / PREPARED_FROZEN_FILE).is_file()
        )

    def prepared_names(self) -> list[str]:
        """已凍結、可當作 360 上傳來源的前處理專案名稱。"""
        return sorted(p.name for p, is_dir, _ in _scan(self.prepare_root) if is_dir and self._is_frozen_prepare(p))

    def _prepared_dirs(self, ref: str, *, fold: bool, names: Optional[list[str]] = None) -> list[Path]:
        """名稱對得上的已凍結前處理輸出（`output/prepare/<名稱>/pano_out`）。`names` 給了就不再掃描。"""
        wanted = ref.casefold() if fold else ref
        return [
            self.prepare_root / name / PREPARED_PANO_DIR
            for name in (self.prepared_names() if names is None else names)
            if (name.casefold() if fold else name) == wanted
        ]

    def _require_frozen_if_prepared(self, path: Path) -> None:
        """路徑落在 `output/prepare/` 之下時：只能是 `<專案>/pano_out` 之內，而且該專案必須已凍結。

        前處理的其他輸出（`frames/` 的原始影格沒有位置與方位角、`geo/` 的中間檔等）都不是上傳來源。
        """
        if not _is_within(path, self.prepare_root):
            return
        parts = path.relative_to(self.prepare_root).parts
        if len(parts) < 2 or parts[1] != PREPARED_PANO_DIR:
            raise ServiceError(
                PATH_NOT_ALLOWED,
                f"前處理的輸出只有 {PREPARED_PANO_DIR}/ 可以當作上傳來源，不能用 output/prepare/ 底下的其他位置",
                http_status=403,
            )
        if not (self.prepare_root / parts[0] / PREPARED_FROZEN_FILE).is_file():
            self._raise_not_frozen(parts[0])

    @staticmethod
    def _raise_not_frozen(project: str) -> None:
        raise ServiceError(
            PREPARE_NOT_FROZEN,
            f"前處理專案 {project} 尚未完成（沒有 SHA256SUMS.txt），不能當作上傳來源。"
            "請先完成前處理（包含確認方向）；開始上傳後不得再重產 JSONL 或 JPG。",
            http_status=409,
            details={"project": project},
        )

    def _raise_if_unfrozen_prepare_named(self, ref: str) -> None:
        """名稱找不到任何來源時，若 `output/prepare/` 有同名的專案（前處理進行中，或停在方向確認），
        給明確的錯誤而不是「找不到」。能走到這裡的專案一定尚未凍結（已凍結的已列入來源）。"""
        for path, is_dir, _ in _scan(self.prepare_root):
            if is_dir and path.name.casefold() == ref.casefold():
                if path.is_symlink():  # 符號連結的專案資料夾一律不認（可能指向別處或兄弟專案），不要說成「尚未完成」
                    raise ServiceError(
                        PATH_NOT_ALLOWED,
                        f"output/prepare/{path.name} 是符號連結，不能當作上傳來源",
                        http_status=403,
                    )
                self._raise_not_frozen(path.name)

    def _locate_for_kind(
        self, kind: str, ref: str, allowed_root: Path, kind_root: Path, *, must_be_dir: bool
    ) -> Optional[Path]:
        """路徑型參數的解析。360 另外允許 `output/prepare/` 之下（且必須已凍結）。"""
        try:
            return self._locate(ref, allowed_root, kind_root, must_be_dir=must_be_dir)
        except ServiceError as exc:
            if kind != "pano" or exc.code != PATH_NOT_ALLOWED:
                raise
            try:
                path = self._locate(ref, self.prepare_root, kind_root, must_be_dir=must_be_dir)
            except ServiceError:
                raise exc from None  # 兩邊都不允許時，維持原本的錯誤訊息
            if path is not None:
                self._require_frozen_if_prepared(path)
            return path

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
        for entry, is_dir, is_file in _scan(base):
            if is_dir:
                names.add(entry.name)
            elif is_file and entry.suffix.lower() in exts:
                names.add(entry.stem)
        if kind == "pano":
            names.update(self.prepared_names())
        return sorted(names)

    def _image_names(self, kind: str) -> list[str]:
        base = self.images_root / kind
        names = {entry.name for entry, is_dir, _ in _scan(base) if is_dir}
        if kind == "pano":
            names.update(self.prepared_names())
        return sorted(names)

    def _resolve_input(self, kind: str, ref: str) -> Path:
        base = self.input_root / kind
        if not _is_name(ref):
            path = self._locate_for_kind(kind, ref, self.input_root, base, must_be_dir=False)
            if path is None:
                raise ServiceError(
                    BATCH_NOT_FOUND, f"找不到輸入: {ref}", http_status=404,
                    details={"available": self._input_names(kind)},
                )
            return path

        exts = DATA_EXTENSIONS[kind]
        # 候選：資料夾，或副檔名符合該種類的資料檔。單次 scandir，不逐項 stat
        candidates = [(e, is_dir) for e, is_dir, is_file in _scan(base) if is_dir or (is_file and e.suffix.lower() in exts)]

        def names_of(entry: Path, is_dir: bool) -> tuple[str, ...]:
            """資料夾只用全名；檔案可用「不含副檔名」或「完整檔名」（b2 與 b2.csv 都找得到 b2.csv）。"""
            return (entry.name,) if is_dir else (entry.stem, entry.name)

        prepared = self.prepared_names() if kind == "pano" else []  # 只掃一次
        found = [e for e, d in candidates if ref in names_of(e, d)]
        found += self._prepared_dirs(ref, fold=False, names=prepared)
        if not found:
            folded = ref.casefold()
            found = [e for e, d in candidates if any(n.casefold() == folded for n in names_of(e, d))]
            found += self._prepared_dirs(ref, fold=True, names=prepared)
        if not found and kind == "pano":
            self._raise_if_unfrozen_prepare_named(ref)
        # 可用名稱清單只在要報錯時才建立（成功的路徑不必再掃描一次）
        return self._pick_one(
            found, ref, lambda: self._input_names(kind), "輸入",
            (self.input_root, self.prepare_root) if kind == "pano" else (self.input_root,),  # 平面種類不能借道 output/prepare
        )

    def _resolve_images(self, kind: str, ref: str) -> Path:
        base = self.images_root / kind
        if not _is_name(ref):
            path = self._locate_for_kind(kind, ref, self.images_root, base, must_be_dir=True)
            if path is None:
                raise ServiceError(
                    BATCH_NOT_FOUND, f"找不到影像資料夾: {ref}", http_status=404,
                    details={"available": self._image_names(kind)},
                )
            return path

        dirs = [e for e, is_dir, _ in _scan(base) if is_dir]
        prepared = self.prepared_names() if kind == "pano" else []  # 只掃一次
        found = [d for d in dirs if d.name == ref]
        found += self._prepared_dirs(ref, fold=False, names=prepared)
        if not found:
            found = [d for d in dirs if d.name.casefold() == ref.casefold()]
            found += self._prepared_dirs(ref, fold=True, names=prepared)
        if not found and kind == "pano":
            self._raise_if_unfrozen_prepare_named(ref)
        return self._pick_one(
            found, ref, lambda: self._image_names(kind), "影像資料夾",
            (self.images_root, self.prepare_root) if kind == "pano" else (self.images_root,),
        )

    def _label(self, path: Path) -> str:
        """候選的顯示名稱；前處理輸出標成 `prepare/<專案>`，避免與同名的批次混淆。"""
        if _is_within(path, self.prepare_root):
            return f"prepare/{path.relative_to(self.prepare_root).parts[0]}"
        return str(path.name)

    def _pick_one(
        self, found: list[Path], ref: str, available: Callable[[], list[str]], what: str, allowed_roots: tuple[Path, ...]
    ) -> Path:
        if not found:
            raise ServiceError(
                BATCH_NOT_FOUND,
                f"找不到{what}: {ref}",
                http_status=404,
                details={"available": available()},
            )
        if len(found) > 1:
            raise ServiceError(
                AMBIGUOUS_NAME,
                f"{what}名稱 {ref} 對應到多個項目，請改用路徑指定",
                http_status=409,
                details={"candidates": sorted(self._label(p) for p in found)},
            )
        resolved = found[0].resolve()
        # 名稱型的解析也要檢查：指向 volume 外的符號連結不可用（與路徑型相同）
        if not any(_is_within(resolved, root) for root in allowed_roots):
            raise ServiceError(
                PATH_NOT_ALLOWED,
                f"{what} {ref} 指向 {allowed_roots[0].name}/ 以外的位置，不允許",
                http_status=403,
            )
        return resolved
