"""Vector-store interface + sqlite-vec adapter (S401).

The store is an isolated abstraction keyed by the S311 provenance space
(provider, model, dims, version): every operation names its space, and a
search only ever compares vectors inside that one space (INV-019).

Two implementations share one contract:

- ``InMemoryVectorStore`` — the deterministic fake used in tests and as
  the swap target proving the contract is implementation-independent.
- ``SqliteVecVectorStore`` — the real adapter, backed by the sqlite-vec
  loadable extension (``vec0`` virtual tables, one per provenance space).

Contract (checked by ``check_vector_store_contract`` for both):

- ``insert(space, doc_id, vector)`` stores/replaces one vector.
- ``search(space, query, top_k)`` returns ``[(doc_id, cosine)]`` sorted
  by score descending, ties broken by doc_id for determinism.
- ``delete(space, doc_id)`` removes a vector; deleting a missing id is
  a no-op.
- Vectors whose length differs from the space dims raise ``ValueError``.
"""

from __future__ import annotations

import hashlib
import math
import sqlite3
import struct
from datetime import UTC, datetime
from abc import ABC, abstractmethod
from pathlib import Path

from runmal.backends.embeddings import EmbeddingProvenance

# SPD-01 read-path connection tuning (research §3) — the single
# definition site: rag_service imports these names from here (rag_service
# already imports this module; the reverse import would be a cycle).
# READ_MMAP_SIZE asks SQLite to memory-map up to 2 GiB of a store file so
# the OS page cache serves reads directly (SQLite clamps the value to its
# own maximum). READ_CACHE_SIZE is the per-connection page cache in
# negative-KiB units: 256 MB, up from the ~2 MB compiled default.
READ_MMAP_SIZE = 1 << 31
READ_CACHE_SIZE = -262144


def tune_read_connection(conn: sqlite3.Connection) -> sqlite3.Connection:
    """Apply the SPD-01 read-path PRAGMAs to ``conn`` and return it.

    mmap_size / cache_size / temp_store=MEMORY (value 2) only: journal
    mode, synchronous and every other durability or write setting are
    deliberately untouched.
    """
    conn.execute(f"PRAGMA mmap_size = {READ_MMAP_SIZE}")
    conn.execute(f"PRAGMA cache_size = {READ_CACHE_SIZE}")
    conn.execute("PRAGMA temp_store = MEMORY")
    return conn


# SPD-05 two-stage quantized retrieval (research §5 + §7): per space, a
# derived quantized companion vec0 table in the SAME file (bit = 1 bit/dim,
# int8 = 1 byte/dim), registered in vec_quantized. The float table stays
# the source of truth; the quantized table only nominates candidates and
# every returned hit is rescored exactly against the float vectors.
# Quantization ALWAYS happens inside SQL (vec_quantize_binary /
# vec_quantize_int8(..., 'unit')) so the vec0 type subtype survives
# (research §5 trap). Quantized rowids are the float table's rowids, so
# candidates resolve through the float space's vec_ids rows unchanged.
QUANT_KINDS = ("bit", "int8")
QUANT_OVERSAMPLE_DEFAULT = 4

_QUANT_SCHEMA = """
CREATE TABLE IF NOT EXISTS vec_quantized (
    space_key TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    tbl TEXT NOT NULL,
    src_tbl TEXT NOT NULL,
    dims INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'building',
    cursor INTEGER NOT NULL DEFAULT 0,
    built_count INTEGER NOT NULL DEFAULT 0,
    oversample INTEGER NOT NULL DEFAULT 4,
    updated_at TEXT NOT NULL DEFAULT ''
);
"""


def _quant_expr(kind: str, expr: str) -> str:
    """SQL expression quantizing a float-vector expression in-SQL."""
    if kind == "bit":
        return f"vec_quantize_binary({expr})"
    if kind == "int8":
        return f"vec_quantize_int8({expr}, 'unit')"
    raise ValueError(f"unknown quantization kind: {kind!r}")


