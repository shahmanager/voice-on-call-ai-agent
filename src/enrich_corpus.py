"""Rebuild manual-page understanding without replacing the proven DOCX text extraction."""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from visual_enrichment import (EnrichmentError, GeminiStructuredVisionProvider,
                               PaddleOcrVlProvider, build_visual_record)


def convert_docx_to_pdf(source: Path, output_dir: Path) -> Path:
    """Render through an office engine so page positions match what a human sees."""
    source, output_dir = Path(source).resolve(), Path(output_dir).resolve()
    output_dir.mkdir(parents=True, exist_ok=True)
    expected = output_dir / f"{source.stem}.pdf"
    if expected.is_file() and expected.stat().st_size and expected.stat().st_mtime >= source.stat().st_mtime:
        return expected
    office = os.getenv("ONCALL_OFFICE_CONVERTER") or shutil.which("soffice") or shutil.which("libreoffice")
    if office:
        result = subprocess.run([office, "--headless", "--convert-to", "pdf", "--outdir",
                                 str(output_dir), str(source)], capture_output=True, text=True, timeout=180)
        if result.returncode or not expected.is_file():
            raise EnrichmentError(f"LibreOffice PDF conversion failed: {result.stderr.strip()}")
        return expected
    if sys.platform != "win32":
        raise EnrichmentError("install LibreOffice or set ONCALL_OFFICE_CONVERTER")
    script = "$w=New-Object -ComObject Word.Application;$w.Visible=$false;try{$d=$w.Documents.Open($env:ONCALL_DOCX_SOURCE);$d.SaveAs2($env:ONCALL_PDF_TARGET,17);$d.Close()}finally{$w.Quit()}"
    env = os.environ.copy()
    env.update({"ONCALL_DOCX_SOURCE": str(source), "ONCALL_PDF_TARGET": str(expected)})
    result = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
                            capture_output=True, text=True, timeout=180, env=env)
    if result.returncode or not expected.is_file():
        raise EnrichmentError(f"Word PDF conversion failed: {result.stderr.strip()}")
    return expected


def render_pdf_pages(pdf_path: Path, output_dir: Path, *, scale: float = 2.0) -> list[Path]:
    """Create canonical full-page images in page order."""
    try:
        import pypdfium2 as pdfium  # type: ignore
    except ImportError as exc:
        raise EnrichmentError("pypdfium2 is required for full-page rendering") from exc
    output_dir.mkdir(parents=True, exist_ok=True)
    document = pdfium.PdfDocument(str(pdf_path))
    pages: list[Path] = []
    try:
        for index in range(len(document)):
            target = output_dir / f"page-{index + 1:04d}.png"
            document[index].render(scale=scale).to_pil().save(target, format="PNG")
            pages.append(target)
    finally:
        document.close()
    return pages


def docling_page_context(pdf_path: Path, output_path: Path) -> dict[int, list[str]]:
    """Persist Docling's full parse and return text grouped by original PDF page."""
    try:
        from docling.datamodel.base_models import InputFormat  # type: ignore
        from docling.datamodel.pipeline_options import PdfPipelineOptions  # type: ignore
        from docling.document_converter import DocumentConverter, PdfFormatOption  # type: ignore
    except ImportError as exc:
        raise EnrichmentError("Docling is required for page structure") from exc
    options = PdfPipelineOptions()
    # Word-rendered PDFs already carry selectable text; PDFium and Gemini handle page images.
    options.do_ocr = False
    options.generate_page_images = False
    options.generate_picture_images = False
    converter = DocumentConverter(format_options={InputFormat.PDF: PdfFormatOption(pipeline_options=options)})
    document = converter.convert(pdf_path).document
    output_path.write_text(json.dumps(document.export_to_dict(), ensure_ascii=False, indent=2), encoding="utf-8")
    pages: dict[int, list[str]] = {}
    for item, _level in document.iterate_items():
        text = str(getattr(item, "text", "")).strip()
        for provenance in getattr(item, "prov", []) or []:
            page_no = int(getattr(provenance, "page_no", 0) or 0)
            if page_no and text:
                pages.setdefault(page_no, []).append(text)
    return pages


