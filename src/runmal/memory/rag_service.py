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
RAG-03 (D2): rag_retrieve() fuses THREE signals computed inside the character's
own file only - Vector A KNN, Vector B KNN, FTS5 bm25 - by Reciprocal Rank
Fusion (RRF_K = 60, per-signal top-50). NOTE, plainly: this RRF law coexists
with the LEGACY weighted fusion in memory/retrieval.py (VECTOR_WEIGHT 0.65 /
FTS_WEIGHT 0.35 over memory scopes). The two fusion laws are DELIBERATE and
separate - the legacy hybrid keeps its banked contract for legacy scopes; the
RAG path is this new function beside it. Do not "unify" them.
Query-time degradation mirrors ingest-time: a signal that cannot run (e.g.
Vector A with no profile configured, or Ollama unreachable at query time)
drops out, is NAMED in the result's degraded list, and fusion continues on
the remaining signals - never a crash, never silently presented as full.
Pinned documents (rag_documents.pinned) get PINNED_RRF_BONUS added to their
fused score AFTER fusion; the boost is exposed on every boosted hit.
RAG-04: delete_document() removes ONE document - its row, its chunks, its
FTS rows and its vectors in EVERY space - in ONE transaction on the
character's file (the vec0 deletes join the same transaction; the
connection loads sqlite_vec for exactly that), then rewrites the registry
counts true. This is D6's tombstone mechanic arriving early because the
webface DELETE route needs it. vector_a_status() names the ACTIVE Vector A
provider in words for the RAG panel (W-06 EMBEDDING_NOTE discipline):
resolved from the character owner's embedding activation + profile exactly
as ingest resolves it, without embedding anything.
RAG-06 (D6 endless mechanics): backfill_space() embeds every chunk of a
character into a (possibly new) space under a rag_reembedding_jobs ledger
row IN the character's own file - chunk-id cursor persisted per batch,
resumable after a kill, replace semantics per chunk (idempotent).
delete_document's tombstone is proven against every signal (FTS,
Vector A KNN, Vector B KNN, fused rag_retrieve) by test_rag06_endless.
SPD-05 (two-stage vector retrieval): build_quantized_index() builds a
derived quantized companion index per space inside the same character
file (bit or int8 vec0 table + vec_quantized registry, float tables
remain the source of truth, INV-019 holds - it is an index OF a space,
not a new space). The build mirrors the backfill discipline (rowid
cursor in the registry, committed per batch, idempotent, resumable);
until a space's build is COMPLETE, search_vector serves that space on
the exact path unchanged. When complete, search_vector runs stage 1
quantized KNN at the registry oversample, then rescores the candidates
exactly against the float vectors in one batched fetch + one numpy
matvec, returning the same RagVectorHit shape and ordering semantics.
Ingest/delete keep COMPLETE indexes in step inside the vector store's
own insert/delete (a maintenance failure marks the index dirty and
queries fall back to exact); delete_document's raw-SQL tombstone
removes quantized rows in the same transaction. vacuum_store() is the ONLY VACUUM road and is explicit maintenance -
never called from ingest/retrieve/chat paths. No constant anywhere in
the RAG path caps how many documents or chunks a store may hold: the
only limits are retrieval knobs (SIGNAL_LIMIT per signal, the fused
result limit) which bound one query's work, never the store's size.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import sqlite3
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from runmal.backends.embeddings import EmbeddingProvenance
from runmal.memory.ingestion import chunk_text
from runmal.memory.vectorstore import (
    READ_CACHE_SIZE,
    READ_MMAP_SIZE,
    SqliteVecVectorStore,
    space_key,
    tune_read_connection,
)

SCHEMA_VERSION = 1
CHUNK_SIZE = 120
CHUNK_OVERLAP = 20

# RAG-03 fusion constants (D2). RRF_K is the reciprocal-rank-fusion constant:
# score(d) = sum over signals of 1 / (RRF_K + rank_signal(d)), ranks 1-based
# per signal over that signal's own list. SIGNAL_LIMIT caps each signal's
# list before fusion. PINNED_RRF_BONUS is the fixed post-fusion bonus for
# chunks of pinned documents: exactly the RRF value of a rank-1 placement in
# one signal (1 / (60 + 1)) - a pinned chunk is lifted as if one more signal
# had ranked it first, no more and no less, so the boost is strong enough to
# surface pinned memory yet cannot bury a chunk every signal ranked top.
RRF_K = 60
SIGNAL_LIMIT = 50
PINNED_RRF_BONUS = 1.0 / (RRF_K + 1)

# SPD-01 read-path connection tuning (research §3): connections that
# READ a per-character store file get mmap (READ_MMAP_SIZE = 1 << 31,
# clamped by SQLite to its own maximum), a 256 MB page cache
# (READ_CACHE_SIZE = -262144) and temp_store=MEMORY via
# _tune_read_connection. The constants and the applicator live in
# vectorstore (this module imports vectorstore, never the reverse) and
# are imported above. Write paths and main-DB/registry connections keep
# their existing settings exactly: no journal_mode, synchronous or any
# other durability setting changes anywhere in this slice.
def _tune_read_connection(conn: sqlite3.Connection) -> sqlite3.Connection:
    return tune_read_connection(conn)

SIGNAL_VECTOR_A = "vector_a"
SIGNAL_VECTOR_B = "vector_b"
SIGNAL_FTS = "fts"
SIGNAL_ORDER = (SIGNAL_VECTOR_A, SIGNAL_VECTOR_B, SIGNAL_FTS)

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
class RagFusedHit:
    """One rag_retrieve() hit: fused RRF score plus its full trace.

    ``ranks`` maps every signal name to its 1-based rank for this chunk or
    None when that signal did not rank it; ``paths`` names the signals that
    DID rank it (cf. legacy RetrievalHit.paths in retrieval.py - the same
    modelling idea, a different fusion law). ``pinned`` / ``pinned_bonus``
    expose the post-fusion pinned boost when one was applied.
    """

    chunk_id: str
    document_id: str
    chunk_index: int
    text: str
    character_id: str
    title: str
    score: float
    ranks: dict = field(default_factory=dict)
    paths: tuple = ()
    pinned: bool = False
    pinned_bonus: float = 0.0

    def to_dict(self) -> dict:
        return {"chunk_id": self.chunk_id, "document_id": self.document_id, "chunk_index": self.chunk_index, "text": self.text, "character_id": self.character_id, "title": self.title, "score": self.score, "ranks": dict(self.ranks), "paths": list(self.paths), "pinned": self.pinned, "pinned_bonus": self.pinned_bonus}


