# Learnings

- PaddleOCR-VL CPU run appeared hung -> 0.9B generation took too long per page -> keep enrichment resumable; require modern GPU or use Gemini page vision.
- Laptop reported NVIDIA GPU but Paddle stayed CPU -> GeForce 940MX compute 5.0 is below Paddle 3.x GPU wheel requirement >7.5 -> do not install incompatible wheel; record hardware gate first.
- Atomic SQLite replace failed on Windows -> connection context committed but did not close file -> wrap validation connection with `contextlib.closing`.
- Gemini 2.5 returned 404 for valid key -> retired for new users -> use configurable current Flash failover.
- Full batch initialized duplicate Docling OCR -> Word PDFs already contain text and PDFium owns renders -> disable Docling OCR/page images; retain layout parse only.
- Batch checkpointed only per manual -> interruption could lose completed API pages -> atomically write records/report after every page.
- Three Gemini workers triggered 429/503 after 16 pages -> free/current capacity cannot sustain parallel burst -> default corpus worker count to one; resume missing pages.
