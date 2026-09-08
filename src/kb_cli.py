"""Command line entry point for inventory, extraction, validation, publication, and query."""
from __future__ import annotations

import argparse
import json
import shutil
from pathlib import Path

from knowledge_models import SourceManifest
from knowledge_retrieval import evidence_packet, index_chunks, search_chunks
from multimodal_ingest import (DoclingParser, IngestError, build_semantic_chunks,
                               build_source_manifest, write_artifacts)


def _identity(path: Path) -> tuple[str, str, str]:
    stem = path.stem.lower()
    if "ethernet communication protocol" in stem:
        family = "ec-es-ep"
    else:
        # Specific prefixes must precede their shorter parents (EAN before EA, ESN before ES).
        family = next((x for x in ("codejet", "w108", "t721", "ean", "esn", "eim", "crs", "ea", "ep", "es", "em") if x in stem), "bop")
    model = family.upper()
    version = ""
    for token in stem.replace("(", " ").replace(")", " ").split():
        if token.lower().startswith("v") and len(token) > 1:
            version = token[1:]
            break
    return family, model, version


def inventory(root: Path, output: Path) -> dict:
    rows = []
    for path in sorted(Path(root).rglob("*.docx")):
        family, model, version = _identity(path)
        manifest = build_source_manifest(path, tenant_id="bop", product_family=family,
                                         model=model, manual_title=path.stem,
                                         manual_version=version)
        rows.append(manifest.to_dict())
    result = {"source_root": str(root), "manual_count": len(rows), "manifests": rows}
    Path(output).parent.mkdir(parents=True, exist_ok=True)
    Path(output).write_text(json.dumps(result, indent=2), encoding="utf-8")
    return result


def ingest(root: Path, knowledge_root: Path, db_path: Path) -> dict:
    reports = []
    parser = DoclingParser()
    for path in sorted(Path(root).rglob("*.docx")):
        family, model, version = _identity(path)
        manifest = build_source_manifest(path, tenant_id="bop", product_family=family,
                                         model=model, manual_title=path.stem,
                                         manual_version=version)
        artifact = Path(knowledge_root) / "artifacts" / manifest.document_id
        source = Path(knowledge_root) / "sources" / manifest.tenant_id / family / (version or "unknown") / path.name
        source.parent.mkdir(parents=True, exist_ok=True)
        if not source.exists():
            shutil.copy2(path, source)
        parsed = parser.parse(path, artifact)
        write_artifacts(manifest, parsed, artifact)
        pending = []
        for image in parsed["images"]:
            pending.append({"image_id": image["image_id"], "document_id": manifest.document_id,
                            "image_type": "unknown", "review_status": "pending",
                            "reason": "vision enrichment not configured", "source": str(source)})
        (artifact / "visual_records.jsonl").write_text("\n".join(json.dumps(x) for x in pending) + ("\n" if pending else ""), encoding="utf-8")
        chunks = build_semantic_chunks(parsed, manifest, pending)
        (artifact / "chunks.jsonl").write_text("\n".join(json.dumps(x.to_dict()) for x in chunks) + ("\n" if chunks else ""), encoding="utf-8")
        report = json.loads((artifact / "ingest_report.json").read_text(encoding="utf-8"))
        report.update({"status": "ready", "source_copy": str(source), "pending_visual_records": len(pending)})
        (artifact / "ingest_report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
        index_chunks(db_path, chunks, manifest=manifest.to_dict())
        reports.append({"document_id": manifest.document_id, "manual": path.name,
                        "blocks": len(parsed["blocks"]), "tables": sum(b["block_type"] == "table" for b in parsed["blocks"]),
                        "images": len(parsed["images"]), "chunks": len(chunks), "pending_visual": len(pending)})
    return {"manual_count": len(reports), "reports": reports, "index": str(db_path)}


def main() -> int:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command", required=True)
    inv = sub.add_parser("inventory"); inv.add_argument("root", type=Path); inv.add_argument("output", type=Path)
    ing = sub.add_parser("ingest"); ing.add_argument("root", type=Path); ing.add_argument("knowledge", type=Path); ing.add_argument("db", type=Path)
    query = sub.add_parser("query"); query.add_argument("db", type=Path); query.add_argument("text"); query.add_argument("--tenant", default="bop"); query.add_argument("--product", default="")
    args = parser.parse_args()
    if args.command == "inventory":
        print(json.dumps(inventory(args.root, args.output), indent=2))
    elif args.command == "ingest":
        print(json.dumps(ingest(args.root, args.knowledge, args.db), indent=2))
    else:
        print(json.dumps(evidence_packet(search_chunks(args.db, args.text, tenant_id=args.tenant, product_family=args.product)), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