@dataclass(frozen=True)
class RagRetrieveResult:
    """rag_retrieve() result: fused hits + the signals that did NOT run.

    ``degraded`` names every signal that did not run (in SIGNAL_ORDER), so a
    thinner-than-full fusion is always presented as what it is.
    """

    character_id: str
    query: str
    hits: tuple = ()
    degraded: tuple = ()

    def to_dict(self) -> dict:
        return {"character_id": self.character_id, "query": self.query, "hits": [h.to_dict() for h in self.hits], "degraded": list(self.degraded)}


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
    chunk_overlap INTEGER NOT NULL DEFAULT 20,
    pinned INTEGER NOT NULL DEFAULT 0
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

_JOBS_SCHEMA = """
CREATE TABLE IF NOT EXISTS rag_reembedding_jobs (
    id TEXT PRIMARY KEY,
    space_key TEXT NOT NULL,
    provider TEXT NOT NULL DEFAULT '',
    model TEXT NOT NULL DEFAULT '',
    dims INTEGER NOT NULL DEFAULT 0,
    version TEXT NOT NULL DEFAULT '',
    cursor TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'pending',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    total_count INTEGER NOT NULL DEFAULT 0,
    processed_count INTEGER NOT NULL DEFAULT 0
);
"""


@dataclass(frozen=True)
class RagBackfillJob:
    """One row of the per-character rag_reembedding_jobs ledger (RAG-06).

    Mirrors the S311 reembedding_jobs shape (id, space provenance,
    status, timestamps) at per-character-file granularity, plus the
    chunk-id cursor and total/processed counts D6 requires: the cursor
    is the LAST chunk id durably embedded into the job's space, so a
    killed run resumes strictly after it and never re-embeds (the
    store's replace semantics make even an overlap harmless).
    """

    id: str
    character_id: str
    space_key: str
    provider: str
    model: str
    dims: int
    version: str
    cursor: str
    status: str
    created_at: str
    updated_at: str
    total_count: int
    processed_count: int

    def to_dict(self) -> dict:
        return {"id": self.id, "character_id": self.character_id, "space_key": self.space_key, "provider": self.provider, "model": self.model, "dims": self.dims, "version": self.version, "cursor": self.cursor, "status": self.status, "created_at": self.created_at, "updated_at": self.updated_at, "total_count": self.total_count, "processed_count": self.processed_count}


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
        # SPD-02: per-instance cache of per-store space counts for the
        # retrieve path: store path string -> (st_mtime_ns, st_size,
        # counts). The counts only change when the store mutates; the
        # stat key catches any rewrite, and _sync_registry_counts drops
        # the entry explicitly after this instance's own mutations.
        # Plain dict, no locks: worst case under a race is one
        # duplicate recount.
        self._counts_cache: dict = {}
        # SPD-04: persistent per-service pool for parallel signal
        # execution in rag_retrieve (max_workers=3, one per signal).
        # Threads are created lazily by the executor on first submit,
        # so constructing a service stays cheap. Futures are per-call
        # state; the pool itself holds no mutable per-query state, so
        # concurrent rag_retrieve calls on one instance stay correct.
        self._signal_pool = ThreadPoolExecutor(max_workers=3, thread_name_prefix="rag-signal")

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
        _tune_read_connection(conn)
        try:
            conn.executescript(_PER_CHARACTER_SCHEMA)
            # RAG-03 defensive migration: stores created by RAG-01/02 have a
            # rag_documents table without the pinned column (CREATE TABLE IF
            # NOT EXISTS above does not alter an existing table).
            doc_cols = {r[1] for r in conn.execute("PRAGMA table_info(rag_documents)")}
            if doc_cols and "pinned" not in doc_cols:
                conn.execute("ALTER TABLE rag_documents ADD COLUMN pinned INTEGER NOT NULL DEFAULT 0")
                conn.commit()
            conn.executescript(_JOBS_SCHEMA)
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
        _tune_read_connection(conn)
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
        _tune_read_connection(conn)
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

    def _read_space_counts_cached(self, character_id: str) -> dict:
        """SPD-02: space counts for the rag_retrieve degradation gate.

        Returns the cached counts when the store file's (mtime_ns,
        size) still match the cached entry; otherwise recounts from
        disk and refreshes the entry. A missing store file yields {}
        and is not cached. Every other caller keeps using
        _read_space_counts (true counts from disk).
        """
        path = self.store_path(character_id)
        try:
            stat = os.stat(path)
        except OSError:
            return {}
        key = str(path)
        entry = self._counts_cache.get(key)
        if entry is not None and entry[0] == stat.st_mtime_ns and entry[1] == stat.st_size:
            return entry[2]
        counts = self._read_space_counts(character_id)
        self._counts_cache[key] = (stat.st_mtime_ns, stat.st_size, counts)
        return counts

    def _sync_registry_counts(self, character_id: str) -> dict:
        path = self.store_path(character_id)
        # SPD-02: invoked after mutations of this store - drop the
        # cached counts so the retrieve path recounts (the stat key
        # would catch the change too; this covers same-stat rewrites).
        self._counts_cache.pop(str(path), None)
        if not path.exists():
            return {}
        conn = sqlite3.connect(path)
        _tune_read_connection(conn)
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

    def ingest(self, character_id: str, text: str, source_kind: str = "", source_id: str = "", title: str = "", *, extractor=None, chunk_size: int = CHUNK_SIZE, chunk_overlap: int = CHUNK_OVERLAP, claimed_character_id=None, pinned: bool = False) -> IngestedRagDocument:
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
                conn.execute("INSERT INTO rag_documents(id, character_id, source_kind, source_id, title, ingested_at, extractor_json, chunk_size, chunk_overlap, pinned) VALUES(?,?,?,?,?,?,?,?,?,?)", (document_id, character_id, source_kind, source_id, title, now, json.dumps(extractor_payload), chunk_size, chunk_overlap, 1 if pinned else 0))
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
        conn = sqlite3.connect(path)
        _tune_read_connection(conn)
        try:
            conn.row_factory = sqlite3.Row
            kept = tokens
            # SPD-03 rarity filtering, SCALE-GATED: only on stores with
            # >= 1000 chunks. Below the gate the query is exactly the
            # bare-term OR of every token, as on large stores pre-filter.
            n_chunks = conn.execute("SELECT COUNT(*) FROM rag_chunks").fetchone()[0]
            if n_chunks >= 1000:
                kept = self._fts_rarity_filter(conn, tokens, n_chunks)
            fts_query = " OR ".join(kept)
            rows = conn.execute("SELECT f.chunk_id AS chunk_id, f.document_id AS document_id, rank AS score FROM rag_fts f WHERE rag_fts MATCH ? ORDER BY rank LIMIT ?", (fts_query, limit)).fetchall()
            if not rows:
                return []
            ids = [r["chunk_id"] for r in rows]
            placeholders = ",".join("?" for _ in ids)
            meta = {}
            for m in conn.execute(f"SELECT c.id, c.document_id, c.chunk_index, c.text, c.character_id, COALESCE(d.title, '') AS title FROM rag_chunks c LEFT JOIN rag_documents d ON d.id = c.document_id WHERE c.id IN ({placeholders})", ids).fetchall():
                meta[m["id"]] = m
            hits = []
            for r in rows:
                m = meta.get(r["chunk_id"])
                if m is None:
                    continue
                hits.append(RagHit(chunk_id=r["chunk_id"], document_id=r["document_id"], chunk_index=m["chunk_index"] or 0, text=m["text"], character_id=m["character_id"], title=m["title"], score=float(r["score"])))
            return hits
        finally:
            conn.close()

    @staticmethod
    def _fts_rarity_filter(conn, tokens, n_chunks):
        """Drop query terms whose fts5vocab document fraction > 0.5.

        Always keeps at least the 2 rarest terms, so the filtered query
        is never empty. Terms missing from the vocab count as doc=0
        (rarest, always kept). _TOKEN preserves case while the FTS5
        unicode61 tokenizer lowercases, so vocab lookups use lowercased
        copies; the MATCH terms keep their exact original strings.
        On any vocab error the unfiltered term list is returned.
        """
        terms = list(dict.fromkeys(tokens))
        try:
            conn.execute("CREATE VIRTUAL TABLE IF NOT EXISTS rag_fts_vocab USING fts5vocab('rag_fts', 'row')")
            lowered = list(dict.fromkeys(t.lower() for t in terms))
            placeholders = ",".join("?" for _ in lowered)
            doc_by_lower = {r[0]: r[1] for r in conn.execute(f"SELECT term, doc FROM rag_fts_vocab WHERE term IN ({placeholders})", lowered).fetchall()}
        except sqlite3.Error:
            return tokens
        doc_of = {t: doc_by_lower.get(t.lower(), 0) for t in terms}
        threshold = 0.5 * n_chunks
        kept = {t for t in terms if doc_of[t] <= threshold}
        if len(kept) < 2:
            for t in sorted(terms, key=lambda t: doc_of[t]):
                if len(kept) >= 2:
                    break
                kept.add(t)
        return [t for t in tokens if t in kept]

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
            # SPD-05: two-stage when this space's quantized index is
            # complete and in step; None means serve the exact path.
            raw_hits = store.search_two_stage(provenance, vector, top_k=limit)
            if raw_hits is None:
                raw_hits = store.search(provenance, vector, top_k=limit)
        finally:
            store.close()
        if not raw_hits:
            return []
        conn = sqlite3.connect(path)
        _tune_read_connection(conn)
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

    def rag_retrieve(self, character_id: str, query: str, limit: int = 8) -> RagRetrieveResult:
        """RAG-03: three-signal Reciprocal Rank Fusion over THIS character's file.

        Signals (each computed inside the character's own file only):
        Vector A KNN (query embedded via the same profile-resolved backend
        path as ingest; provenance-matched space), Vector B KNN (in-tree
        local provider), FTS5 bm25 over rag_fts. Each signal contributes
        its top-SIGNAL_LIMIT list; score(d) = sum of 1 / (RRF_K + rank)
        over the signals that ranked d. Pinned documents' chunks then get
        PINNED_RRF_BONUS added AFTER fusion. Ordering is deterministic:
        fused score descending, ties break by chunk id. ``limit`` applies
        after fusion + boost.

        Degradation (query-time, mirroring ingest-time): a signal that
        cannot run - Vector A unresolvable/unreachable, a vector space
        with no vectors in this file, an FTS query with no tokens - drops
        out and is NAMED in the result's degraded list; fusion continues
        on the rest and never crashes. This RRF law is separate from the
        legacy weighted fusion in retrieval.py (see module docstring).
        """
        _validate_character_id(character_id)
        path = self.store_path(character_id)
        if not path.exists() or limit < 1:
            return RagRetrieveResult(character_id=character_id, query=query, hits=(), degraded=SIGNAL_ORDER)
        owner = self._file_owner(character_id)
        if owner is not None and owner != character_id:
            raise ValueError(f"RAG store owner mismatch: file at {path} belongs to {owner!r}, not {character_id!r}")
        rank_maps: dict = {}
        info: dict = {}
        degraded: set = set()

        def _record(signal: str, hits: list) -> None:
            rmap: dict = {}
            for index, hit in enumerate(hits):
                rmap[hit.chunk_id] = index + 1
                info.setdefault(hit.chunk_id, hit)
            rank_maps[signal] = rmap

        counts = self._read_space_counts_cached(character_id)
        # SPD-04: the three signal searches run CONCURRENTLY on the
        # persistent per-service pool. The degradation gates below are
        # evaluated on the calling thread first, in the original order,
        # with the original conditions; only eligible signals are
        # submitted. Each signal function opens its own SQLite
        # connections inside its call (search_fts / search_vector /
        # SqliteVecVectorStore are constructed per call), so no
        # connection is ever shared across threads. Vector A's query
        # embedding (_embed_vector_a, via _run_coro) stays on the
        # calling thread exactly as before; the Vector A *search* takes
        # the precomputed vector, so no _run_coro runs on a worker.
        # Results are collected and _record-ed in SIGNAL_ORDER
        # (A, B, FTS) regardless of completion order, so rank_maps,
        # the info setdefault winner, RRF summation order and every
        # degraded outcome are byte-identical to the sequential path;
        # a signal exception degrades that signal exactly as before.
        jobs: dict = {}
        # Vector A: embed the query through the profile-resolved path.
        result_a, _reason = self._embed_vector_a(character_id, [query]) if query else (None, "empty_query")
        if result_a is None:
            degraded.add(SIGNAL_VECTOR_A)
        else:
            prov_a = result_a.provenance
            if counts.get(space_key(prov_a), 0) < 1:
                degraded.add(SIGNAL_VECTOR_A)
            else:
                jobs[SIGNAL_VECTOR_A] = self._signal_pool.submit(self.search_vector, character_id, result_a.vectors[0], provenance=prov_a, limit=SIGNAL_LIMIT)
        # Vector B: in-tree local provider, always embeddable; degraded only
        # when its space holds no vectors in this file (or KNN itself fails).
        from runmal.lorebooks.vector_match import LocalEmbeddingBackend

        prov_b = LocalEmbeddingBackend().provenance
        if counts.get(space_key(prov_b), 0) < 1:
            degraded.add(SIGNAL_VECTOR_B)
        else:
            jobs[SIGNAL_VECTOR_B] = self._signal_pool.submit(self.search_vector, character_id, query, provenance=prov_b, limit=SIGNAL_LIMIT)
        # FTS5 bm25 over rag_fts.
        if not _TOKEN.findall(query or ""):
            degraded.add(SIGNAL_FTS)
        else:
            jobs[SIGNAL_FTS] = self._signal_pool.submit(self.search_fts, character_id, query, limit=SIGNAL_LIMIT)
        for signal in SIGNAL_ORDER:
            future = jobs.get(signal)
            if future is None:
                continue
            try:
                _record(signal, future.result())
            except Exception:
                degraded.add(signal)
        if not rank_maps:
            return RagRetrieveResult(character_id=character_id, query=query, hits=(), degraded=tuple(s for s in SIGNAL_ORDER if s in degraded))
        scores: dict = {}
        for rmap in rank_maps.values():
            for chunk_id, rank in rmap.items():
                scores[chunk_id] = scores.get(chunk_id, 0.0) + 1.0 / (RRF_K + rank)
        conn = sqlite3.connect(path)
        _tune_read_connection(conn)
        try:
            placeholders = ",".join("?" for _ in scores)
            pinned_by_chunk = {cid: bool(pinned) for cid, pinned in conn.execute(f"SELECT c.id, COALESCE(d.pinned, 0) FROM rag_chunks c LEFT JOIN rag_documents d ON d.id = c.document_id WHERE c.id IN ({placeholders})", tuple(scores))}
        finally:
            conn.close()
        hits: list = []
        for chunk_id, base_score in scores.items():
            pinned = pinned_by_chunk.get(chunk_id, False)
            bonus = PINNED_RRF_BONUS if pinned else 0.0
            src = info[chunk_id]
            ranks = {signal: rank_maps.get(signal, {}).get(chunk_id) for signal in SIGNAL_ORDER}
            paths = tuple(signal for signal in SIGNAL_ORDER if ranks[signal] is not None)
            hits.append(RagFusedHit(chunk_id=chunk_id, document_id=src.document_id, chunk_index=src.chunk_index, text=src.text, character_id=src.character_id, title=src.title, score=base_score + bonus, ranks=ranks, paths=paths, pinned=pinned, pinned_bonus=bonus))
        hits.sort(key=lambda h: (-h.score, h.chunk_id))
        return RagRetrieveResult(character_id=character_id, query=query, hits=tuple(hits[:limit]), degraded=tuple(s for s in SIGNAL_ORDER if s in degraded))

    def space_counts(self, character_id: str) -> dict:
        _validate_character_id(character_id)
        return self._read_space_counts(character_id)

    def list_documents(self, character_id: str) -> list:
        _validate_character_id(character_id)
        path = self.store_path(character_id)
        if not path.exists():
            return []
        conn = sqlite3.connect(path)
        _tune_read_connection(conn)
        try:
            conn.row_factory = sqlite3.Row
            return [dict(r) for r in conn.execute("SELECT * FROM rag_documents ORDER BY ingested_at, id")]
        finally:
            conn.close()

    # -- RAG-04: document records, provider words, delete ----------
    def _document_record(self, conn, row) -> dict:
        record = dict(row)
        record["pinned"] = bool(record.get("pinned"))
        try:
            record["extractor"] = json.loads(record.pop("extractor_json") or "{}")
        except ValueError:
            record["extractor"] = {}
        chunk_ids = [r[0] for r in conn.execute("SELECT id FROM rag_chunks WHERE document_id=? ORDER BY chunk_index", (record["id"],))]
        record["chunk_ids"] = chunk_ids
        record["chunk_count"] = len(chunk_ids)
        return record

    def get_document(self, character_id: str, document_id: str):
        _validate_character_id(character_id)
        path = self.store_path(character_id)
        if not path.exists():
            return None
        conn = sqlite3.connect(path)
        _tune_read_connection(conn)
        try:
            conn.row_factory = sqlite3.Row
            row = conn.execute("SELECT * FROM rag_documents WHERE id=?", (document_id,)).fetchone()
            return self._document_record(conn, row) if row else None
        finally:
            conn.close()

    def list_document_records(self, character_id: str) -> list:
        _validate_character_id(character_id)
        path = self.store_path(character_id)
        if not path.exists():
            return []
        conn = sqlite3.connect(path)
        _tune_read_connection(conn)
        try:
            conn.row_factory = sqlite3.Row
            rows = conn.execute("SELECT * FROM rag_documents ORDER BY ingested_at, id").fetchall()
            return [self._document_record(conn, r) for r in rows]
        finally:
            conn.close()

    def chunk_space_counts(self, character_id: str, chunk_ids: list) -> dict:
        """Per-space counts for ONE chunk set (a document's own indexing outcome)."""
        if not chunk_ids:
            return {}
        path = self.store_path(character_id)
        if not path.exists():
            return {}
        conn = sqlite3.connect(path)
        _tune_read_connection(conn)
        try:
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if "vec_spaces" not in tables or "vec_ids" not in tables:
                return {}
            placeholders = ",".join("?" for _ in chunk_ids)
            rows = conn.execute(f"SELECT s.space_key, COUNT(v.doc_id) FROM vec_spaces s JOIN vec_ids v ON v.tbl = s.tbl AND v.doc_id IN ({placeholders}) GROUP BY s.space_key", tuple(chunk_ids)).fetchall()
            return {key: int(count) for key, count in rows}
        except sqlite3.Error:
            return {}
        finally:
            conn.close()

    def vector_a_status(self, character_id: str) -> dict:
        """The ACTIVE Vector A provider, in words, for this character's owner.

        Mirrors the ingest-time resolution (owner -> embedding_activation
        -> profile) with plain reads: nothing is embedded and nothing is
        written. ``words`` is the panel sentence: either
        "Vector A: <backend> / <model>" or the not-configured sentence.
        """
        not_configured = {"configured": False, "provider": "", "model": "", "reason": "", "words": "Vector A: not configured — lexical + local signals only"}
        owner_id = self._character_owner_id(character_id)
        if owner_id is None or not self.main_db_path.exists():
            return {**not_configured, "reason": "no_character_owner"}
        conn = sqlite3.connect(self.main_db_path)
        try:
            try:
                row = conn.execute("SELECT profile_id FROM embedding_activation WHERE user_id=?", (owner_id,)).fetchone()
            except sqlite3.Error:
                return {**not_configured, "reason": "no_active_embedding_profile"}
            if row is None or not row[0]:
                return {**not_configured, "reason": "no_active_embedding_profile"}
            profile = conn.execute("SELECT embedding_backend, embedding_model FROM backend_profiles WHERE id=? AND user_id=?", (row[0], owner_id)).fetchone()
        finally:
            conn.close()
        if profile is None:
            return {**not_configured, "reason": "active_embedding_profile_missing"}
        backend, model = (profile[0] or ""), (profile[1] or "")
        if not backend:
            return {**not_configured, "reason": "no_embedding_profile_configured"}
        defaults = {"ollama": "nomic-embed-text", "aesir": "local-embed", "openai": "text-embedding-3-small", "fake": "fake-embeddings"}
        model = model or defaults.get(backend, "")
        words = f"Vector A: {backend} / {model}" if model else f"Vector A: {backend}"
        return {"configured": True, "provider": backend, "model": model, "reason": "", "words": words}

    def delete_document(self, character_id: str, document_id: str):
        """Remove ONE document completely, in ONE transaction (RAG-04/D6).

        The document row, its chunks, its FTS rows and its vectors in
        EVERY space are deleted inside a single transaction on the
        character's own file: the connection loads sqlite_vec so the
        vec0 row deletes join the same transaction as the table
        deletes - all of it lands or none of it does. Registry counts
        (documents / chunks / space_counts_json) are rewritten from the
        true store counts afterwards. Returns the deletion record, or
        None when the character has no store or the document is not in
        it. The store FILE is never removed (park-never-delete stands).
        """
        _validate_character_id(character_id)
        path = self.store_path(character_id)
        if not path.exists():
            return None
        owner = self._file_owner(character_id)
        if owner is not None and owner != character_id:
            raise ValueError(f"RAG store owner mismatch: file at {path} belongs to {owner!r}, not {character_id!r}")
        conn = sqlite3.connect(path)
        try:
            try:
                import sqlite_vec

                conn.enable_load_extension(True)
                sqlite_vec.load(conn)
                conn.enable_load_extension(False)
            except Exception:
                pass  # vec_ids cleanup below still keeps counts + search true
            row = conn.execute("SELECT id FROM rag_documents WHERE id=?", (document_id,)).fetchone()
            if row is None:
                return None
            chunk_ids = [r[0] for r in conn.execute("SELECT id FROM rag_chunks WHERE document_id=?", (document_id,))]
            with conn:
                if chunk_ids:
                    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                    if "vec_spaces" in tables and "vec_ids" in tables:
                        placeholders = ",".join("?" for _ in chunk_ids)
                        for (tbl,) in conn.execute("SELECT tbl FROM vec_spaces").fetchall():
                            if re.fullmatch(r"vec_[0-9a-f]+", tbl or ""):
                                rowids = [r[0] for r in conn.execute(f"SELECT rowid FROM vec_ids WHERE tbl=? AND doc_id IN ({placeholders})", (tbl, *chunk_ids))]
                                for rowid in rowids:
                                    conn.execute(f"DELETE FROM {tbl} WHERE rowid=?", (rowid,))
                                # SPD-05: the quantized companion of this
                                # space loses the same rowids in the same
                                # transaction, and its built_count is
                                # recounted true before commit.
                                if "vec_quantized" in tables:
                                    for (qtbl,) in conn.execute("SELECT tbl FROM vec_quantized WHERE src_tbl=?", (tbl,)).fetchall():
                                        if re.fullmatch(r"vecq_[0-9a-f]+", qtbl or ""):
                                            for rowid in rowids:
                                                conn.execute(f"DELETE FROM {qtbl} WHERE rowid=?", (rowid,))
                                            conn.execute("UPDATE vec_quantized SET built_count = (SELECT COUNT(*) FROM " + qtbl + ") WHERE tbl=?", (qtbl,))
                            conn.execute(f"DELETE FROM vec_ids WHERE tbl=? AND doc_id IN ({placeholders})", (tbl, *chunk_ids))
                conn.execute("DELETE FROM rag_fts WHERE document_id=?", (document_id,))
                conn.execute("DELETE FROM rag_chunks WHERE document_id=?", (document_id,))
                conn.execute("DELETE FROM rag_documents WHERE id=?", (document_id,))
        finally:
            conn.close()
        self._register_store(character_id)
        space_counts = self._sync_registry_counts(character_id)
        return {"document_id": document_id, "character_id": character_id, "deleted": True, "chunk_ids": chunk_ids, "chunk_count": len(chunk_ids), "space_counts": space_counts}

    # -- RAG-07: source-addressed delete + legacy migrator (D7) ---

    def find_document_by_source(self, character_id: str, source_kind: str,
                                source_id: str):
        """The document record for one (source_kind, source_id), or None."""
        for record in self.list_document_records(character_id):
            if (record.get("source_kind") == source_kind
                    and record.get("source_id") == source_id):
                return record
        return None

    def delete_document_by_source(self, character_id: str, source_kind: str,
                                  source_id: str):
        """Delete the document a provenance source owns (RAG-07 pin mirror).

        The pin is its document's provenance: unpinning (or deleting
        the pin memory) withdraws exactly the pin-sourced document,
        through the same one-transaction tombstone as delete_document.
        Returns the deletion record, or None when no such document.
        """
        record = self.find_document_by_source(character_id, source_kind, source_id)
        if record is None:
            return None
        return self.delete_document(character_id, record["id"])

    def migrate_legacy_character_memories(self) -> dict:
        """D7 legacy migrator: copy character-scoped memories into RAG.

        Every main-DB memory with ``scope="character"`` is copied into
        its character's RAG file as a document
        (``source_kind="legacy_memory"``, ``source_id`` = the memory
        id, title from the memory's subject or the stated fallback
        ``"Legacy memory"``). Originals are untouched -- copy, never
        move. User/global/chat/witness rows are NOT migrated: the RAG
        is character-private by definition. Idempotent: ingest's
        replace-on-reingest by (source_kind, source_id) makes a
        re-run land the same documents with the same counts.
        """
        result = {"migrated": 0, "characters": 0, "skipped": 0}
        if not self.main_db_path.exists():
            return result
        conn = sqlite3.connect(self.main_db_path)
        try:
            try:
                rows = conn.execute(
                    "SELECT id, character_id, content, subject FROM memories "
                    "WHERE scope='character' ORDER BY created_at, id").fetchall()
            except sqlite3.Error:
                return result
        finally:
            conn.close()
        characters = set()
        for memory_id, character_id, content, subject in rows:
            if not character_id or not (content or "").strip():
                result["skipped"] += 1
                continue
            self.ingest(
                character_id, content,
                source_kind="legacy_memory", source_id=memory_id,
                title=(subject or "").strip() or "Legacy memory",
                extractor={"kind": "legacy_memory", "memory_id": memory_id})
            result["migrated"] += 1
            characters.add(character_id)
        result["characters"] = len(characters)
        return result

    # -- RAG-06: re-embedding ledger, resumable backfill, VACUUM ---
    def _job_from_row(self, character_id: str, row) -> RagBackfillJob:
        return RagBackfillJob(id=row[0], character_id=character_id, space_key=row[1], provider=row[2], model=row[3], dims=int(row[4]), version=row[5], cursor=row[6], status=row[7], created_at=row[8], updated_at=row[9], total_count=int(row[10]), processed_count=int(row[11]))

    _JOB_COLS = "id, space_key, provider, model, dims, version, cursor, status, created_at, updated_at, total_count, processed_count"

    def get_backfill_job(self, character_id: str, job_id: str):
        _validate_character_id(character_id)
        path = self.store_path(character_id)
        if not path.exists():
            return None
        conn = sqlite3.connect(path)
        _tune_read_connection(conn)
        try:
            conn.executescript(_JOBS_SCHEMA)
            row = conn.execute(f"SELECT {self._JOB_COLS} FROM rag_reembedding_jobs WHERE id=?", (job_id,)).fetchone()
            return self._job_from_row(character_id, row) if row else None
        finally:
            conn.close()

    def list_backfill_jobs(self, character_id: str) -> list:
        _validate_character_id(character_id)
        path = self.store_path(character_id)
        if not path.exists():
            return []
        conn = sqlite3.connect(path)
        _tune_read_connection(conn)
        try:
            conn.executescript(_JOBS_SCHEMA)
            rows = conn.execute(f"SELECT {self._JOB_COLS} FROM rag_reembedding_jobs ORDER BY created_at, id").fetchall()
            return [self._job_from_row(character_id, r) for r in rows]
        finally:
            conn.close()

    def backfill_status(self, character_id: str, provenance=None, space: str | None = None):
        """Latest ledger job for one space (or for the character)."""
        _validate_character_id(character_id)
        key = space_key(provenance) if provenance is not None else space
        jobs = self.list_backfill_jobs(character_id)
        if key is not None:
            jobs = [j for j in jobs if j.space_key == key]
        return jobs[-1] if jobs else None

    def _embed_for_backfill(self, character_id: str, backend, texts: list):
        """Embed one batch for backfill; returns an EmbeddingResult.

        ``backend=None`` resolves Vector A exactly as ingest does and
        raises RuntimeError when it is unavailable (a backfill into an
        unnamed space cannot guess its embedder). A backend with
        ``embed_sync`` (the in-tree local provider) is called directly;
        any other backend's async ``embed`` runs via _run_coro.
        """
        if backend is None:
            result, reason = self._embed_vector_a(character_id, texts)
            if result is None:
                raise RuntimeError(f"backfill backend unavailable: {reason}")
            return result
        embed_sync = getattr(backend, "embed_sync", None)
        if callable(embed_sync):
            return embed_sync(texts)
        return _run_coro(lambda: backend.embed(texts))

    def backfill_space(self, character_id: str, backend=None, provenance=None, *, batch_size: int = 64, max_batches: int | None = None) -> RagBackfillJob:
        """Embed EVERY chunk of the character into one space (RAG-06/D6).

        The space is created if absent. Chunks are processed in
        chunk-id order, in batches; after each batch the ledger row
        (rag_reembedding_jobs, in the character's own file) is updated
        with cursor = last embedded chunk id and the processed count,
        committed before the next batch starts - so a killed run
        resumes strictly after the cursor with a fresh service
        instance, and the store's replace-on-insert semantics make
        the resume idempotent (no duplicate vectors, ever). While the
        job is pending/running the space is PARTIAL: rag_retrieve
        already tolerates partial spaces, and callers can tell the
        state from the ledger (get_backfill_job / backfill_status).
        On completion the job is marked complete and the registry
        space_counts_json is rewritten from the true store counts.
        Re-running a completed backfill whose space already holds
        every chunk is a no-op returning the completed job.
        ``max_batches`` bounds one call (the kill/resume seam).
        """
        _validate_character_id(character_id)
        if batch_size < 1:
            raise ValueError("batch_size must be >= 1")
        if provenance is None and backend is not None:
            provenance = getattr(backend, "provenance", None)
        if provenance is None and backend is not None:
            info = backend.model_info() if hasattr(backend, "model_info") else None
            if info is not None and info.dims:
                provenance = EmbeddingProvenance(provider=info.provider, model=info.model_id, dims=info.dims, version=info.version)
        self.ensure_store(character_id)
        path = self.store_path(character_id)
        conn = sqlite3.connect(path)
        try:
            conn.executescript(_JOBS_SCHEMA)
            total = conn.execute("SELECT COUNT(*) FROM rag_chunks").fetchone()[0]
            job = None
            if provenance is not None:
                key = space_key(provenance)
                row = conn.execute(f"SELECT {self._JOB_COLS} FROM rag_reembedding_jobs WHERE space_key=? AND status IN ('pending', 'running') ORDER BY created_at LIMIT 1", (key,)).fetchone()
                if row:
                    job = self._job_from_row(character_id, row)
                else:
                    done = conn.execute(f"SELECT {self._JOB_COLS} FROM rag_reembedding_jobs WHERE space_key=? AND status='complete' ORDER BY updated_at DESC LIMIT 1", (key,)).fetchone()
                    if done is not None:
                        done_job = self._job_from_row(character_id, done)
                        if done_job.processed_count >= total and self._read_space_counts(character_id).get(key, 0) >= total:
                            return done_job
            if job is None:
                now = _utcnow_iso()
                job = RagBackfillJob(id=uuid.uuid4().hex, character_id=character_id, space_key=space_key(provenance) if provenance is not None else "", provider=provenance.provider if provenance is not None else "", model=provenance.model if provenance is not None else "", dims=provenance.dims if provenance is not None else 0, version=provenance.version if provenance is not None else "", cursor="", status="pending", created_at=now, updated_at=now, total_count=total, processed_count=0)
                conn.execute("INSERT INTO rag_reembedding_jobs(id, space_key, provider, model, dims, version, cursor, status, created_at, updated_at, total_count, processed_count) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)", (job.id, job.space_key, job.provider, job.model, job.dims, job.version, job.cursor, job.status, job.created_at, job.updated_at, job.total_count, job.processed_count))
                conn.commit()
        finally:
            conn.close()
        store = self._open_vector_store(character_id)
        batches = 0
        try:
            while True:
                read = sqlite3.connect(path)
                _tune_read_connection(read)
                try:
                    rows = read.execute("SELECT id, text FROM rag_chunks WHERE id > ? ORDER BY id LIMIT ?", (job.cursor, batch_size)).fetchall()
                finally:
                    read.close()
                if not rows:
                    break
                texts = [r[1] for r in rows]
                result = self._embed_for_backfill(character_id, backend, texts)
                if provenance is None:
                    provenance = result.provenance
                    upd = sqlite3.connect(path)
                    try:
                        upd.execute("UPDATE rag_reembedding_jobs SET space_key=?, provider=?, model=?, dims=?, version=? WHERE id=?", (space_key(provenance), provenance.provider, provenance.model, provenance.dims, provenance.version, job.id))
                        upd.commit()
                    finally:
                        upd.close()
                elif result.provenance.key() != provenance.key():
                    raise ValueError(f"backfill backend provenance {space_key(result.provenance)} does not match the job space {space_key(provenance)}")
                for (chunk_id, _text), vector in zip(rows, result.vectors, strict=True):
                    store.insert(provenance, chunk_id, vector)
                cursor = rows[-1][0]
                processed = job.processed_count + len(rows)
                now = _utcnow_iso()
                upd = sqlite3.connect(path)
                try:
                    upd.execute("UPDATE rag_reembedding_jobs SET cursor=?, processed_count=?, status='running', updated_at=? WHERE id=?", (cursor, processed, now, job.id))
                    upd.commit()
                finally:
                    upd.close()
                job = RagBackfillJob(id=job.id, character_id=character_id, space_key=space_key(provenance), provider=provenance.provider, model=provenance.model, dims=provenance.dims, version=provenance.version, cursor=cursor, status="running", created_at=job.created_at, updated_at=now, total_count=job.total_count, processed_count=processed)
                batches += 1
                if max_batches is not None and batches >= max_batches:
                    return job
        finally:
            store.close()
        now = _utcnow_iso()
        total_now = job.processed_count
        upd = sqlite3.connect(path)
        try:
            upd.execute("UPDATE rag_reembedding_jobs SET status='complete', total_count=?, updated_at=? WHERE id=?", (total_now, now, job.id))
            upd.commit()
        finally:
            upd.close()
        self._sync_registry_counts(character_id)
        return RagBackfillJob(id=job.id, character_id=character_id, space_key=job.space_key, provider=job.provider, model=job.model, dims=job.dims, version=job.version, cursor=job.cursor, status="complete", created_at=job.created_at, updated_at=now, total_count=total_now, processed_count=job.processed_count)

    # -- SPD-05: quantized companion index maintenance -------------

    def quantized_index_status(self, character_id: str) -> dict:
        """Per-space quantized-index registry rows for this character.

        Plain read: {space_key: registry dict}; {} when the store or
        the registry does not exist. Never builds anything.
        """
        _validate_character_id(character_id)
        path = self.store_path(character_id)
        if not path.exists():
            return {}
        conn = sqlite3.connect(path)
        _tune_read_connection(conn)
        try:
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if "vec_quantized" not in tables:
                return {}
            conn.row_factory = sqlite3.Row
            return {r["space_key"]: dict(r) for r in conn.execute("SELECT * FROM vec_quantized")}
        except sqlite3.Error:
            return {}
        finally:
            conn.close()

    def build_quantized_index(self, character_id: str, *, kind: str | None = None, oversample: int = 4, batch_size: int = 512, max_batches: int | None = None) -> dict:
        """Build/resume the quantized companion index for EVERY space.

        Maintenance ONLY, beside backfill_space/vacuum_store: nothing
        in the ingest / retrieve / chat paths calls this. ``kind`` is
        'bit' (default) or 'int8', applied to every space in the file
        (per-space kinds are chosen by re-calling for one space via
        the vector store when measurement demands it - see
        build_quantized_index_for_space). The build is resumable by
        the registry's rowid cursor and idempotent; a bounded call
        (``max_batches``) returns with the status still 'building'
        and the exact path keeps serving that space. Returns
        {space_key: registry dict} read back from disk.
        """
        _validate_character_id(character_id)
        if kind is not None and kind not in ("bit", "int8"):
            raise ValueError(f"unknown quantization kind: {kind!r}")
        self.ensure_store(character_id)
        counts = self._read_space_counts(character_id)
        store = self._open_vector_store(character_id)
        try:
            for key in counts:
                prov = _parse_space_key(key)
                # kind=None auto-picks per space: bit where sqlite-vec
                # allows it (dims divisible by 8), else int8.
                chosen = kind or ("bit" if prov.dims % 8 == 0 else "int8")
                store.build_quantized(prov, kind=chosen, oversample=oversample, batch_size=batch_size, max_batches=max_batches)
        finally:
            store.close()
        return self.quantized_index_status(character_id)

    def build_quantized_index_for_space(self, character_id: str, provenance=None, *, space: str | None = None, kind: str = "bit", oversample: int = 4, batch_size: int = 512, max_batches: int | None = None) -> dict:
        """One-space variant of build_quantized_index (per-space kind
        and oversample are chosen by measurement - research §5: the
        two spaces' distributions differ and may quantize differently).
        Returns the space's registry dict."""
        _validate_character_id(character_id)
        if provenance is None and space is not None:
            provenance = _parse_space_key(space)
        if provenance is None:
            raise ValueError("a space must be named (provenance= or space=)")
        self.ensure_store(character_id)
        store = self._open_vector_store(character_id)
        try:
            return store.build_quantized(provenance, kind=kind, oversample=oversample, batch_size=batch_size, max_batches=max_batches)
        finally:
            store.close()

    def vacuum_store(self, character_id: str) -> dict:
        """Explicit maintenance VACUUM of the character's file (RAG-06/D6).

        Maintenance ONLY: nothing in the ingest / retrieve / chat paths
        calls this (grep-provable - the sole caller is an operator or a
        test). The registry row survives and its counts are rewritten
        true afterwards. Returns the post-VACUUM record.
        """
        _validate_character_id(character_id)
        path = self.store_path(character_id)
        if not path.exists():
            raise FileNotFoundError(path)
        owner = self._file_owner(character_id)
        if owner is not None and owner != character_id:
            raise ValueError(f"RAG store owner mismatch: file at {path} belongs to {owner!r}, not {character_id!r}")
        conn = sqlite3.connect(path, isolation_level=None)
        try:
            conn.execute("VACUUM")
        finally:
            conn.close()
        self._register_store(character_id)
        spaces = self._sync_registry_counts(character_id)
        return {"character_id": character_id, "vacuumed": True, "size_bytes": path.stat().st_size, "space_counts": spaces}

    def optimize_store(self, character_id: str) -> dict:
        """Explicit maintenance FTS optimize of the character's file (SPD-03).

        Maintenance ONLY, beside vacuum_store: nothing in the ingest /
        retrieve / chat paths calls this. Runs the FTS5 'optimize'
        command, which merges the rag_fts b-tree segments. Returns the
        post-optimize record in vacuum_store's style.
        """
        _validate_character_id(character_id)
        path = self.store_path(character_id)
        if not path.exists():
            raise FileNotFoundError(path)
        owner = self._file_owner(character_id)
        if owner is not None and owner != character_id:
            raise ValueError(f"RAG store owner mismatch: file at {path} belongs to {owner!r}, not {character_id!r}")
        conn = sqlite3.connect(path, isolation_level=None)
        try:
            conn.execute("INSERT INTO rag_fts(rag_fts) VALUES('optimize')")
        finally:
            conn.close()
        return {"character_id": character_id, "optimized": True, "size_bytes": path.stat().st_size}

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


def rag_retrieve(character_id: str, query: str, limit: int = 8, *, base_path=None) -> RagRetrieveResult:
    return RagService(base_path).rag_retrieve(character_id, query, limit)


def park_store(character_id: str, *, base_path=None) -> bool:
    return RagService(base_path).park_store(character_id)


def backfill_space(character_id: str, backend=None, provenance=None, *, base_path=None, **kwargs) -> RagBackfillJob:
    return RagService(base_path, embedding_backend=backend).backfill_space(character_id, backend, provenance, **kwargs)


def vacuum_store(character_id: str, *, base_path=None) -> dict:
    return RagService(base_path).vacuum_store(character_id)


def optimize_store(character_id: str, *, base_path=None) -> dict:
    return RagService(base_path).optimize_store(character_id)


def build_quantized_index(character_id: str, *, base_path=None, **kwargs) -> dict:
    return RagService(base_path).build_quantized_index(character_id, **kwargs)
