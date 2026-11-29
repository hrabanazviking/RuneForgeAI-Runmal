"""RAG-06: endless mechanics - backfill ledger, tombstone, VACUUM, no cap.

Hermetic battery (FakeEmbeddingBackend spaces; the REAL 100k scale run
is scripts/rag06_proof.py). Real on-disk SQLite throughout. Covers:
- backfill resume: a run stopped after batch 1 (max_batches seam) and a
  run whose backend FAILS mid-flight both leave a persisted cursor;
  a FRESH service instance resumes and completes; per-space count ==
  chunk count exactly; re-running a completed backfill is a no-op.
- backfill into a SECOND backend's space while the first space (and
  fused retrieval) keeps serving throughout.
- tombstone: after delete_document, the document's chunks are
  unfindable by FTS, Vector A KNN, Vector B KNN and fused rag_retrieve;
  other documents untouched; registry counts true.
- VACUUM op: runs as explicit maintenance, file intact, counts true.
- no-cap: a few hundred documents ingest with no gate; plus the grep
  audit - no MAX-style ingest-cap constant exists in the RAG path.
"""

from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path

import pytest

from runmal.backends.embeddings import EmbeddingProvenance, FakeEmbeddingBackend
from runmal.db.migrate import migrate_to_head
from runmal.lorebooks.vector_match import LocalEmbeddingBackend
from runmal.memory.rag_service import RagService

B_PROV = LocalEmbeddingBackend().provenance
B_KEY = "local|hash-ngram-1|256|1"
A_PROV = EmbeddingProvenance(provider="fake", model="fake-embed-1", dims=8, version="1")
A_KEY = "fake|fake-embed-1|8|1"
C_PROV = EmbeddingProvenance(provider="fake", model="fake-embed-2", dims=8, version="1")
C_KEY = "fake|fake-embed-2|8|1"


def _service(tmp_path, backend=None):
    main_db = tmp_path / "runmal.db"
    if not main_db.exists():
        migrate_to_head(main_db)
    return RagService(tmp_path, embedding_backend=backend)


def _fake(model="fake-embed-1"):
    return FakeEmbeddingBackend(dims=8, model=model)


def _fake_vec(text, model="fake-embed-1"):
    return asyncio.run(_fake(model).embed([text])).vectors[0]


def _registry(svc, character_id):
    row = svc.get_registry_row(character_id)
    assert row is not None
    return row, json.loads(row["space_counts_json"])


def _ingest_n(svc, character_id, n, prefix):
    ids = []
    for i in range(n):
        res = svc.ingest(character_id, f"{prefix} entry {i} harbour lantern tide compass entry {i}", source_kind="document", source_id=f"{prefix}-{i}", title=f"{prefix} {i}")
        ids.extend(res.chunk_ids)
    return ids


def test_backfill_resume_after_stop_and_failure(tmp_path):
    svc = _service(tmp_path)  # no Vector A: chunks exist, space C absent
    chunk_ids = _ingest_n(svc, "char-alpha", 10, "resume")
    assert svc.space_counts("char-alpha").get(B_KEY) == 10
    assert C_KEY not in svc.space_counts("char-alpha")
    # Run 1: stopped after batch 1 (the kill seam).
    job = svc.backfill_space("char-alpha", _fake("fake-embed-2"), C_PROV, batch_size=2, max_batches=1)
    assert job.status == "running"
    assert job.processed_count == 2 and job.total_count == 10
    assert job.cursor == sorted(chunk_ids)[1]
    assert job.space_key == C_KEY and job.provider == "fake" and job.dims == 8
    assert svc.space_counts("char-alpha")[C_KEY] == 2
    # The ledger is queryable from a FRESH instance (state is on disk).
    svc2 = _service(tmp_path)
    status = svc2.backfill_status("char-alpha", provenance=C_PROV)
    assert status is not None and status.id == job.id and status.status == "running"
    assert svc2.get_backfill_job("char-alpha", job.id).cursor == job.cursor
    # Run 2: a failing backend leaves the cursor where it stopped.
    with pytest.raises(Exception):
        svc2.backfill_space("char-alpha", FakeEmbeddingBackend(dims=8, model="fake-embed-2", fail=True), C_PROV, batch_size=2)
    after_fail = svc2.backfill_status("char-alpha", provenance=C_PROV)
    assert after_fail.status == "running" and after_fail.processed_count == 2
    assert svc2.space_counts("char-alpha")[C_KEY] == 2
    # Run 3: resume with a fresh instance completes exactly.
    svc3 = _service(tmp_path)
    done = svc3.backfill_space("char-alpha", _fake("fake-embed-2"), C_PROV, batch_size=2)
    assert done.status == "complete" and done.processed_count == 10
    assert done.cursor == sorted(chunk_ids)[-1]
    counts = svc3.space_counts("char-alpha")
    assert counts[C_KEY] == 10 and counts[B_KEY] == 10
    row, reg = _registry(svc3, "char-alpha")
    assert reg["chunks"] == 10 and reg["spaces"][C_KEY] == 10
    # The new space actually answers.
    hits = svc3.search_vector("char-alpha", _fake_vec("resume entry 3 harbour lantern", "fake-embed-2"), provenance=C_PROV, limit=10)
    assert hits
    # Re-running a completed backfill is a no-op (no duplicates).
    again = svc3.backfill_space("char-alpha", _fake("fake-embed-2"), C_PROV, batch_size=2)
    assert again.status == "complete" and again.id == done.id
    assert svc3.space_counts("char-alpha")[C_KEY] == 10


