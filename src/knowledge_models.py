"""Versioned, JSON-safe contracts for the multimodal manual knowledge base."""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any, ClassVar

SCHEMA_VERSION = 1


class ModelError(ValueError):
    pass


@dataclass
class SourceManifest:
    tenant_id: str
    product_family: str
    model: str = ""
    manual_title: str = ""
    manual_version: str = ""
    source_filename: str = ""
    sha256: str = ""
    source_path: str = ""
    source_timestamp: str = ""
    ingested_at: str = ""
    document_id: str = ""
    parser: str = ""
    parser_version: str = ""
    state: str = "candidate"
    warnings: list[str] = field(default_factory=list)
    failed_assets: list[str] = field(default_factory=list)
    schema_version: int = SCHEMA_VERSION

    def __post_init__(self) -> None:
        if not self.tenant_id or not self.product_family or len(self.sha256) not in (0, 64):
            raise ModelError("manifest requires tenant_id, product_family, and a valid SHA-256")

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, value: dict[str, Any]) -> "SourceManifest":
        return cls(**{k: value[k] for k in cls.__dataclass_fields__ if k in value})


@dataclass
class DocumentRecord:
    document_id: str
    manifest: dict[str, Any] = field(default_factory=dict)
    blocks: list[dict[str, Any]] = field(default_factory=list)
    images: list[dict[str, Any]] = field(default_factory=list)
    schema_version: int = SCHEMA_VERSION

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, value: dict[str, Any]) -> "DocumentRecord":
        return cls(**{k: value[k] for k in cls.__dataclass_fields__ if k in value})


@dataclass
class VisualRecord:
    image_id: str
    document_id: str
    image_type: str = "unknown"
    section: str = ""
    page: str = ""
    ordinal: int = 0
    original_path: str = ""
    image_sha256: str = ""
    nearby_text: list[str] = field(default_factory=list)
    caption: str = ""
    screen_name: str = ""
    summary: str = ""
    visible_text: list[str] = field(default_factory=list)
    ocr_text: str = ""
    ocr_boxes: list[dict[str, Any]] = field(default_factory=list)
    screen_regions: list[dict[str, Any]] = field(default_factory=list)
    status_fields: list[dict[str, Any]] = field(default_factory=list)
    components: list[dict[str, Any]] = field(default_factory=list)
    controls: list[dict[str, Any]] = field(default_factory=list)
    arrows: list[dict[str, Any]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    unresolved: list[str] = field(default_factory=list)
    provider: str = ""
    provider_version: str = ""
    schema_version: int = SCHEMA_VERSION
    confidence: float = 0.0
    review_status: str = "pending"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, value: dict[str, Any]) -> "VisualRecord":
        return cls(**{k: value[k] for k in cls.__dataclass_fields__ if k in value})


@dataclass
class SemanticChunk:
    chunk_id: str
    document_id: str
    tenant_id: str
    product_family: str
    model: str
    manual_version: str
    chunk_type: str
    text: str
    section: str = ""
    page: str = ""
    ordinal: int = 0
    image_ids: list[str] = field(default_factory=list)
    exact_labels: list[str] = field(default_factory=list)
    steps: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    citations: list[str] = field(default_factory=list)
    review_status: str = "approved"
    schema_version: int = SCHEMA_VERSION

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class EvidencePacket:
    answer_facts: list[str] = field(default_factory=list)
    ordered_steps: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    visual_facts: list[str] = field(default_factory=list)
    exact_labels: list[str] = field(default_factory=list)
    citations: list[str] = field(default_factory=list)
    confidence: float = 0.0
    needs_clarification: bool = False
    schema_version: int = SCHEMA_VERSION

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)
