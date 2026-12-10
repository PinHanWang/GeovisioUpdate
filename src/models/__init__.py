"""
標準化資料模型套件

提供 GeoVisio 上傳與屬性回填（Backfill）共用的固定資料契約與差異計算工具。
"""

from .schema import (
    SemanticTag,
    StandardAnnotation,
    StandardImageRecord,
    ImageRecord,
    SequenceBatch,
    SequenceDBState,
    PictureDBRecord,
    AnnotationDBRecord,
    compute_semantics_upsert_diff,
)

__all__ = [
    "SemanticTag",
    "StandardAnnotation",
    "StandardImageRecord",
    "ImageRecord",
    "SequenceBatch",
    "SequenceDBState",
    "PictureDBRecord",
    "AnnotationDBRecord",
    "compute_semantics_upsert_diff",
]