def test_backfill_second_space_while_first_serves(tmp_path):
    svc = _service(tmp_path, backend=_fake())  # Vector A + B at ingest
    _ingest_n(svc, "char-beta", 6, "serve")
    counts = svc.space_counts("char-beta")
    assert counts[A_KEY] == 6 and counts[B_KEY] == 6
    before = svc.rag_retrieve("char-beta", "harbour lantern tide", limit=8)
    assert before.hits and "vector_a" not in before.degraded
    # Partial backfill of space C: retrieval keeps serving throughout.
    job = svc.backfill_space("char-beta", _fake("fake-embed-2"), C_PROV, batch_size=2, max_batches=1)
    assert job.status == "running"
    during = svc.rag_retrieve("char-beta", "harbour lantern tide", limit=8)
    assert during.hits
    done = svc.backfill_space("char-beta", _fake("fake-embed-2"), C_PROV, batch_size=2)
    assert done.status == "complete"
    after = svc.rag_retrieve("char-beta", "harbour lantern tide", limit=8)
    assert after.hits and "vector_a" not in after.degraded
    counts = svc.space_counts("char-beta")
    assert counts[A_KEY] == 6 and counts[B_KEY] == 6 and counts[C_KEY] == 6


def test_tombstone_delete_unfindable_by_every_signal(tmp_path):
    svc = _service(tmp_path, backend=_fake())
    victim = svc.ingest("char-gamma", "zanzibar quixotic wombat dances under ultraviolet moonlight", source_kind="document", source_id="victim", title="Victim")
    keeper = svc.ingest("char-gamma", "harbour keeper brews ember tea beside the tide gauge", source_kind="document", source_id="keeper", title="Keeper")
    victim_chunks = set(victim.chunk_ids)
    result = svc.delete_document("char-gamma", victim.document_id)
    assert result is not None and result["chunk_count"] == len(victim_chunks)
    # FTS signal.
    assert svc.search_fts("char-gamma", "zanzibar quixotic wombat", limit=10) == []
    # Vector A KNN signal.
    a_hits = svc.search_vector("char-gamma", _fake_vec("zanzibar quixotic wombat dances"), provenance=A_PROV, limit=50)
    assert not victim_chunks.intersection(h.chunk_id for h in a_hits)
    # Vector B KNN signal.
    b_hits = svc.search_vector("char-gamma", "zanzibar quixotic wombat", provenance=B_PROV, limit=50)
    assert not victim_chunks.intersection(h.chunk_id for h in b_hits)
    # Fused retrieval.
    fused = svc.rag_retrieve("char-gamma", "zanzibar quixotic wombat ultraviolet", limit=8)
    assert not victim_chunks.intersection(h.chunk_id for h in fused.hits)
    assert all(h.document_id != victim.document_id for h in fused.hits)
    # The other document is untouched on every signal.
    assert svc.search_fts("char-gamma", "harbour keeper ember", limit=10)
    fused2 = svc.rag_retrieve("char-gamma", "harbour keeper ember tea", limit=8)
    assert any(h.chunk_id == keeper.chunk_ids[0] for h in fused2.hits)
    # Registry counts are true.
    row, reg = _registry(svc, "char-gamma")
    assert row["document_count"] == 1 and row["chunk_count"] == 1
    assert reg["documents"] == 1 and reg["chunks"] == 1
    assert reg["spaces"].get(A_KEY) == 1 and reg["spaces"].get(B_KEY) == 1
    assert svc.space_counts("char-gamma") == reg["spaces"]


def test_vacuum_store_maintenance(tmp_path):
    svc = _service(tmp_path, backend=_fake())
    doomed = []
    for i in range(6):
        res = svc.ingest("char-delta", f"vacuum filler document {i} " + ("ballast " * 40) + f" tail {i}", source_kind="document", source_id=f"v-{i}", title=f"V{i}")
        if i < 4:
            doomed.append(res.document_id)
    for doc_id in doomed:
        svc.delete_document("char-delta", doc_id)
    out = svc.vacuum_store("char-delta")
    assert out["vacuumed"] is True and out["size_bytes"] > 0
    assert out["size_bytes"] == svc.store_path("char-delta").stat().st_size
    # File still opens; search + counts intact; registry row intact.
    assert svc.search_fts("char-delta", "vacuum filler", limit=10)
    row, reg = _registry(svc, "char-delta")
    assert row["document_count"] == 2 and reg["chunks"] == row["chunk_count"]
    assert svc.space_counts("char-delta") == reg["spaces"]
    fused = svc.rag_retrieve("char-delta", "vacuum filler document", limit=8)
    assert fused.hits
    with pytest.raises(FileNotFoundError):
        svc.vacuum_store("char-never-existed")


def test_no_cap_ingest_and_grep_audit(tmp_path):
    svc = _service(tmp_path)  # Vector B only, for speed
    n = 300
    _ingest_n(svc, "char-epsilon", n, "nocap")
    docs = svc.list_documents("char-epsilon")
    assert len(docs) == n
    row, reg = _registry(svc, "char-epsilon")
    assert row["document_count"] == n and row["chunk_count"] == n
    assert reg["spaces"].get(B_KEY) == n
    # Grep audit (recorded in full in the slice report): no constant in
    # the RAG ingest path caps documents or chunks. Retrieval knobs
    # (SIGNAL_LIMIT, the fused limit, the router's le=50 query bound)
    # bound one query's work - they are not ingest caps and must not be
    # classified as such; what must NOT exist is a MAX-style gate.
    src = Path(__file__).resolve().parent.parent / "src" / "runmal" / "memory"
    for name in ("rag_service.py", "rag_router.py"):
        text = (src / name).read_text()
        caps = re.findall(r"\bMAX_[A-Z_]*(?:DOC|CHUNK|STORE|INGEST)[A-Z_]*\b", text)
        assert caps == [], (name, caps)
        assert "MAX_DOCUMENTS" not in text and "MAX_CHUNKS" not in text
