#!/usr/bin/env python3
"""SPD-00 RAG SPEED RUN measurement harness over the RAG-06 100k store.

Reusable bench: end-to-end rag_retrieve latency by the RAG-06 method
(5 warm-up + N distinct queries, limit=8, query shape mirrored from
scripts/rag06_proof.py) with Vector A served by an injected
fixed-vector backend (isolates the retrieve path from Ollama HTTP),
plus a per-signal split (FTS / Vector B string / Vector A fixed
vector, limit=50 each) and verify-once checks: stored-norm sampling
per space, a GIL scaling test (two concurrent raw vec0 KNNs on
separate connections vs sequential), and a bounded-KNN sanity check.
Machine load + MemAvailable are printed at run start. If the store
file is missing this script exits with a clear message; it never
rebuilds the store (that is the rag06 road's job).
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import statistics
import struct
import sys
import threading
import time
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src"))

TOTAL_CHUNKS = 100_000
PROV_A_DIMS = 768


def _loadavg() -> str:
    try:
        return Path("/proc/loadavg").read_text().strip()
    except OSError:
        return "unavailable"


def _mem_available_kb() -> str:
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            if line.startswith("MemAvailable:"):
                return line.split()[1]
    except OSError:
        pass
    return "unavailable"


def _vec_conn(path):
    """sqlite3 connection with the sqlite-vec extension loaded (vec0 tables)."""
    import sqlite_vec

    conn = sqlite3.connect(path)
    conn.enable_load_extension(True)
    sqlite_vec.load(conn)
    conn.enable_load_extension(False)
    return conn


def _percentile_index(sorted_vals, frac):
    return sorted_vals[max(0, int(frac * len(sorted_vals)) - 1)]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--data-dir", type=Path, default=Path.home() / "rag-tmp" / "rag06-proof-data")
    ap.add_argument("--character", default="rag06-scale")
    ap.add_argument("--queries", type=int, default=120)
    ap.add_argument("--warmup", type=int, default=5)
    args = ap.parse_args()

    from runmal.backends.embeddings import (
        EmbeddingBackend,
        EmbeddingModelInfo,
        EmbeddingProvenance,
        EmbeddingResult,
    )
    from runmal.backends.models import HealthStatus
    from runmal.memory.rag_service import RagService
    from runmal.memory.vectorstore import SqliteVecVectorStore

    svc_probe = RagService(args.data_dir)
    store_file = svc_probe.store_path(args.character)
    if not store_file.exists():
        print(f"FAIL: store file missing: {store_file} — build it via scripts/rag06_proof.py first (this harness never rebuilds it)")
        return 1

    print(f"data_dir={args.data_dir}")
    print(f"character={args.character}")
    print(f"loadavg: {_loadavg()}")
    print(f"MemAvailable_kB: {_mem_available_kb()}")
    size = store_file.stat().st_size
    print(f"store_file_size_bytes: {size} ({size / 1e6:.1f} MB)")
    counts = svc_probe.space_counts(args.character)
    print(f"space_counts: {json.dumps(counts, sort_keys=True)}")

    prov_a = EmbeddingProvenance(provider="ollama", model="nomic-embed-text", dims=PROV_A_DIMS, version="1")
    prov_b = EmbeddingProvenance(provider="local", model="hash-ngram-1", dims=256, version="1")

    # Fixed Vector A query vector: one real stored vector from space A.
    conn = _vec_conn(store_file)
    try:
        spaces = conn.execute("SELECT space_key, dims, tbl FROM vec_spaces ORDER BY space_key").fetchall()
        tbl_a = {k: t for k, _d, t in spaces}["ollama|nomic-embed-text|768|1"]
        blob = conn.execute(f"SELECT embedding FROM {tbl_a} LIMIT 1").fetchone()[0]
        fixed_vec = tuple(struct.unpack(f"{PROV_A_DIMS}f", blob))
    finally:
        conn.close()
    print(f"fixed_vector_a: derived from one stored space-A vector (dims={len(fixed_vec)})")

    class FixedVectorBackend(EmbeddingBackend):
        backend_key = "fixed-vector-a"

        async def embed(self, texts):
            return EmbeddingResult(vectors=tuple(fixed_vec for _ in texts), provenance=prov_a)

        def model_info(self):
            return EmbeddingModelInfo(model_id="nomic-embed-text", provider="ollama", dims=PROV_A_DIMS, version="1")

        async def health_check(self):
            return HealthStatus(ok=True, detail="fixed vector (bench)")

    # ---- End-to-end (RAG-06 method) ----
    svc = RagService(args.data_dir, embedding_backend=FixedVectorBackend())
    queries = []
    for i in range(args.queries):
        doc_idx = (i * 829) % TOTAL_CHUNKS
        queries.append(f"uniqueterm{doc_idx:06d} harbour tide lantern")
    for q in queries[: args.warmup]:
        svc.rag_retrieve(args.character, q, limit=8)
    latencies = []
    sample_result = None
    for q in queries:
        t0 = time.monotonic()
        res = svc.rag_retrieve(args.character, q, limit=8)
        latencies.append((time.monotonic() - t0) * 1000.0)
        sample_result = res
    latencies.sort()
    p50 = statistics.median(latencies)
    p95 = _percentile_index(latencies, 0.95)
    print(f"e2e_queries: {len(latencies)} distinct queries (warmup={args.warmup}); sample_degraded={list(sample_result.degraded) if sample_result else 'n/a'} sample_hits={len(sample_result.hits) if sample_result else 'n/a'}")
    print(f"e2e_latency_ms: p50={p50:.1f} p95={p95:.1f} max={latencies[-1]:.1f}")
    print(f"BUDGET p95<250ms: {'MET' if p95 < 250 else 'NOT MET'} (p95={p95:.1f} ms)")

    # ---- Per-signal split (>=30 timed reps each, median) ----
    reps = max(30, args.queries)
    sig_queries = queries[:reps]

    def _timeit(fn):
        vals = []
        for q in sig_queries:
            t0 = time.monotonic()
            fn(q)
            vals.append((time.monotonic() - t0) * 1000.0)
        return statistics.median(vals)

    med_fts = _timeit(lambda q: svc.search_fts(args.character, q, limit=50))
    print(f"signal_fts_ms: median={med_fts:.1f} (reps={reps}, limit=50)")
    med_vb = _timeit(lambda q: svc.search_vector(args.character, q, provenance=prov_b, limit=50))
    print(f"signal_vector_b_ms: median={med_vb:.1f} (reps={reps}, limit=50, string query)")
    med_va = _timeit(lambda q: svc.search_vector(args.character, fixed_vec, provenance=prov_a, limit=50))
    print(f"signal_vector_a_ms: median={med_va:.1f} (reps={reps}, limit=50, fixed vector)")

    # ---- Verify-once (a): stored-norm sampling ----
    import numpy as np

    conn = _vec_conn(store_file)
    try:
        for space_key, dims, tbl in spaces:
            rows = conn.execute(f"SELECT embedding FROM {tbl} LIMIT 200").fetchall()
            norms = []
            for (b,) in rows:
                v = np.frombuffer(b, dtype=np.float32)
                norms.append(float(np.linalg.norm(v)))
            norms.sort()
            print(f"norms[{space_key}]: n={len(norms)} min={norms[0]:.4f} median={statistics.median(norms):.4f} max={norms[-1]:.4f}")
    finally:
        conn.close()

    # ---- Verify-once (b): GIL scaling ----
    def _knn_five(store_path):
        st = SqliteVecVectorStore(store_path)
        try:
            t0 = time.monotonic()
            for _ in range(5):
                st.search(prov_a, fixed_vec, top_k=50)
            return time.monotonic() - t0
        finally:
            st.close()

    seq_measured = _knn_five(store_file) + _knn_five(store_file)  # two workers worth, sequential
    results = {}

    def _worker(idx):
        results[idx] = _knn_five(store_file)

    t0 = time.monotonic()
    threads = [threading.Thread(target=_worker, args=(i,)) for i in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    wall = time.monotonic() - t0
    ratio = seq_measured / wall if wall > 0 else 0.0
    print(f"gil_scaling: sequential_10_knn_s={seq_measured:.3f} concurrent_wall_s={wall:.3f} ratio={ratio:.2f} (per-thread times: {[round(v, 3) for v in results.values()]})")

    # ---- Verify-once (c): bounded-KNN sanity ----
    st = SqliteVecVectorStore(store_file)
    try:
        hits = st.search(prov_a, fixed_vec, top_k=50)
    finally:
        st.close()
    distances = [1.0 - score for _doc, score in hits]  # store.search returns 1-distance as score
    nondecreasing = all(distances[i] <= distances[i + 1] + 1e-9 for i in range(len(distances) - 1))
    ok = len(hits) == 50 and nondecreasing
    print(f"bounded_knn_sanity: n={len(hits)} distances_non_decreasing={nondecreasing} {'PASS' if ok else 'FAIL'}")

    print("RAG_SPEED_BENCH_DONE")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
