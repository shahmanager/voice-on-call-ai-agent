# BOP knowledge-base status

This file applies to the `bop` branch. The branch contains the 17 original Loogal/BOP DOCX
manuals under `knowledge/sources/bop/` plus the reproducible multimodal ingestion code.

Current extraction inventory: 6,212 ordered text blocks, 97 tables, and 766 embedded images.
Raw extraction remains useful and unchanged. Visual rebuild code now uses rendered PDF pages,
Docling page structure, PaddleOCR-VL layout, current Gemini Flash structured vision, attributable
human review, human gold-set gates, and atomic staging publication.

Visual corpus remains **not production-approved** until all manuals are processed and human gold
passes. Machine confidence cannot approve a record. CPU PaddleOCR-VL is too slow for corpus-scale
work on this workstation; use a GPU batch worker or omit Paddle only for smoke tests.

Do not claim the KB is complete until the image enrichment/evaluation gates in
`MULTIMODAL_KB_RUNBOOK.md` pass. Generated artifacts, extracted images, SQLite indexes, parser
bakeoffs, and self-generated evaluation reports are intentionally excluded from Git; rebuild them
from the versioned source manuals. Curated gold records must be human-authored, not generated from
the same corpus being evaluated.
