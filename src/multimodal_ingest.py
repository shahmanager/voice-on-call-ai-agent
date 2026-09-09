"""Deterministic DOCX ingestion and artifact publication primitives.

Optional heavyweight parsers are adapters around this contract; the native ZIP/XML reader is a
reproducible fallback and is also useful for source/image accounting.
"""
from __future__ import annotations

import hashlib
import json
import mimetypes
import re
import shutil
import sqlite3
import uuid
import zipfile
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol, runtime_checkable
from xml.etree import ElementTree as ET

from knowledge_models import DocumentRecord, SemanticChunk, SourceManifest

W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
R_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
REL_NS = "http://schemas.openxmlformats.org/package/2006/relationships"
MAX_DOCX_BYTES = 250 * 1024 * 1024


class IngestError(ValueError):
    pass


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for block in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def validate_docx(path: Path, *, max_bytes: int = MAX_DOCX_BYTES) -> None:
    path = Path(path)
    if not path.is_file():
        raise IngestError(f"source not found: {path}")
    if path.suffix.lower() != ".docx":
        raise IngestError("source must have a .docx extension")
    if path.stat().st_size > max_bytes:
        raise IngestError(f"DOCX exceeds maximum size of {max_bytes} bytes")
    if not zipfile.is_zipfile(path):
        raise IngestError("DOCX is not a valid ZIP package")
    with zipfile.ZipFile(path) as zf:
        names = set(zf.namelist())
        if "word/document.xml" not in names or "[Content_Types].xml" not in names:
            raise IngestError("DOCX package is missing required OOXML parts")


def build_source_manifest(path: Path, *, tenant_id: str, product_family: str,
                          model: str = "", manual_title: str = "",
                          manual_version: str = "") -> SourceManifest:
    validate_docx(path)
    path = Path(path)
    digest = _sha256(path)
    document_id = "doc-" + digest[:16]
    return SourceManifest(
        tenant_id=tenant_id, product_family=product_family, model=model,
        manual_title=manual_title or path.stem, manual_version=manual_version,
        source_filename=path.name, sha256=digest, source_path=str(path),
        source_timestamp=datetime.fromtimestamp(path.stat().st_mtime, UTC).isoformat(timespec="seconds"),
        ingested_at=_now(), document_id=document_id,
    )


@runtime_checkable
class DocumentParser(Protocol):
    name: str
    version: str

    def parse(self, source: Path, artifact_dir: Path) -> dict[str, Any]: ...


def _text(node: ET.Element) -> str:
    return " ".join((x.text or "") for x in node.iter(f"{{{W_NS}}}t")).strip()


def _table(node: ET.Element) -> list[list[str]]:
    return [[_text(cell) for cell in row.findall(f".//{{{W_NS}}}tc")] for row in node.findall(f"./{{{W_NS}}}tr")]


class NativeDocxParser:
    name = "native-ooxml"
    version = "1"

    def parse(self, source: Path, artifact_dir: Path) -> dict[str, Any]:
        return extract_docx(source, artifact_dir, parser=self)


class DoclingParser:
    """Production parser adapter selected by the real-manual bake-off.

    Native OOXML extraction remains the accounting fallback for original media and provenance;
    Docling supplies the normalized layout model when its optional runtime is available.
    """
    name = "docling"
    version = "2.124.0"

    def parse(self, source: Path, artifact_dir: Path) -> dict[str, Any]:
        try:
            from docling.document_converter import DocumentConverter  # type: ignore
            result = DocumentConverter().convert(str(source))
            document = result.document
            exported = document.export_to_dict()
            parsed = extract_docx(source, artifact_dir, parser=self)
            parsed["docling"] = {"texts": len(exported.get("texts", [])),
                                 "tables": len(exported.get("tables", [])),
                                 "pictures": len(exported.get("pictures", [])),
                                 "reading_order_items": len(exported.get("body", {}).get("children", []))}
            return parsed
        except ImportError as exc:
            raise IngestError("Docling is not installed in the active environment") from exc


