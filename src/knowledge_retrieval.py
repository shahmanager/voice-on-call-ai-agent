"""SQLite FTS5 index and compact provider-neutral evidence packets for multimodal chunks."""
from __future__ import annotations

import json
import re
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any

from knowledge_models import EvidencePacket, SemanticChunk

WORD = re.compile(r"[a-z0-9][a-z0-9._-]+", re.I)


def initialize_retrieval(db_path: Path) -> None:
    Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(db_path)) as db:
        with db:
            db.executescript("""
        CREATE TABLE IF NOT EXISTS kb_documents (
          document_id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, product_family TEXT NOT NULL,
          model TEXT NOT NULL, manual_version TEXT NOT NULL, state TEXT NOT NULL,
          manifest_json TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS kb_chunks (
          chunk_id TEXT PRIMARY KEY, document_id TEXT NOT NULL, tenant_id TEXT NOT NULL,
          product_family TEXT NOT NULL, model TEXT NOT NULL, manual_version TEXT NOT NULL,
          chunk_type TEXT NOT NULL, text TEXT NOT NULL, section TEXT NOT NULL, page TEXT NOT NULL,
          ordinal INTEGER NOT NULL, image_ids_json TEXT NOT NULL, exact_labels_json TEXT NOT NULL,
          steps_json TEXT NOT NULL, warnings_json TEXT NOT NULL, citations_json TEXT NOT NULL,
          review_status TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_kb_scope ON kb_chunks(tenant_id, product_family, model, manual_version);
        CREATE VIRTUAL TABLE IF NOT EXISTS kb_chunks_fts USING fts5(chunk_id UNINDEXED, text, exact_labels);
            """)


def _terms(query: str) -> list[str]:
    return list(dict.fromkeys(WORD.findall(str(query).lower())))[:32]


def index_chunks(db_path: Path, chunks: list[SemanticChunk], *, manifest: dict[str, Any]) -> int:
    initialize_retrieval(db_path)
    if not chunks:
        return 0
    with closing(sqlite3.connect(db_path)) as db:
      with db:
        doc = manifest
        db.execute("INSERT OR REPLACE INTO kb_documents VALUES (?,?,?,?,?,?,?)",
                   (chunks[0].document_id, chunks[0].tenant_id, chunks[0].product_family,
                    chunks[0].model, chunks[0].manual_version, "active", json.dumps(doc)))
        stale_ids = [row[0] for row in db.execute("SELECT chunk_id FROM kb_chunks WHERE document_id = ?", (chunks[0].document_id,))]
        for stale_id in stale_ids:
            db.execute("DELETE FROM kb_chunks_fts WHERE chunk_id = ?", (stale_id,))
        db.execute("DELETE FROM kb_chunks WHERE document_id = ?", (chunks[0].document_id,))
        for chunk in chunks:
            db.execute("INSERT INTO kb_chunks VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", (
                chunk.chunk_id, chunk.document_id, chunk.tenant_id, chunk.product_family, chunk.model,
                chunk.manual_version, chunk.chunk_type, chunk.text, chunk.section, chunk.page,
                chunk.ordinal, json.dumps(chunk.image_ids), json.dumps(chunk.exact_labels),
                json.dumps(chunk.steps), json.dumps(chunk.warnings), json.dumps(chunk.citations),
                chunk.review_status))
            if chunk.review_status == "approved":
                db.execute("INSERT INTO kb_chunks_fts VALUES (?,?,?)",
                           (chunk.chunk_id, chunk.text, " ".join(chunk.exact_labels)))
        db.commit()
    return len(chunks)


def search_chunks(db_path: Path, query: str, *, tenant_id: str, product_family: str = "",
                  model: str = "", manual_version: str = "", limit: int = 5) -> list[dict[str, Any]]:
    terms = _terms(query)
    if not terms:
        return []
    initialize_retrieval(db_path)
    expression = " OR ".join('"' + term.replace('"', '') + '"' for term in terms)
    with closing(sqlite3.connect(db_path)) as db:
      with db:
        db.row_factory = sqlite3.Row
        sql = "SELECT c.*, bm25(kb_chunks_fts) AS rank FROM kb_chunks_fts f JOIN kb_chunks c ON c.chunk_id=f.chunk_id WHERE kb_chunks_fts MATCH ? AND c.tenant_id=? AND c.review_status='approved'"
        params: list[Any] = [expression, tenant_id]
        for column, value in (("product_family", product_family), ("model", model), ("manual_version", manual_version)):
            if value:
                sql += f" AND c.{column}=?"
                params.append(value)
        sql += " ORDER BY rank LIMIT ?"
        params.append(max(1, min(20, limit)))
        return [dict(row) for row in db.execute(sql, params)]


def evidence_packet(rows: list[dict[str, Any]], *, max_chars: int = 5000) -> dict[str, Any]:
    packet = EvidencePacket()
    for row in rows:
        text = str(row["text"])[:900]
        if row["chunk_type"] == "procedure":
            packet.ordered_steps.extend(json.loads(row["steps_json"] or "[]"))
        else:
            packet.answer_facts.append(text)
        packet.warnings.extend(json.loads(row["warnings_json"] or "[]"))
        packet.exact_labels.extend(json.loads(row["exact_labels_json"] or "[]"))
        packet.citations.extend(json.loads(row["citations_json"] or "[]"))
        if row["image_ids_json"] != "[]":
            packet.visual_facts.append(text)
        if sum(len(x) for x in packet.answer_facts + packet.ordered_steps + packet.visual_facts) >= max_chars:
            break
    packet.citations = list(dict.fromkeys(packet.citations))[:8]
    packet.exact_labels = list(dict.fromkeys(packet.exact_labels))[:24]
    packet.confidence = 0.0 if not rows else round(min(0.99, 0.55 + 0.08 * len(rows)), 3)
    packet.needs_clarification = not bool(rows)
    return packet.to_dict()
