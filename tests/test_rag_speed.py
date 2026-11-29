"""SPD-02: cached space counts for the rag_retrieve degradation gate.

The retrieve path used to re-run the vec_spaces/vec_ids GROUP BY count
(~61 ms at 100k chunks, research SS1) on every rag_retrieve. SPD-02
caches the counts per service instance, keyed by the store file's
(mtime_ns, size), and drops the entry whenever the same instance syncs
registry counts after a mutation. Public space_counts() and every
other caller keep reading true counts from disk exactly as before.
Hermetic small-store fixtures follow tests/test_rag03_fusion.py.
"""

from __future__ import annotations

from runmal.backends.embeddings import (
    EmbeddingBackend,
    EmbeddingModelInfo,
    EmbeddingProvenance,
    EmbeddingResult,
)
from runmal.backends.models import HealthStatus
from runmal.db.migrate import migrate_to_head
from runmal.lorebooks.vector_match import LocalEmbeddingBackend
from runmal.memory.rag_service import SIGNAL_VECTOR_B, RagService
from runmal.memory.vectorstore import SqliteVecVectorStore, space_key

B_PROV = LocalEmbeddingBackend().provenance
A_PROV = EmbeddingProvenance(provider="marker", model="marker-embed-1", dims=2, version="1")
QUERY = "ember lantern tide qqorigin"
TEXT_CHAMP = "champmark ember lantern tide harbour keeper brews tea at dawn beside the gauge"
TEXT_SECOND = "secondmark ember lantern keeper sorts the harbour charts by lamplight"


class MarkerBackend(EmbeddingBackend):
    """Deterministic Vector A: 2-D vectors keyed by marker words."""

    backend_key = "marker"

    def _vector(self, text: str):
        if "qqorigin" in text:
            return (0.0, 0.0)
        if "champmark" in text:
            return (0.10, 0.0)
        if "secondmark" in text:
            return (0.30, 0.0)
        return (0.90, 0.90)

    async def embed(self, texts):
        return EmbeddingResult(vectors=tuple(self._vector(t) for t in texts), provenance=A_PROV)

    def model_info(self):
        return EmbeddingModelInfo(model_id="marker-embed-1", provider="marker", dims=2, version="1")

    async def health_check(self):
        return HealthStatus(ok=True, detail="marker embeddings")


def _service(tmp_path, backend=None):
    main_db = tmp_path / "runmal.db"
    migrate_to_head(main_db)
    return RagService(tmp_path, embedding_backend=backend)


def _delete_from_b(svc, character_id, chunk_id):
    store = SqliteVecVectorStore(svc.store_path(character_id))
    try:
        store.delete(B_PROV, chunk_id)
    finally:
        store.close()


def test_repeated_retrieve_on_unchanged_store_counts_once(tmp_path, monkeypatch):
    svc = _service(tmp_path, backend=MarkerBackend())
    svc.ingest("char-alpha", TEXT_CHAMP, source_kind="document", source_id="champ", title="Champ")
    calls = []
    original = RagService._read_space_counts

    def counting(self, character_id):
        calls.append(character_id)
        return original(self, character_id)

    monkeypatch.setattr(RagService, "_read_space_counts", counting)
    first = svc.rag_retrieve("char-alpha", QUERY)
    second = svc.rag_retrieve("char-alpha", QUERY)
    # Two retrieves on an unchanged store: exactly one recount.
    assert calls == ["char-alpha"]
    # And the cached path returns identical results.
    assert second == first
    assert second.degraded == ()


def test_ingest_through_same_instance_clears_vector_b_degradation(tmp_path):
    svc = _service(tmp_path, backend=MarkerBackend())
    doc = svc.ingest("char-alpha", TEXT_CHAMP, source_kind="document", source_id="champ", title="Champ")
    _delete_from_b(svc, "char-alpha", doc.chunk_ids[0])
    before = svc.rag_retrieve("char-alpha", QUERY)
    assert SIGNAL_VECTOR_B in before.degraded
    # Ingest through the SAME service instance: the mutation invalidates
    # the cached counts, so the degradation gate sees the new B vectors.
    svc.ingest("char-alpha", TEXT_SECOND, source_kind="document", source_id="second", title="Second")
    after = svc.rag_retrieve("char-alpha", QUERY)
    assert SIGNAL_VECTOR_B not in after.degraded


def test_external_change_seen_via_stat_key_and_space_counts_reads_disk(tmp_path):
    svc1 = _service(tmp_path, backend=MarkerBackend())
    doc = svc1.ingest("char-alpha", TEXT_CHAMP, source_kind="document", source_id="champ", title="Champ")
    warm = svc1.rag_retrieve("char-alpha", QUERY)
    assert SIGNAL_VECTOR_B not in warm.degraded  # svc1 cache now populated
    # External mutation through a SECOND service instance on the same
    # data dir; svc1 performs no mutation of its own.
    svc2 = _service(tmp_path, backend=MarkerBackend())
    _delete_from_b(svc2, "char-alpha", doc.chunk_ids[0])
    # Public space_counts still reads disk truth.
    counts = svc1.space_counts("char-alpha")
    assert counts.get(space_key(B_PROV), 0) == 0
    # And svc1's retrieve path notices the change via the stat key.
    after = svc1.rag_retrieve("char-alpha", QUERY)
    assert SIGNAL_VECTOR_B in after.degraded


