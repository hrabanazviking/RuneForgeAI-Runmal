"""RAG-02: multi-space vector indexing.

Vector A (profile-resolved backend; FakeEmbeddingBackend injected
for the hermetic battery - the REAL Ollama A path is proven by
scripts/rag02_proof.py) and Vector B (in-tree local hash-ngram-1),
one vec0 space per provenance inside the SAME per-character file.
Provenance isolation (INV-019), dims-mismatch, replace-on-reingest,
honest degradation when Vector A is absent, true registry counts,
per-character separation. Real on-disk SQLite throughout.
"""

from __future__ import annotations

import json

import pytest

from runmal.backends.embeddings import EmbeddingProvenance, FakeEmbeddingBackend
from runmal.db.migrate import migrate_to_head
from runmal.lorebooks.vector_match import LocalEmbeddingBackend
from runmal.memory.rag_service import RagService
from runmal.memory.vectorstore import SqliteVecVectorStore

B_PROV = LocalEmbeddingBackend().provenance
A_PROV = EmbeddingProvenance(provider="fake", model="fake-embed-1", dims=8, version="1")
B_KEY = "local|hash-ngram-1|256|1"
A_KEY = "fake|fake-embed-1|8|1"


def _service(tmp_path, backend=None):
    main_db = tmp_path / "runmal.db"
    migrate_to_head(main_db)
    return RagService(tmp_path, embedding_backend=backend)


def _fake():
    return FakeEmbeddingBackend(dims=8, model="fake-embed-1")


def _registry_spaces(svc, character_id):
    row = svc.get_registry_row(character_id)
    assert row is not None
    return json.loads(row["space_counts_json"])


def test_vector_b_indexes_with_no_ollama_configured(tmp_path):
    svc = _service(tmp_path)  # no backend, no character row, no profile
    result = svc.ingest("char-alpha", "The harbour keeper brews ember tea at dawn beside the tide gauge", source_kind="document", source_id="doc-1", title="Harbour")
    assert len(result.chunk_ids) == 1
    counts = svc.space_counts("char-alpha")
    assert counts.get(B_KEY) == 1
    assert A_KEY not in counts
    hits = svc.search_vector("char-alpha", "ember tea", provenance=B_PROV, limit=5)
    assert hits and hits[0].chunk_id == result.chunk_ids[0]


def test_vector_a_absence_degrades_honestly(tmp_path):
    svc = _service(tmp_path)
    result = svc.ingest("char-alpha", "degradation honesty quokka text", source_kind="document", source_id="d", title="Deg")
    assert result.chunk_ids  # ingest succeeded
    assert any(n.startswith("vector_a:") for n in result.not_indexed), result.not_indexed
    assert result.space_counts.get(B_KEY) == 1
    assert A_KEY not in result.space_counts
    spaces = _registry_spaces(svc, "char-alpha")
    assert spaces["spaces"].get(B_KEY) == 1 and A_KEY not in spaces["spaces"]


def test_failing_vector_a_backend_degrades_not_crashes(tmp_path):
    svc = _service(tmp_path, backend=FakeEmbeddingBackend(fail=True))
    result = svc.ingest("char-alpha", "failing backend still ingests walrus words", source_kind="document", source_id="d", title="Fail")
    assert result.chunk_ids
    assert any(n.startswith("vector_a:") for n in result.not_indexed)
    assert svc.space_counts("char-alpha").get(B_KEY) == 1


def test_provenance_isolation_both_directions(tmp_path):
    svc_a = _service(tmp_path, backend=_fake())
    svc_none = _service(tmp_path)
    # Chunk X: indexed under A and B, then its B vector is removed ->
    # it lives ONLY in space A. A B-space query must never return it.
    res_x = svc_a.ingest("char-alpha", "xylophone quasar zebrafish distinctive alpha content", source_kind="document", source_id="x", title="X")
    chunk_x = res_x.chunk_ids[0]
    store = SqliteVecVectorStore(svc_a.store_path("char-alpha"))
    store.delete(B_PROV, chunk_x)
    store.close()
    assert svc_a.space_counts("char-alpha")[B_KEY] == 0
    b_hits = svc_a.search_vector("char-alpha", "xylophone quasar zebrafish", provenance=B_PROV, limit=5)
    assert chunk_x not in [h.chunk_id for h in b_hits]
    a_vec = _fake_vec("xylophone quasar zebrafish distinctive alpha content")
    a_hits = svc_a.search_vector("char-alpha", a_vec, provenance=A_PROV, limit=5)
    assert chunk_x in [h.chunk_id for h in a_hits]
    # Chunk Y: ingested with NO Vector A -> lives ONLY in space B.
    # An A-space query must never return it.
    res_y = svc_none.ingest("char-alpha", "yellow yak yogurt yonder distinctive beta content", source_kind="document", source_id="y", title="Y")
    chunk_y = res_y.chunk_ids[0]
    y_vec = _fake_vec("yellow yak yogurt yonder distinctive beta content")
    a_hits2 = svc_none.search_vector("char-alpha", y_vec, provenance=A_PROV, limit=5)
    assert chunk_y not in [h.chunk_id for h in a_hits2]
    b_hits2 = svc_none.search_vector("char-alpha", "yellow yak yogurt", provenance=B_PROV, limit=5)
    assert chunk_y in [h.chunk_id for h in b_hits2]


