"""Resumable OCR enrichment for the extracted multimodal corpus."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from visual_enrichment import EnrichmentError, PaddleOcrProvider


def enrich(root: Path, *, limit: int | None = None) -> dict[str, Any]:
    provider = PaddleOcrProvider()
    processed = failed = detections = 0
    failures: list[dict[str, str]] = []
    for record_path in sorted(Path(root).glob("artifacts/*/visual_records.jsonl")):
        document_path = record_path.parent / "document.json"
        document = json.loads(document_path.read_text(encoding="utf-8"))
        images = {item["image_id"]: item for item in document.get("images", [])}
        records = []
        for line in record_path.read_text(encoding="utf-8").splitlines():
            record = json.loads(line)
            if limit is not None and processed >= limit:
                records.append(record)
                continue
            image = images.get(record.get("image_id"), {})
            image_path = Path(image.get("original_path", ""))
            if not image_path.is_file():
                record.update({"ocr_error": "image file missing", "review_status": "pending"})
                failed += 1; failures.append({"image_id": record.get("image_id", ""), "error": "image file missing"})
            elif record.get("ocr_boxes") is not None:
                records.append(record); continue
            else:
                try:
                    boxes = provider.extract(image_path)
                    record.update({"ocr_text": " ".join(box.text for box in boxes),
                                   "ocr_boxes": [box.to_dict() for box in boxes],
                                   "ocr_provider": provider.name, "ocr_provider_version": provider.version,
                                   "review_status": "pending", "reason": "OCR captured; visual validation pending"})
                    processed += 1; detections += len(boxes)
                except EnrichmentError as exc:
                    record.update({"ocr_error": str(exc), "review_status": "pending"})
                    failed += 1; failures.append({"image_id": record.get("image_id", ""), "error": str(exc)})
            records.append(record)
        record_path.write_text("\n".join(json.dumps(x) for x in records) + ("\n" if records else ""), encoding="utf-8")
    return {"processed": processed, "failed": failed, "ocr_detections": detections, "failures": failures}


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument("root", type=Path)
    parser.add_argument("--limit", type=int)
    args = parser.parse_args()
    print(json.dumps(enrich(args.root, limit=args.limit), indent=2))