def _page_id(document_id: str, page_no: int, image: Path) -> str:
    digest = hashlib.sha256(image.read_bytes()).hexdigest()[:12]
    return f"page-{document_id}-{page_no:04d}-{digest}"


def rebuild_document_visuals(source: Path, artifact_dir: Path, *, limit: int | None = None,
                             use_gemini: bool = True, use_paddle: bool = True,
                             workers: int = 1) -> dict[str, Any]:
    """Build resumable page records. No record is approved automatically."""
    artifact_dir = Path(artifact_dir)
    document_path = artifact_dir / "document.json"
    if not document_path.is_file():
        raise EnrichmentError(f"missing raw document artifact: {document_path}")
    document = json.loads(document_path.read_text(encoding="utf-8"))
    document_id = document["document_id"]
    page_root = artifact_dir / "pages"
    pdf = convert_docx_to_pdf(source, page_root)
    pages = render_pdf_pages(pdf, page_root / "renders")
    context_cache = page_root / "page_context.json"
    if context_cache.is_file():
        contexts = {int(page): text for page, text in json.loads(context_cache.read_text(encoding="utf-8")).items()}
    else:
        contexts = docling_page_context(pdf, page_root / "docling.json")
        context_cache.write_text(json.dumps(contexts, ensure_ascii=False, indent=2), encoding="utf-8")
    layout = PaddleOcrVlProvider() if use_paddle else None
    vision = GeminiStructuredVisionProvider() if use_gemini else None
    record_path = artifact_dir / "page_visual_records.jsonl"
    existing = {}
    if record_path.is_file():
        existing = {row["image_id"]: row for row in map(json.loads, record_path.read_text(encoding="utf-8").splitlines())}
    records: list[dict[str, Any]] = []
    failures: list[dict[str, Any]] = []
    processed = 0

    def checkpoint() -> dict[str, Any]:
        tmp = record_path.with_suffix(".jsonl.tmp")
        ordered = sorted(records, key=lambda row: int(row.get("ordinal", 0)))
        tmp.write_text("\n".join(json.dumps(row, ensure_ascii=False) for row in ordered)
                       + ("\n" if records else ""), encoding="utf-8")
        tmp.replace(record_path)
        report = {"document_id": document_id, "pages": len(pages), "enriched": len(records),
                  "pending_human_review": len(records), "failures": failures, "status": "candidate"}
        (artifact_dir / "visual_rebuild_report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
        return report

    jobs = []
    for page_no, image in enumerate(pages, 1):
        image_id = _page_id(document_id, page_no, image)
        if image_id in existing:
            records.append(existing[image_id])
            continue
        jobs.append((page_no, image, image_id))
    if limit is not None:
        jobs = jobs[:limit]

    def process_page(page_no: int, image: Path, image_id: str, *, isolated: bool = False) -> dict[str, Any]:
        page_layout = layout
        page_vision = GeminiStructuredVisionProvider() if isolated and use_gemini else vision
        boxes = page_layout.extract(image) if page_layout else []
        payload = page_vision.enrich(image, ocr_boxes=boxes, nearby_text=contexts.get(page_no, []),
                                    metadata={"documentId": document_id, "page": page_no}) if page_vision else None
        record = build_visual_record(image_id=image_id, document_id=document_id, image_path=image,
                                     section="", page=f"p.{page_no}", ordinal=page_no,
                                     nearby_text=contexts.get(page_no, []), ocr_boxes=boxes, vision=payload,
                                     provider=page_vision.name if page_vision else page_layout.name if page_layout else "docling",
                                     provider_version=page_vision.version if page_vision else page_layout.version if page_layout else "")
        record.image_sha256 = hashlib.sha256(image.read_bytes()).hexdigest()
        return record.to_dict()

    if workers > 1 and not use_paddle:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = {pool.submit(process_page, *job, isolated=True): job[0] for job in jobs}
            for future in as_completed(futures):
                try:
                    records.append(future.result())
                    processed += 1
                except Exception as exc:
                    failures.append({"page": futures[future], "error": f"{type(exc).__name__}: {exc}"})
                checkpoint()
    else:
        for page_no, image, image_id in jobs:
            try:
                records.append(process_page(page_no, image, image_id))
                processed += 1
            except Exception as exc:
                failures.append({"page": page_no, "error": f"{type(exc).__name__}: {exc}"})
            checkpoint()
    return checkpoint()


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as source:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def rebuild_corpus_visuals(source_root: Path, knowledge_root: Path, *, use_gemini: bool = True,
                           use_paddle: bool = True, workers: int = 1) -> dict[str, Any]:
    """Run every source, checkpointing corpus-level page accounting after each manual."""
    knowledge_root = Path(knowledge_root)
    sources = {_file_sha256(path): path for path in Path(source_root).rglob("*.docx")}
    artifacts = sorted((knowledge_root / "artifacts").glob("*/document.json"))
    reports, failures = [], []
    report_path = knowledge_root / "evaluations" / "visual_corpus_report.json"
    report_path.parent.mkdir(parents=True, exist_ok=True)

    def checkpoint() -> dict[str, Any]:
        pages = sum(int(row.get("pages", 0)) for row in reports)
        enriched = sum(int(row.get("enriched", 0)) for row in reports)
        complete = (len(reports) == len(sources) == len(artifacts) and enriched == pages
                    and not failures and not any(row.get("failures") for row in reports))
        result = {"status": "machine_complete" if complete else "incomplete",
                  "sources": len(sources), "artifacts": len(artifacts), "manuals": len(reports),
                  "pages": pages, "enriched": enriched, "failures": failures, "reports": reports}
        tmp = report_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(report_path)
        return result

    for document_path in artifacts:
        document = json.loads(document_path.read_text(encoding="utf-8"))
        document_id = document.get("document_id", document_path.parent.name)
        source = sources.get(document.get("manifest", {}).get("sha256", ""))
        if not source:
            failures.append({"document_id": document_id, "error": "source SHA-256 not found"})
            checkpoint()
            continue
        try:
            reports.append(rebuild_document_visuals(source, document_path.parent,
                                                    use_gemini=use_gemini, use_paddle=use_paddle,
                                                    workers=workers))
        except Exception as exc:
            failures.append({"document_id": document_id, "error": f"{type(exc).__name__}: {exc}"})
        checkpoint()
    return checkpoint()


def evaluate_human_gold(records_path: Path, gold_path: Path, output_path: Path,
                        *, minimum_examples: int = 30, minimum_label_accuracy: float = .97,
                        minimum_spatial_examples: int = 10) -> dict[str, Any]:
    """Evaluate against human-authored labels; generated questions are never a release gate."""
    records = {row["image_id"]: row for row in map(json.loads, Path(records_path).read_text(encoding="utf-8").splitlines())}
    gold = list(map(json.loads, Path(gold_path).read_text(encoding="utf-8").splitlines()))
    def contains(actual: Any, expected: Any) -> bool:
        if isinstance(expected, dict):
            return isinstance(actual, dict) and all(key in actual and contains(actual[key], value)
                                                    for key, value in expected.items())
        if isinstance(expected, list):
            return isinstance(actual, list) and all(any(contains(candidate, item) for candidate in actual)
                                                    for item in expected)
        return str(actual).strip().casefold() == str(expected).strip().casefold()

    correct = total = type_errors = review_errors = structure_errors = spatial_examples = 0
    for expected in gold:
        record = records.get(expected["image_id"], {})
        review_errors += record.get("review_status") != "approved"
        labels = {str(x).strip().casefold() for x in record.get("visible_text", [])}
        labels.update(str(x.get("label", "")).strip().casefold() for x in record.get("controls", []) if isinstance(x, dict))
        for label in expected.get("expected_labels", []):
            total += 1
            correct += str(label).strip().casefold() in labels
        type_errors += bool(expected.get("expected_image_type") and record.get("image_type") != expected["expected_image_type"])
        expected_fields = expected.get("expected_fields", {})
        spatial_examples += bool(expected_fields)
        structure_errors += bool(expected_fields) and not contains(record, expected_fields)
    accuracy = correct / total if total else 0.0
    approved = sum(row.get("review_status") == "approved" for row in records.values())
    report = {"status": "passed" if len(gold) >= minimum_examples and spatial_examples >= minimum_spatial_examples and accuracy >= minimum_label_accuracy and not type_errors and not review_errors and not structure_errors else "failed",
              "gold_source": "human", "gold_set": str(gold_path), "examples": len(gold),
              "records_sha256": hashlib.sha256(Path(records_path).read_bytes()).hexdigest(),
              "label_accuracy": accuracy, "type_errors": type_errors, "review_errors": review_errors,
              "spatial_examples": spatial_examples, "structure_errors": structure_errors,
              "approved_visuals": approved, "excluded_pending_visuals": len(records) - approved,
              "unreviewed_visuals": 0}
    Path(output_path).write_text(json.dumps(report, indent=2), encoding="utf-8")
    return report


def apply_human_reviews(records_path: Path, reviews_path: Path) -> dict[str, int]:
    """Apply explicit, attributable human decisions without changing page provenance."""
    records_path = Path(records_path)
    records = {row["image_id"]: row for row in map(json.loads, records_path.read_text(encoding="utf-8").splitlines())}
    editable = {"image_type", "screen_name", "summary", "visible_text", "screen_regions",
                "status_fields", "components", "controls", "arrows", "warnings", "unresolved"}
    approved = rejected = 0
    for review in map(json.loads, Path(reviews_path).read_text(encoding="utf-8").splitlines()):
        image_id = review.get("image_id", "")
        decision, reviewer = review.get("decision"), str(review.get("reviewed_by", "")).strip()
        if image_id not in records or decision not in {"approved", "rejected"} or not reviewer:
            raise EnrichmentError(f"invalid human review for {image_id or 'unknown image'}")
        corrections = review.get("corrections", {})
        if not isinstance(corrections, dict) or set(corrections) - editable:
            raise EnrichmentError(f"review changes protected or unknown fields for {image_id}")
        records[image_id].update(corrections)
        records[image_id].update({"review_status": decision, "reviewed_by": reviewer,
                                  "reviewed_at": datetime.now(UTC).isoformat()})
        approved += decision == "approved"
        rejected += decision == "rejected"
    tmp = records_path.with_suffix(".jsonl.tmp")
    tmp.write_text("\n".join(json.dumps(row, ensure_ascii=False) for row in records.values()) + "\n", encoding="utf-8")
    tmp.replace(records_path)
    return {"approved": approved, "rejected": rejected}


def main() -> int:
    import argparse
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command", required=True)
    build = sub.add_parser("build")
    build.add_argument("source", type=Path)
    build.add_argument("artifact", type=Path)
    build.add_argument("--limit", type=int)
    build.add_argument("--no-gemini", action="store_true")
    build.add_argument("--no-paddle", action="store_true")
    build.add_argument("--workers", type=int, default=1)
    corpus = sub.add_parser("build-corpus")
    corpus.add_argument("sources", type=Path)
    corpus.add_argument("knowledge", type=Path)
    corpus.add_argument("--no-gemini", action="store_true")
    corpus.add_argument("--no-paddle", action="store_true")
    corpus.add_argument("--workers", type=int, default=1)
    evaluate = sub.add_parser("evaluate")
    evaluate.add_argument("records", type=Path)
    evaluate.add_argument("gold", type=Path)
    evaluate.add_argument("output", type=Path)
    review = sub.add_parser("review")
    review.add_argument("records", type=Path)
    review.add_argument("reviews", type=Path)
    args = parser.parse_args()
    if args.command == "build":
        result = rebuild_document_visuals(args.source, args.artifact, limit=args.limit,
                                          use_gemini=not args.no_gemini, use_paddle=not args.no_paddle,
                                          workers=max(1, args.workers))
    elif args.command == "build-corpus":
        result = rebuild_corpus_visuals(args.sources, args.knowledge,
                                        use_gemini=not args.no_gemini, use_paddle=not args.no_paddle,
                                        workers=max(1, args.workers))
    elif args.command == "review":
        result = apply_human_reviews(args.records, args.reviews)
    else:
        result = evaluate_human_gold(args.records, args.gold, args.output)
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