# ---------------------------------------------------------------------
# SPD-03: FTS reconstruction (ORDER BY rank, bare terms, scale-gated
# rarity filter, post-LIMIT metadata, optimize_store).
# ---------------------------------------------------------------------

import sqlite3
import uuid

import pytest

from runmal.memory.rag_service import RagService


def test_small_store_fts_stuffed_decoy_ranks_first(tmp_path):
    """(a) Small store (N<1000, no rarity filtering): the new search_fts
    keeps the bm25 semantics - the term-stuffed decoy (the rag03
    ftsking pattern) must rank first, ahead of the champ."""
    svc = _service(tmp_path)
    champ = svc.ingest("char-alpha", TEXT_CHAMP, source_kind="document", source_id="champ", title="Champ")
    decoy = svc.ingest("char-alpha", "ember lantern tide ember lantern tide ember lantern tide decoy salve", source_kind="document", source_id="ftsking", title="Decoy")
    hits = svc.search_fts("char-alpha", "ember lantern tide", limit=10)
    ids = [h.chunk_id for h in hits]
    assert ids[0] == decoy.chunk_ids[0]
    assert ids[1] == champ.chunk_ids[0]
    assert len(ids) == 2
    # RagHit shape survives the post-LIMIT metadata rebuild.
    top = hits[0]
    assert top.document_id == decoy.document_id
    assert top.title == "Decoy"
    assert "decoy salve" in top.text
    assert top.character_id == "char-alpha"


def test_optimize_store_runs_and_search_still_works(tmp_path):
    """(b) optimize_store runs the FTS 'optimize' command; search
    results are unchanged by it; a missing store raises."""
    svc = _service(tmp_path)
    svc.ingest("char-alpha", TEXT_CHAMP, source_kind="document", source_id="champ", title="Champ")
    before = [h.chunk_id for h in svc.search_fts("char-alpha", "ember lantern", limit=10)]
    assert before
    result = svc.optimize_store("char-alpha")
    assert result["optimized"] is True
    assert result["size_bytes"] > 0
    assert result["character_id"] == "char-alpha"
    after = [h.chunk_id for h in svc.search_fts("char-alpha", "ember lantern", limit=10)]
    assert after == before
    with pytest.raises(FileNotFoundError):
        svc.optimize_store("char-missing")


def _build_bulk_store(svc, character_id, n=1200):
    """Bulk-SQL store (rag06 build_store pattern): 'commonword' and
    'padding' in every chunk, 'midword' in the first 100, 'rareword'
    only in chunk 777. Returns {index: chunk_id}."""
    svc.ensure_store(character_id)
    path = svc.store_path(character_id)
    conn = sqlite3.connect(path)
    now = "2026-11-29T00:00:00+00:00"
    ids = {}
    docs, chunks, fts = [], [], []
    for i in range(n):
        if i == 777:
            text = "commonword padding rareword filler 777"
        elif i < 100:
            text = f"commonword padding midword filler {i}"
        else:
            text = f"commonword padding filler {i}"
        doc_id = uuid.uuid4().hex
        chunk_id = uuid.uuid4().hex
        ids[i] = chunk_id
        docs.append((doc_id, character_id, "document", f"bulk-{i}", f"Bulk {i}", now, "{}", 120, 20, 0))
        chunks.append((chunk_id, doc_id, 0, text, character_id, now))
        fts.append((text, chunk_id, doc_id, character_id))
    try:
        with conn:
            conn.executemany("INSERT INTO rag_documents(id, character_id, source_kind, source_id, title, ingested_at, extractor_json, chunk_size, chunk_overlap, pinned) VALUES(?,?,?,?,?,?,?,?,?,?)", docs)
            conn.executemany("INSERT INTO rag_chunks(id, document_id, chunk_index, text, character_id, created_at) VALUES(?,?,?,?,?,?)", chunks)
            conn.executemany("INSERT INTO rag_fts(text, chunk_id, document_id, character_id) VALUES(?,?,?,?)", fts)
    finally:
        conn.close()
    return ids


