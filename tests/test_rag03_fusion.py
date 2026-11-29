"""RAG-03: RRF fusion retrieval (rag_retrieve).

Three signals (Vector A / Vector B / FTS5) fused by Reciprocal Rank
Fusion, RRF_K=60, per-signal top-50, inside the character's own file
only. Hermetic: Vector A is a deterministic marker backend injected
through the service seam (the REAL Ollama A arithmetic is proven by
scripts/rag03_proof.py). Real on-disk SQLite throughout.

NOTE (deliberate, D2): this RRF law coexists with the legacy weighted
fusion in memory/retrieval.py (0.65/0.35). Two fusion laws, two scopes;
this battery pins the RAG one only.
"""

from __future__ import annotations

import sqlite3

import pytest

from runmal.backends.embeddings import (
    EmbeddingBackend,
    EmbeddingModelInfo,
    EmbeddingProvenance,
    EmbeddingResult,
    FakeEmbeddingBackend,
)
from runmal.backends.models import HealthStatus
from runmal.db.migrate import migrate_to_head
from runmal.lorebooks.vector_match import LocalEmbeddingBackend
from runmal.memory.rag_service import (
    PINNED_RRF_BONUS,
    RRF_K,
    SIGNAL_LIMIT,
    RagService,
)
from runmal.memory.vectorstore import SqliteVecVectorStore

B_PROV = LocalEmbeddingBackend().provenance
A_PROV = EmbeddingProvenance(provider="marker", model="marker-embed-1", dims=2, version="1")
QUERY = "ember lantern tide qqorigin"


class MarkerBackend(EmbeddingBackend):
    """Deterministic Vector A: 2-D vectors keyed by marker words.

    The query (carrying 'qqorigin') embeds at the origin; 'champmark'
    chunks sit nearest, 'secondmark' next, everything else far away -
    so Vector A ranks are known by construction.
    """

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


def _seed_fusion_store(tmp_path):
    """champ: A+B+FTS. second: A+B+FTS. ftsking: FTS only."""
    svc_a = _service(tmp_path, backend=MarkerBackend())
    svc_none = _service(tmp_path)
    champ = svc_a.ingest("char-alpha", "champmark ember lantern tide harbour keeper brews tea at dawn beside the gauge", source_kind="document", source_id="champ", title="Champ")
    second = svc_a.ingest("char-alpha", "secondmark ember lantern keeper sorts the harbour charts by lamplight", source_kind="document", source_id="second", title="Second")
    ftsking = svc_none.ingest("char-alpha", "ember lantern tide ember lantern tide ember lantern tide decoy salve", source_kind="document", source_id="ftsking", title="Decoy")
    _delete_from_b(svc_a, "char-alpha", ftsking.chunk_ids[0])
    return svc_a, {"champ": champ.chunk_ids[0], "second": second.chunk_ids[0], "ftsking": ftsking.chunk_ids[0]}


def _signal_ranks(svc, character_id, query):
    ranks = {}
    a_hits = svc.search_vector(character_id, query, provenance=A_PROV, limit=SIGNAL_LIMIT)
    ranks["vector_a"] = {h.chunk_id: i + 1 for i, h in enumerate(a_hits)}
    b_hits = svc.search_vector(character_id, query, provenance=B_PROV, limit=SIGNAL_LIMIT)
    ranks["vector_b"] = {h.chunk_id: i + 1 for i, h in enumerate(b_hits)}
    f_hits = svc.search_fts(character_id, query, limit=SIGNAL_LIMIT)
    ranks["fts"] = {h.chunk_id: i + 1 for i, h in enumerate(f_hits)}
    return ranks


def test_constants_are_the_design_values():
    assert RRF_K == 60
    assert SIGNAL_LIMIT == 50
    assert PINNED_RRF_BONUS == pytest.approx(1.0 / 61.0)