def _quant_coltype(kind: str, dims: int) -> str:
    if kind == "bit":
        return f"bit[{dims}]"
    if kind == "int8":
        return f"int8[{dims}]"
    raise ValueError(f"unknown quantization kind: {kind!r}")


def space_key(provenance: EmbeddingProvenance) -> str:
    return "|".join(
        [provenance.provider, provenance.model, str(provenance.dims), provenance.version]
    )


def _cosine(a, b) -> float:
    dot = sum(x * y for x, y in zip(a, b, strict=True))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na == 0 or nb == 0:
        return 0.0
    return dot / (na * nb)


class VectorStore(ABC):
    @abstractmethod
    def insert(self, provenance: EmbeddingProvenance, doc_id: str, vector) -> None: ...

    @abstractmethod
    def search(self, provenance: EmbeddingProvenance, query, top_k: int = 5) -> list: ...

    @abstractmethod
    def delete(self, provenance: EmbeddingProvenance, doc_id: str) -> None: ...

    @abstractmethod
    def count(self, provenance: EmbeddingProvenance) -> int: ...

    def clear(self, provenance: EmbeddingProvenance | None = None) -> None:
        raise NotImplementedError


class InMemoryVectorStore(VectorStore):
    """Deterministic fake store (contract-test swap target)."""

    def __init__(self) -> None:
        self._spaces: dict[str, dict[str, tuple[float, ...]]] = {}

    def insert(self, provenance, doc_id, vector) -> None:
        if len(vector) != provenance.dims:
            raise ValueError("vector dims do not match provenance dims")
        self._spaces.setdefault(space_key(provenance), {})[doc_id] = tuple(
            float(x) for x in vector
        )

    def search(self, provenance, query, top_k: int = 5) -> list:
        if len(query) != provenance.dims:
            raise ValueError("query dims do not match provenance dims")
        bucket = self._spaces.get(space_key(provenance), {})
        scored = [(doc_id, _cosine(query, vec)) for doc_id, vec in bucket.items()]
        scored.sort(key=lambda pair: (-pair[1], pair[0]))
        return scored[:top_k]

    def delete(self, provenance, doc_id) -> None:
        self._spaces.get(space_key(provenance), {}).pop(doc_id, None)

    def count(self, provenance) -> int:
        return len(self._spaces.get(space_key(provenance), {}))

    def clear(self, provenance=None) -> None:
        if provenance is None:
            self._spaces.clear()
        else:
            self._spaces.pop(space_key(provenance), None)