def extract_docx(source: Path, artifact_dir: Path, *, parser: DocumentParser | None = None) -> dict[str, Any]:
    validate_docx(source)
    source_digest = _sha256(source)
    artifact_dir = Path(artifact_dir)
    image_dir = artifact_dir / "images"
    image_dir.mkdir(parents=True, exist_ok=True)
    parser = parser or NativeDocxParser()
    with zipfile.ZipFile(source) as zf:
        root = ET.fromstring(zf.read("word/document.xml"))
        rels: dict[str, str] = {}
        if "word/_rels/document.xml.rels" in zf.namelist():
            rel_root = ET.fromstring(zf.read("word/_rels/document.xml.rels"))
            for rel in rel_root.findall(f"{{{REL_NS}}}Relationship"):
                rels[rel.attrib.get("Id", "")] = rel.attrib.get("Target", "")
        images: list[dict[str, Any]] = []
        for name in zf.namelist():
            if not name.startswith("word/media/") or name.endswith("/"):
                continue
            # DOCX media names restart at image1.png in every manual. Include the source digest so
            # IDs remain stable but cannot collide across documents.
            image_id = "img-" + hashlib.sha256(f"{source_digest}:{name}".encode()).hexdigest()[:16]
            ext = Path(name).suffix.lower() or ".bin"
            target = image_dir / f"{image_id}{ext}"
            target.write_bytes(zf.read(name))
            images.append({"image_id": image_id, "original_path": str(target),
                           "source_member": name, "sha256": _sha256(target),
                           "ordinal": len(images), "extension": ext})
        blocks: list[dict[str, Any]] = []
        body = root.find(f".//{{{W_NS}}}body")
        if body is None:
            raise IngestError("DOCX has no document body")
        ordinal = 0
        for child in list(body):
            kind = child.tag.rsplit("}", 1)[-1]
            if kind == "p":
                text = _text(child)
                style = child.find(f"./{{{W_NS}}}pPr/{{{W_NS}}}pStyle")
                style_name = style.attrib.get(f"{{{W_NS}}}val", "") if style is not None else ""
                block_type = "heading" if style_name.lower().startswith("heading") else "paragraph"
                if not text and not child.findall(f".//{{{W_NS}}}drawing"):
                    continue
                associated = []
                for blip in child.iter():
                    rel_id = blip.attrib.get(f"{{{R_NS}}}embed", "")
                    if not rel_id:
                        continue
                    target_name = rels.get(rel_id, "")
                    target_name = "word/" + target_name.lstrip("/") if target_name else ""
                    for image in images:
                        if image["source_member"] == target_name:
                            associated.append(image["image_id"])
                blocks.append({"block_id": f"block-{ordinal:06d}", "block_type": block_type,
                               "section": [], "page": "", "ordinal": ordinal, "text": text,
                               "table": None, "associated_image_ids": associated,
                               "provenance": {"source": str(source), "xml": "word/document.xml"}})
                ordinal += 1
            elif kind == "tbl":
                blocks.append({"block_id": f"block-{ordinal:06d}", "block_type": "table",
                               "section": [], "page": "", "ordinal": ordinal, "text": "",
                               "table": _table(child), "associated_image_ids": [],
                               "provenance": {"source": str(source), "xml": "word/document.xml"}})
                ordinal += 1
        return {"parser": parser.name, "parser_version": parser.version,
                "blocks": blocks, "images": images,
                "warnings": [], "failed_assets": [], "source": str(source)}