def test_hand_computed_rrf_order_and_scores(tmp_path):
    svc, ids = _seed_fusion_store(tmp_path)
    ranks = _signal_ranks(svc, "char-alpha", QUERY)
    # By construction: A ranks champ 1, second 2, ftsking absent.
    assert ranks["vector_a"] == {ids["champ"]: 1, ids["second"]: 2}
    # ftsking carries no vector at all: B ranks only champ + second.
    assert set(ranks["vector_b"]) == {ids["champ"], ids["second"]}
    # The stuffed decoy is the FTS-obvious answer: rank 1, FTS only.
    assert ranks["fts"][ids["ftsking"]] == 1
    # Hand computation of the fused table from the three rank lists.
    expected = {}
    for rmap in ranks.values():
        for chunk_id, rank in rmap.items():
            expected[chunk_id] = expected.get(chunk_id, 0.0) + 1.0 / (RRF_K + rank)
    expected_order = sorted(expected, key=lambda c: (-expected[c], c))
    result = svc.rag_retrieve("char-alpha", QUERY, limit=8)
    assert result.degraded == ()
    assert [h.chunk_id for h in result.hits] == expected_order
    for hit in result.hits:
        assert hit.score == pytest.approx(expected[hit.chunk_id])
        assert hit.ranks == {signal: ranks[signal].get(hit.chunk_id) for signal in ("vector_a", "vector_b", "fts")}
        assert hit.paths == tuple(s for s in ("vector_a", "vector_b", "fts") if ranks[s].get(hit.chunk_id) is not None)
    # The all-three-signals chunk beats the chunk ranked #1 by FTS alone:
    # champ >= 1/61 + 1/62 + 1/63 > 1/61 = ftsking, by the arithmetic.
    by_id = {h.chunk_id: h for h in result.hits}
    assert by_id[ids["ftsking"]].paths == ("fts",)
    assert by_id[ids["champ"]].paths == ("vector_a", "vector_b", "fts")
    assert by_id[ids["champ"]].score > by_id[ids["ftsking"]].score
    assert expected_order.index(ids["champ"]) < expected_order.index(ids["ftsking"])


def test_degraded_vector_a_still_answers(tmp_path):
    svc = _service(tmp_path)  # no backend, no profile anywhere
    res = svc.ingest("char-alpha", "ember lantern tide harbour keeper brews tea", source_kind="document", source_id="d", title="D")
    result = svc.rag_retrieve("char-alpha", "ember lantern tide")
    assert result.degraded == ("vector_a",)
    assert result.hits and result.hits[0].chunk_id == res.chunk_ids[0]
    assert result.hits[0].ranks["vector_a"] is None
    assert "vector_a" not in result.hits[0].paths


def test_degraded_failing_vector_a_backend(tmp_path):
    svc = _service(tmp_path, backend=FakeEmbeddingBackend(fail=True))
    svc.ingest("char-alpha", "ember lantern tide walrus words", source_kind="document", source_id="d", title="D")
    result = svc.rag_retrieve("char-alpha", "ember lantern")
    assert result.degraded == ("vector_a",)
    assert result.hits


def test_degraded_all_vector_spaces_empty_fts_only(tmp_path):
    svc = _service(tmp_path)
    res = svc.ingest("char-alpha", "ember lantern tide solitary fts answer", source_kind="document", source_id="d", title="D")
    _delete_from_b(svc, "char-alpha", res.chunk_ids[0])
    assert svc.space_counts("char-alpha").get("local|hash-ngram-1|256|1", 0) == 0
    result = svc.rag_retrieve("char-alpha", "ember lantern tide")
    assert result.degraded == ("vector_a", "vector_b")
    assert [h.chunk_id for h in result.hits] == [res.chunk_ids[0]]
    assert result.hits[0].paths == ("fts",)


def test_pinned_boost_overtakes_by_exactly_the_bonus(tmp_path):
    svc = _service(tmp_path)
    unpinned = svc.ingest("char-alpha", "quill harbor quill harbor quill harbor extra words here", source_kind="document", source_id="u", title="U")
    pinned = svc.ingest("char-alpha", "quill harbor pebble stone", source_kind="document", source_id="p", title="P", pinned=True)
    for chunk_id in (unpinned.chunk_ids[0], pinned.chunk_ids[0]):
        _delete_from_b(svc, "char-alpha", chunk_id)
    fts = svc.search_fts("char-alpha", "quill harbor", limit=10)
    fts_rank = {h.chunk_id: i + 1 for i, h in enumerate(fts)}
    assert fts_rank[unpinned.chunk_ids[0]] == 1
    assert fts_rank[pinned.chunk_ids[0]] == 2
    result = svc.rag_retrieve("char-alpha", "quill harbor")
    by_id = {h.chunk_id: h for h in result.hits}
    hit_u, hit_p = by_id[unpinned.chunk_ids[0]], by_id[pinned.chunk_ids[0]]
    # Arithmetic, not just order: raw RRF from the FTS ranks + the bonus.
    assert hit_u.score == pytest.approx(1.0 / (RRF_K + 1))
    assert hit_u.pinned is False and hit_u.pinned_bonus == 0.0
    assert hit_p.score == pytest.approx(1.0 / (RRF_K + 2) + PINNED_RRF_BONUS)
    assert hit_p.pinned is True and hit_p.pinned_bonus == PINNED_RRF_BONUS
    assert result.hits[0].chunk_id == pinned.chunk_ids[0]
    docs = {d["source_id"]: d for d in svc.list_documents("char-alpha")}
    assert docs["p"]["pinned"] == 1 and docs["u"]["pinned"] == 0


