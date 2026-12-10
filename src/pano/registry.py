"""
360 全景本機序列註冊表模組（第五批 Task 2b）

在 `state_dir` 維護 `pano_collections.jsonl`，於 `upload` 模式呼叫 `create_collection`
成功後、上傳任何照片之前立即追加一行：
`{"collection_id": ..., "sequence_id": ..., "title": ..., "created_at": ...}`

用途（fail-closed）：
1. `--collection-id` 備援路徑僅接受「出現在註冊表內、且不在受保護清單內」的序列 ID。
2. 後補模式（annotate / heading / visibility）除了完整預期標題比對外，
   另核對 JSONL `sequence_id` 對應的註冊表／狀態檔 `collection_id` 必須與目標一致。
"""

from __future__ import annotations

import datetime
import json
import os
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from src.pano.guards import (
    CollectionRegistryGuardError,
    validate_not_protected_collection,
    validate_state_dir,
)

COLLECTIONS_REGISTRY_FILENAME = "pano_collections.jsonl"


def _norm_id(value: Optional[str]) -> str:
    return str(value or "").strip().lower()


class PanoCollectionRegistry:
    """本機序列註冊表（`state_dir/pano_collections.jsonl`，逐行追加、即時落盤）。"""

    def __init__(self, state_dir: Path):
        self.state_dir: Path = validate_state_dir(str(state_dir))
        self.registry_file: Path = self.state_dir / COLLECTIONS_REGISTRY_FILENAME
        self._by_cid: Dict[str, Dict[str, Any]] = {}
        self._by_seq_order: Dict[str, List[str]] = {}
        self._load()

    def _load(self) -> None:
        if not self.registry_file.is_file():
            return
        with self.registry_file.open("r", encoding="utf-8") as f:
            for line in f:
                text = line.strip()
                if not text:
                    continue
                try:
                    entry = json.loads(text)
                except json.JSONDecodeError:
                    continue
                if not isinstance(entry, dict):
                    continue
                cid = str(entry.get("collection_id") or "").strip()
                seq = str(entry.get("sequence_id") or "").strip()
                if not cid:
                    continue
                norm = _norm_id(cid)
                self._by_cid[norm] = entry
                if seq:
                    bucket = self._by_seq_order.setdefault(seq, [])
                    if norm not in [_norm_id(x) for x in bucket]:
                        bucket.append(cid)

    def register_collection(
        self,
        *,
        collection_id: str,
        sequence_id: str,
        title: str,
        created_at: Optional[str] = None,
    ) -> Dict[str, Any]:
        """在 `create_collection` 成功後、上傳任何照片前追加一筆序列註冊紀錄並即時落盤。"""
        cid = str(collection_id or "").strip()
        seq = str(sequence_id or "").strip()
        if not cid:
            raise ValueError("collection_id 不可為空")
        if not seq:
            raise ValueError("sequence_id 不可為空")

        ts = created_at or (
            datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
        )
        entry: Dict[str, Any] = {
            "collection_id": cid,
            "sequence_id": seq,
            "title": str(title or ""),
            "created_at": ts,
        }
        self.state_dir.mkdir(parents=True, exist_ok=True)
        with self.registry_file.open("a", encoding="utf-8", newline="\n") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
            f.flush()
            os.fsync(f.fileno())

        norm = _norm_id(cid)
        self._by_cid[norm] = entry
        bucket = self._by_seq_order.setdefault(seq, [])
        if norm not in [_norm_id(x) for x in bucket]:
            bucket.append(cid)
        return entry

    def contains_collection(self, collection_id: Optional[str]) -> bool:
        norm = _norm_id(collection_id)
        return bool(norm) and norm in self._by_cid

    def get_entry(self, collection_id: Optional[str]) -> Optional[Dict[str, Any]]:
        norm = _norm_id(collection_id)
        if not norm:
            return None
        return self._by_cid.get(norm)

    def get_collection_id_for_sequence(self, sequence_id: str) -> Optional[str]:
        bucket = self._by_seq_order.get(sequence_id)
        if not bucket:
            return None
        return bucket[-1]

    def get_all_collection_ids_for_sequence(self, sequence_id: str) -> Tuple[str, ...]:
        return tuple(self._by_seq_order.get(sequence_id, ()))

    def validate_fallback_collection_id(
        self,
        collection_id: str,
        *,
        expected_sequence_id: Optional[str] = None,
        protected_ids: Optional[Sequence[str]] = None,
        mode: str = "backfill",
    ) -> Dict[str, Any]:
        """
        驗證 `--collection-id` 備援路徑（fail-closed）：
        1. 不得屬於受保護清單（即使在註冊表內亦立即中止）。
        2. 必須存在於本機序列註冊表 `pano_collections.jsonl` 中，否則中止。
        3. 若指定 `expected_sequence_id`，註冊表記錄的 `sequence_id` 必須與之一致。
        """
        cid = str(collection_id or "").strip()
        if not cid:
            raise CollectionRegistryGuardError("--collection-id 不可為空")

        validate_not_protected_collection(
            cid,
            protected_ids=protected_ids,
            mode=mode,
            sequence_id=expected_sequence_id,
        )

        entry = self.get_entry(cid)
        if entry is None:
            raise CollectionRegistryGuardError(
                f"--collection-id={cid} 未出現在本機序列註冊表 ({self.registry_file})，"
                f"拒絕執行（僅接受本機建立並已註冊且非受保護之序列）"
            )

        if expected_sequence_id is not None:
            reg_seq = str(entry.get("sequence_id") or "").strip()
            if reg_seq != expected_sequence_id:
                raise CollectionRegistryGuardError(
                    f"--collection-id={cid} 在序列註冊表對應 sequence_id={reg_seq!r}，"
                    f"與 JSONL 的 sequence_id={expected_sequence_id!r} 不一致，已中止"
                )

        return entry
