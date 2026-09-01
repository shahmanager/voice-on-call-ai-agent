# Internal Owner Workstream — Multimodal DOCX Knowledge Base

This work is prepared by the project owner/us, not by the Gemini Live friend/implementer. Implement
`docs/PRD_MULTIMODAL_KB.md` before Vantage integration, then publish a stable evidence contract for
the voice runtime to consume.

## Guardrails

- Work in voice-agent repo only.
- Do not edit Vantage.
- Do not implement Vantage API/client.
- Do not discard original DOCX files or overwrite active KB versions.
- Do not send documents to a remote vision provider until data policy permits it.
- No VLM-generated fact becomes production evidence without source anchors and validation.
- Preserve existing `.txt`/`.md` ingestion and FTS5 tests.

## Task 1 — two-document benchmark

Choose one clean manual and one image-heavy manual. Produce extraction report comparing equally:

- MinerU native DOCX (`pipeline` CPU and VLM mode where hardware permits);
- Docling direct DOCX;
- optional DOCX→PDF paths only when native parsing loses page/annotation relationships.

Measure headings, reading order, tables, image count, image placement, OCR labels, page/section
anchors, runtime and peak memory. Select pipeline from evidence.

Exit: parser decision and 20-page/30-image gold set.

## Task 2 — source/version store

Add immutable source manifest and artifact directories. Validate extension, MIME/ZIP structure,
size, SHA-256 and duplicate/version behaviour.

Exit: same hash is idempotent; new version cannot silently replace active version.

## Task 3 — structured conversion

Create `src/multimodal_ingest.py`. Keep MinerU and Docling behind a local `DocumentParser`
protocol, but ship only the benchmark winner as the default. Save normalized JSON, Markdown,
images and ingest report. Preserve headings, lists, tables, captions, picture order and provenance.

Exit: gold pages reproduce structure and image count above agreed threshold.

## Task 4 — OCR and visual enrichment

Create `src/visual_enrichment.py` with separate `OcrProvider` and `VisionProvider` protocols.
Implement PaddleOCR adapter and OpenAI-compatible vision adapter. Require versioned JSON schema.

Prompt vision with image + OCR boxes + nearby text. Validate JSON, OCR agreement, confidence and
source anchors. Decorative assets do not enter retrieval. Low-confidence/safety-critical facts go
to review JSONL; never auto-publish.

Exit: screenshot controls, regions, arrows and warnings represented correctly on gold images.

## Task 5 — semantic chunk builder

Build typed chunks for procedures, warnings, screens, controls, parts, faults and specs. Extend
current schema additively; do not break old KB readers. Store document version, section/page,
image IDs, exact labels and review state.

Exit: every gold fact appears in one self-contained traceable chunk.

## Task 6 — retrieval baseline

Run existing FTS5 first. Build gold query runner and measure Recall@5. Add metadata filters before
ranking. Only then add `EmbeddingProvider` + sqlite-vec and reciprocal-rank fusion.

Recommended self-hosted candidate: Qwen3-Embedding-0.6B. Keep model configurable. Add reranker only
if fused retrieval still misses target.

Exit: PRD retrieval gates pass or misses are categorized with evidence.

## Task 7 — evidence packet

Create provider-neutral evidence packet containing answer facts, steps, warnings, visual facts,
citations, confidence and clarification requirement. Cap size for Gemini Live latency/context.

Exit: voice diagnostic tool receives no raw DB rows, unbounded pages or prompt-like image text.

## Task 8 — review and publish

Implement CLI/report for pending visual records, conflicts and failed pages. Human corrections are
versioned. Publish document version atomically only after extraction and retrieval gates pass.

Exit: partial/failed ingestion cannot leak into production search.

## Tests

- DOCX hash/idempotency/versioning.
- Heading/table/list order.
- Image extraction and source linkage.
- OCR/VLM disagreement.
- Decorative-image exclusion.
- Safety/numeric review requirement.
- Procedure chunk integrity.
- Tenant/model/version isolation.
- FTS exact error/button labels.
- Dense paraphrase retrieval.
- Correct abstention.
- Corrupt/oversized DOCX rejection.
- Remote provider timeout/redaction.

## Definition of done

- Two representative documents benchmarked.
- Minimum real corpus ingested.
- 150+ gold questions available.
- Recall and exactness gates pass.
- Image-derived facts trace to original image and section/page.
- Voice agent answers screenshot-dependent questions without raw image in live context.
- Ingestion reruns deterministically.
- No Vantage dependency introduced.
