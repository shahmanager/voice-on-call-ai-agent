# PRD — Multimodal Product-Manual Knowledge Base

Status: Phase-1 production requirement  
Input: 10–15 DOCX manuals, typically 30–50 pages, containing text, tables, printer screenshots,
annotated diagrams, parts photographs, configuration screens and warnings

## 1. Goal

Turn long visual manuals into grounded evidence a voice agent can retrieve quickly and explain
without seeing the original page during every call.

The KB must answer both textual questions and image-dependent questions such as:

- “Where is Change Start Page?”
- “Which area shows print-head status?”
- “What should the screen show when the head is idle?”
- “Which button stops the current task?”
- “What does this connector/part look like and where is it located?”

OCR alone is insufficient. It may read labels but usually loses which label points to which region,
button, part, warning or screen state.

## 2. Candidate stack and decision gate

| Layer | Phase-1 choice | Why |
|---|---|---|
| DOCX/layout parser | MinerU vs Docling bake-off | Both support native DOCX and structured visual extraction; choose from our manuals, not reputation |
| OCR/layout fallback | PaddleOCR PP-StructureV3 | Regions, coordinates, OCR, tables and document layout |
| Image understanding | Configurable OpenAI-compatible vision endpoint | One-time structured screenshot/diagram interpretation; OpenRouter-compatible |
| Local vision challenger | Qwen3-VL | Open weights, document parsing, OCR and layout-position understanding |
| Lexical retrieval | Existing SQLite FTS5 | Exact error codes, button labels, model/part names |
| Dense retrieval | `sqlite-vec` + Qwen3-Embedding-0.6B adapter | Small corpus, multilingual/Hinglish queries, self-hostable path |
| Optional reranker | Qwen3-Reranker-0.6B adapter | Use only if retrieval evaluation proves need |

Do not add Qdrant, Elasticsearch, LlamaIndex or a knowledge graph for 10–15 manuals. Current scale
fits SQLite. Add infrastructure only from measured retrieval failures or operational need.

## 3. Source and artifact model

Never mutate or overwrite source manuals.

```text
knowledge/
  sources/<tenant>/<product>/<version>/<manual>.docx
  artifacts/<document-id>/
    document.json
    document.md
    images/<image-id>.png
    pages/<page-number>.png
    visual_records.jsonl
    chunks.jsonl
    ingest_report.json
```

Every document records:

- tenant, product family, model and manual version;
- source filename, SHA-256, source date and ingestion timestamp;
- parser/model/prompt/schema versions;
- active/superseded status;
- warnings and failed/low-confidence assets.

Re-ingesting identical SHA-256 is a no-op. New manual version remains separate until explicitly
activated. Retrieval never mixes conflicting active versions silently.

## 4. Ingestion pipeline

```text
DOCX upload
→ validate ZIP/MIME/size and hash
→ selected parser conversion to normalized structured document
→ preserve headings, paragraphs, lists, tables and picture order
→ extract original images and surrounding caption/text
→ classify visual asset
→ OCR visible labels with coordinates
→ vision model produces typed visual record
→ validate against OCR and JSON schema
→ human review low-confidence/safety-critical records
→ semantic chunk construction
→ FTS5 + dense embeddings
→ retrieval evaluation
→ publish document version atomically
```

For unstable DOCX pagination, section path is primary citation. Optionally render DOCX to PDF using
LibreOffice for stable page images/page numbers and QA; original DOCX remains source of truth.

## 5. Visual record schema

Each useful image becomes searchable structured evidence—not only a generic caption.

```json
{
  "imageType": "printer_ui",
  "screenName": "Print Interface",
  "summary": "Main print screen with template preview, controls and status regions.",
  "visibleText": ["Start Print", "Stop Print", "Change Start Page", "Edit TMPL"],
  "regions": [
    {
      "name": "button_function_area",
      "relativePosition": "right side",
      "controls": [
        {"label": "Start Print", "position": "top-right", "action": "starts printing"}
      ]
    }
  ],
  "statusFields": [
    {"label": "Print status", "exampleValue": "Idle"},
    {"label": "Head status", "exampleValue": "Idle"}
  ],
  "warnings": [],
  "ocrEvidence": [],
  "source": {"documentId": "...", "section": "3.2 Print Interface", "imageId": "..."},
  "confidence": 0.94,
  "reviewStatus": "approved"
}
```

Supported image types:

- `printer_ui`
- `part_photo`
- `annotated_diagram`
- `procedure_illustration`
- `wiring_or_flow_diagram`
- `table_or_specification`
- `decorative`

Decorative logos/backgrounds are stored but not indexed as knowledge.

## 6. Vision extraction prompt contract

Vision model receives image, OCR tokens/boxes, section heading, caption and nearby paragraphs.
It returns JSON only:

- image type and screen/part name;
- every visible control/label confirmed by OCR or clear visual evidence;
- relative position using caller-friendly language;
- relationship between arrows/callouts and targets;
- states, values and warnings visible in image;
- unresolved/uncertain items;
- confidence per critical fact.

Rules:

- Never infer hidden behaviour from appearance alone.
- Distinguish “image shows” from “manual text states.”
- Never create configuration values absent from source.
- Low-confidence text, arrows or part identity enters review queue.
- Safety warnings and numeric parameters always require source-text confirmation or human approval.

## 7. Semantic chunks

Chunk by meaning and procedure, not fixed token windows.

Chunk types:

