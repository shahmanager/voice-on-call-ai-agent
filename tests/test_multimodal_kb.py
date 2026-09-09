import json
import tempfile
import zipfile
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

from knowledge_models import DocumentRecord, SourceManifest, VisualRecord
from multimodal_ingest import (
    DocumentParser,
    IngestError,
    NativeDocxParser,
    atomic_publish,
    build_source_manifest,
    build_visual_chunks,
    extract_docx,
)
from visual_enrichment import (
    GEMINI_VISUAL_SCHEMA,
    GeminiStructuredVisionProvider,
    OcrBox,
    EnrichmentError,
    build_visual_record,
    normalize_paddleocr_vl,
    validate_visual_payload,
)
from knowledge_models import SemanticChunk
from knowledge_retrieval import evidence_packet, index_chunks, search_chunks
from kb_cli import _identity, inventory
from enrich_corpus import apply_human_reviews, evaluate_human_gold, rebuild_corpus_visuals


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

    def test_atomic_publish_requires_human_gold_gate_and_swaps_staging_index(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            artifact = root / "artifact"
            artifact.mkdir()
            (artifact / "document.json").write_text("{}")
            (artifact / "ingest_report.json").write_text(json.dumps({"status": "ready"}))
            (artifact / "release_report.json").write_text(json.dumps({
                "status": "passed", "gold_source": "human", "unreviewed_visuals": 0,
            }))
            staging = root / "knowledge.staging.sqlite3"
            manifest = SourceManifest(tenant_id="bop", product_family="w108", model="W108",
                                      manual_title="W108", sha256="a" * 64, document_id="doc-1")
            index_chunks(staging, [SemanticChunk(chunk_id="chunk-1", document_id="doc-1",
                         tenant_id="bop", product_family="w108", model="W108", manual_version="1",
                         chunk_type="general", text="printer setup")], manifest=manifest.to_dict())
            live = root / "knowledge.sqlite3"
            live.write_bytes(b"old-index")

            atomic_publish(artifact, live, staging_index=staging)

            self.assertEqual(live.read_bytes()[:16], b"SQLite format 3\x00")
            self.assertFalse(staging.exists())

    def test_atomic_publish_rejects_machine_generated_gold(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            artifact = root / "artifact"
            artifact.mkdir()
            (artifact / "document.json").write_text("{}")
            (artifact / "ingest_report.json").write_text(json.dumps({"status": "ready"}))
            (artifact / "release_report.json").write_text(json.dumps({
                "status": "passed", "gold_source": "generated", "unreviewed_visuals": 0,
            }))
            staging = root / "staging.sqlite3"
            staging.write_bytes(b"new-index")
            with self.assertRaises(IngestError):
                atomic_publish(artifact, root / "live.sqlite3", staging_index=staging)

    def test_atomic_publish_rejects_corrupt_staging_database(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            artifact = root / "artifact"
            artifact.mkdir()
            (artifact / "document.json").write_text("{}")
            (artifact / "ingest_report.json").write_text(json.dumps({"status": "ready"}))
            (artifact / "release_report.json").write_text(json.dumps({
                "status": "passed", "gold_source": "human", "unreviewed_visuals": 0,
            }))
            staging = root / "staging.sqlite3"
            staging.write_bytes(b"not sqlite")
            with self.assertRaises(IngestError):
                atomic_publish(artifact, root / "live.sqlite3", staging_index=staging)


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
    def test_corpus_rebuild_accounts_for_each_source_and_page(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source_root, knowledge = root / "sources", root / "knowledge"
            source_root.mkdir(); (knowledge / "artifacts" / "doc-1").mkdir(parents=True)
            source = source_root / "manual.docx"
            source.write_bytes(b"manual")
            digest = __import__("hashlib").sha256(source.read_bytes()).hexdigest()
            document = {"document_id": "doc-1", "manifest": {"sha256": digest}}
            (knowledge / "artifacts" / "doc-1" / "document.json").write_text(json.dumps(document))
            with patch("enrich_corpus.rebuild_document_visuals", return_value={
                "document_id": "doc-1", "pages": 4, "enriched": 4, "failures": [], "status": "candidate",
            }):
                report = rebuild_corpus_visuals(source_root, knowledge, use_paddle=False)
            self.assertEqual(report["manuals"], 1)
            self.assertEqual(report["pages"], 4)
            self.assertEqual(report["status"], "machine_complete")

    def test_paddleocr_vl_keeps_page_order_labels_and_coordinates(self):
        blocks = normalize_paddleocr_vl({"res": {"parsing_res_list": [
            {"block_id": 8, "block_order": 2, "block_label": "text", "block_content": "Stop Print", "block_bbox": [70, 50, 90, 65]},
            {"block_id": 2, "block_order": 1, "block_label": "image", "block_content": "Print interface", "block_bbox": [10, 10, 60, 45]},
        ]}})
        self.assertEqual([box.text for box in blocks], ["Print interface", "Stop Print"])
        self.assertEqual(blocks[1].box, [70.0, 50.0, 90.0, 65.0])
        self.assertEqual(blocks[0].label, "image")

    def test_gemini_schema_rejects_free_form_top_level_fields(self):
        self.assertFalse(GEMINI_VISUAL_SCHEMA["additionalProperties"])
        self.assertIn("controls", GEMINI_VISUAL_SCHEMA["properties"])

    def test_gemini_uses_current_flash_models_not_retired_2_5(self):
        provider = GeminiStructuredVisionProvider(api_key="test")
        self.assertEqual(provider.models, ["gemini-3.8-flash", "gemini-3.6-flash", "gemini-3.5-flash"])
        self.assertNotIn("2.5", " ".join(provider.models))

    def test_machine_enrichment_never_self_approves(self):
        record = build_visual_record(
            image_id="page-1", document_id="doc-1", image_path=Path("page.png"),
            section="Print interface", page="p.1", ordinal=1,
            nearby_text=["Click Start Print"],
            ocr_boxes=[OcrBox("Start Print", [1, 2, 3, 4], 0.99)],
            vision={"imageType": "printer_ui", "visibleText": ["Start Print"],
                    "confidence": 0.99, "reviewRequired": False},
            provider="gemini", provider_version="gemini-2.5-flash",
        )
        self.assertEqual(record.review_status, "pending")

    def test_only_human_approved_visuals_become_retrievable_chunks(self):
        manifest = SourceManifest(tenant_id="bop", product_family="w108", model="W108",
                                  manual_title="W108 manual", sha256="a" * 64, document_id="doc-1")
        pending = {"image_id": "page-1", "document_id": "doc-1", "review_status": "pending",
                   "page": "p.1", "summary": "Start screen", "visible_text": ["Start Print"]}
        approved = dict(pending, image_id="page-2", page="p.2", review_status="approved",
                        screen_regions=[{"name": "Button area", "location": "right", "purpose": "print controls"}])
        chunks = build_visual_chunks([pending, approved], manifest)
        self.assertEqual(len(chunks), 1)
        self.assertEqual(chunks[0].exact_labels, ["Start Print"])
        self.assertEqual(chunks[0].citations, ["W108 manual, p.2"])
        self.assertIn("Button area (right): print controls", chunks[0].text)

    def test_human_gold_fails_closed_below_required_sample(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            records = root / "records.jsonl"
            gold = root / "gold.jsonl"
            output = root / "release.json"
            records.write_text(json.dumps({"image_id": "page-1", "image_type": "printer_ui",
                                           "visible_text": ["Start Print"], "review_status": "approved"}) + "\n")
            gold.write_text(json.dumps({"image_id": "page-1", "expected_image_type": "printer_ui",
                                        "expected_labels": ["Start Print"]}) + "\n")
            report = evaluate_human_gold(records, gold, output, minimum_examples=2)
            self.assertEqual(report["status"], "failed")
            self.assertEqual(report["label_accuracy"], 1.0)

    def test_human_gold_requires_reviewed_record(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            records, gold, output = root / "records.jsonl", root / "gold.jsonl", root / "release.json"
            records.write_text(json.dumps({"image_id": "page-1", "image_type": "printer_ui",
                                           "visible_text": ["Start Print"], "review_status": "pending"}) + "\n")
            gold.write_text(json.dumps({"image_id": "page-1", "expected_image_type": "printer_ui",
                                        "expected_labels": ["Start Print"]}) + "\n")
            report = evaluate_human_gold(records, gold, output, minimum_examples=1)
            self.assertEqual(report["status"], "failed")
            self.assertEqual(report["review_errors"], 1)

    def test_review_file_can_correct_then_approve_a_page(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            records, reviews = root / "records.jsonl", root / "reviews.jsonl"
            records.write_text(json.dumps({"image_id": "page-1", "summary": "wrong", "review_status": "pending"}) + "\n")
            reviews.write_text(json.dumps({"image_id": "page-1", "decision": "approved", "reviewed_by": "DS",
                                           "corrections": {"summary": "Print interface"}}) + "\n")
            result = apply_human_reviews(records, reviews)
            updated = json.loads(records.read_text().strip())
            self.assertEqual(result["approved"], 1)
            self.assertEqual(updated["summary"], "Print interface")
            self.assertEqual(updated["review_status"], "approved")

    def test_gold_rejects_wrong_spatial_relationship(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            records, gold, output = root / "records.jsonl", root / "gold.jsonl", root / "release.json"
            records.write_text(json.dumps({"image_id": "page-1", "image_type": "printer_ui",
                                           "visible_text": ["Start Print"], "review_status": "approved",
                                           "controls": [{"label": "Start Print", "location": "right", "action": "starts printing"}]}) + "\n")
            gold.write_text(json.dumps({"image_id": "page-1", "expected_image_type": "printer_ui",
                                        "expected_labels": ["Start Print"],
                                        "expected_fields": {"controls": [{"label": "Start Print", "location": "left"}]}}) + "\n")
            report = evaluate_human_gold(records, gold, output, minimum_examples=1, minimum_spatial_examples=1)
            self.assertEqual(report["status"], "failed")
            self.assertEqual(report["structure_errors"], 1)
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
