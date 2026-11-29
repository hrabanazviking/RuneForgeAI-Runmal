"""Per-character RAG store foundation (RAG-01) + multi-space vector indexing (RAG-02).

Design D1/D5: one SQLite file per character at ``<data-dir>/rag/<character_id>.db``.
RAG-01: rag_documents / rag_chunks / rag_fts, 120/20 chunking, rag_stores registry (m0044).
RAG-02 (D2): ingest ALSO indexes every chunk into vector spaces inside the SAME
per-character file via SqliteVecVectorStore - one vec0 space per provenance
(provider+model+dims+version, INV-019; spaces never mix):
- Vector A: profile-resolved embedding backend of the character's owner (owner from
  the characters table of the main DB; active profile from the S311
  embedding_activation row; backend built by build_embedding_backend - profile
  config carries the base URL exactly as the backend takes it; no hardcoded
  addresses). No profile / unavailable / unreachable -> Vector A SKIPPED for that
  ingest, skip recorded on the result; ingest never crashes (D2 degradation).
- Vector B: in-tree local provider (lorebooks.vector_match.LocalEmbeddingBackend,
  provider local, model hash-ngram-1), in-process, always available.
Chunk text in rag_chunks is the source of truth; vectors are per-space inserts keyed
by chunk id, replace-on-reingest per S401 (same source_kind+source_id replaces its
chunks/vectors, never duplicates). Registry space_counts_json is rewritten after
ingest with TRUE per-space counts read back from the store.
Nothing here ever deletes a RAG file; park_store renames to .db.parked only.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import sqlite3
import threading
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from runmal.backends.embeddings import EmbeddingProvenance
from runmal.memory.ingestion import chunk_text
from runmal.memory.vectorstore import SqliteVecVectorStore, space_key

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


def _run_coro(coro_factory):
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro_factory())
    box: dict = {}

    def _target() -> None:
        try:
            box["value"] = asyncio.run(coro_factory())
        except BaseException as exc:
            box["error"] = exc

    thread = threading.Thread(target=_target, daemon=True)
    thread.start()
    thread.join()
    if "error" in box:
        raise box["error"]
    return box.get("value")


def _parse_space_key(key: str) -> EmbeddingProvenance:
    provider, model, dims, version = key.split("|")
    return EmbeddingProvenance(provider=provider, model=model, dims=int(dims), version=version)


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
        return {"chunk_id": self.chunk_id, "document_id": self.document_id, "chunk_index": self.chunk_index, "text": self.text, "character_id": self.character_id, "title": self.title, "score": self.score}


@dataclass(frozen=True)
class RagVectorHit:
    chunk_id: str
    document_id: str
    chunk_index: int
    text: str
    character_id: str
    title: str
    score: float
    space: str

    def to_dict(self) -> dict:
        return {"chunk_id": self.chunk_id, "document_id": self.document_id, "chunk_index": self.chunk_index, "text": self.text, "character_id": self.character_id, "title": self.title, "score": self.score, "space": self.space}


@dataclass(frozen=True)
class IngestedRagDocument:
    document_id: str
    character_id: str
    chunk_ids: tuple[str, ...] = field(default_factory=tuple)
    chunk_size: int = CHUNK_SIZE
    chunk_overlap: int = CHUNK_OVERLAP
    space_counts: dict = field(default_factory=dict)
    not_indexed: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict:
        return {"document_id": self.document_id, "character_id": self.character_id, "chunk_ids": list(self.chunk_ids), "chunk_size": self.chunk_size, "chunk_overlap": self.chunk_overlap, "space_counts": dict(self.space_counts), "not_indexed": list(self.not_indexed)}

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
    """Per-character RAG store service (RAG-01 FTS + RAG-02 vectors).

    ``embedding_backend`` is an optional injected Vector A backend (tests,
    proof scripts). When None, Vector A is resolved per ingest from the
    character owner's active embedding activation via build_embedding_backend.
    """

    def __init__(self, base_path=None, *, main_db_path=None, embedding_backend=None):
        self.base_path = Path(base_path) if base_path is not None else Path(os.environ.get("RUNMAL_DATA_DIR", ".runmal-data"))
        self.main_db_path = Path(main_db_path) if main_db_path is not None else self.base_path / "runmal.db"
        self._injected_backend = embedding_backend

    def rag_dir(self) -> Path:
        return self.base_path / "rag"

    def store_path(self, character_id: str) -> Path:
        _validate_character_id(character_id)
        return self.rag_dir() / f"{character_id}.db"

    def parked_path(self, character_id: str) -> Path:
        _validate_character_id(character_id)
        return self.rag_dir() / f"{character_id}.db.parked"

    def _open_store(self, character_id: str, *, create: bool = True) -> sqlite3.Connection:
        path = self.store_path(character_id)
        if not create and not path.exists():
            raise FileNotFoundError(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(path)
        try:
            conn.executescript(_PER_CHARACTER_SCHEMA)
            row = conn.execute("SELECT value FROM rag_store_meta WHERE key='character_id'").fetchone()
            if row is None:
                conn.execute("INSERT INTO rag_store_meta(key, value) VALUES('character_id', ?)", (character_id,))
                conn.execute("INSERT OR REPLACE INTO rag_store_meta(key, value) VALUES('schema_version', ?)", (str(SCHEMA_VERSION),))
                conn.execute("INSERT OR REPLACE INTO rag_store_meta(key, value) VALUES('created_at', ?)", (_utcnow_iso(),))
                conn.commit()
            elif row[0] != character_id:
                raise ValueError(f"RAG store owner mismatch: file at {path} belongs to {row[0]!r}, not {character_id!r}")
            return conn
        except Exception:
            conn.close()
            raise

    def _file_owner(self, character_id: str):
        path = self.store_path(character_id)
        if not path.exists():
            return None
        conn = sqlite3.connect(path)
        try:
            try:
                row = conn.execute("SELECT value FROM rag_store_meta WHERE key='character_id'").fetchone()
            except sqlite3.Error:
                return None
            return row[0] if row else None
        finally:
            conn.close()

    def _registry_connect(self) -> sqlite3.Connection:
        self.main_db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.main_db_path)
        conn.executescript(_REGISTRY_SCHEMA)
        return conn

    def _register_store(self, character_id: str) -> None:
        path = self.store_path(character_id)
        conn = self._registry_connect()
        try:
            conn.execute("INSERT INTO rag_stores(character_id, path, created_at, schema_version, status) VALUES(?, ?, ?, ?, 'active') ON CONFLICT(character_id) DO NOTHING", (character_id, str(path), _utcnow_iso(), SCHEMA_VERSION))
            conn.commit()
        finally:
            conn.close()

    def _read_space_counts(self, character_id: str) -> dict:
        path = self.store_path(character_id)
        if not path.exists():
            return {}
        conn = sqlite3.connect(path)
        try:
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if "vec_spaces" not in tables or "vec_ids" not in tables:
                return {}
            rows = conn.execute("SELECT s.space_key, COUNT(v.doc_id) FROM vec_spaces s LEFT JOIN vec_ids v ON v.tbl = s.tbl GROUP BY s.space_key").fetchall()
            return {key: int(count) for key, count in rows}
        except sqlite3.Error:
            return {}
        finally:
            conn.close()

    def _sync_registry_counts(self, character_id: str) -> dict:
        path = self.store_path(character_id)
        if not path.exists():
            return {}
        conn = sqlite3.connect(path)
        try:
            docs = conn.execute("SELECT COUNT(*) FROM rag_documents").fetchone()[0]
            chunks = conn.execute("SELECT COUNT(*) FROM rag_chunks").fetchone()[0]
        finally:
            conn.close()
        spaces = self._read_space_counts(character_id)
        counts = json.dumps({"documents": docs, "chunks": chunks, "spaces": spaces})
        reg = self._registry_connect()
        try:
            reg.execute("UPDATE rag_stores SET document_count=?, chunk_count=?, space_counts_json=? WHERE character_id=?", (docs, chunks, counts, character_id))
            reg.commit()
        finally:
            reg.close()
        return spaces

    def get_registry_row(self, character_id: str):
        if not self.main_db_path.exists():
            return None
        conn = self._registry_connect()
        try:
            conn.row_factory = sqlite3.Row
            row = conn.execute("SELECT * FROM rag_stores WHERE character_id=?", (character_id,)).fetchone()
            return dict(row) if row else None
        finally:
            conn.close()

    def list_registry(self) -> list:
        if not self.main_db_path.exists():
            return []
        conn = self._registry_connect()
        try:
            conn.row_factory = sqlite3.Row
            return [dict(r) for r in conn.execute("SELECT * FROM rag_stores ORDER BY character_id")]
        finally:
            conn.close()

    # -- Vector A resolution (profile machinery) --------------------
    def _character_owner_id(self, character_id: str):
        if not self.main_db_path.exists():
            return None
        conn = sqlite3.connect(self.main_db_path)
        try:
            try:
                row = conn.execute("SELECT user_id FROM characters WHERE id=?", (character_id,)).fetchone()
            except sqlite3.Error:
                return None
            return row[0] if row else None
        finally:
            conn.close()

    async def _embed_with_profile_backend(self, owner_id: str, texts: list):
        from runmal.backends.embedding_profiles import get_activation
        from runmal.backends.embeddings import UnavailableEmbeddingBackend
        from runmal.backends.profiles import build_embedding_backend, get_profile
        from runmal.db.base import create_db_engine, create_session_factory

        engine = create_db_engine(self.main_db_path)
        try:
            factory = create_session_factory(engine)
            async with factory() as session:
                activation = await get_activation(session, owner_id)
                if activation is None or not activation.profile_id:
                    return None, "no_active_embedding_profile"
                profile = await get_profile(session, owner_id, activation.profile_id)
                if profile is None:
                    return None, "active_embedding_profile_missing"
                if not profile.embedding_backend:
                    return None, "no_embedding_profile_configured"
                backend = await build_embedding_backend(session, profile)
                if isinstance(backend, UnavailableEmbeddingBackend):
                    return None, "embedding_backend_unavailable"
                result = await backend.embed(texts)
                return result, ""
        finally:
            await engine.dispose()

    def _embed_vector_a(self, character_id: str, texts: list):
        """Returns (EmbeddingResult | None, skip_reason). NEVER raises for an unavailable backend."""
        if not texts:
            return None, "no_chunks"
        try:
            if self._injected_backend is not None:
                result = _run_coro(lambda: self._injected_backend.embed(texts))
                return result, ""
            owner_id = self._character_owner_id(character_id)
            if owner_id is None:
                return None, "no_embedding_profile"
            result, reason = _run_coro(lambda: self._embed_with_profile_backend(owner_id, texts))
            return result, reason
        except Exception as exc:
            return None, f"embedding_backend_error:{type(exc).__name__}"

    # -- vector indexing ---------------------------------------------
    def _open_vector_store(self, character_id: str) -> SqliteVecVectorStore:
        return SqliteVecVectorStore(self.store_path(character_id))

    def _index_vectors(self, character_id: str, chunk_ids: list, pieces: list):
        notes: list = []
        if not chunk_ids:
            return self._read_space_counts(character_id), tuple(notes)
        store = self._open_vector_store(character_id)
        try:
            from runmal.lorebooks.vector_match import LocalEmbeddingBackend

            local = LocalEmbeddingBackend()
            result_b = local.embed_sync(pieces)
            for chunk_id, vector in zip(chunk_ids, result_b.vectors, strict=True):
                store.insert(result_b.provenance, chunk_id, vector)
            result_a, reason = self._embed_vector_a(character_id, pieces)
            if result_a is None:
                notes.append(f"vector_a:{reason}")
            else:
                for chunk_id, vector in zip(chunk_ids, result_a.vectors, strict=True):
                    store.insert(result_a.provenance, chunk_id, vector)
        finally:
            store.close()
        return self._read_space_counts(character_id), tuple(notes)

    def _delete_chunk_vectors(self, character_id: str, chunk_ids: list) -> None:
        if not chunk_ids:
            return
        counts = self._read_space_counts(character_id)
        if not counts:
            return
        store = self._open_vector_store(character_id)
        try:
            for key in counts:
                provenance = _parse_space_key(key)
                for chunk_id in chunk_ids:
                    store.delete(provenance, chunk_id)
        finally:
            store.close()

    # -- public API --------------------------------------------------
    def ensure_store(self, character_id: str) -> Path:
        _validate_character_id(character_id)
        conn = self._open_store(character_id, create=True)
        conn.close()
        self._register_store(character_id)
        self._sync_registry_counts(character_id)
        return self.store_path(character_id)

    def ingest(self, character_id: str, text: str, source_kind: str = "", source_id: str = "", title: str = "", *, extractor=None, chunk_size: int = CHUNK_SIZE, chunk_overlap: int = CHUNK_OVERLAP, claimed_character_id=None) -> IngestedRagDocument:
        _validate_character_id(character_id)
        owner_for_chunks = claimed_character_id if claimed_character_id is not None else character_id
        if owner_for_chunks != character_id:
            raise ValueError(f"RAG owner assertion failed: chunks for {owner_for_chunks!r} cannot be written to {character_id!r}'s store")
        pieces = chunk_text(text, size=chunk_size, overlap=chunk_overlap)
        document_id = uuid.uuid4().hex
        extractor_payload = dict(extractor) if extractor is not None else {"kind": source_kind or "rag_ingest", "source_kind": source_kind, "source_id": source_id}
        now = _utcnow_iso()
        replaced_chunk_ids: list = []
        conn = self._open_store(character_id, create=True)
        try:
            with conn:
                if source_id:
                    old_docs = conn.execute("SELECT id FROM rag_documents WHERE source_kind=? AND source_id=?", (source_kind, source_id)).fetchall()
                    for (old_id,) in old_docs:
                        replaced_chunk_ids.extend(r[0] for r in conn.execute("SELECT id FROM rag_chunks WHERE document_id=?", (old_id,)))
                        conn.execute("DELETE FROM rag_fts WHERE document_id=?", (old_id,))
                        conn.execute("DELETE FROM rag_chunks WHERE document_id=?", (old_id,))
                        conn.execute("DELETE FROM rag_documents WHERE id=?", (old_id,))
                conn.execute("INSERT INTO rag_documents(id, character_id, source_kind, source_id, title, ingested_at, extractor_json, chunk_size, chunk_overlap) VALUES(?,?,?,?,?,?,?,?,?)", (document_id, character_id, source_kind, source_id, title, now, json.dumps(extractor_payload), chunk_size, chunk_overlap))
                chunk_ids: list = []
                for index, piece in enumerate(pieces):
                    chunk_id = uuid.uuid4().hex
                    conn.execute("INSERT INTO rag_chunks(id, document_id, chunk_index, text, character_id, created_at) VALUES(?,?,?,?,?,?)", (chunk_id, document_id, index, piece, character_id, now))
                    conn.execute("INSERT INTO rag_fts(text, chunk_id, document_id, character_id) VALUES(?,?,?,?)", (piece, chunk_id, document_id, character_id))
                    chunk_ids.append(chunk_id)
        finally:
            conn.close()
        if replaced_chunk_ids:
            self._delete_chunk_vectors(character_id, replaced_chunk_ids)
        space_counts, not_indexed = self._index_vectors(character_id, chunk_ids, pieces)
        self._register_store(character_id)
        space_counts = self._sync_registry_counts(character_id)
        return IngestedRagDocument(document_id=document_id, character_id=character_id, chunk_ids=tuple(chunk_ids), chunk_size=chunk_size, chunk_overlap=chunk_overlap, space_counts=space_counts, not_indexed=not_indexed)

    def search_fts(self, character_id: str, query: str, limit: int = 10) -> list:
        _validate_character_id(character_id)
        path = self.store_path(character_id)
        if not path.exists():
            return []
        owner = self._file_owner(character_id)
        if owner is not None and owner != character_id:
            raise ValueError(f"RAG store owner mismatch: file at {path} belongs to {owner!r}, not {character_id!r}")
        tokens = _TOKEN.findall(query or "")
        if not tokens or limit < 1:
            return []
        fts_query = " OR ".join(f'"{t}"' for t in tokens)
        conn = sqlite3.connect(path)
        try:
            conn.row_factory = sqlite3.Row
            rows = conn.execute("SELECT f.chunk_id AS chunk_id, f.document_id AS document_id, f.text AS text, f.character_id AS character_id, c.chunk_index AS chunk_index, COALESCE(d.title, '') AS title, bm25(rag_fts) AS score FROM rag_fts f LEFT JOIN rag_chunks c ON c.id = f.chunk_id LEFT JOIN rag_documents d ON d.id = f.document_id WHERE rag_fts MATCH ? ORDER BY score LIMIT ?", (fts_query, limit)).fetchall()
            return [RagHit(chunk_id=r["chunk_id"], document_id=r["document_id"], chunk_index=r["chunk_index"] or 0, text=r["text"], character_id=r["character_id"], title=r["title"], score=float(r["score"])) for r in rows]
        finally:
            conn.close()

    def search_vector(self, character_id: str, query, *, provenance=None, space=None, limit: int = 10) -> list:
        """KNN over ONE provenance space in this character's file (thin; RRF is RAG-03)."""
        _validate_character_id(character_id)
        path = self.store_path(character_id)
        if not path.exists() or limit < 1:
            return []
        owner = self._file_owner(character_id)
        if owner is not None and owner != character_id:
            raise ValueError(f"RAG store owner mismatch: file at {path} belongs to {owner!r}, not {character_id!r}")
        if provenance is None and space is not None:
            provenance = _parse_space_key(space)
        if isinstance(query, str):
            if provenance is None:
                from runmal.lorebooks.vector_match import LocalEmbeddingBackend
                provenance = LocalEmbeddingBackend().provenance
            if provenance.provider == "local":
                from runmal.lorebooks.vector_match import LocalEmbeddingBackend
                vector = LocalEmbeddingBackend(dims=provenance.dims).embed_sync([query]).vectors[0]
            else:
                result, reason = self._embed_vector_a(character_id, [query])
                if result is None:
                    raise ValueError(f"cannot embed query for space {space_key(provenance)}: {reason}")
                if result.provenance.key() != provenance.key():
                    raise ValueError(f"resolved Vector A provenance {space_key(result.provenance)} does not match the requested space {space_key(provenance)}")
                vector = result.vectors[0]
        else:
            if provenance is None:
                raise ValueError("a vector query must name its space (provenance= or space=)")
            vector = tuple(float(x) for x in query)
        store = self._open_vector_store(character_id)
        try:
            raw_hits = store.search(provenance, vector, top_k=limit)
        finally:
            store.close()
        if not raw_hits:
            return []
        conn = sqlite3.connect(path)
        try:
            conn.row_factory = sqlite3.Row
            hits: list = []
            for chunk_id, score in raw_hits:
                row = conn.execute("SELECT c.document_id AS document_id, c.chunk_index AS chunk_index, c.text AS text, c.character_id AS character_id, COALESCE(d.title, '') AS title FROM rag_chunks c LEFT JOIN rag_documents d ON d.id = c.document_id WHERE c.id=?", (chunk_id,)).fetchone()
                if row is None:
                    continue
                hits.append(RagVectorHit(chunk_id=chunk_id, document_id=row["document_id"], chunk_index=row["chunk_index"] or 0, text=row["text"], character_id=row["character_id"], title=row["title"], score=float(score), space=space_key(provenance)))
            return hits
        finally:
            conn.close()

    def space_counts(self, character_id: str) -> dict:
        _validate_character_id(character_id)
        return self._read_space_counts(character_id)

    def list_documents(self, character_id: str) -> list:
        _validate_character_id(character_id)
        path = self.store_path(character_id)
        if not path.exists():
            return []
        conn = sqlite3.connect(path)
        try:
            conn.row_factory = sqlite3.Row
            return [dict(r) for r in conn.execute("SELECT * FROM rag_documents ORDER BY ingested_at, id")]
        finally:
            conn.close()

    def park_store(self, character_id: str) -> bool:
        _validate_character_id(character_id)
        path = self.store_path(character_id)
        parked = self.parked_path(character_id)
        parked_file = False
        if path.exists():
            if parked.exists():
                parked = self.rag_dir() / f"{character_id}.db.parked-{_utcnow_iso().replace(':', '').replace('+', 'Z')}"
            path.rename(parked)
            parked_file = True
        if self.main_db_path.exists() or parked_file:
            conn = self._registry_connect()
            try:
                row = conn.execute("SELECT character_id FROM rag_stores WHERE character_id=?", (character_id,)).fetchone()
                if row is None and parked_file:
                    conn.execute("INSERT INTO rag_stores(character_id, path, created_at, schema_version, status) VALUES(?,?,?,?, 'parked')", (character_id, str(parked), _utcnow_iso(), SCHEMA_VERSION))
                elif row is not None:
                    conn.execute("UPDATE rag_stores SET status='parked', path=? WHERE character_id=?", (str(parked if parked_file else path), character_id))
                conn.commit()
            finally:
                conn.close()
        return parked_file


def ingest(character_id: str, text: str, source_kind: str = "", source_id: str = "", title: str = "", *, base_path=None, **kwargs) -> IngestedRagDocument:
    return RagService(base_path).ingest(character_id, text, source_kind, source_id, title, **kwargs)


def search_fts(character_id: str, query: str, limit: int = 10, *, base_path=None) -> list:
    return RagService(base_path).search_fts(character_id, query, limit)


def park_store(character_id: str, *, base_path=None) -> bool:
    return RagService(base_path).park_store(character_id)
