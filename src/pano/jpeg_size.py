"""
純 Python 標準庫 JPEG 影像尺寸讀取模組（第三批 Task 2 / P5）

以 `struct` 解析 JPEG 標頭區段，尋找 SOF0 / SOF1 / SOF2（`0xFFC0`、`0xFFC1`、`0xFFC2`）
等 Start Of Frame 標記取得實際 `(width, height)`。

設計原則：
- 零第三方相依（不依賴 Pillow，不呼叫外部工具）
- 不匯入 `standard_adapter._get_image_dimensions`
- 檔案不存在、非 JPEG、截斷或缺少 SOF 標記時拋出明確繁體中文例外
"""

from __future__ import annotations

from pathlib import Path
import struct
from typing import BinaryIO, Tuple, Union

# 帶有影格寬高資訊的 SOF 標記（必含 SOF0=0xC0, SOF1=0xC1, SOF2=0xC2）
_SOF_MARKERS = frozenset(
    {
        0xC0,  # SOF0 (Baseline DCT)
        0xC1,  # SOF1 (Extended sequential DCT)
        0xC2,  # SOF2 (Progressive DCT)
        0xC3,  # SOF3 (Lossless)
        0xC5,
        0xC6,
        0xC7,
        0xC9,
        0xCA,
        0xCB,
        0xCD,
        0xCE,
        0xCF,
    }
)

# 無 payload 長度欄位的獨立標記
_STANDALONE_MARKERS = frozenset({0x01, 0xD0, 0xD1, 0xD2, 0xD3, 0xD4, 0xD5, 0xD6, 0xD7, 0xD8})


class InvalidJpegError(ValueError):
    """JPEG 檔案格式不合法、截斷或找不到 SOF 尺寸標記時拋出。"""


def _read_exact(stream: BinaryIO, n: int, context: str) -> bytes:
    data = stream.read(n)
    if len(data) != n:
        raise InvalidJpegError(f"JPEG 檔案截斷（{context}：預期 {n} bytes，實際僅 {len(data)} bytes）")
    return data


def read_jpeg_dimensions_from_stream(stream: BinaryIO) -> Tuple[int, int]:
    """從二進位串流解析 JPEG SOF 標記並回傳 `(width, height)`。"""
    soi = _read_exact(stream, 2, "讀取 SOI 標記")
    if soi != b"\xff\xd8":
        raise InvalidJpegError(f"非合法 JPEG 檔（缺少 SOI 0xFFD8，開頭為 {soi.hex()}）")

    while True:
        # 尋找下一個 0xFF 標記前導位元組
        b = stream.read(1)
        if not b:
            raise InvalidJpegError("JPEG 檔案結尾前未找到 SOF 標記（檔案可能截斷）")
        if b != b"\xff":
            raise InvalidJpegError(f"JPEG 區段同步失敗：預期 0xFF，實際讀到 0x{b.hex()}")

        # 跳過連續填充的 0xFF
        marker_byte = stream.read(1)
        while marker_byte == b"\xff":
            marker_byte = stream.read(1)
        if not marker_byte:
            raise InvalidJpegError("JPEG 標記截斷（0xFF 後無標記類型）")

        marker = marker_byte[0]
        if marker == 0x00:
            raise InvalidJpegError("JPEG 標記無效（遇到 stuffed 0xFF00）")

        # 遇到 EOI (0xD9) 或 SOS (0xDA) 表示已進入壓縮掃描區或結尾，仍未找到 SOF
        if marker in (0xD9, 0xDA):
            raise InvalidJpegError(f"在遇到標記 0xFF{marker:02X} 前未找到 JPEG SOF 尺寸資訊")

        if marker in _STANDALONE_MARKERS:
            continue

        # 讀取 2-byte big-endian 區段長度（長度包含此 2 bytes 本身）
        seg_len_bytes = _read_exact(stream, 2, f"讀取標記 0xFF{marker:02X} 長度")
        (seg_len,) = struct.unpack(">H", seg_len_bytes)
        if seg_len < 2:
            raise InvalidJpegError(f"JPEG 區段 0xFF{marker:02X} 長度無效: {seg_len}")

        payload_len = seg_len - 2

        if marker in _SOF_MARKERS:
            if payload_len < 5:
                raise InvalidJpegError(
                    f"JPEG SOF 區段 0xFF{marker:02X} 長度不足（至少需 7 bytes，實際 {seg_len} bytes）"
                )
            sof_head = _read_exact(stream, 5, f"讀取 SOF 0xFF{marker:02X} 寬高")
            _precision, height, width = struct.unpack(">BHH", sof_head)
            if width <= 0 or height <= 0:
                raise InvalidJpegError(f"JPEG SOF 尺寸無效: {width}x{height}")
            return int(width), int(height)

        # 跳過 APPn、DQT、DHT、COM 等非 SOF 區段
        if payload_len > 0:
            skipped = stream.read(payload_len)
            if len(skipped) != payload_len:
                raise InvalidJpegError(
                    f"JPEG 區段 0xFF{marker:02X} 資料截斷（預期 {payload_len} bytes，實際僅 {len(skipped)} bytes）"
                )


def read_jpeg_dimensions(image_path: Union[str, Path]) -> Tuple[int, int]:
    """讀取本機 JPEG 檔案之實際 `(width, height)`；檔案不存在或格式錯誤時拋出明確例外。"""
    p = Path(image_path)
    if not p.is_file():
        raise FileNotFoundError(f"找不到 JPEG 影像檔案: {p}")
    with p.open("rb") as f:
        return read_jpeg_dimensions_from_stream(f)


def is_equirectangular_2_to_1(width: int, height: int) -> bool:
    """檢查影像寬高是否精確為 2:1 等距長方全景比例。"""
    return width > 0 and height > 0 and width == height * 2
