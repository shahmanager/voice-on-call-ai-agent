import json
import tempfile
import zipfile
from pathlib import Path
from unittest import TestCase

from knowledge_models import DocumentRecord, SourceManifest, VisualRecord
from multimodal_ingest import (
    DocumentParser,
    IngestError,
    NativeDocxParser,
    atomic_publish,
    build_source_manifest,
    extract_docx,
)
from visual_enrichment import OcrBox, EnrichmentError, build_visual_record, validate_visual_payload
from knowledge_models import SemanticChunk
from knowledge_retrieval import evidence_packet, index_chunks, search_chunks
from kb_cli import _identity, inventory


class MultimodalModelTests(TestCase):
    def test_models_round_trip_with_versioned_schema(self):
        manifest = SourceManifest(
            tenant_id="bop", product_family="bentsai", model="W108",
            manual_title="W108 Operation Manual", manual_version="1.7",
            source_filename="manual.docx", sha256="a" * 64,
            source_path="knowledge/sources/bop/W108/1.7/manual.docx",
        )
        self.assertEqual(SourceManifest.from_dict(manifest.to_dict()).sha256, "a" * 64)
        visual = VisualRecord(image_id="img-1", document_id="doc-1", image_type="printer_ui")
        self.assertEqual(VisualRecord.from_dict(visual.to_dict()).schema_version, 1)
        self.assertEqual(DocumentRecord.from_dict(DocumentRecord(document_id="doc-1").to_dict()).document_id, "doc-1")


class DocxIngestTests(TestCase):
    def _docx(self, root: Path, *, corrupt=False) -> Path:
        path = root / "sample.docx"
        if corrupt:
            path.write_bytes(b"not a zip")
            return path
        document = b'''<?xml version="1.0"?><w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body><w:p><w:pPr><w:pStyle w:val="Heading1"/></w:pPr><w:r><w:t>Setup</w:t></w:r></w:p><w:p><w:r><w:t>Press Start Print.</w:t></w:r></w:p><w:tbl><w:tr><w:tc><w:p><w:r><w:t>Value</w:t></w:r></w:p></w:tc></w:tr></w:tbl></w:body></w:document>'''
        with zipfile.ZipFile(path, "w") as zf:
            zf.writestr("word/document.xml", document)
            zf.writestr("[Content_Types].xml", b"<Types xmlns='http://schemas.openxmlformats.org/package/2006/content-types'/>")
            zf.writestr("word/media/image1.png", b"png-bytes")
        return path

    def test_extracts_ordered_blocks_and_images(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = extract_docx(self._docx(Path(tmp)), Path(tmp) / "artifact")
            self.assertEqual([b["block_type"] for b in result["blocks"]], ["heading", "paragraph", "table"])
            self.assertEqual(len(result["images"]), 1)
            self.assertEqual(result["blocks"][1]["associated_image_ids"], [])

    def test_image_ids_do_not_collide_across_manuals(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            first = self._docx(root)
            first_id = extract_docx(first, root / "first")["images"][0]["image_id"]
            with zipfile.ZipFile(first, "a") as zf:
                zf.writestr("custom/change.txt", "different manual")
            second_id = extract_docx(first, root / "second")["images"][0]["image_id"]
            self.assertNotEqual(first_id, second_id)

    def test_rejects_corrupt_docx(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(IngestError):
                build_source_manifest(self._docx(Path(tmp), corrupt=True), tenant_id="bop", product_family="W108")

    def test_parser_protocol_is_implemented(self):
        self.assertIsInstance(NativeDocxParser(), DocumentParser)

    def test_atomic_publish_refuses_incomplete_artifact(self):
        with tempfile.TemporaryDirectory() as tmp:
            artifact = Path(tmp) / "artifact"
            artifact.mkdir()
            (artifact / "ingest_report.json").write_text(json.dumps({"status": "failed"}))
            with self.assertRaises(IngestError):
                atomic_publish(artifact, Path(tmp) / "index.sqlite3")


class InventoryTests(TestCase):
    def test_nested_sources_and_specific_product_names(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            nested = root / "tenant" / "ean" / "1.2"
            nested.mkdir(parents=True)
            source = DocxIngestTests()._docx(nested)
            source.rename(nested / "EAN Operation Manual v1.2.docx")
            result = inventory(root, root / "inventory.json")
            self.assertEqual(result["manual_count"], 1)
            self.assertEqual(result["manifests"][0]["product_family"], "ean")
            self.assertEqual(_identity(Path("ESN Operation Manual v1.1.docx"))[0], "esn")
            self.assertEqual(_identity(Path("EC,ES,EP Ethernet Communication Protocol v1.2.docx"))[0], "ec-es-ep")


class VisualEnrichmentTests(TestCase):
    def test_ocr_disagreement_and_numeric_claim_require_review(self):
        boxes = [OcrBox("Start Print", [0, 0, 10, 10], 0.99)]
        payload = validate_visual_payload({"imageType": "printer_ui", "visibleText": ["Start Print", "120"], "confidence": 0.7}, ocr_boxes=boxes, nearby_text=[])
        self.assertTrue(payload["reviewRequired"])
        with tempfile.TemporaryDirectory() as tmp:
            image = Path(tmp) / "a.png"
            image.write_bytes(b"data")
            record = build_visual_record(image_id="i", document_id="d", image_path=image,
                                         section="Setup", page="p.1", ordinal=0,
                                         nearby_text=[], ocr_boxes=boxes, vision=payload)
            self.assertEqual(record.review_status, "pending")

    def test_unknown_vision_fields_are_rejected(self):
        with self.assertRaises(EnrichmentError):
            validate_visual_payload({"caption": "free form", "confidence": 1}, ocr_boxes=[], nearby_text=[])


class RetrievalTests(TestCase):
    def test_exact_label_is_scoped_and_returned_as_compact_packet(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "knowledge.sqlite3"
            chunks = [SemanticChunk("c1", "d1", "tenant-a", "w108", "W108", "1.7",
                                    "procedure", "Press Change Start Page on the right side.",
                                    section="Print Interface", steps=["Press Change Start Page"],
                                    exact_labels=["Change Start Page"], citations=["W108, p.4"])]
            index_chunks(db, chunks, manifest={"document_id": "d1"})
            self.assertEqual(len(search_chunks(db, "Change Start Page", tenant_id="tenant-a", product_family="w108")), 1)
            self.assertEqual(search_chunks(db, "Change Start Page", tenant_id="tenant-b"), [])
            packet = evidence_packet(search_chunks(db, "Change Start Page", tenant_id="tenant-a"))
            self.assertEqual(packet["ordered_steps"], ["Press Change Start Page"])
            self.assertLessEqual(len(json.dumps(packet)), 5000)