- `overview`
- `procedure`
- `warning`
- `ui_screen`
- `ui_control`
- `part`
- `fault_diagnosis`
- `specification`
- `compatibility`

Each chunk contains:

- self-contained searchable text;
- tenant/product/model/version filters;
- section path and page when reliable;
- related image IDs;
- exact labels/error codes/part numbers;
- prerequisites, steps, warnings and expected result where applicable;
- source evidence and review status.

Procedures remain whole when short. Long procedures split at safe step groups while carrying goal,
prerequisites and warnings into every child chunk.

## 8. Retrieval

```text
caller transcript + CallSession device
→ normalize aliases/error codes
→ tenant/product/model/version filter
→ FTS5 top 20
→ dense top 20
→ reciprocal-rank fusion
→ optional rerank top 10
→ expand parent procedure/visual record
→ return top 3–5 evidence packets
```

FTS5 remains mandatory because exact screen labels, error codes and part numbers matter. Dense
retrieval handles paraphrases such as “button to change first page” versus “Change Start Page.”

Evidence packet:

```json
{
  "answerFacts": [],
  "procedureSteps": [],
  "warnings": [],
  "visualFacts": [],
  "citations": [],
  "confidence": 0.0,
  "needsClarification": false
}
```

Gemini receives compact evidence packet, not full pages or raw screenshots during ordinary calls.
This preserves latency and cost. Image is fetched only for QA or a future caller-photo channel.

## 9. Human review

Review required when:

- confidence below configured threshold;
- OCR and vision labels disagree;
- image contains arrows/callouts with unclear targets;
- safety warning or numeric configuration appears;
- duplicate manuals conflict;
- part identity is inferred only visually.

Reviewer sees original page, crop, OCR boxes, structured record and surrounding text. Approval and
correction are versioned so re-ingestion can reproduce final knowledge.

## 10. Evaluation gates

Create 150–250 gold questions across manuals:

- 40% ordinary text questions;
- 25% procedures/configuration;
- 20% image-dependent UI/parts questions;
- 10% exact codes/numbers;
- 5% deliberate no-answer cases.

Release gates:

- Retrieval Recall@5 ≥95% overall.
- Image-dependent Recall@5 ≥90% initially, then ≥95% before broad rollout.
- Exact code/label/number accuracy ≥98%.
- Unsupported answers: zero in release set.
- Correct abstention on no-answer cases ≥95%.
- Retrieval p95 ≤150 ms excluding remote embedding; total evidence tool p95 ≤400 ms.
- Every answer trace points to document version, section/page and image when used.

## 11. Delivery sequence

1. Benchmark current MinerU and Docling on two representative DOCX files: one clean, one image-heavy.
2. Hand-label 20 pages and 30 images as extraction gold set.
3. Implement deterministic source/artifact/version store.
4. Select the parser from gold-set accuracy, runtime, memory and operational simplicity; record the decision.
5. Add OCR and typed vision enrichment.
6. Add semantic chunk builder and current FTS5 ingestion.
7. Add dense adapter/sqlite-vec only after FTS baseline measurement.
8. Build retrieval evaluator and correction workflow.
9. Ingest remaining manuals in batches; publish only passing versions.
10. Connect evidence packets to Gemini Live diagnostic tool.

## 12. Tools considered

- **MinerU — primary candidate for the bake-off:** current releases provide native DOCX, image
  extraction/descriptions, structured JSON/Markdown, layout visualization, 109-language OCR and a
  pure-CPU pipeline. It is heavier operationally and its additional license conditions must be
  reviewed before commercial packaging.
- **Docling — equal candidate:** strong unified document model, DOCX structure and configurable
  picture enrichment, with a mature integration surface.
- **PaddleOCR — selected fallback/enricher:** strong OCR and region/layout coordinates.
- **Unstructured:** mature partitioning alternative; useful benchmark, but image partitioning and
  visual semantics still require extra work.
- Do not run both parsers permanently unless the gold-set report proves a complementary fallback
  worth the extra maintenance. Whichever wins still needs our typed visual-enrichment pass because
  generic captions do not reliably encode arrow-to-target and button-to-region relationships.
- **Marker:** strong PDF conversion; not first choice for DOCX source workflow.
- **Microsoft MarkItDown:** fast text conversion; insufficient as primary visual-layout parser.
- **LlamaParse/cloud document APIs:** fast managed option, but weaker self-ownership and ongoing
  ingestion dependency.
- **ColPali/visual page retrieval:** defer; voice agent needs structured visual facts more than
  page-image similarity. Revisit for caller-photo matching.

## 13. Primary references

- [Docling supported formats](https://github.com/docling-project/docling/blob/main/docs/usage/supported_formats.md)
- [Docling picture enrichment](https://docling-project.github.io/docling/usage/enrichments/)
- [Docling pipeline options](https://docling-project.github.io/docling/reference/pipeline_options/)
- [PaddleOCR PP-StructureV3](https://github.com/PaddlePaddle/PaddleOCR/blob/main/docs/version3.x/pipeline_usage/PP-StructureV3.en.md)
- [Qwen3-VL](https://github.com/QwenLM/Qwen3-VL)
- [Qwen3 Embedding/Reranker](https://github.com/QwenLM/Qwen3-Embedding)
- [sqlite-vec](https://github.com/asg017/sqlite-vec)
- [Unstructured DOCX partitioner](https://github.com/Unstructured-IO/unstructured/blob/main/unstructured/partition/docx.py)
- [MinerU](https://github.com/opendatalab/MinerU)
