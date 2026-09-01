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