def test_determinism_and_chunk_id_tiebreak(tmp_path):
    svc_a = _service(tmp_path, backend=MarkerBackend())
    svc_none = _service(tmp_path)
    m = svc_a.ingest("char-alpha", "tiemark oboe zanzibar meadow", source_kind="document", source_id="m", title="M")
    _delete_from_b(svc_a, "char-alpha", m.chunk_ids[0])
    n = svc_none.ingest("char-alpha", "plain walnut fjord pebble", source_kind="document", source_id="n", title="N")
    # Query 'qqorigin': A embeds at origin (tiemark chunk is A rank 1, the
    # only A chunk); B's space holds only N (B rank 1); FTS matches nothing.
    # Both score exactly 1/(60+1) -> the tie breaks by chunk id.
    first = svc_a.rag_retrieve("char-alpha", "qqorigin")
    second_run = svc_a.rag_retrieve("char-alpha", "qqorigin")
    assert [h.chunk_id for h in first.hits] == [h.chunk_id for h in second_run.hits]
    assert [h.score for h in first.hits] == [h.score for h in second_run.hits]
    assert {h.chunk_id for h in first.hits} == {m.chunk_ids[0], n.chunk_ids[0]}
    assert all(h.score == pytest.approx(1.0 / (RRF_K + 1)) for h in first.hits)
    assert [h.chunk_id for h in first.hits] == sorted([m.chunk_ids[0], n.chunk_ids[0]])
    by_id = {h.chunk_id: h for h in first.hits}
    assert by_id[m.chunk_ids[0]].paths == ("vector_a",)
    assert by_id[n.chunk_ids[0]].paths == ("vector_b",)


def test_limit_applies_after_fusion(tmp_path):
    svc, ids = _seed_fusion_store(tmp_path)
    result = svc.rag_retrieve("char-alpha", QUERY, limit=1)
    assert len(result.hits) == 1
    full = svc.rag_retrieve("char-alpha", QUERY, limit=8)
    assert result.hits[0].chunk_id == full.hits[0].chunk_id


def test_pinned_column_migration_on_rag01_02_file(tmp_path):
    # Build a store file in the RAG-01/02 shape (no pinned column), by hand.
    svc = _service(tmp_path)
    path = svc.ensure_store("char-legacy")
    conn = sqlite3.connect(path)
    try:
        conn.execute("DROP TABLE rag_documents")
        conn.execute("CREATE TABLE rag_documents (id TEXT PRIMARY KEY, character_id TEXT NOT NULL, source_kind TEXT NOT NULL DEFAULT '', source_id TEXT NOT NULL DEFAULT '', title TEXT NOT NULL DEFAULT '', ingested_at TEXT NOT NULL, extractor_json TEXT NOT NULL DEFAULT '{}', chunk_size INTEGER NOT NULL DEFAULT 120, chunk_overlap INTEGER NOT NULL DEFAULT 20)")
        conn.execute("INSERT INTO rag_documents(id, character_id, source_kind, source_id, title, ingested_at) VALUES('olddoc', 'char-legacy', 'document', 'old', 'Old', '2026-01-01T00:00:00+00:00')")
        conn.execute("INSERT INTO rag_chunks(id, document_id, chunk_index, text, character_id, created_at) VALUES('oldchunk', 'olddoc', 0, 'ember lantern tide old words', 'char-legacy', '2026-01-01T00:00:00+00:00')")
        conn.execute("INSERT INTO rag_fts(text, chunk_id, document_id, character_id) VALUES('ember lantern tide old words', 'oldchunk', 'olddoc', 'char-legacy')")
        conn.commit()
    finally:
        conn.close()
    # The next open must add the column defensively; old rows read pinned=0.
    svc.ingest("char-legacy", "ember lantern tide fresh pinned words", source_kind="document", source_id="new", title="New", pinned=True)
    cols = {r[1] for r in sqlite3.connect(path).execute("PRAGMA table_info(rag_documents)")}
    assert "pinned" in cols
    docs = {d["source_id"]: d for d in svc.list_documents("char-legacy")}
    assert docs["old"]["pinned"] == 0 and docs["new"]["pinned"] == 1
    result = svc.rag_retrieve("char-legacy", "ember lantern tide")
    assert result.hits  # fusion runs over the migrated file
