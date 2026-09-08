# BOP knowledge-base status

This file applies to the `bop` branch. The branch contains the 17 original Loogal/BOP DOCX
manuals under `knowledge/sources/bop/` plus the reproducible multimodal ingestion code.

Current extraction inventory: 6,212 ordered text blocks, 97 tables, and 766 embedded images.
The text/table corpus is useful, but the visual layer is **not production-approved**: all 766
visual records still require diagram/screen understanding and human review. OCR alone cannot
reliably explain screen regions, arrows, button positions, wiring, or multi-step diagrams.

Do not claim the KB is complete until the image enrichment/evaluation gates in
`MULTIMODAL_KB_RUNBOOK.md` pass. Generated artifacts, extracted images, SQLite indexes, parser
bakeoffs, and self-generated evaluation reports are intentionally excluded from Git; rebuild them
from the versioned source manuals. Curated gold questions should be added later as reviewed test
fixtures, not generated from the same corpus being evaluated.
