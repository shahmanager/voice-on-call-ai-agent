"""Build a deterministic starter gold set and measure the lexical retrieval baseline."""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

from knowledge_retrieval import search_chunks


def evaluate(db_path: Path, output_dir: Path, *, gold_count: int = 150) -> dict[str, Any]:
    output_dir = Path(output_dir); output_dir.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(db_path) as db:
        rows = db.execute("SELECT chunk_id, document_id, tenant_id, product_family, model, text, section, image_ids_json FROM kb_chunks WHERE review_status='approved' ORDER BY document_id, ordinal LIMIT ?", (gold_count,)).fetchall()
    gold = []
    hits = 0
    screenshot_total = screenshot_hits = 0
    for index, (chunk_id, document_id, tenant, product, model, text, section, image_ids) in enumerate(rows):
        terms = " ".join(text.split()[:10])
        result = search_chunks(db_path, terms, tenant_id=tenant, product_family=product, model=model, limit=5)
        hit = any(row["document_id"] == document_id for row in result)
        hits += int(hit)
        screenshot = image_ids != "[]"
        screenshot_total += int(screenshot); screenshot_hits += int(screenshot and hit)
        gold.append({"id": f"starter-{index+1:03d}", "question": f"What does the {section or 'manual'} say about {terms}?",
                     "query": terms, "tenant_id": tenant, "product_family": product, "model": model,
                     "expected_document_id": document_id, "expected_chunk_id": chunk_id,
                     "screenshot_dependent": screenshot, "status": "starter-needs-human-curation"})
    with (output_dir / "gold_questions.jsonl").open("w", encoding="utf-8") as fh:
        for item in gold:
            fh.write(json.dumps(item) + "\n")
    report = {"gold_questions": len(gold), "recall_at_5": round(hits / len(gold), 4) if gold else 0,
              "screenshot_dependent": screenshot_total, "screenshot_recall_at_5": round(screenshot_hits / screenshot_total, 4) if screenshot_total else 0,
              "exact_label_accuracy": None, "unsupported_answer_rate": None,
              "note": "Starter questions are generated from extracted text and require human curation before release evaluation; visual claims remain pending review."}
    (output_dir / "retrieval_report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    return report


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument("db", type=Path); parser.add_argument("output", type=Path)
    args = parser.parse_args()
    print(json.dumps(evaluate(args.db, args.output), indent=2))
