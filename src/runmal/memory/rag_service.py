"""Per-character RAG store foundation (RAG-01).

Design D1/D5 of the Per-character RAG campaign: one SQLite file
per character at ``<data-dir>/rag/<character_id>.db`` — isolation
is physical first (a query opens only that character's file),
logical second (every document/chunk row carries ``character_id``
denormalised and asserted equal to the file's owner on ingest).

RAG-01 scope is FTS only: ``rag_documents`` / ``rag_chunks`` /
one FTS5 table ``rag_fts`` over chunk text, chunking reusing
``ingestion.chunk_text`` at 120 words / 20 overlap (recorded on
every document row), plus the ``rag_stores`` registry in the main
DB (migration m0044). Vector spaces arrive in RAG-02 inside this
same service and these same files.

Data-dir resolution follows the house convention used across the
engine: an explicit base-path parameter (tests, proof scripts),
defaulting to ``Path(os.environ.get("RUNMAL_DATA_DIR",
".runmal-data"))``. The main DB is ``<base>/runmal.db``.

Nothing here ever deletes a RAG file. ``park_store`` renames a
store to ``<character_id>.db.parked`` and marks its registry row
parked; destruction is the owner's word only.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from runmal.memory.ingestion import chunk_text

SCHEMA_VERSION = 1
CHUNK_SIZE = 120
CHUNK_OVERLAP = 20

_SAFE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
_TOKEN = re.compile(r"[A-Za-z0-9_]+")


def _utcnow_iso() -> str:
    return datetime.now(UTC).isoformat()


def _validate_character_id(character_id: str) -> str:
    if not character_id or character_id in (".", "..") or not _SAFE_ID.match(character_id):
        raise ValueError(f"unsafe character_id for a RAG store filename: {character_id!r}")
    if ".." in character_id:
        raise ValueError(f"unsafe character_id for a RAG store filename: {character_id!r}")
    return character_id


@dataclass(frozen=True)
class RagHit:
    chunk_id: str
    document_id: str
    chunk_index: int
    text: str
    character_id: str
    title: str
    score: float

    def to_dict(self) -> dict:
        return {
            "chunk_id": self.chunk_id,
            "document_id": self.document_id,
            "chunk_index": self.chunk_index,
            "text": self.text,
            "character_id": self.character_id,
            "title": self.title,
            "score": self.score,
        }


@dataclass(frozen=True)
class IngestedRagDocument:
    document_id: str
    character_id: str
    chunk_ids: tuple[str, ...] = field(default_factory=tuple)
    chunk_size: int = CHUNK_SIZE
    chunk_overlap: int = CHUNK_OVERLAP

    def to_dict(self) -> dict:
        return {
            "document_id": self.document_id,
            "character_id": self.character_id,
            "chunk_ids": list(self.chunk_ids),
            "chunk_size": self.chunk_size,
            "chunk_overlap": self.chunk_overlap,
        }


_PER_CHARACTER_SCHEMA = """
CREATE TABLE IF NOT EXISTS rag_store_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS rag_documents (
    id TEXT PRIMARY KEY,
    character_id TEXT NOT NULL,
    source_kind TEXT NOT NULL DEFAULT '',
    source_id TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL DEFAULT '',
    ingested_at TEXT NOT NULL,
    extractor_json TEXT NOT NULL DEFAULT '{}',
    chunk_size INTEGER NOT NULL DEFAULT 120,
    chunk_overlap INTEGER NOT NULL DEFAULT 20
);
CREATE TABLE IF NOT EXISTS rag_chunks (
    id TEXT PRIMARY KEY,
    document_id TEXT NOT NULL REFERENCES rag_documents(id),
    chunk_index INTEGER NOT NULL,
    text TEXT NOT NULL,
    character_id TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE VIRTUAL TABLE IF NOT EXISTS rag_fts USING fts5(
    text, chunk_id UNINDEXED, document_id UNINDEXED, character_id UNINDEXED
);
"""

_REGISTRY_SCHEMA = """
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


class RagService:
    """FTS-only per-character RAG store service (RAG-01 skeleton)."""

    def __init__(
        self, base_path: str | Path | None = None, *, main_db_path: str | Path | None = None
    ):
        self.base_path = (
            Path(base_path)
            if base_path is not None
            else Path(os.environ.get("RUNMAL_DATA_DIR", ".runmal-data"))
        )
        self.main_db_path = (
            Path(main_db_path) if main_db_path is not None else self.base_path / "runmal.db"
        )

    # -- paths -----------------------------------------------------
    def rag_dir(self) -> Path:
        return self.base_path / "rag"

    def store_path(self, character_id: str) -> Path:
        _validate_character_id(character_id)
        return self.rag_dir() / f"{character_id}.db"

    def parked_path(self, character_id: str) -> Path:
        _validate_character_id(character_id)
        return self.rag_dir() / f"{character_id}.db.parked"

    # -- per-character file ----------------------------------------
    def _open_store(self, character_id: str, *, create: bool = True) -> sqlite3.Connection:
        path = self.store_path(character_id)
        if not create and not path.exists():
            raise FileNotFoundError(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(path)
        try:
            conn.executescript(_PER_CHARACTER_SCHEMA)
            row = conn.execute(
                "SELECT value FROM rag_store_meta WHERE key='character_id'"
            ).fetchone()
            if row is None:
                conn.execute(
                    "INSERT INTO rag_store_meta(key, value) VALUES('character_id', ?)",
                    (character_id,),
                )
                conn.execute(
                    "INSERT OR REPLACE INTO rag_store_meta(key, value) VALUES('schema_version', ?)",
                    (str(SCHEMA_VERSION),),
                )
                conn.execute(
                    "INSERT OR REPLACE INTO rag_store_meta(key, value) VALUES('created_at', ?)",
                    (_utcnow_iso(),),
                )
                conn.commit()
            elif row[0] != character_id:
                raise ValueError(
                    f"RAG store owner mismatch: file at {path} belongs to "
                    f"{row[0]!r}, not {character_id!r}"
                )
            return conn
        except Exception:
            conn.close()
            raise

    def _file_owner(self, character_id: str) -> str | None:
        path = self.store_path(character_id)
        if not path.exists():
            return None
        conn = sqlite3.connect(path)
        try:
            try:
                row = conn.execute(
                    "SELECT value FROM rag_store_meta WHERE key='character_id'"
                ).fetchone()
            except sqlite3.Error:
                return None
            return row[0] if row else None
        finally:
            conn.close()

    # -- registry (main DB) -----------------------------------------
    def _registry_connect(self) -> sqlite3.Connection:
        self.main_db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.main_db_path)
        conn.executescript(_REGISTRY_SCHEMA)
        return conn

    def _register_store(self, character_id: str) -> None:
        path = self.store_path(character_id)
        conn = self._registry_connect()
        try:
            conn.execute(
                "INSERT INTO rag_stores(character_id, path, created_at, schema_version, status) "
                "VALUES(?, ?, ?, ?, 'active') ON CONFLICT(character_id) DO NOTHING",
                (character_id, str(path), _utcnow_iso(), SCHEMA_VERSION),
            )
            conn.commit()
        finally:
            conn.close()

    def _sync_registry_counts(self, character_id: str) -> None:
        path = self.store_path(character_id)
        if not path.exists():
            return
        conn = sqlite3.connect(path)
        try:
            docs = conn.execute("SELECT COUNT(*) FROM rag_documents").fetchone()[0]
            chunks = conn.execute("SELECT COUNT(*) FROM rag_chunks").fetchone()[0]
        finally:
            conn.close()
        counts = json.dumps({"documents": docs, "chunks": chunks})
        reg = self._registry_connect()
        try:
            reg.execute(
                "UPDATE rag_stores SET document_count=?, chunk_count=?, "
                "space_counts_json=? WHERE character_id=?",
                (docs, chunks, counts, character_id),
            )
            reg.commit()
        finally:
            reg.close()

    def get_registry_row(self, character_id: str) -> dict | None:
        if not self.main_db_path.exists():
            return None
        conn = self._registry_connect()
        try:
            conn.row_factory = sqlite3.Row
            row = conn.execute(
                "SELECT * FROM rag_stores WHERE character_id=?", (character_id,)
            ).fetchone()
            return dict(row) if row else None
        finally:
            conn.close()

    def list_registry(self) -> list[dict]:
        if not self.main_db_path.exists():
            return []
        conn = self._registry_connect()
        try:
            conn.row_factory = sqlite3.Row
            return [dict(r) for r in conn.execute("SELECT * FROM rag_stores ORDER BY character_id")]
        finally:
            conn.close()

    # -- public API --------------------------------------------------
    def ensure_store(self, character_id: str) -> Path:
        """Create (or open) the character's store file + registry row."""
        _validate_character_id(character_id)
        conn = self._open_store(character_id, create=True)
        conn.close()
        self._register_store(character_id)
        self._sync_registry_counts(character_id)
        return self.store_path(character_id)

    def ingest(
        self,
        character_id: str,
        text: str,
        source_kind: str = "",
        source_id: str = "",
        title: str = "",
        *,
        extractor: dict | None = None,
        chunk_size: int = CHUNK_SIZE,
        chunk_overlap: int = CHUNK_OVERLAP,
        claimed_character_id: str | None = None,
    ) -> IngestedRagDocument:
        """Ingest one document: document + chunks + FTS in one transaction.

        Owner assertion: the character every chunk is stamped with
        must equal the owner of the file being written — a claimed /
        denormalised character id that differs raises, as does a
        file whose recorded owner differs (a hand-merged file).
        """
        _validate_character_id(character_id)
        owner_for_chunks = (
            claimed_character_id if claimed_character_id is not None else character_id
        )
        if owner_for_chunks != character_id:
            raise ValueError(
                f"RAG owner assertion failed: chunks for {owner_for_chunks!r} "
                f"cannot be written to {character_id!r}'s store"
            )
        pieces = chunk_text(text, size=chunk_size, overlap=chunk_overlap)
        document_id = uuid.uuid4().hex
        extractor_payload = (
            dict(extractor)
            if extractor is not None
            else {
                "kind": source_kind or "rag_ingest",
                "source_kind": source_kind,
                "source_id": source_id,
            }
        )
        now = _utcnow_iso()
        conn = self._open_store(character_id, create=True)
        try:
            with conn:
                conn.execute(
                    "INSERT INTO rag_documents(id, character_id, source_kind, "
                    "source_id, title, ingested_at, extractor_json, chunk_size, "
                    "chunk_overlap) VALUES(?,?,?,?,?,?,?,?,?)",
                    (
                        document_id,
                        character_id,
                        source_kind,
                        source_id,
                        title,
                        now,
                        json.dumps(extractor_payload),
                        chunk_size,
                        chunk_overlap,
                    ),
                )
                chunk_ids: list[str] = []
                for index, piece in enumerate(pieces):
                    chunk_id = uuid.uuid4().hex
                    chunk_character_id = character_id
                    if chunk_character_id != character_id:  # pragma: no cover - guarded above
                        raise ValueError("RAG owner assertion failed on chunk write")
                    conn.execute(
                        "INSERT INTO rag_chunks(id, document_id, chunk_index, text, "
                        "character_id, created_at) VALUES(?,?,?,?,?,?)",
                        (chunk_id, document_id, index, piece, chunk_character_id, now),
                    )
                    conn.execute(
                        "INSERT INTO rag_fts(text, chunk_id, document_id, character_id) "
                        "VALUES(?,?,?,?)",
                        (piece, chunk_id, document_id, chunk_character_id),
                    )
                    chunk_ids.append(chunk_id)
        finally:
            conn.close()
        self._register_store(character_id)
        self._sync_registry_counts(character_id)
        return IngestedRagDocument(
            document_id=document_id,
            character_id=character_id,
            chunk_ids=tuple(chunk_ids),
            chunk_size=chunk_size,
            chunk_overlap=chunk_overlap,
        )

    def search_fts(self, character_id: str, query: str, limit: int = 10) -> list[RagHit]:
        """FTS5 MATCH + bm25 over this character's own file only."""
        _validate_character_id(character_id)
        path = self.store_path(character_id)
        if not path.exists():
            return []
        owner = self._file_owner(character_id)
        if owner is not None and owner != character_id:
            raise ValueError(
                f"RAG store owner mismatch: file at {path} belongs to "
                f"{owner!r}, not {character_id!r}"
            )
        tokens = _TOKEN.findall(query or "")
        if not tokens or limit < 1:
            return []
        fts_query = " OR ".join(f'"{t}"' for t in tokens)
        conn = sqlite3.connect(path)
        try:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                "SELECT f.chunk_id AS chunk_id, f.document_id AS document_id, f.text AS text, "
                "f.character_id AS character_id, c.chunk_index AS chunk_index, "
                "COALESCE(d.title, '') AS title, bm25(rag_fts) AS score "
                "FROM rag_fts f LEFT JOIN rag_chunks c ON c.id = f.chunk_id "
                "LEFT JOIN rag_documents d ON d.id = f.document_id "
                "WHERE rag_fts MATCH ? ORDER BY score LIMIT ?",
                (fts_query, limit),
            ).fetchall()
            return [
                RagHit(
                    chunk_id=r["chunk_id"],
                    document_id=r["document_id"],
                    chunk_index=r["chunk_index"] or 0,
                    text=r["text"],
                    character_id=r["character_id"],
                    title=r["title"],
                    score=float(r["score"]),
                )
                for r in rows
            ]
        finally:
            conn.close()

    def list_documents(self, character_id: str) -> list[dict]:
        _validate_character_id(character_id)
        path = self.store_path(character_id)
        if not path.exists():
            return []
        conn = sqlite3.connect(path)
        try:
            conn.row_factory = sqlite3.Row
            return [
                dict(r)
                for r in conn.execute("SELECT * FROM rag_documents ORDER BY ingested_at, id")
            ]
        finally:
            conn.close()

    def park_store(self, character_id: str) -> bool:
        """Park the character's store: rename to .db.parked, mark registry.

        Never deletes anything. Returns True when a file was parked.
        """
        _validate_character_id(character_id)
        path = self.store_path(character_id)
        parked = self.parked_path(character_id)
        parked_file = False
        if path.exists():
            if parked.exists():
                # Never overwrite / delete an earlier parked file.
                parked = (
                    self.rag_dir()
                    / f"{character_id}.db.parked-{_utcnow_iso().replace(':', '').replace('+', 'Z')}"
                )
            path.rename(parked)
            parked_file = True
        if self.main_db_path.exists() or parked_file:
            conn = self._registry_connect()
            try:
                row = conn.execute(
                    "SELECT character_id FROM rag_stores WHERE character_id=?", (character_id,)
                ).fetchone()
                if row is None and parked_file:
                    conn.execute(
                        "INSERT INTO rag_stores(character_id, path, created_at, "
                        "schema_version, status) VALUES(?,?,?,?, 'parked')",
                        (character_id, str(parked), _utcnow_iso(), SCHEMA_VERSION),
                    )
                elif row is not None:
                    conn.execute(
                        "UPDATE rag_stores SET status='parked', path=? WHERE character_id=?",
                        (str(parked if parked_file else path), character_id),
                    )
                conn.commit()
            finally:
                conn.close()
        return parked_file


# Module-level convenience wrappers (one service per call).
def ingest(
    character_id: str,
    text: str,
    source_kind: str = "",
    source_id: str = "",
    title: str = "",
    *,
    base_path: str | Path | None = None,
    **kwargs,
) -> IngestedRagDocument:
    return RagService(base_path).ingest(character_id, text, source_kind, source_id, title, **kwargs)


def search_fts(
    character_id: str, query: str, limit: int = 10, *, base_path: str | Path | None = None
) -> list[RagHit]:
    return RagService(base_path).search_fts(character_id, query, limit)


def park_store(character_id: str, *, base_path: str | Path | None = None) -> bool:
    return RagService(base_path).park_store(character_id)