def _fake_vec(text):
    import asyncio
    return asyncio.run(_fake().embed([text])).vectors[0]


def test_dims_mismatch_raises(tmp_path):
    svc = _service(tmp_path, backend=_fake())
    svc.ingest("char-alpha", "dims mismatch probe content", source_kind="document", source_id="d", title="Dims")
    store = SqliteVecVectorStore(svc.store_path("char-alpha"))
    try:
        with pytest.raises(ValueError):
            store.insert(A_PROV, "bad-chunk", (1.0, 2.0, 3.0))
    finally:
        store.close()
    with pytest.raises(ValueError):
        svc.search_vector("char-alpha", (1.0, 2.0), provenance=B_PROV, limit=5)


def test_replace_on_reingest_no_duplicates(tmp_path):
    svc = _service(tmp_path, backend=_fake())
    text = "replaceable otter manuscript with amber lanterns"
    first = svc.ingest("char-alpha", text, source_kind="document", source_id="same-doc", title="Same")
    counts_first = svc.space_counts("char-alpha")
    second = svc.ingest("char-alpha", text, source_kind="document", source_id="same-doc", title="Same")
    counts_second = svc.space_counts("char-alpha")
    assert counts_first == counts_second
    assert counts_second[A_KEY] == 1 and counts_second[B_KEY] == 1
    assert len(svc.list_documents("char-alpha")) == 1
    # Old chunk ids are gone from every space; no duplicate chunk ids.
    store = SqliteVecVectorStore(svc.store_path("char-alpha"))
    try:
        assert store.count(A_PROV) == 1 and store.count(B_PROV) == 1
    finally:
        store.close()
    hits = svc.search_vector("char-alpha", "amber lanterns", provenance=B_PROV, limit=5)
    assert [h.chunk_id for h in hits] == [second.chunk_ids[0]]
    assert first.chunk_ids[0] not in [h.chunk_id for h in hits]


def test_registry_counts_true_after_mixed_ingests(tmp_path):
    svc_a = _service(tmp_path, backend=_fake())
    svc_none = _service(tmp_path)
    svc_a.ingest("char-alpha", "mixed ingest one mango telescope", source_kind="document", source_id="m1", title="M1")
    svc_none.ingest("char-alpha", "mixed ingest two papaya telescope", source_kind="document", source_id="m2", title="M2")
    svc_a.ingest("char-alpha", "mixed ingest three kiwi telescope", source_kind="document", source_id="m3", title="M3")
    spaces = _registry_spaces(svc_a, "char-alpha")
    assert spaces["documents"] == 3 and spaces["chunks"] == 3
    assert spaces["spaces"][A_KEY] == 2  # only the two A-ingested docs
    assert spaces["spaces"][B_KEY] == 3  # B indexes every chunk
    assert svc_a.space_counts("char-alpha") == spaces["spaces"]


def test_two_characters_spaces_fully_separate(tmp_path):
    svc = _service(tmp_path, backend=_fake())
    ra = svc.ingest("char-alpha", "alphaonly wombat semaphore secret", source_kind="document", source_id="a", title="A")
    rb = svc.ingest("char-beta", "betaonly herring semaphore secret", source_kind="document", source_id="b", title="B")
    assert svc.space_counts("char-alpha") == {A_KEY: 1, B_KEY: 1}
    assert svc.space_counts("char-beta") == {A_KEY: 1, B_KEY: 1}
    hits_beta = svc.search_vector("char-beta", "alphaonly wombat", provenance=B_PROV, limit=5)
    assert ra.chunk_ids[0] not in [h.chunk_id for h in hits_beta]
    hits_alpha = svc.search_vector("char-alpha", "alphaonly wombat", provenance=B_PROV, limit=5)
    assert hits_alpha and hits_alpha[0].chunk_id == ra.chunk_ids[0]
    assert rb.chunk_ids[0] not in [h.chunk_id for h in hits_alpha]
