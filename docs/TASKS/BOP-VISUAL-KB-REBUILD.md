---
status: paused
branch: codex/bop-visual-kb-rebuild
---

# BOP visual KB rebuild

Goal: account for and enrich every rendered page from all 17 BOP manuals without changing raw text extraction.

Success gates:

- 17/17 source manuals matched to artifacts.
- Every PDF page rendered at 2x; page counts and SHA-256 recorded.
- Docling context and structured Gemini vision attempted for every page; failures explicit and resumable.
- PaddleOCR-VL uses GPU only if local hardware/runtime passes a real page benchmark.
- Machine output remains pending; approved retrieval index waits for human spatial gold set.
- Full tests pass; branch pushed with run report and commit SHA.

Current proof:

- Raw corpus: 6,212 ordered blocks, 97 tables, 766 embedded images.
- Real 3-page DOCX render and Docling parse passed.
- One real page Gemini structured vision passed.
- GeForce 940MX present; installed Paddle 3.3.1 is CPU-only. Official Paddle 3.x GPU wheels require
  compute capability >7.5; 940MX is 5.0 and cannot accelerate PaddleOCR-VL.
- Real batch checkpoint: first manual 3/3; second manual 16/41 before three-worker API rate limit.

## Resume

Run `build-corpus knowledge\sources\bop knowledge --no-paddle --workers 1`. Stable page IDs skip
19 saved records and retry missing pages. Do not use local Paddle GPU: 940MX is unsupported.
