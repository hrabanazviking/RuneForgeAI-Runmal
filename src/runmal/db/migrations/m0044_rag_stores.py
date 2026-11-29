"""0044 — per-character RAG store registry (RAG-01).

Design D1 (Per-character RAG campaign, 2026-11-28): one RAG
database file per character at ``<data-dir>/rag/<character_id>.db``.
The main DB keeps only a small registry cross-reference — one row
per character that has a RAG store — so the main ``runmal.db``
keeps today's ``memories`` semantics untouched.

Note: the campaign design named this migration "m0043", but that
number was taken by W-12 (m0043_default_chat_profile) after the
design was written, so this slice uses m0044.

``space_counts_json`` holds per-space chunk counts as JSON; in
RAG-01 (FTS only, no vector spaces yet) it carries the document /
chunk totals, and RAG-02 adds per-provenance-space counts beside
them. ``status`` is ``active`` or ``parked``: character deletion
parks a store (file renamed to ``.db.parked``), it never deletes
it — destruction is the owner's word only.
"""

from __future__ import annotations

import sqlite3

REVISION = "0044"
DESCRIPTION = "rag_stores registry (per-character RAG store foundation)"


def upgrade(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS rag_stores (
            character_id TEXT PRIMARY KEY,
            path TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            schema_version INTEGER NOT NULL DEFAULT 1,
            document_count INTEGER NOT NULL DEFAULT 0,
            chunk_count INTEGER NOT NULL DEFAULT 0,
            space_counts_json TEXT NOT NULL DEFAULT '{}',
            status TEXT NOT NULL DEFAULT 'active'
        );
        """
    )
