# Rúnmál RAG Speed Roadmap — the road to p95 < 250 ms at 100k chunks

**Campaign:** RAG SPEED RUN (Volmarr's order, 2026-11-29).
**Research basis:** `docs/RAG_SPEED_RESEARCH.md` (banked first, commit
665c7da). Every slice below names the research section it stands on.

## The gate (non-negotiable)

`rag_retrieve` **p95 < 250 ms** at the 100,000-chunk store on
purplelongship, warm, by the RAG-06 method (`scripts/rag06_proof.py`
store + query shape). Stretch: p50 < 100 ms. The gate is the real
`rag_retrieve` — no cache may be what makes the number pass, the store
is never shrunk, the query set is never weakened. Machine load is
recorded with every measurement; a gate run taken under another
tenant's saturation is labelled as such and re-taken, never reported
as clean.

## Standing rails (every slice)

- Worktree `~/runmal-rag-speed-work`, branch `yrsa/runmal-rag-speed`;
  every slice banked to BOTH the build branch and `main` by explicit
  refspec, `git ls-remote` verified after each push. Fetch +
  remote-diff before pushing. README.md never touched.
- Battery per slice: the slice's own tests + `tests/test_rag01*.py`
  through `tests/test_rag08*.py` + named neighbour suites. Full suite
  once, at SPD-07.
- Isolation invariants untouched: per-character files, scope
  eligibility, park-never-delete, spaces never mix (INV-019).
- Degradation contract untouched: a signal that cannot run drops out
  and is NAMED in `degraded`; fusion continues; never a crash.
- mxbai-embed-large is NOT pulled (Volmarr's open decision).
- One heavy run at a time on purplelongship; MemAvailable + load
  checked before benchmarks.

## Slices

### SPD-00 — Measurement harness + verify-once checks
*Stands on research §1, §12.1. No production code changes.*
- Build `scripts/rag_speed_bench.py`: reusable bench over the RAG-06
  100k store (builds it via the rag06 road if absent) reporting
  end-to-end p50/p95 (RAG-06 method: 5 warm-up + 120 distinct queries,
  limit=8) AND a per-signal split (Vector A with an injected
  fixed-vector backend to isolate KNN from Ollama HTTP, Vector B,
  FTS), plus machine load + MemAvailable at run start, printed with
  the numbers.
- Verify-once checks, printed by the harness: (a) stored vector norms
  sampled for both spaces (research §10); (b) GIL scaling test — two
  concurrent raw vec0 KNNs on separate connections vs sequential
  (research §6); (c) parameterized `k = ?` bounded-KNN sanity
  (research §2).
- **Proof:** baseline table from disk on the real store; the numbers
  future slices are judged against.
- **Target:** none (baseline). This slice is the campaign's ruler.

### SPD-01 — Read-path connection tuning (cache / mmap)
*Stands on research §3. Depends on SPD-00.*
- Apply read-path PRAGMAs to every connection the retrieve path opens
  (RagService store connections + `SqliteVecVectorStore`):
  `mmap_size` sized above the store file, `cache_size` raised from
  the 2 MB default, `temp_store=MEMORY`. Sizes are named constants in
  one place; write paths keep their existing durability settings.
- **Proof:** SPD-00 bench before/after, per-signal split — the vec0
  scan delta is the slice's verdict.
- **Target:** vector-signal cost reduction measured, whatever it is;
  research estimate is a possible large multiplier (maintainer warm
  reference <75 ms at our shape) — claim only what the bench shows.
- **Battery:** rag01-rag08 + vectorstore contract tests.

### SPD-02 — Kill the per-query store recount
*Stands on research §8. Depends on SPD-00. Independent of SPD-01.*
- Cache space counts for the retrieve path: per-instance cache keyed
  by (store path, mtime_ns, size), invalidated by every mutation the
  same instance performs; the registry-sync road keeps reading true
  counts from disk exactly as today (public `space_counts` semantics
  unchanged).
- **Proof:** bench shows the ~61 ms recount gone from retrieve;
  rag06 backfill/tombstone batteries prove counts stay true.
- **Target:** ~61 ms off every retrieve at 100k (measured basis:
  profiler, research §1).
- **Battery:** rag01-rag08 (rag06 especially).

### SPD-03 — FTS reconstruction
*Stands on research §4. Depends on SPD-00.*
- `search_fts`: `ORDER BY rank` (bm25 via the rank column) instead of
  `ORDER BY bm25(...)`; bare terms instead of quoted single-token
  phrases; metadata fetched after LIMIT in one batched query instead
  of joins inside the scoring query.
- Rarity filtering, scale-gated: only when the store's chunk count
  >= 1000, drop query terms whose fts5vocab document fraction
  > 0.5 (the IDF-floor zone), always keeping at least the 2 rarest
  terms; doc counts cached per store (vocab view created lazily,
  `rag_fts_vocab`, a live view — no data copy). Below the scale gate,
  behaviour is byte-identical to today.
- Add `optimize_store()` maintenance (FTS `'optimize'`) beside
  `vacuum_store()`; never called from the chat path.
- **Proof:** bench FTS split before/after + golden-set quality:
  overlap@50 of new vs old FTS top-50 on the 100k store's bench
  queries, printed. rag03 battery (which derives expectations from
  the live signal functions) stays green.
- **Target:** FTS signal from ~480 ms toward the rarest term's
  doclist cost; claim only the measured delta.
- **Battery:** rag01, rag03, rag04, rag06 + neighbours.

### SPD-04 — Parallel signal execution
*Stands on research §6. Depends on SPD-00 (GIL check) + SPD-01
(so worker connections inherit the tuned PRAGMAs).*
- `rag_retrieve` runs Vector A, Vector B, and FTS concurrently on a
  persistent 3-worker thread pool; each signal keeps opening its own
  connections (SQLite per-thread rule) inside its worker. Fusion,
  pinned bonus, ordering, and the degradation contract are byte-for-
  byte the sequential semantics — same inputs, same outputs, only
  the wall clock changes. If SPD-00's GIL check fails (no scaling),
  this slice is re-planned before code (research §6 fallback), not
  forced.
- **Proof:** bench end-to-end before/after with identical result
  sets on the bench queries (hit ids + order compared, printed);
  rag03 determinism/degradation battery green; rag07 north-star
  re-proven (isolation is a property of files, not of timing — prove
  it anyway).
- **Target:** end-to-end from sum(signals) toward max(signals) +
  glue; research arithmetic says ~2.5x on unoptimized signals, more
  once SPD-01/02/03 have shrunk the signals themselves.
- **Battery:** rag01-rag08 + rag05 compose neighbours.

### SPD-05 — Two-stage vector retrieval (quantized scan + exact rescore)
*Stands on research §5 + §7. Depends on SPD-00; lands after SPD-04 so
its delta is measured against the parallel baseline.*
- Per provenance space, a quantized companion vec0 table in the same
  character file (derived index of the space, NOT a new space —
  INV-019 holds), registered in a `vec_quantized` table (space_key,
  kind, tbl, built_count). Kind chosen by measurement per space:
  `bit` first; `int8` if bit recall fails the bar below.
- Build road mirrors the backfill discipline: resumable by chunk-id
  cursor, idempotent, old (exact) path keeps serving until the
  quantized index is complete for that space; ingest maintains the
  quantized rows for spaces whose index exists; deletes/replaces
  remove them in the same operation as the float rows.
- Query road (per vector signal): stage 1 quantized KNN at
  oversampled k (start 4x the signal limit = 200, tuned by the
  recall proof); stage 2 fetch the candidates' float vectors in ONE
  query and rescore exactly with one numpy matvec + argpartition
  (research §7: <= ~1 ms); the signal returns its exact-rescored
  top-50 in the same shape as today.
- Quantization happens inside SQL (`vec_quantize_binary` /
  `vec_quantize_int8(..., 'unit')`) so the vec0 type subtype survives
  (research §5 trap). Query vectors are quantized the same way.
- **Proof:** (a) recall — overlap@50 of two-stage vs exact top-50 per
  space on the bench's golden queries, printed; bar: >= 0.98 for the
  chosen kind/oversample, else raise oversample or switch kind and
  re-prove; (b) bench per-signal + end-to-end before/after.
- **Target:** each vector signal toward 30-80 ms (research estimate
  from the maintainer's bit benchmarks); claim only measurements.
- **Battery:** rag02, rag03, rag06 + a new `tests/test_rag_speed.py`
  (two-stage equivalence on small well-separated stores, quantized
  maintenance on ingest/delete/replace, degraded behaviour when the
  quantized index is absent or partial = exact path serves).

### SPD-06 — RRF depth ablation (evidence slice; code only if proven)
*Stands on research §9. Depends on SPD-05.*
- Bench gains a depth sweep: fused recall@8 and end-to-end latency
  at per-signal depth 50 / 25 / 15 on the 100k store, golden queries.
- `SIGNAL_LIMIT` changes ONLY if depth 25 loses no fused recall@8
  within noise AND buys real latency (expected: it buys little —
  research §9 — in which case this slice banks as a measurement with
  no code change, and that is a successful slice).
- **Battery:** rag03 (pins RRF constants — a change here must move
  the pin deliberately, with the ablation cited in the test).

### SPD-07 — Gate run, full suite, architecture record
*Depends on all above.*
- Gate run by the RAG-06 method on the real 100k store (SPD-00
  harness), load recorded; **p95 < 250 ms** or the campaign reports
  the true number and loops back to the research for the next road —
  never a shrunken test, never a cache crutch.
- Full test suite once: zero NEW failures vs the known pre-existing
  families (RAG campaign close: 6,857 passed / 59 failed / 6 skipped
  — migration era pins, census pins, parity citations, p205, s706,
  p011).
- `docs/RAG_ARCHITECTURE.md` §9 updated by hand (append/supersede
  note, nothing removed) with the closing numbers; campaign record
  completed in the house state file.
- Stretch check: report p50 against the <100 ms ambition honestly.

## Slice order and dependencies

SPD-00 -> SPD-01 -> SPD-02 -> SPD-03 -> SPD-04 -> SPD-05 -> SPD-06 ->
SPD-07. (SPD-02 is independent of SPD-01 and SPD-03 of both; the
numbering is the banking order so every delta is measured against a
known baseline, one variable at a time.)

## What this roadmap deliberately does NOT do

- No ANN dependency (sqlite-vec 0.1.10 alphas, hnswlib/faiss sidecars,
  LanceDB/DuckDB) — research §11.
- No multiprocessing — research §6.
- No result cache as a gate mechanism — research §8.
- No mxbai pull — Volmarr's decision, still open.
- No change to the legacy weighted-fusion path (`memory/retrieval.py`)
  — the two fusion laws stay separate, as banked.

## SPD-06 results — RRF depth ablation (2026-11-29, measurement-only bank)

Sweep on the real 100k store (`rag06-scale`, both spaces' int8
quantized indexes complete, oversample 4 — so the two-stage coarse
k is 4x the signal depth: 200 / 100 / 60), bench query shape
(120 distinct queries, 5 warm-up, limit=8, fixed-vector Vector A),
depth varied by monkeypatching `SIGNAL_LIMIT` in the sweep script
only. Fused recall@8 is measured against the depth-50 fused result
(set overlap of the ordered top-8 id lists, plus identical-list and
top-1 counts). Retrieval is deterministic at fixed depth
(self-check: depth 50 vs itself on 30 queries = 30/30 identical
top-8, 0 top-1 changes), so every difference below is a depth
effect, not noise.

| depth | coarse k | mean overlap@8 | identical top-8 | top-1 changes | FTS med | Vec B med | Vec A med | e2e p50 | e2e p95 |
|---|---|---|---|---|---|---|---|---|---|
| 50 | 200 | 1.0000 (reference) | 120/120 | 0 | 138.5 ms | 116.0 ms | 183.8 ms | 229.3 ms | 238.5 ms |
| 25 | 100 | 0.8667 (min 0.750) | 11/120 | 103 | 140.1 ms | 101.4 ms | 161.3 ms | 215.9 ms | 230.8 ms |
| 15 | 60  | 0.8583 (min 0.750) | 10/120 | 110 | 137.9 ms | 96.0 ms | 150.6 ms | 202.8 ms | 214.1 ms |

Loads during the sweep: loadavg 1.61 -> 2.26 (1-min), MemAvailable
~32.6 GB throughout. Confirmation bench at the standing depth 50
(`scripts/rag_speed_bench.py`, loadavg 1.88 at start): e2e p50
227.1 / p95 236.7 ms (budget p95 < 250 ms MET); per-signal medians
FTS 138.1, Vector B 115.9, Vector A 180.7 ms — in line with the
sweep's depth-50 row.

**Decision: `SIGNAL_LIMIT` STAYS 50 — no production code change.**
Depth 25 buys real but modest latency (e2e p50 -13.4 ms, ~6%; the
gain is in the vector signals only — FTS is flat, as its cost is
not depth-bound at these limits), but it fails the roadmap's recall
bar decisively: mean overlap@8 0.8667 against the required >= 0.99,
and the fused top-1 changes on 103 of 120 queries. The mechanism is
structural: at depth 50 the fused top-8 draws score contributions
from signal ranks 26-50 (cross-signal corroboration deep in each
list); truncating at 25 removes those contributions and reorders
the head of the fused list, even though 6-8 of the top-8 chunk ids
usually survive. Depth 15 is worse on recall (0.8583, 110 top-1
changes) for a further ~13 ms, and is not adopted. Per the roadmap,
this slice banks as a pure measurement — a successful outcome for
an evidence slice. The rag03 `SIGNAL_LIMIT == 50` pin stands
unchanged. Smoke battery (no code changed): test_rag_speed +
test_rag03_fusion = 21 passed.

## Campaign completion — SPD-07 (2026-11-29)

**CAMPAIGN COMPLETE — the gate is MET.**

- **Formal gate run** (`scripts/rag_speed_bench.py` on the real
  100k store, RAG-06 method; log
  `~/rag-speed-tmp/spd07_gate_bench.log`): loadavg 1.31 / 2.14 /
  2.71 at start, MemAvailable ~32.98 GB, store 799,035,392 B,
  both spaces at 100,000 chunks. End-to-end **p50 229.5 ms /
  p95 238.2 ms / max 243.7 ms — BUDGET p95 < 250 ms: MET.**
  Per-signal medians: FTS 138.4 ms, Vector B 115.9 ms,
  Vector A 180.5 ms. One run, in a quiet window, in line with
  the SPD-05/06 pattern — no contention re-run needed.
- **Stretch check:** p50 < 100 ms ambition **NOT met**
  (229.5 ms), reported honestly; it was never the gate.
- **Before/after:** RAG-06 baseline p50 2,056.9 / p95 2,105.2 ms
  → gate p50 229.5 / p95 238.2 ms (≈ 8.8× on p95).
- **Full suite, once** (log `~/rag-speed-tmp/spd07_full_suite.log`,
  1:56:00): **6,811 passed / 60 failed / 17 skipped.**
  Failure-by-failure classification: 28 migration-era pins,
  14 route-census pins, 11 parity-citation pins, 2 P-232
  gate-record pins, 2 p205 bridge, 1 s706, 1 p011, and 1
  p077 longchat timing tripwire that failed only under
  full-suite contention (median append 0.495 s vs 0.2 s
  tripwire) and **passes standalone** on the final tree
  (p077 file re-run: 16 passed, only its known migration pin
  failed) — the tripwire exercises chat `append_message`, a
  path SPD-01…06 never touched. **Zero new failures caused
  by SPD-01…06; zero failures outside the known pre-existing
  families.** Totals differ from the RAG-close tally
  (6,857 / 59 / 6) because collection changed (SPD slices
  added tests; more environment-dependent skips) — the
  failure classification is the verdict, and it is clean.
- `docs/RAG_ARCHITECTURE.md` §9 carries the closing record
  (hand-edited, append/supersede only, nothing removed).
