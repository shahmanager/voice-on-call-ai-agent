# Multimodal KB runbook

Offline pipeline. Never install KB dependencies into live voice runtime. BOP branch tracks 17 source
manuals; generated pages, model output, evaluations, and SQLite files stay ignored.

## 1. Environment and raw extraction

```powershell
python -m venv .venv-kb
.venv-kb\Scripts\python.exe -m pip install -r requirements-kb.txt
$env:PYTHONPATH = "src"
.venv-kb\Scripts\python.exe -m kb_cli ingest knowledge\sources\bop knowledge knowledge\indexes\raw-candidate.sqlite3
```

Raw extraction remains unchanged: 6,212 ordered blocks, 97 tables, 766 embedded images. Ingest now
marks artifacts `candidate`, never `ready`.

## 2. Rebuild visual layer

Each DOCX is rendered by LibreOffice (`ONCALL_OFFICE_CONVERTER`) or Microsoft Word on Windows.
PDFium saves 2× full-page PNGs. Docling parses those same PDF pages and preserves page provenance.
PaddleOCR-VL 1.6 supplies ordered layout blocks and coordinates. Gemini receives full page + Docling
text + Paddle blocks and must return the closed JSON schema in `visual_enrichment.py`.

```powershell
$env:GEMINI_API_KEY = "..."
$env:ONCALL_VISION_MODELS = "gemini-3.8-flash,gemini-3.6-flash,gemini-3.5-flash"
$env:ONCALL_PADDLE_DEVICE = "gpu:0" # recommended; CPU too slow for corpus throughput
.venv-kb\Scripts\python.exe -m enrich_corpus build <source.docx> knowledge\artifacts\<document-id>
.venv-kb\Scripts\python.exe -m enrich_corpus build-corpus knowledge\sources\bop knowledge --no-paddle
```

Use `--limit 1 --no-paddle` only for Gemini/renderer smoke tests. Not production approval.
Runs resume by stable page ID and page-image SHA-256. Every machine record remains `pending`.

Gemini 2.5 Flash is retired for new users. Default failover uses current Flash models above. Override
through config; model name is not part of KB schema.

## 3. Human review and gold set

```powershell
.venv-kb\Scripts\python.exe -m kb_cli collect-visuals knowledge knowledge\release\page_visual_records.jsonl
.venv-kb\Scripts\python.exe -m enrich_corpus review knowledge\release\page_visual_records.jsonl knowledge\evaluations\human_reviews.jsonl
.venv-kb\Scripts\python.exe -m enrich_corpus evaluate knowledge\release\page_visual_records.jsonl knowledge\evaluations\human_gold.jsonl knowledge\release\release_report.json
```

Review JSONL: `image_id`, `decision`, `reviewed_by`, optional `corrections`. IDs/provenance cannot
change. Gold JSONL: `image_id`, `expected_image_type`, `expected_labels`, plus `expected_fields`
subsets for controls/locations/arrows/regions/status fields. Default gate: at least 30 reviewed
examples, 10 spatial examples, label accuracy >=97%, zero type/structure errors. Generated
questions never count as gold.

## 4. Atomic publication

```powershell
.venv-kb\Scripts\python.exe -m kb_cli stage knowledge knowledge\indexes\knowledge.staging.sqlite3 --visual-records knowledge\release\page_visual_records.jsonl --release knowledge\release
.venv-kb\Scripts\python.exe -m kb_cli publish knowledge\release knowledge\indexes\knowledge.staging.sqlite3 knowledge\indexes\knowledge.sqlite3
```

Only human-approved visual records become searchable. Publication fails unless gold passed and its
records SHA-256 matches staged corpus, then atomically swaps staging DB into place.

## Verified locally

- Real BOP DOCX rendered to 3-page PDF and ordered 2× PNG pages.
- Docling parsed page provenance.
- Gemini structured vision described a real error-table page with exact labels.
- PaddleOCR-VL dependencies/models installed; CPU inference failed throughput gate. Current Paddle
  GPU wheels require compute capability >7.5, so GeForce 940MX cannot run them. Use modern GPU batch.