class SqliteVecVectorStore(VectorStore):
    """sqlite-vec adapter: one ``vec0`` table per provenance space."""

    def __init__(self, db_path: str | Path) -> None:
        import sqlite_vec

        self._conn = sqlite3.connect(str(db_path))
        tune_read_connection(self._conn)
        self._conn.enable_load_extension(True)
        sqlite_vec.load(self._conn)
        self._conn.enable_load_extension(False)
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS vec_spaces ("
            "space_key TEXT PRIMARY KEY, dims INTEGER NOT NULL, tbl TEXT NOT NULL)"
        )
        self._conn.executescript(_QUANT_SCHEMA)
        self._conn.commit()

    def _table(self, provenance: EmbeddingProvenance) -> str:
        key = space_key(provenance)
        row = self._conn.execute(
            "SELECT tbl FROM vec_spaces WHERE space_key = ?", (key,)
        ).fetchone()
        if row:
            return row[0]
        tbl = "vec_" + hashlib.sha256(key.encode()).hexdigest()[:16]
        self._conn.execute(
            f"CREATE VIRTUAL TABLE {tbl} USING vec0(embedding float[{provenance.dims}])"
        )
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS vec_ids ("
            "tbl TEXT NOT NULL, rowid INTEGER NOT NULL, doc_id TEXT NOT NULL, "
            "PRIMARY KEY (tbl, doc_id))"
        )
        self._conn.execute(
            "INSERT INTO vec_spaces (space_key, dims, tbl) VALUES (?, ?, ?)",
            (key, provenance.dims, tbl),
        )
        self._conn.commit()
        return tbl

    def insert(self, provenance, doc_id, vector) -> None:
        if len(vector) != provenance.dims:
            raise ValueError("vector dims do not match provenance dims")
        tbl = self._table(provenance)
        self.delete(provenance, doc_id)
        blob = struct.pack(f"{len(vector)}f", *[float(x) for x in vector])
        cur = self._conn.execute(f"INSERT INTO {tbl} (embedding) VALUES (?)", (blob,))
        rowid = cur.lastrowid
        self._conn.execute(
            "INSERT INTO vec_ids (tbl, rowid, doc_id) VALUES (?, ?, ?)",
            (tbl, rowid, doc_id),
        )
        self._conn.commit()
        # SPD-05: keep a COMPLETE quantized index in step, in the same
        # logical operation. A failure marks the index dirty instead of
        # failing the float write; queries then fall back to exact.
        qrow = self._quant_row(provenance)
        if qrow is not None and qrow["status"] == "complete":
            try:
                self._conn.execute(
                    f"INSERT OR REPLACE INTO {qrow['tbl']} (rowid, embedding) "
                    f"VALUES (?, {_quant_expr(qrow['kind'], '?')})",
                    (rowid, blob),
                )
                self._conn.execute(
                    "UPDATE vec_quantized SET built_count = built_count + 1, updated_at = ? WHERE space_key = ?",
                    (datetime.now(UTC).isoformat(), qrow["space_key"]),
                )
                self._conn.commit()
            except sqlite3.Error:
                self._conn.rollback()
                self._mark_quant_dirty(qrow["space_key"])

    def search(self, provenance, query, top_k: int = 5) -> list:
        if len(query) != provenance.dims:
            raise ValueError("query dims do not match provenance dims")
        tbl = self._table(provenance)
        blob = struct.pack(f"{len(query)}f", *[float(x) for x in query])
        rows = self._conn.execute(
            f"SELECT rowid, distance FROM {tbl} "
            "WHERE embedding MATCH ? AND k = ? ORDER BY distance",
            (blob, top_k),
        ).fetchall()
        out = []
        for rowid, distance in rows:
            doc = self._conn.execute(
                "SELECT doc_id FROM vec_ids WHERE tbl = ? AND rowid = ?", (tbl, rowid)
            ).fetchone()
            if doc:  # vec0 L2 distance on float vectors -> cosine-like rank; store 1-d
                out.append((doc[0], 1.0 - float(distance)))
        out.sort(key=lambda pair: (-pair[1], pair[0]))
        return out

    def delete(self, provenance, doc_id) -> None:
        tbl = self._table(provenance)
        row = self._conn.execute(
            "SELECT rowid FROM vec_ids WHERE tbl = ? AND doc_id = ?", (tbl, doc_id)
        ).fetchone()
        if row:
            self._conn.execute(f"DELETE FROM {tbl} WHERE rowid = ?", (row[0],))
            self._conn.execute(
                "DELETE FROM vec_ids WHERE tbl = ? AND doc_id = ?", (tbl, doc_id)
            )
            self._conn.commit()
            # SPD-05: drop the quantized twin row in the same operation.
            qrow = self._quant_row(provenance)
            if qrow is not None:
                try:
                    cur = self._conn.execute(f"DELETE FROM {qrow['tbl']} WHERE rowid = ?", (row[0],))
                    if cur.rowcount and qrow["status"] == "complete":
                        self._conn.execute(
                            "UPDATE vec_quantized SET built_count = built_count - 1, updated_at = ? WHERE space_key = ?",
                            (datetime.now(UTC).isoformat(), qrow["space_key"]),
                        )
                    self._conn.commit()
                except sqlite3.Error:
                    self._conn.rollback()
                    self._mark_quant_dirty(qrow["space_key"])

    def count(self, provenance) -> int:
        tbl = self._table(provenance)
        return self._conn.execute(
            "SELECT COUNT(*) FROM vec_ids WHERE tbl = ?", (tbl,)
        ).fetchone()[0]

    def clear(self, provenance=None) -> None:
        if provenance is None:
            tables = [r[0] for r in self._conn.execute("SELECT tbl FROM vec_spaces")]
            for tbl in tables:
                self._conn.execute(f"DROP TABLE IF EXISTS {tbl}")
            for (qtbl,) in self._conn.execute("SELECT tbl FROM vec_quantized").fetchall():
                self._conn.execute(f"DROP TABLE IF EXISTS {qtbl}")
            self._conn.execute("DELETE FROM vec_quantized")
            self._conn.execute("DELETE FROM vec_spaces")
            self._conn.execute("DELETE FROM vec_ids")
        else:
            tbl = self._table(provenance)
            qrow = self._quant_row(provenance)
            if qrow is not None:
                self._conn.execute(f"DROP TABLE IF EXISTS {qrow['tbl']}")
                self._conn.execute("DELETE FROM vec_quantized WHERE space_key = ?", (qrow["space_key"],))
            self._conn.execute(f"DROP TABLE IF EXISTS {tbl}")
            self._conn.execute("DELETE FROM vec_spaces WHERE tbl = ?", (tbl,))
            self._conn.execute("DELETE FROM vec_ids WHERE tbl = ?", (tbl,))
        self._conn.commit()

    # -- SPD-05: quantized companion index ---------------------------

    def _quant_row(self, provenance):
        """Registry row for this space's quantized index, or None.

        Read-only probe: never creates the float space or the registry
        as a side effect of asking.
        """
        tables = {r[0] for r in self._conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "vec_quantized" not in tables:
            return None
        self._conn.row_factory = sqlite3.Row
        try:
            row = self._conn.execute("SELECT * FROM vec_quantized WHERE space_key = ?", (space_key(provenance),)).fetchone()
            return dict(row) if row else None
        finally:
            self._conn.row_factory = None

    def _mark_quant_dirty(self, key: str) -> None:
        try:
            self._conn.execute("UPDATE vec_quantized SET status = 'dirty', updated_at = ? WHERE space_key = ?", (datetime.now(UTC).isoformat(), key))
            self._conn.commit()
        except sqlite3.Error:
            pass

    def quantized_status(self, provenance):
        return self._quant_row(provenance)

    def build_quantized(self, provenance, kind: str = "bit", oversample: int = QUANT_OVERSAMPLE_DEFAULT, *, batch_size: int = 512, max_batches: int | None = None) -> dict:
        """Build (or resume) this space's quantized companion index.

        Mirrors the RAG-06 backfill discipline: batches in float-rowid
        order, the registry cursor + built_count committed after every
        batch, idempotent replace per row, safe to interrupt - the
        status stays 'building' and the exact path keeps serving until
        the status flips to 'complete'. Re-calling with the same kind
        on a complete index only refreshes the stored oversample;
        calling with a different kind rebuilds from scratch.
        """
        if kind not in QUANT_KINDS:
            raise ValueError(f"unknown quantization kind: {kind!r}")
        if kind == "bit" and provenance.dims % 8 != 0:
            # sqlite-vec binary quantization requires dims divisible
            # by 8; int8 has no such constraint.
            raise ValueError(f"bit quantization requires dims divisible by 8, got {provenance.dims}")
        if oversample < 1:
            raise ValueError("oversample must be >= 1")
        src_tbl = self._table(provenance)
        key = space_key(provenance)
        self._conn.executescript(_QUANT_SCHEMA)
        qrow = self._quant_row(provenance)
        float_count = self._conn.execute("SELECT COUNT(*) FROM vec_ids WHERE tbl = ?", (src_tbl,)).fetchone()[0]
        if qrow is not None and qrow["kind"] == kind and qrow["status"] == "complete" and qrow["built_count"] == float_count:
            if qrow["oversample"] != oversample:
                self._conn.execute("UPDATE vec_quantized SET oversample = ?, updated_at = ? WHERE space_key = ?", (oversample, datetime.now(UTC).isoformat(), key))
                self._conn.commit()
                qrow = self._quant_row(provenance)
            return qrow
        if qrow is not None and qrow["kind"] != kind:
            self._conn.execute(f"DROP TABLE IF EXISTS {qrow['tbl']}")
            self._conn.execute("DELETE FROM vec_quantized WHERE space_key = ?", (key,))
            self._conn.commit()
            qrow = None
        if qrow is None:
            qtbl = "vecq_" + hashlib.sha256(key.encode()).hexdigest()[:16]
            self._conn.execute(f"CREATE VIRTUAL TABLE {qtbl} USING vec0(embedding {_quant_coltype(kind, provenance.dims)})")
            self._conn.execute("INSERT INTO vec_quantized (space_key, kind, tbl, src_tbl, dims, status, cursor, built_count, oversample, updated_at) VALUES (?, ?, ?, ?, ?, 'building', 0, 0, ?, ?)", (key, kind, qtbl, src_tbl, provenance.dims, oversample, datetime.now(UTC).isoformat()))
            self._conn.commit()
            qrow = self._quant_row(provenance)
        elif qrow["status"] == "complete":
            # Complete but the float space moved underneath it (count
            # mismatch): rebuild from scratch rather than trust it.
            self._conn.execute(f"DELETE FROM {qrow['tbl']}")
            self._conn.execute("UPDATE vec_quantized SET status = 'building', cursor = 0, built_count = 0, oversample = ?, updated_at = ? WHERE space_key = ?", (oversample, datetime.now(UTC).isoformat(), key))
            self._conn.commit()
            qrow = self._quant_row(provenance)
        else:
            self._conn.execute("UPDATE vec_quantized SET status = 'building', oversample = ?, updated_at = ? WHERE space_key = ?", (oversample, datetime.now(UTC).isoformat(), key))
            self._conn.commit()
            qrow = self._quant_row(provenance)
        qtbl = qrow["tbl"]
        cursor = int(qrow["cursor"])
        built = int(qrow["built_count"])
        batches = 0
        while True:
            rowids = [r[0] for r in self._conn.execute(f"SELECT rowid FROM {src_tbl} WHERE rowid > ? ORDER BY rowid LIMIT ?", (cursor, batch_size)).fetchall()]
            if not rowids:
                break
            self._conn.execute(f"INSERT OR REPLACE INTO {qtbl} (rowid, embedding) SELECT rowid, {_quant_expr(kind, 'embedding')} FROM {src_tbl} WHERE rowid IN ({','.join('?' for _ in rowids)})", rowids)
            cursor = rowids[-1]
            built = self._conn.execute(f"SELECT COUNT(*) FROM {qtbl}").fetchone()[0]
            self._conn.execute("UPDATE vec_quantized SET cursor = ?, built_count = ?, updated_at = ? WHERE space_key = ?", (cursor, built, datetime.now(UTC).isoformat(), key))
            self._conn.commit()
            batches += 1
            if max_batches is not None and batches >= max_batches:
                return self._quant_row(provenance)
        built = self._conn.execute(f"SELECT COUNT(*) FROM {qtbl}").fetchone()[0]
        self._conn.execute("UPDATE vec_quantized SET status = 'complete', built_count = ?, updated_at = ? WHERE space_key = ?", (built, datetime.now(UTC).isoformat(), key))
        self._conn.commit()
        return self._quant_row(provenance)

    def search_two_stage(self, provenance, query, top_k: int = 5, oversample: int | None = None):
        """Two-stage retrieval: quantized coarse KNN + exact rescore.

        Returns the same [(doc_id, score)] shape as search() - score is
        1.0 - L2 distance computed EXACTLY on the float vectors, sorted
        score-descending with doc_id tie-break, exactly like search() -
        or None when the quantized index cannot serve (absent, still
        building, dirty, or out of step with the float space), in
        which case the caller uses the exact path unchanged.
        """
        if len(query) != provenance.dims:
            raise ValueError("query dims do not match provenance dims")
        qrow = self._quant_row(provenance)
        if qrow is None or qrow["status"] != "complete":
            return None
        src_tbl = qrow["src_tbl"]
        float_count = self._conn.execute("SELECT COUNT(*) FROM vec_ids WHERE tbl = ?", (src_tbl,)).fetchone()[0]
        if float_count != qrow["built_count"] or float_count == 0:
            return None
        factor = oversample if oversample is not None else int(qrow["oversample"])
        k = min(top_k * max(1, factor), float_count)
        blob = struct.pack(f"{len(query)}f", *[float(x) for x in query])
        rows = self._conn.execute(f"SELECT rowid FROM {qrow['tbl']} WHERE embedding MATCH {_quant_expr(qrow['kind'], '?')} AND k = ?", (blob, k)).fetchall()
        cand_rowids = [r[0] for r in rows]
        if not cand_rowids:
            return None
        placeholders = ",".join("?" for _ in cand_rowids)
        doc_by_rowid = {rowid: doc for rowid, doc in self._conn.execute(f"SELECT rowid, doc_id FROM vec_ids WHERE tbl = ? AND rowid IN ({placeholders})", (src_tbl, *cand_rowids)).fetchall()}
        vec_rows = self._conn.execute(f"SELECT rowid, embedding FROM {src_tbl} WHERE rowid IN ({placeholders})", cand_rowids).fetchall()
        if not vec_rows:
            return None
        import numpy as np

        mat = np.frombuffer(b"".join(b for _r, b in vec_rows), dtype=np.float32).reshape(len(vec_rows), provenance.dims)
        q = np.asarray(query, dtype=np.float32)
        dists = np.linalg.norm(mat.astype(np.float64) - q.astype(np.float64), axis=1)
        out = []
        for (rowid, _b), dist in zip(vec_rows, dists, strict=True):
            doc = doc_by_rowid.get(rowid)
            if doc is not None:
                out.append((doc, 1.0 - float(dist)))
        out.sort(key=lambda pair: (-pair[1], pair[0]))
        return out[:top_k]

    def close(self) -> None:
        self._conn.close()


def check_vector_store_contract(store: VectorStore) -> None:
    """Shared S401 contract: identical checks for every implementation."""
    prov = EmbeddingProvenance(provider="fake", model="m1", dims=3, version="1")
    other = EmbeddingProvenance(provider="fake", model="m2", dims=3, version="1")
    store.insert(prov, "a", (1.0, 0.0, 0.0))
    store.insert(prov, "b", (0.9, 0.1, 0.0))
    store.insert(prov, "c", (0.0, 1.0, 0.0))
    assert store.count(prov) == 3
    hits = store.search(prov, (1.0, 0.0, 0.0), top_k=2)
    assert [doc for doc, _ in hits] == ["a", "b"], hits
    assert hits[0][1] > hits[1][1]
    # Space isolation: the other provenance space is empty here.
    assert store.search(other, (1.0, 0.0, 0.0)) == []
    assert store.count(other) == 0
    # Replace + delete semantics.
    store.insert(prov, "a", (0.0, 0.0, 1.0))
    assert store.count(prov) == 3
    store.delete(prov, "a")
    assert store.count(prov) == 2
    store.delete(prov, "missing")  # no-op
    try:
        store.insert(prov, "bad", (1.0, 2.0))
    except ValueError:
        pass
    else:  # pragma: no cover
        raise AssertionError("dims mismatch must raise ValueError")
