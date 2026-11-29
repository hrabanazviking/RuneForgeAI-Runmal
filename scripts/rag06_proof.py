#!/usr/bin/env python3
"""RAG-06 REAL scale proof: 100,000-chunk store on purplelongship.

Builds a synthetic store for a scratch character in a scratch dir
(~/rag-tmp by default - never in the repo): 100,000 documents of
varied synthetic text, chunked at the production 120/20 (each doc is
110 words, so exactly one chunk per document - asserted), FTS +
Vector B (in-tree local provider) indexed for ALL 100k chunks, the
Vector B indexing done through the RAG-06 backfill ledger itself.
Vector A (real Ollama nomic-embed-text; base URL from the OLLAMA_HOST
env var ONLY, never a literal) is measured first on 1,000 chunks: if
the extrapolated full-100k time is <= ~30 min, A is indexed for all
100k (via backfill_space); otherwise A is indexed for the largest
round subset that measurement allows in ~30 min and the subset +
measurement are printed (honesty over symmetry).
Then: >=100 distinct rag_retrieve queries against the 100k store
(p50/p95; budget p95 < 250 ms on this box), the store file size, and
peak RSS of a retrieve-only process against the 100k store vs the
same process against a 1,000-chunk store (RAM flatness).
Every number is printed. A missed budget is a FINDING, printed as such.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import random
import resource
import shutil
import sqlite3
import statistics
import subprocess
import sys
import time
import uuid
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src"))

TOTAL_CHUNKS = 100_000
SMALL_CHUNKS = 1_000
A_TIME_BUDGET_S = 30 * 60
A_PROV_DIMS = 768
WORDS_PER_DOC = 110

_VOCAB = (
    "harbour tide lantern compass sailor anchor copper kettle voyage "
    "fjord glacier ember saga rune harbourmaster skerry lighthouse "
    "winter summer market forest stone iron silver timber wool "
    "river mountain valley island bridge tower garden orchard "
    "falcon raven wolf bear salmon trout eagle owl crane "
    "north south east west storm calm frost thaw rain snow"
).split()


def doc_text(index: int) -> str:
    rng = random.Random(index * 7919 + 13)
    words = [rng.choice(_VOCAB) for _ in range(WORDS_PER_DOC - 2)]
    words.insert(rng.randrange(len(words)), f"uniqueterm{index:06d}")
    words.append(f"doctoken{index:06d}")
    return " ".join(words)


def build_store(svc, character_id: str, n_docs: int) -> list:
    """Bulk-build chunks + FTS at production chunking; returns chunk ids."""
    from runmal.memory.ingestion import chunk_text

    svc.ensure_store(character_id)
    path = svc.store_path(character_id)
    conn = sqlite3.connect(path)
    chunk_ids: list = []
    now = "2026-11-29T00:00:00+00:00"
    try:
        batch_docs, batch_chunks, batch_fts = [], [], []
        for i in range(n_docs):
            text = doc_text(i)
            pieces = chunk_text(text, size=120, overlap=20)
            assert len(pieces) == 1, (i, len(pieces))
            doc_id = uuid.uuid4().hex
            chunk_id = uuid.uuid4().hex
            batch_docs.append((doc_id, character_id, "document", f"scale-{i}", f"Scale doc {i}", now, "{}", 120, 20, 0))
            batch_chunks.append((chunk_id, doc_id, 0, pieces[0], character_id, now))
            batch_fts.append((pieces[0], chunk_id, doc_id, character_id))
            chunk_ids.append(chunk_id)
            if len(batch_docs) >= 5000:
                with conn:
                    conn.executemany("INSERT INTO rag_documents(id, character_id, source_kind, source_id, title, ingested_at, extractor_json, chunk_size, chunk_overlap, pinned) VALUES(?,?,?,?,?,?,?,?,?,?)", batch_docs)
                    conn.executemany("INSERT INTO rag_chunks(id, document_id, chunk_index, text, character_id, created_at) VALUES(?,?,?,?,?,?)", batch_chunks)
                    conn.executemany("INSERT INTO rag_fts(text, chunk_id, document_id, character_id) VALUES(?,?,?,?)", batch_fts)
                batch_docs, batch_chunks, batch_fts = [], [], []
        if batch_docs:
            with conn:
                conn.executemany("INSERT INTO rag_documents(id, character_id, source_kind, source_id, title, ingested_at, extractor_json, chunk_size, chunk_overlap, pinned) VALUES(?,?,?,?,?,?,?,?,?,?)", batch_docs)
                conn.executemany("INSERT INTO rag_chunks(id, document_id, chunk_index, text, character_id, created_at) VALUES(?,?,?,?,?,?)", batch_chunks)
                conn.executemany("INSERT INTO rag_fts(text, chunk_id, document_id, character_id) VALUES(?,?,?,?)", batch_fts)
    finally:
        conn.close()
    svc._sync_registry_counts(character_id)
    return chunk_ids


def rss_probe(data_dir: Path, character_id: str) -> int:
    from runmal.memory.rag_service import RagService

    svc = RagService(data_dir)
    for i in range(30):
        svc.rag_retrieve(character_id, f"harbour tide uniqueterm{i * 3333:06d} lantern", limit=8)
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss


class FreshOllama:
    """Ollama backend whose httpx client is created per embed call.

    A single OllamaEmbeddingBackend owns one AsyncClient bound to the
    first event loop that uses it; calling asyncio.run() per batch
    (the naive pattern) dies with 'Event loop is closed' on the second
    batch. Production code builds a fresh backend per embed (the
    profile machinery), so this wrapper mirrors production exactly.
    """

    def __init__(self, base_url: str, model: str = "nomic-embed-text"):
        self._base_url = base_url
        self._model = model

    async def embed(self, texts):
        from runmal.backends.embeddings import OllamaEmbeddingBackend

        backend = OllamaEmbeddingBackend(base_url=self._base_url, model=self._model)
        try:
            return await backend.embed(texts)
        finally:
            await backend._client.aclose()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--data-dir", type=Path, default=Path.home() / "rag-tmp" / "rag06-proof-data")
    ap.add_argument("--rss-probe", action="store_true")
    ap.add_argument("--character", default="rag06-scale")
    ap.add_argument("--skip-build", action="store_true", help="reuse an existing built store in --data-dir (rerun after a partial failure)")
    args = ap.parse_args()
    if args.rss_probe:
        print(f"RSS_PROBE_KB {rss_probe(args.data_dir, args.character)}")
        return 0
    base_url = os.environ.get("OLLAMA_HOST", "")
    if not base_url:
        print("FAIL: OLLAMA_HOST env var is required (the Ollama base URL lives in config/env, never in code)")
        return 1
    if args.data_dir.exists() and not args.skip_build:
        shutil.rmtree(args.data_dir)
    args.data_dir.mkdir(parents=True, exist_ok=True)
    from runmal.backends.embeddings import EmbeddingProvenance, OllamaEmbeddingBackend
    from runmal.db.migrate import migrate_to_head
    from runmal.lorebooks.vector_match import LocalEmbeddingBackend
    from runmal.memory.rag_service import RagService
    from runmal.memory.vectorstore import SqliteVecVectorStore

    migrate_to_head(args.data_dir / "runmal.db")
    svc = RagService(args.data_dir)
    char = "rag06-scale"
    small = "rag06-small"
    print(f"data_dir={args.data_dir}", flush=True)
    local = LocalEmbeddingBackend()
    reuse = False
    if args.skip_build and svc.store_path(char).exists():
        existing = svc.space_counts(char)
        chk = sqlite3.connect(svc.store_path(char))
        try:
            n_chunks = chk.execute("SELECT COUNT(*) FROM rag_chunks").fetchone()[0]
        finally:
            chk.close()
        reuse = n_chunks == TOTAL_CHUNKS and existing.get("local|hash-ngram-1|256|1") == TOTAL_CHUNKS
    if reuse:
        print(f"skip_build: reusing existing store ({TOTAL_CHUNKS} chunks, Vector B complete)", flush=True)
        if svc.space_counts(small).get("local|hash-ngram-1|256|1", 0) < SMALL_CHUNKS:
            build_store(svc, small, SMALL_CHUNKS)
            svc.backfill_space(small, local, local.provenance, batch_size=512)
    else:
        t0 = time.monotonic()
        chunk_ids = build_store(svc, char, TOTAL_CHUNKS)
        print(f"build_chunks_fts: {TOTAL_CHUNKS} chunks in {time.monotonic() - t0:.1f}s", flush=True)
        build_store(svc, small, SMALL_CHUNKS)
        print(f"build_small_store: {SMALL_CHUNKS} chunks", flush=True)
        # Vector B for ALL 100k, through the RAG-06 backfill ledger itself.
        t0 = time.monotonic()
        job_b = svc.backfill_space(char, local, local.provenance, batch_size=512)
        b_secs = time.monotonic() - t0
        counts = svc.space_counts(char)
        print(f"vector_b_backfill: job_status={job_b.status} processed={job_b.processed_count}/{job_b.total_count} space_count={counts.get('local|hash-ngram-1|256|1')} in {b_secs:.1f}s", flush=True)
        svc.backfill_space(small, local, local.provenance, batch_size=512)
    # Vector A: measure throughput on 1,000 chunks first.
    backend_a = FreshOllama(base_url)
    prov_a = EmbeddingProvenance(provider="ollama", model="nomic-embed-text", dims=A_PROV_DIMS, version="1")
    conn = sqlite3.connect(svc.store_path(char))
    try:
        sample = conn.execute("SELECT id, text FROM rag_chunks ORDER BY id LIMIT 1000").fetchall()
        ordered_ids = [r[0] for r in conn.execute("SELECT id FROM rag_chunks ORDER BY id").fetchall()]
        text_by_id = dict(conn.execute("SELECT id, text FROM rag_chunks").fetchall()) if False else None
    finally:
        conn.close()
    t0 = time.monotonic()
    measured_vectors = []
    for start in range(0, len(sample), 100):
        batch = [r[1] for r in sample[start:start + 100]]
        result = asyncio.run(backend_a.embed(batch))
        measured_vectors.extend(result.vectors)
    measure_secs = time.monotonic() - t0
    per_chunk = measure_secs / len(sample)
    extrapolated = per_chunk * TOTAL_CHUNKS
    print(f"vector_a_measure: 1000 chunks embedded in {measure_secs:.2f}s -> {per_chunk * 1000:.1f} ms/chunk; extrapolated full-100k = {extrapolated:.0f}s (budget {A_TIME_BUDGET_S}s)")
    if extrapolated <= A_TIME_BUDGET_S:
        a_target = TOTAL_CHUNKS
    else:
        a_target = max(1000, int(A_TIME_BUDGET_S / per_chunk // 1000) * 1000)
    print(f"vector_a_decision: indexing Vector A for {a_target} of {TOTAL_CHUNKS} chunks")
    t0 = time.monotonic()
    if a_target >= TOTAL_CHUNKS:
        job_a = svc.backfill_space(char, backend_a, prov_a, batch_size=256)
        print(f"vector_a_backfill: job_status={job_a.status} processed={job_a.processed_count}/{job_a.total_count} in {time.monotonic() - t0:.1f}s")
    else:
        store = SqliteVecVectorStore(svc.store_path(char))
        try:
            done = 0
            pending = [(cid, vec) for (cid, _t), vec in zip(sample, measured_vectors)]
            for cid, vec in pending:
                store.insert(prov_a, cid, vec)
            done += len(pending)
            rest = ordered_ids[len(sample):a_target]
            for start in range(0, len(rest), 100):
                batch_ids = rest[start:start + 100]
                c2 = sqlite3.connect(svc.store_path(char))
                try:
                    texts = [c2.execute("SELECT text FROM rag_chunks WHERE id=?", (cid,)).fetchone()[0] for cid in batch_ids]
                finally:
                    c2.close()
                result = asyncio.run(backend_a.embed(texts))
                for cid, vec in zip(batch_ids, result.vectors, strict=True):
                    store.insert(prov_a, cid, vec)
                done += len(batch_ids)
        finally:
            store.close()
        print(f"vector_a_subset_index: {done} chunks indexed directly in {time.monotonic() - t0:.1f}s")
    svc._sync_registry_counts(char)
    counts = svc.space_counts(char)
    print(f"final_space_counts: {json.dumps(counts, sort_keys=True)}")
    size = svc.store_path(char).stat().st_size
    print(f"store_file_size_bytes: {size} ({size / 1e6:.1f} MB)")
    # Latency: >=100 distinct queries, Vector A live via injected backend.
    svc_a = RagService(args.data_dir, embedding_backend=backend_a)
    queries = []
    for i in range(120):
        doc_idx = (i * 829) % TOTAL_CHUNKS
        queries.append(f"uniqueterm{doc_idx:06d} harbour tide lantern")
    for q in queries[:5]:
        svc_a.rag_retrieve(char, q, limit=8)
    latencies = []
    sample_result = None
    for q in queries:
        t0 = time.monotonic()
        res = svc_a.rag_retrieve(char, q, limit=8)
        latencies.append((time.monotonic() - t0) * 1000.0)
        sample_result = res
    latencies.sort()
    p50 = statistics.median(latencies)
    p95 = latencies[max(0, int(0.95 * len(latencies)) - 1)]
    print(f"latency_queries: {len(latencies)} distinct queries; sample_degraded={list(sample_result.degraded) if sample_result else 'n/a'} sample_hits={len(sample_result.hits) if sample_result else 'n/a'}")
    print(f"latency_ms: p50={p50:.1f} p95={p95:.1f} max={latencies[-1]:.1f}")
    print(f"BUDGET p95<250ms: {'MET' if p95 < 250 else 'NOT MET'} (p95={p95:.1f} ms)")
    # RAM flatness: retrieve-only child processes.
    for label, ch in (("100k", char), ("1k", small)):
        out = subprocess.run([sys.executable, str(Path(__file__).resolve()), "--rss-probe", "--data-dir", str(args.data_dir), "--character", ch], capture_output=True, text=True, env={**os.environ, "PYTHONPATH": str(REPO / "src")})
        line = [ln for ln in out.stdout.splitlines() if ln.startswith("RSS_PROBE_KB")]
        print(f"rss_{label}: {line[0] if line else 'FAILED ' + out.stdout[-200:] + out.stderr[-200:]}")
    print("RAG06_PROOF_DONE")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