def write_artifacts(manifest: SourceManifest, parsed: dict[str, Any], artifact_dir: Path) -> Path:
    artifact_dir = Path(artifact_dir)
    artifact_dir.mkdir(parents=True, exist_ok=True)
    manifest.parser = str(parsed.get("parser", ""))
    manifest.parser_version = str(parsed.get("parser_version", ""))
    record = DocumentRecord(document_id=manifest.document_id, manifest=manifest.to_dict(),
                            blocks=parsed["blocks"], images=parsed["images"])
    (artifact_dir / "document.json").write_text(json.dumps(record.to_dict(), indent=2), encoding="utf-8")
    md = []
    for block in parsed["blocks"]:
        if block["block_type"] == "table":
            md.append("\n".join(" | ".join(row) for row in block["table"]))
        else:
            md.append(block["text"])
    (artifact_dir / "document.md").write_text("\n\n".join(x for x in md if x), encoding="utf-8")
    report = {"status": "extracted", "document_id": manifest.document_id,
              "parser": manifest.parser, "blocks": len(parsed["blocks"]),
              "images": len(parsed["images"]), "warnings": parsed.get("warnings", []),
              "failed_assets": parsed.get("failed_assets", [])}
    (artifact_dir / "ingest_report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    return artifact_dir


def atomic_publish(artifact_dir: Path, index_path: Path, *, staging_index: Path | None = None) -> None:
    artifact_dir = Path(artifact_dir)
    report_path = artifact_dir / "ingest_report.json"
    document_path = artifact_dir / "document.json"
    corpus_path = artifact_dir / "corpus_manifest.json"
    release_path = artifact_dir / "release_report.json"
    if not report_path.is_file() or not (document_path.is_file() or corpus_path.is_file()) or not release_path.is_file():
        raise IngestError("cannot publish incomplete artifact")
    report = json.loads(report_path.read_text(encoding="utf-8"))
    if report.get("status") != "ready":
        raise IngestError("only validated ready artifacts may be published")
    release = json.loads(release_path.read_text(encoding="utf-8"))
    if (release.get("status") != "passed" or release.get("gold_source") != "human"
            or release.get("unreviewed_visuals") != 0):
        raise IngestError("human gold-set validation must pass before publication")
    if corpus_path.is_file():
        corpus = json.loads(corpus_path.read_text(encoding="utf-8"))
        if not release.get("records_sha256") or release["records_sha256"] != corpus.get("visual_records_sha256"):
            raise IngestError("release report does not match staged visual records")
    if staging_index is None or not Path(staging_index).is_file():
        raise IngestError("validated staging index is required")
    try:
        with closing(sqlite3.connect(staging_index)) as db:
            tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type IN ('table','view')")}
            if not {"kb_documents", "kb_chunks", "kb_chunks_fts"}.issubset(tables):
                raise IngestError("staging index has wrong schema")
            if db.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                raise IngestError("staging index failed integrity check")
            if not db.execute("SELECT EXISTS(SELECT 1 FROM kb_documents)").fetchone()[0]:
                raise IngestError("staging index is empty")
    except sqlite3.DatabaseError as exc:
        raise IngestError("staging index is not a valid SQLite database") from exc
    index_path = Path(index_path)
    index_path.parent.mkdir(parents=True, exist_ok=True)
    Path(staging_index).replace(index_path)
    marker = Path(index_path).with_suffix(Path(index_path).suffix + ".manifest")
    tmp = marker.with_suffix(marker.suffix + ".tmp")
    tmp.write_text(json.dumps({"document_id": report.get("document_id"), "published_at": _now(),
                               "gold_set": release.get("gold_set", "")}), encoding="utf-8")
    tmp.replace(marker)


def build_semantic_chunks(parsed: dict[str, Any], manifest: SourceManifest,
                          visual_records: list[dict[str, Any]] | None = None) -> list[SemanticChunk]:
    """Create compact meaning-oriented chunks while preserving procedure step order."""
    visuals = visual_records or []
    chunks: list[SemanticChunk] = []
    section = ""
    buffer: list[str] = []
    image_ids: list[str] = []
    ordinal = 0

    def flush(kind: str = "general") -> None:
        nonlocal buffer, image_ids, ordinal
        if not buffer:
            return
        text = " ".join(x.strip() for x in buffer if x.strip())
        steps = [re.sub(r"^\s*(?:\d+[.)]|[-*])\s*", "", x).strip() for x in buffer]
        labels = sorted({label for record in visuals if record.get("image_id") in image_ids
                         for label in record.get("controls", []) if isinstance(label, str)})
        chunks.append(SemanticChunk(
            chunk_id=f"chunk-{manifest.document_id}-{ordinal:06d}", document_id=manifest.document_id,
            tenant_id=manifest.tenant_id, product_family=manifest.product_family, model=manifest.model,
            manual_version=manifest.manual_version, chunk_type=kind, text=text, section=section,
            ordinal=ordinal, image_ids=list(image_ids), exact_labels=labels, steps=steps,
            citations=[f"{manifest.manual_title}, {section or 'document'}"],
        ))
        ordinal += 1
        buffer, image_ids = [], []

    for block in parsed.get("blocks", []):
        if block["block_type"] == "heading":
            flush()
            section = block.get("text", "")
        elif block["block_type"] == "table":
            flush()
            rows = block.get("table") or []
            text = " | ".join(" | ".join(row) for row in rows)
            chunks.append(SemanticChunk(
                chunk_id=f"chunk-{manifest.document_id}-{ordinal:06d}", document_id=manifest.document_id,
                tenant_id=manifest.tenant_id, product_family=manifest.product_family, model=manifest.model,
                manual_version=manifest.manual_version, chunk_type="table", text=text, section=section,
                ordinal=ordinal, citations=[f"{manifest.manual_title}, {section or 'table'}"],
            ))
            ordinal += 1
        else:
            buffer.append(block.get("text", ""))
            image_ids.extend(block.get("associated_image_ids", []))
            if image_ids or len(" ".join(buffer).split()) > 180:
                flush("ui_screen" if image_ids else "procedure" if any(re.match(r"\s*\d+[.)]", x) for x in buffer) else "general")
    flush()
    return chunks


def build_visual_chunks(records: list[dict[str, Any]], manifest: SourceManifest) -> list[SemanticChunk]:
    """Turn only human-approved page understanding into grounded retrieval chunks."""
    chunks: list[SemanticChunk] = []
    for record in records:
        if record.get("review_status") != "approved":
            continue
        controls = record.get("controls", [])
        labels = list(dict.fromkeys(
            [str(x) for x in record.get("visible_text", []) if str(x).strip()]
            + [str(x.get("label", "")) for x in controls if isinstance(x, dict) and x.get("label")]
        ))
        details = [record.get("screen_name", ""), record.get("summary", "")]
        details.extend(f"{x.get('name')} ({x.get('location')}): {x.get('purpose')}"
                       for x in record.get("screen_regions", []) if isinstance(x, dict) and x.get("name"))
        details.extend(f"{x.get('name')} ({x.get('location')}): {x.get('description')}"
                       for x in record.get("components", []) if isinstance(x, dict) and x.get("name"))
        details.extend(f"{x.get('label')}: {x.get('value')}" for x in record.get("status_fields", [])
                       if isinstance(x, dict) and x.get("label"))
        details.extend(f"{x.get('label')}: {x.get('action')}" for x in controls
                       if isinstance(x, dict) and x.get("label"))
        details.extend(f"Arrow from {x.get('from')} to {x.get('to')}: {x.get('meaning')}"
                       for x in record.get("arrows", []) if isinstance(x, dict) and x.get("from") and x.get("to"))
        text = ". ".join(str(x).strip() for x in details if str(x).strip())
        if not text:
            continue
        page = str(record.get("page", ""))
        chunks.append(SemanticChunk(
            chunk_id=f"visual-{record['image_id']}", document_id=manifest.document_id,
            tenant_id=manifest.tenant_id, product_family=manifest.product_family,
            model=manifest.model, manual_version=manifest.manual_version,
            chunk_type=str(record.get("image_type", "visual")), text=text,
            section=str(record.get("screen_name", "")), page=page,
            ordinal=int(record.get("ordinal", 0)), image_ids=[record["image_id"]],
            exact_labels=labels, warnings=[str(x) for x in record.get("warnings", [])],
            citations=[f"{manifest.manual_title}, {page or 'page unknown'}"],
            review_status="approved",
        ))
    return chunks
