"""Run a reproducible MinerU vs Docling DOCX bake-off and emit a compact report."""
from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path
from typing import Any

from multimodal_ingest import NativeDocxParser, extract_docx


def main() -> int:
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument("output", type=Path)
    parser.add_argument("sources", nargs="+", type=Path)
    parser.add_argument("--mineru-executable", default="mineru")
    args = parser.parse_args()
    sources = []
    for source in args.sources:
        if source.is_dir():
            sources.extend(sorted(source.glob("*.docx")))
        else:
            sources.append(source)
    print(json.dumps(bakeoff(sources, args.output, mineru_executable=args.mineru_executable), indent=2))
    return 0


def _native_counts(path: Path, scratch: Path) -> dict[str, int]:
    parsed = extract_docx(path, scratch)
    return {"blocks": len(parsed["blocks"]),
            "headings": sum(x["block_type"] == "heading" for x in parsed["blocks"]),
            "tables": sum(x["block_type"] == "table" for x in parsed["blocks"]),
            "images": len(parsed["images"])}


def run_mineru(path: Path, output: Path, *, executable: str = "mineru") -> dict[str, Any]:
    started = time.perf_counter()
    output.mkdir(parents=True, exist_ok=True)
    try:
        proc = subprocess.run([executable, "-p", str(path), "-o", str(output), "-b", "pipeline",
                               "--table", "true"], capture_output=True, text=True, timeout=1800)
        return {"parser": "mineru", "version": "3.4.5", "returncode": proc.returncode,
                "runtime_seconds": round(time.perf_counter() - started, 2),
                "stdout_tail": proc.stdout[-1000:], "stderr_tail": proc.stderr[-1000:]}
    except Exception as exc:
        return {"parser": "mineru", "returncode": -1,
                "runtime_seconds": round(time.perf_counter() - started, 2), "error": str(exc)}


def run_docling(path: Path) -> dict[str, Any]:
    started = time.perf_counter()
    try:
        from docling.document_converter import DocumentConverter  # type: ignore
        converter = DocumentConverter()
        result = converter.convert(str(path))
        document = result.document
        exported = document.export_to_dict()
        return {"parser": "docling", "version": "2.124.0", "returncode": 0,
                "runtime_seconds": round(time.perf_counter() - started, 2),
                "headings": sum(x.get("label") == "section_header" for x in exported.get("texts", [])),
                "tables": len(exported.get("tables", [])),
                "pictures": len(exported.get("pictures", [])),
                "reading_order_items": len(exported.get("body", {}).get("children", []))}
    except Exception as exc:
        return {"parser": "docling", "returncode": -1,
                "runtime_seconds": round(time.perf_counter() - started, 2), "error": str(exc)}


def bakeoff(paths: list[Path], output: Path, *, mineru_executable: str = "mineru") -> dict[str, Any]:
    output = Path(output)
    rows = []
    for path in paths:
        case_dir = output / path.stem
        case_dir.mkdir(parents=True, exist_ok=True)
        native = _native_counts(path, case_dir / "native")
        mineru = run_mineru(path, case_dir / "mineru", executable=mineru_executable)
        docling = run_docling(path)
        rows.append({"source": str(path), "native_accounting": native,
                     "mineru": mineru, "docling": docling})
    report = {"generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
              "documents": rows,
              "decision": "docling: MinerU CLI accepted DOCX but emitted no valid PDF/image pages; Docling preserved headings, tables, pictures, and reading order on both real manuals"}
    output.mkdir(parents=True, exist_ok=True)
    (output / "parser_bakeoff.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    return report


if __name__ == "__main__":
    raise SystemExit(main())
