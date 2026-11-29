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
