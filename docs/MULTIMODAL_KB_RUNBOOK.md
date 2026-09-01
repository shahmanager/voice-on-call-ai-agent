# Multimodal KB runbook

The phase-1 pipeline is local and tenant-scoped. Source manuals remain outside git; generated
corpus artifacts are written to `knowledge/` and are intentionally ignored.

## Inventory and extraction

```powershell
$env:PYTHONPATH = "src"
.venv-kb\Scripts\python.exe -m kb_cli inventory "C:\Users\Devam Shah\Documents\bop-operating manuals" knowledge\evaluations\corpus_inventory.json
.venv-kb\Scripts\python.exe -m kb_cli ingest "C:\Users\Devam Shah\Documents\bop-operating manuals" knowledge knowledge\indexes\knowledge.sqlite3
```

The selected default parser is Docling 2.124.0. MinerU 3.4.5 is retained as a reproducible
bake-off adapter; the real-manual bake-off showed its DOCX CLI accepting the files but producing
no valid PDF/image pages, while Docling preserved headings, tables, pictures, and reading order.

## Bake-off and evaluation

```powershell
$env:PYTHONPATH = "src"
.venv-kb\Scripts\python.exe -c "import sys;sys.path.insert(0,'src');from pathlib import Path;from parser_bakeoff import bakeoff;root=Path.home()/'Documents'/'bop-operating manuals';print(bakeoff([root/'W108 Operation Manual v1.7 (1).docx',root/'EA 3.0 Operation Manual V1.0 (4).docx'],Path('knowledge/evaluations/bakeoff'),mineru_executable='.venv-kb/Scripts/mineru.exe'))"
.venv-kb\Scripts\python.exe -m evaluate_kb knowledge\indexes\knowledge.sqlite3 knowledge\evaluations
```

OCR and vision enrichment are opt-in. Set `ONCALL_VISION_BASE_URL`, `ONCALL_VISION_API_KEY`, and
`ONCALL_VISION_MODEL` only after data-policy approval. Without them, every image is retained and
represented in `visual_records.jsonl` as pending review; no image-derived claim is searchable.

## Local outputs

- `knowledge/sources/<tenant>/<product>/<version>/` — immutable source copies
- `knowledge/artifacts/<document-id>/` — normalized JSON/Markdown, original images, visual records, chunks, and report
- `knowledge/indexes/knowledge.sqlite3` — FTS5 retrieval index
- `knowledge/evaluations/` — inventory, bake-off, starter gold questions, and retrieval report
