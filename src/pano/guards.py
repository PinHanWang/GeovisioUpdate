"""
360 全景上傳防呆護欄模組（第三批 Task 1 / P5）

所有護欄皆採 fail-closed 設計，防止誤寫未授權埠（port 5000 / 5001 / 5446 或經由
Nginx 80 / 443 轉發）：
1. 埠白名單（第一層，預設僅允許正式機 3000）：空網址、無 scheme、缺主機、無埠號、埠號解析失敗、
   不在白名單一律中止。
2. 禁用埠黑名單（第二層，預設 5000 / 5001 / 5446）：即使被誤加入白名單亦一律中止。
3. 同一個值原則：`validate_target_url` 通過後回傳去掉尾端 `/` 的已驗證 `base_url`，後續所有
   請求一律使用此回傳值。
4. `--confirm-target` 精確比對、非空標題前綴、單次張數上限（≤ 100）、並發上限（≤ 2）與
   狀態檔資料夾路徑安全檢查（禁止空值、D 槽與 repo 內）。
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Optional, Sequence
from urllib.parse import urlparse

from src.config.app_config import AppConfig

_REPO_ROOT = Path(__file__).resolve().parent.parent.parent

DEFAULT_ALLOWED_PORTS: tuple[int, ...] = (3000,)
DEFAULT_BLOCKED_PORTS: tuple[int, ...] = (5000, 5001, 5446)
DEFAULT_PROTECTED_COLLECTION_IDS: tuple[str, ...] = (
    "a581d3fe-7656-4dd9-a6e7-7ce04d7d2b2d",
    "f5b47c7f-93c8-47cc-b156-be79e661e10c",
)
HARD_MAX_CONCURRENT: int = 2
HARD_MAX_PICTURES_PER_RUN: int = 100


class PanoGuardError(ValueError):
    """360 上傳防呆護欄檢查失敗基底例外。"""


class TargetUrlGuardError(PanoGuardError):
    """目標網址、埠白名單或禁用埠檢查失敗。"""


class ConfirmTargetGuardError(PanoGuardError):
    """`--confirm-target` 目標確認比對失敗。"""


class TitlePrefixGuardError(PanoGuardError):
    """序列標題前綴檢查失敗。"""


class PictureLimitGuardError(PanoGuardError):
    """單次上傳張數上限檢查失敗。"""


class ConcurrencyGuardError(PanoGuardError):
    """上傳並發數上限檢查失敗。"""


class StateDirGuardError(PanoGuardError):
    """續傳狀態檔資料夾檢查失敗。"""


class ProtectedCollectionGuardError(PanoGuardError):
    """目標序列屬於受保護永久公開清單，任何模式均禁止修改（無覆蓋旗標）。"""


class CollectionRegistryGuardError(PanoGuardError):
    """序列註冊表或 sequence_id 對應 collection_id 一致性檢查失敗。"""


@dataclass(frozen=True)
class VerifiedUploadParams:
    """通過非 dry-run 護欄驗證後的不可變執行參數。"""

    base_url: str
    title_prefix: str
    concurrency: int
    max_pictures: int
    state_dir: Path


def _resolve_port_tuple(
    explicit: Optional[Sequence[int]],
    field: str,
    default_ports: tuple[int, ...],
    config: Optional[AppConfig] = None,
) -> tuple[int, ...]:
    """解析埠清單（若傳入或設定讀值為 None 或空清單時，fail-closed 退回預設清單）。"""
    cfg = config or AppConfig.default()
    raw = explicit if explicit is not None else getattr(cfg.pano, field, None)
    if not raw:
        return default_ports
    return tuple(int(p) for p in raw)


def validate_target_url(
    raw_url: Optional[str],
    *,
    allowed_ports: Optional[Sequence[int]] = None,
    blocked_ports: Optional[Sequence[int]] = None,
    config: Optional[AppConfig] = None,
) -> str:
    """
    以 fail-closed 規則檢查目標 GeoVisio URL，通過後回傳去掉尾端 `/` 的已驗證 `base_url`。

    檢查順序：
    1. 網址非空、scheme 為 http/https、具主機名稱
    2. 明確指定合法整數埠號（無埠號、解析失敗一律中止）
    3. 埠號不得落於禁用清單 `blocked_ports`（第二層，優先擋下）
    4. 埠號必須存在於白名單 `allowed_ports`（第一層，預設僅 3000）
    """
    cfg = config or AppConfig.default()
    if not isinstance(raw_url, str) or not raw_url.strip():
        raise TargetUrlGuardError("目標 GeoVisio URL 不可為空（請設定 TMS_GEOVISIO_URL）")

    cleaned = raw_url.strip()
    try:
        parsed = urlparse(cleaned)
    except Exception as exc:
        raise TargetUrlGuardError(f"目標 URL 格式無效，無法解析: {cleaned!r} ({exc})") from exc

    if parsed.scheme.lower() not in ("http", "https"):
        raise TargetUrlGuardError(f"目標 URL 必須使用 http 或 https 協定: {cleaned!r}")

    if not parsed.hostname:
        raise TargetUrlGuardError(f"目標 URL 缺少主機名稱 (hostname): {cleaned!r}")

    try:
        port = parsed.port
    except ValueError as exc:
        raise TargetUrlGuardError(f"目標 URL 埠號解析失敗: {cleaned!r} ({exc})") from exc

    if port is None:
        raise TargetUrlGuardError(
            f"目標 URL 未明確指定埠號（禁止使用預設 80/443 以防經反向代理到達正式機）: {cleaned!r}"
        )

    eff_blocked = _resolve_port_tuple(blocked_ports, "blocked_ports", DEFAULT_BLOCKED_PORTS, config=cfg)
    eff_allowed = _resolve_port_tuple(allowed_ports, "allowed_ports", DEFAULT_ALLOWED_PORTS, config=cfg)

    if port in eff_blocked:
        raise TargetUrlGuardError(
            f"目標埠號 {port} 屬於禁用埠清單 {list(eff_blocked)}，禁止寫入（URL: {cleaned!r}）"
        )

    if port not in eff_allowed:
        raise TargetUrlGuardError(
            f"目標埠號 {port} 不在允許白名單 {list(eff_allowed)} 內，拒絕執行（URL: {cleaned!r}）"
        )

    return cleaned.rstrip("/")


def validate_confirm_target(verified_base_url: str, confirm_target: Optional[str]) -> str:
    """檢查 `--confirm-target` 是否提供且與已驗證的 `base_url`（去尾端 `/`）完全相符。"""
    if not isinstance(confirm_target, str) or not confirm_target.strip():
        raise ConfirmTargetGuardError(
            "非 dry-run 執行必須明確指定 --confirm-target <URL> 以確認目標伺服器"
        )

    expected = verified_base_url.strip().rstrip("/")
    actual = confirm_target.strip().rstrip("/")
    if actual != expected:
        raise ConfirmTargetGuardError(
            f"--confirm-target 與目標 URL 不符：傳入 {actual!r}，預期 {expected!r}"
        )
    return actual


def validate_title_prefix(title_prefix: Optional[str], *, dry_run: bool = False) -> str:
    """檢查序列標題前綴；非 dry-run 時前綴不得為空字串或純空白。"""
    prefix = "" if title_prefix is None else str(title_prefix)
    if not dry_run and not prefix.strip():
        raise TitlePrefixGuardError("非 dry-run 執行時序列標題前綴 (--title-prefix) 不可為空字串")
    return prefix


def get_effective_picture_limit(
    max_pictures_per_run: Optional[int] = None,
    config: Optional[AppConfig] = None,
) -> int:
    """回傳目前有效的單次張數上限（取設定值與硬上限 `HARD_MAX_PICTURES_PER_RUN` 之較小者）。"""
    cfg = config or AppConfig.default()
    cfg_max = cfg.pano.max_pictures_per_run if max_pictures_per_run is None else max_pictures_per_run
    if cfg_max <= 0:
        raise PictureLimitGuardError(f"單次張數上限設定無效: {cfg_max}")
    return min(HARD_MAX_PICTURES_PER_RUN, int(cfg_max))


def validate_picture_count(
    total_pictures: int,
    *,
    limit: Optional[int] = None,
    max_pictures_per_run: Optional[int] = None,
    config: Optional[AppConfig] = None,
) -> int:
    """
    檢查本次預計處理（待處理）的張數不得超過上限（預設與硬上限均為 100），回傳本次實際執行張數。

    - 若給 `--limit N`：必須滿足 `1 <= N <= cap`
    - 若未給 `--limit`：`total_pictures`（待處理張數）不可超過 `cap`
    """
    cap = get_effective_picture_limit(max_pictures_per_run, config=config)

    if limit is not None:
        if limit <= 0:
            raise PictureLimitGuardError(f"--limit 必須為正整數，目前為: {limit}")
        if limit > cap:
            raise PictureLimitGuardError(
                f"--limit={limit} 超過單次張數上限 {cap}（本程式不提供解除上限旗標）"
            )
        effective = min(total_pictures, limit)
    else:
        if total_pictures > cap:
            raise PictureLimitGuardError(
                f"待上傳張數 {total_pictures} 超過單次上限 {cap}，請以 --limit N（N <= {cap}）限制張數"
            )
        effective = total_pictures

    if effective <= 0:
        raise PictureLimitGuardError("待上傳照片張數為 0，無資料可處理")
    return effective


def validate_concurrency(
    concurrency: Optional[int] = None,
    config: Optional[AppConfig] = None,
) -> int:
    """檢查並發數必須介於 1 與硬上限 2 之間（超過 2 立即中止）。"""
    cfg = config or AppConfig.default()
    val = cfg.pano.max_concurrent if concurrency is None else concurrency
    if isinstance(val, bool) or not isinstance(val, int):
        raise ConcurrencyGuardError(f"並發數必須為整數，目前為: {val!r}")
    if val < 1:
        raise ConcurrencyGuardError(f"並發數至少需為 1，目前為: {val}")
    if val > HARD_MAX_CONCURRENT:
        raise ConcurrencyGuardError(
            f"並發數 {val} 超過允許上限 {HARD_MAX_CONCURRENT}（7680 寬全景對伺服器負載高，禁止提高並發）"
        )
    return val


def validate_state_dir(state_dir: Optional[str]) -> Path:
    """檢查續傳狀態檔資料夾不可為空，且不得位於 D 槽或 repo 專案內。"""
    if not isinstance(state_dir, str) or not state_dir.strip():
        raise StateDirGuardError(
            "續傳狀態檔資料夾 (PANO_STATE_DIR) 不可為空，請設於 F 槽（例如 F:\\pano_prep\\upload_state）"
        )
    resolved = Path(state_dir.strip()).resolve()
    if resolved.drive.upper() == "D:":
        raise StateDirGuardError(f"安全限制：續傳狀態檔資料夾不得位於 D 槽: {resolved}")
    try:
        resolved.relative_to(_REPO_ROOT)
    except ValueError:
        pass
    else:
        raise StateDirGuardError(f"安全限制：續傳狀態檔資料夾不得位於 repo 專案內: {resolved}")
    return resolved


def get_protected_collection_ids(
    protected_ids: Optional[Sequence[str]] = None,
    config: Optional[AppConfig] = None,
) -> tuple[str, ...]:
    """
    取得受保護的永久公開序列 ID 清單（一律正規化為小寫去空白）。

    fail-closed：永遠將內建預設清單 `DEFAULT_PROTECTED_COLLECTION_IDS` 與設定／傳入清單
    取聯集，確保預設兩個永久公開序列 ID 即使在設定缺項、為 `None` 或空清單 `[]` 時仍永遠受保護。
    """
    cfg = config or AppConfig.default()
    merged: list[str] = list(DEFAULT_PROTECTED_COLLECTION_IDS)
    seen: set[str] = set(merged)
    raw = protected_ids if protected_ids is not None else getattr(cfg.pano, "protected_collection_ids", None)
    if raw is not None:
        for cid in raw:
            norm = str(cid).strip().lower()
            if norm and norm not in seen:
                seen.add(norm)
                merged.append(norm)
    return tuple(merged)


def format_protected_collection_ids(
    protected_ids: Optional[Sequence[str]] = None,
    config: Optional[AppConfig] = None,
) -> list[str]:
    """將受保護序列 ID 清單格式化為僅含前 8 碼的預覽清單（供護欄輸出使用）。"""
    return [cid[:8] for cid in get_protected_collection_ids(protected_ids, config=config)]


def validate_not_protected_collection(
    collection_id: Optional[str],
    *,
    protected_ids: Optional[Sequence[str]] = None,
    mode: str = "",
    sequence_id: Optional[str] = None,
    config: Optional[AppConfig] = None,
) -> Optional[str]:
    """
    檢查目標 `collection_id` 不得落於受保護序列清單（fail-closed，無覆蓋旗標）。

    任何模式遇到受保護序列皆立即拋出 `ProtectedCollectionGuardError` 中止。
    """
    if collection_id is None:
        return None
    cleaned = str(collection_id).strip()
    if not cleaned:
        return None
    eff_protected = get_protected_collection_ids(protected_ids, config=config)
    if cleaned.lower() in eff_protected:
        mode_tag = f" [{mode}]" if mode else ""
        preview = format_protected_collection_ids(eff_protected)
        seq_hint = (
            f"（sequence_id={sequence_id!r}；若要重新上傳請改用新的 sequence_id）"
            if sequence_id
            else ""
        )
        raise ProtectedCollectionGuardError(
            f"目標序列 {cleaned[:8]}... 屬於受保護永久公開清單 {preview}，"
            f"禁止任何模式{mode_tag}修改或寫入{seq_hint}（不提供覆蓋旗標）"
        )
    return cleaned