def test_rarity_filter_drops_common_terms_and_keeps_rare(tmp_path):
    """(c) At N>=1000 the >50% terms are dropped (keeping >= the 2
    rarest); the rare chunk wins; an all-common query still returns."""
    svc = _service(tmp_path)
    ids = _build_bulk_store(svc, "char-bulk")
    conn = sqlite3.connect(svc.store_path("char-bulk"))
    try:
        kept = RagService._fts_rarity_filter(conn, ["commonword", "midword", "rareword"], 1200)
        assert kept == ["midword", "rareword"]  # commonword (1200/1200) dropped
        kept_common_only = RagService._fts_rarity_filter(conn, ["commonword", "padding"], 1200)
        assert kept_common_only == ["commonword", "padding"]  # top-up: never empties
        kept_two = RagService._fts_rarity_filter(conn, ["commonword", "rareword"], 1200)
        assert kept_two == ["commonword", "rareword"]  # top-up to the 2 rarest
    finally:
        conn.close()
    hits = svc.search_fts("char-bulk", "commonword rareword", limit=10)
    assert hits[0].chunk_id == ids[777]
    hits3 = svc.search_fts("char-bulk", "commonword midword rareword", limit=10)
    assert hits3[0].chunk_id == ids[777]
    hits_common = svc.search_fts("char-bulk", "commonword padding", limit=10)
    assert len(hits_common) > 0


# --- SPD-04: parallel signal execution in rag_retrieve -----------------

def _manual_fusion(svc, character_id, query, limit=8):
    """Sequential reference fusion, mirroring rag_retrieve's contract:
    per-signal top-SIGNAL_LIMIT lists, RRF k=60, recorded in
    SIGNAL_ORDER so the info winner matches, degraded gates identical
    in effect for this fully-indexed small store."""
    from runmal.memory.rag_service import (
        RRF_K,
        SIGNAL_FTS,
        SIGNAL_LIMIT,
        SIGNAL_ORDER,
        SIGNAL_VECTOR_A,
        SIGNAL_VECTOR_B,
    )

    rank_maps = {}
    info = {}

    def record(signal, hits):
        rmap = {}
        for index, hit in enumerate(hits):
            rmap[hit.chunk_id] = index + 1
            info.setdefault(hit.chunk_id, hit)
        rank_maps[signal] = rmap

    result_a, _ = svc._embed_vector_a(character_id, [query])
    assert result_a is not None
    record(SIGNAL_VECTOR_A, svc.search_vector(character_id, result_a.vectors[0], provenance=result_a.provenance, limit=SIGNAL_LIMIT))
    record(SIGNAL_VECTOR_B, svc.search_vector(character_id, query, provenance=B_PROV, limit=SIGNAL_LIMIT))
    record(SIGNAL_FTS, svc.search_fts(character_id, query, limit=SIGNAL_LIMIT))
    scores = {}
    for rmap in rank_maps.values():
        for chunk_id, rank in rmap.items():
            scores[chunk_id] = scores.get(chunk_id, 0.0) + 1.0 / (RRF_K + rank)
    ordered = sorted(scores.items(), key=lambda kv: (-kv[1], kv[0]))
    # No pinned docs in this fixture, so the bonus term is zero for all.
    return [chunk_id for chunk_id, _score in ordered[:limit]], info, rank_maps, scores


def test_parallel_retrieve_matches_sequential_fusion(tmp_path):
    """SPD-04: rag_retrieve (signals on the persistent pool) returns
    exactly the manually fused sequential expectation: same chunk ids
    in the same order, same scores, ranks, paths and degraded tuple."""
    from runmal.memory.rag_service import RRF_K, SIGNAL_ORDER

    svc = _service(tmp_path, backend=MarkerBackend())
    svc.ingest("char-alpha", TEXT_CHAMP, source_kind="document", source_id="champ", title="Champ")
    svc.ingest("char-alpha", TEXT_SECOND, source_kind="document", source_id="second", title="Second")
    for query in (QUERY, "ember lantern", "harbour keeper tea"):
        expected_ids, info, rank_maps, scores = _manual_fusion(svc, "char-alpha", query)
        result = svc.rag_retrieve("char-alpha", query)
        assert result.degraded == ()
        assert [h.chunk_id for h in result.hits] == expected_ids
        for hit in result.hits:
            assert hit.score == scores[hit.chunk_id]
            assert hit.ranks == {signal: rank_maps.get(signal, {}).get(hit.chunk_id) for signal in SIGNAL_ORDER}
            assert hit.paths == tuple(signal for signal in SIGNAL_ORDER if hit.ranks[signal] is not None)
            src = info[hit.chunk_id]
            assert (hit.document_id, hit.chunk_index, hit.text, hit.title) == (src.document_id, src.chunk_index, src.text, src.title)
            _ = RRF_K  # fusion constant is exercised via scores above


def test_parallel_retrieve_deterministic_across_repeated_calls(tmp_path):
    """SPD-04: repeated parallel retrieves are byte-identical, and the
    pool is the same persistent object across calls."""
    svc = _service(tmp_path, backend=MarkerBackend())
    svc.ingest("char-alpha", TEXT_CHAMP, source_kind="document", source_id="champ", title="Champ")
    svc.ingest("char-alpha", TEXT_SECOND, source_kind="document", source_id="second", title="Second")
    pool = svc._signal_pool
    first = svc.rag_retrieve("char-alpha", QUERY)
    for _ in range(5):
        assert svc.rag_retrieve("char-alpha", QUERY) == first
    assert svc._signal_pool is pool
