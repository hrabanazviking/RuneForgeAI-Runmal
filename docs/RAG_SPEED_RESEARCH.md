# Rúnmál RAG Speed Research — closing the RAG-06 latency gate

**Campaign:** RAG SPEED RUN (Volmarr's order, 2026-11-29: "Make that ultra
advanced speed run! First massively research as a MD file how to accomplish
that and add that MD file to the repo. Then make a roadmap in MD for that
work and add that to the repo. Then go for that roadmap.")

**The gate:** `rag_retrieve` **p95 < 250 ms** at the 100,000-chunk
per-character store on purplelongship, warm, measured by the RAG-06 method
(`scripts/rag06_proof.py`). Stretch ambition: p50 < 100 ms.

**Baseline (RAG-06, banked in `docs/RAG_ARCHITECTURE.md` §9):**
p50 = 2,056.9 ms, p95 = 2,105.2 ms — about 8x over budget. Per-signal warm
costs at 100k: FTS ~480 ms, Vector B KNN ~690 ms, Vector A KNN ~770 ms,
summed sequentially before RRF fusion (k=60, per-signal top-50, fused
top-8 returned).

**Evidence discipline:** every claim below names its source (URL) or its
measurement basis (the local profiling run of 2026-11-29, script
`~/rag-speed-tmp/profile_baseline.py` on purplelongship, output
`~/rag-speed-tmp/profile_out.txt`). Estimates are labelled estimates with
their basis stated. Anything unverified is flagged unverified.

---

## 1. Where the time actually goes (measured locally, 2026-11-29)

The profiler ran the production code (`RagService` from
`src/runmal/memory/rag_service.py`) against the surviving RAG-06 store
(`~/rag-tmp/rag06-proof-data/rag/rag06-scale.db`, 691,617,792 bytes;
100,000 chunks; Vector A space `ollama|nomic-embed-text|768|1` = 100,000
vectors; Vector B space `local|hash-ngram-1|256|1` = 100,000 vectors —
all verified live via `space_counts`). Vector A used an injected
fixed-vector backend (provenance-matched, returns instantly), so the
numbers isolate the KNN path from Ollama HTTP. Queries were the RAG-06
style: `uniquetermNNNNNN harbour tide lantern`. >=3 warm-ups, 20 timed
repetitions, medians reported.

**Contention label (honesty):** the machine was heavily loaded during
profiling (load average 12.87 at first check, 16.89 at script start,
17.45-17.54 at end; another tenant's process was using ~1298% CPU).
Absolute medians are therefore inflated ~2.4x vs the RAG-06 reference
(profiler end-to-end median 5,136.7 ms vs 2,056.9 ms p50 reference).
The *shares* and the *ranking* of costs are the robust result; the
gate measurement must be re-taken with load recorded.

| Measurement | Median (under contention) |
|---|---|
| `rag_retrieve` end-to-end | 5,136.7 ms |
| Vector A signal (`search_vector`, fixed vector) | 1,859.9 ms |
| Raw vec0 KNN only, A (`store.search`, top-50) | 1,878.3 ms |
| Vector B signal (`search_vector`, incl. local embed) | 1,671.4 ms |
| Raw vec0 KNN only, B | 1,657.9 ms |
| FTS signal (`search_fts`, limit 50) | 1,428.2 ms |
| `_read_space_counts` (once per retrieve) | 61.1 ms |
| `LocalEmbeddingBackend.embed_sync([query])` | 0.050 ms |
| `SqliteVecVectorStore(path)` construction | 0.502 ms |
| `_file_owner` | 0.259 ms |
| Metadata for 50 hits, 50 individual SELECTs | 0.681 ms |
| Metadata for same 50 ids, one batched IN query | 0.232 ms |

Signal sum = 4,959.5 ms = 96.5% of end-to-end. Ranked contributors:

1. **The two brute-force vec0 scans (~69% combined).** Wrapper minus raw
   KNN is ~0 ms for both vector signals: the vec0 `MATCH ... k=50` scan
   itself is the cost, not the Python around it.
2. **FTS (~28%)**, driven by match-set size (see §4): the production OR
   query matches **99,814 of 100,000 rows** (`harbour` 87,124; `tide`
   87,239; `lantern` 87,468; the unique term 1). `EXPLAIN QUERY PLAN`
   shows the FTS scan feeding two LEFT JOINs and `USE TEMP B-TREE FOR
   ORDER BY` — i.e. bm25 scores essentially the whole corpus and sorts
   it to return 50 rows.
3. **`_read_space_counts` (61.1 ms, ~1.2%)**: a `vec_spaces LEFT JOIN
   vec_ids GROUP BY` recount over 200k vec_id rows, executed on *every*
   `rag_retrieve` call.

**The dimension paradox (a clue):** Vector B (256-d) is only ~220 ms
cheaper than Vector A (768-d) despite 3x fewer dimensions. If distance
arithmetic dominated, B should cost roughly a third of A. Per-row /
per-page overhead dominating instead is consistent with the connection
state found on a fresh connection to the store: `page_size=4096`,
`cache_size=-2000` (~2 MB), `mmap_size=0` (off), `journal_mode=delete` —
a 2 MB page cache and no mmap against a 692 MB file (measured via
PRAGMA on the store, 2026-11-29).

### Ruled OUT by measurement (do not spend slices here)

- **The N+1 metadata pattern** in `SqliteVecVectorStore.search`
  (one SELECT per returned rowid): 0.681 ms for all 50 rows. Batching
  saves ~0.45 ms per call (~0.02%). Clean it up only if already open.
- **Per-signal connection/store reopening:** 0.5 ms per construction.
- **Vector B query embedding:** 0.05 ms for a short query. The
  pure-Python hash-ngram embedder is *not* a latency floor at query
  time (it matters at ingest/backfill, a different budget).
- **FTS ID-column distortion:** the store DDL (verified in source and
  in the live file's `sqlite_master`) is `fts5(text, chunk_id
  UNINDEXED, document_id UNINDEXED, character_id UNINDEXED)` — only
  `text` is indexed; the ID columns do not distort bm25 or inflate
  the index.

---

## 2. What vec0 is (and is not) in sqlite-vec v0.1.9

Installed version is **v0.1.9**, which is also the newest *stable*
release (PyPI / GitHub releases, checked 2026-11-29). Facts:

- **Brute force only.** vec0 KNN is an exact full scan; there is no ANN
  index (no HNSW/IVF/PQ) in any stable release. The maintainer's launch
  post: "sqlite-vec is currently focused on really fast brute-force
  vector search." Vectors are stored packed in chunks in shadow tables
  and read chunk-by-chunk; distance maths is SIMD-accelerated (AVX2 on
  x86). Cost model: O(N*d) arithmetic + O(N*bytes) I/O per query — at
  100k x 768 float32 that is 307 MB streamed and ~76.8M multiply-adds:
  **memory/cache-bandwidth bound, not FLOP bound** (derived estimate
  from the data sizes).
  Sources: https://alexgarcia.xyz/blog/2024/sqlite-vec-stable-release/index.html ,
  https://github.com/asg017/sqlite-vec/releases ,
  https://pypi.org/project/sqlite-vec/
- **The maintainer's own disk-resident benchmark at exactly our shape**
  (100k vectors): 3072-d float = 214 ms, 1536-d = 105 ms, and "for small
  dimensions (1024/768/384/192), all responses are below 75 ms"; bit
  vectors at 3072-d = 11 ms. An independent 0.1.9 benchmark (100k x
  384-d, Apple Silicon, k=10) measured p50 19.8 ms / p99 24.8 ms at
  recall@10 = 1.0. Our measured ~1.7-1.9 s raw KNN (under contention;
  ~700 ms uncontended per RAG-06) is roughly an order of magnitude
  above the warm-cache reference — which is why §3 (cache state) is a
  first-class lever and not a footnote.
  Sources: https://alexgarcia.xyz/blog/2024/sqlite-vec-stable-release/index.html ,
  https://docs.urna.dev/benchmarks
- **The scan is single-threaded per query.** No thread option or vec0
  pragma exists; parallelism is only available at the application
  level (concurrent queries on separate connections).
  Source: https://alexgarcia.xyz/sqlite-vec/features/knn.html
- **`k = ?` vs LIMIT:** `k = n` is the canonical bound; `LIMIT n` works
  on SQLite >= 3.41. Our query shape (`WHERE embedding MATCH ? AND
  k = ? ORDER BY distance`) is canonical; the ORDER BY is redundant
  (results come back distance-ordered) but harmless at k=50. One
  binding-ecosystem report claims a parameterized `k` can degrade to
  an unbounded scan in some bindings — **not confirmed for Python**;
  our profiler's raw-KNN timing used the production parameterized
  shape and returned correct top-50s, so treat this as a verify-once
  item (EXPLAIN/timing), not a defect.
  Source: https://alexgarcia.xyz/sqlite-vec/features/knn.html
- **chunk_size** (default 1024 vectors/chunk) trades insert throughput
  against query speed; the maintainer's benchmarks show only a small
  query effect (33 vs 35 ms on SIFT1M). A tuning knob, not a lever.
  Source: https://alexgarcia.xyz/sqlite-vec/features/vec0.html
- **Metadata / auxiliary / partition columns exist in 0.1.9** (added
  v0.1.6): metadata columns are filterable inside KNN but the docs warn
  they make a "slower full scan" and are inefficient for strings
  > 12 chars; auxiliary (`+`) columns are returned with KNN results
  with no JOIN. Given §1's measurement (the side-table lookup costs
  0.68 ms total), neither is a speed lever for us; integer keys only,
  if ever used.
  Source: https://alexgarcia.xyz/sqlite-vec/features/vec0.html

## 3. Lever 1 — page cache and mmap (the cold-scan multiplier)

SQLite read-path facts (sources: https://sqlite.org/pragma.html and the
benchmarks below):

- `mmap_size` defaults to 0 (off). Setting it >= file size lets the OS
  page cache serve reads directly. Measured on a 228 MB database,
  200k point lookups: 0.81/0.78 s default -> 0.63/0.61 s with 1 GiB mmap
  (~29% faster from the first pass); on a ~170 MB full-scan test:
  498.8 ms -> 334.5 ms with full mmap. The sqlite-vec maintainer
  explicitly recommends `PRAGMA mmap_size` "to make KNN searches much
  faster."
  Sources: https://zeroexp.dev/library/sqlite-mmap-cache-size ,
  https://oldmoe.blog/2024/02/03/turn-on-mmap-support-for-your-sqlite-connections/ ,
  https://alexgarcia.xyz/sqlite-vec/features/knn.html
- `cache_size=-2000` (~2 MB) is the compiled default our connections
  run with (measured, §1). A larger cache (e.g. -262144 = 256 MB)
  helps repeated passes without mmap; with mmap on, added cache gave
  nothing further in the 228 MB benchmark. Per-connection cost: each
  connection carries its own cache — multiply by connection count.
- `temp_store=MEMORY` keeps sorter/temp b-trees in RAM; cheap hygiene
  for read connections (no FTS-specific benchmark found — labelled
  estimate: helps exactly where the current FTS query spills its
  sorter; §4 shrinks that sorter anyway).
- `PRAGMA optimize` does nothing for FTS5 internals (ordinary tables
  only); the FTS-specific `'optimize'` command is the real one (§4).
- `page_size` cannot be changed on an existing DB except via VACUUM
  (and not in WAL mode); no reputable benchmark shows a large-page win
  for this workload. **Not a lever; do not rebuild for it.**
- Connection lifetime: opening a connection re-reads schema and starts
  with a cold page cache; FTS5 is compiled into the amalgamation
  (SQLite >= 3.9), so only the sqlite-vec extension pays a per-open
  load (measured total store construction: 0.5 ms — the *cache warmth*,
  not the open call, is what reopening forfeits).
  Sources: https://www.sqlite.org/fts5.html ,
  https://sqlite.org/pragma.html

**Expected effect (labelled estimate):** unknown until measured on our
store — the dimension paradox (§1) suggests page-touch overhead is a
large share of the ~700 ms uncontended scan, and the maintainer's warm
reference is <75 ms at our shape. This is the cheapest experiment in
the campaign: PRAGMAs on the retrieve-path connections, re-measure.
If it lands anywhere near the reference, the whole campaign gets much
easier; if it does not, §5 carries the load.

## 4. Lever 2 — FTS: stop scoring the whole corpus

Production FTS today: regex tokens, each wrapped as a quoted phrase,
joined with OR; `WHERE rag_fts MATCH ? ORDER BY bm25(rag_fts) LIMIT 50`
with LEFT JOINs to chunks/documents inside the same query. Measured
match set for a typical RAG-06 query: **99,814 of 100,000 rows** (§1).

- **`ORDER BY rank` is the documented fast path.** SQLite's FTS5 docs:
  using the hidden `rank` column "is faster than using bm25()...
  particularly if the caller abandons the query before all rows have
  been returned (or if the queries were modified to include LIMIT
  clauses)"; the forms are logically equivalent, with weights passed
  as `rank MATCH 'bm25(w1, w2, ...)'`. The expression form risks the
  sorter path — score every match, sort, then LIMIT (our EXPLAIN plan
  shows exactly a temp B-tree sort). No generic top-k pushdown is
  documented for `ORDER BY bm25(...)`.
  Source: https://www.sqlite.org/fts5.html (§5.1.1, §5.2)
- **Common terms carry almost no signal here.** bm25's IDF is floored
  at 1e-6 once a term appears in >= half the rows (per the FTS5
  auxiliary-function source, via secondary reading — treat the exact
  floor as corroborated, not authoritative). With terms matching 87%
  of the corpus, ranking among matches is driven by term frequency and
  row length, not discrimination — while the *cost* is driven by the
  union of all their doclists.
  Source: https://upfynd.com/blog/sqlite-fts5-ranking-bm25-scores
- **fts5vocab gives exact rarity statistics.**
  `CREATE VIRTUAL TABLE ... USING fts5vocab('rag_fts','row')` exposes
  per-term `doc` (rows containing the term) and `cnt` — a live view,
  no copy. Cache the doc counts; at query time keep the rarest terms
  and drop terms whose `doc` approaches N (they cost the most and
  discriminate the least). Term *selection*, not term *order* — no
  source supports rarity-ordering changing FTS5 cost (unverified;
  do not spend effort there).
  Source: https://www.sqlite.org/fts5.html (§8)
- **Single-token phrases:** a quoted single token is a 1-token phrase
  — same match set as the bare term, processed through phrase
  machinery. Use bare terms for single tokens.
  Source: https://www.sqlite.org/fts5.html (§3.2)
- **Metadata after LIMIT.** SQLite's optimizer documentation (§12.1)
  describes co-routine subqueries precisely as a way to defer expensive
  per-row work until after `ORDER BY ... LIMIT` has cut the set. Our
  joins are decoration (per-character files already scope the data),
  so: FTS returns 50 ids + rank first, then ONE batched metadata query
  (measured cost of that fetch: 0.232 ms, §1) replaces joins executed
  per matching row before the sort.
  Source: https://www2.sqlite.org/optoverview.html (§12.1)
- **Segment state:** FTS5 indexes are segment b-trees merged per
  transaction batch; every query merges across segments. The
  `'optimize'` command merges all segments into the "fastest form to
  query" — a one-off after bulk ingest (our 100k store was built in
  5,000-row batches). `columnsize=0` must never be set (it makes
  bm25's length lookup re-tokenize on demand).
  Source: https://www.sqlite.org/fts5.html (§4.5, §6.9)
- **Tokenizers:** stay on `unicode61`. `porter unicode61` is a
  stemming/recall experiment with no documented speed effect;
  `trigram` inflates indexes ~3-5x (secondary source) and does not
  fit whole-word retrieval.
  Sources: https://www.sqlite.org/fts5.html (§4.3),
  https://github.com/lsm/HyperNeo/blob/HEAD/docs/agent-memory-research.md

**Expected effect (labelled estimate):** the FTS signal's cost is
proportional to its match set; rarity filtering cuts the match set
from ~99.8% of the corpus to the rarest terms' doclists, and
`ORDER BY rank` + post-LIMIT metadata removes the full sort and the
per-match joins. This is plausibly the largest single-signal win
after §5, but its size must be measured on the real store, and the
*quality* effect of dropping common terms must be proven against the
unfiltered FTS top-50 on golden queries (overlap@50), because the
synthetic RAG-06 corpus (72-word vocabulary) exaggerates term
commonness vs real character memories.

## 5. Lever 3 — two-stage vector retrieval (quantized scan + exact rescore)

The structural fix for a brute-force scan: scan less data per query.

- **Available today in v0.1.9:** vec0 column types `int8[N]` (1 byte/dim,
  4x smaller) and `bit[N]` (1 bit/dim, 32x smaller, Hamming distance),
  plus SQL functions `vec_quantize_int8(vec, 'unit')` and
  `vec_quantize_binary(vec)`. At 100k x 768: float 307 MB -> int8
  76.8 MB -> bit 9.6 MB. Practical trap (documented by implementers):
  quantization must happen inside the SQL statement so sqlite-vec's
  type subtype survives; a table must be queried with a same-type
  quantized query vector (no asymmetric queries).
  Sources: https://alexgarcia.xyz/blog/2024/sqlite-vec-stable-release/index.html ,
  https://pkg.go.dev/gosqlite.org/vec
- **Speed evidence:** the maintainer measured 100k x 3072-d bit vectors
  at 11 ms vs 214 ms float on disk, and claims ~10x faster queries
  from binary quantization generally (the gain is I/O + XOR/popcount).
  No direct vec0 int8-vs-float latency benchmark was found — the int8
  speedup is an estimate from the bandwidth-bound model (4x less data
  => up to ~2-4x faster warm scans). Must be measured locally.
  Source: https://alexgarcia.xyz/blog/2024/sqlite-vec-stable-release/index.html
- **Accuracy evidence (rescore is not optional):** binary search
  *without* rescore collapses to ~0.605 recall@10 vs exact; *with*
  rescore it recovers to 0.977 recall@10 at 2x oversampling and 0.988
  at 4x (Qdrant measurements, secondary summary); OpenSearch's test:
  0.732 alone -> 0.939 with 3x oversampling + rescoring. A 41M-passage
  study reports binary candidates + int8 rescore retaining >95% of
  float32 accuracy with Hamming search 15-45x faster.
  Sources: https://agentic-ai-wiki.vercel.app/deep-dives/retrieval-and-rag/vector-compression-and-the-memory-tier ,
  https://Opensearch.org/blog/lower-your-cost-on-opensearch-using-binary-vectors/ ,
  https://app.readytensor.ai/publications/scaling-semantic-search-to-41-million-documents-with-binary-quantized-embeddings-BMKDEIBrpL9l
- **The documented sqlite-vec shape is manual** (automated `rescore`
  indexing exists only in v0.1.10 alphas / forks — not in 0.1.9): a
  second vec0 table per space holding quantized vectors; stage 1 KNN
  at oversampled k; stage 2 fetch the candidates' float vectors and
  re-rank exactly (`vec_distance_cosine()` / `vec_distance_L2()` SQL
  functions, or numpy — §7). Per-signal staging composes cleanly with
  RRF: rescore happens *inside* each vector signal, and RRF still
  fuses the three final ranked lists exactly as today.
  Source: https://alexgarcia.xyz/blog/2024/sqlite-vec-stable-release/index.html
- **Candidate-set sizing:** for a final per-signal top-50, the
  evidence-backed coarse band is 100-200 candidates (2-4x
  oversampling); int8 needs less oversampling than binary. The exact
  factor for our corpora is a local golden-set measurement, not a
  constant to copy.

**Expected effect (labelled estimate):** coarse bit scan ~10-40 ms +
rescore <1 ms of compute (plus one batched fetch) => a vector signal
plausibly lands at 30-80 ms even if §3 disappoints. This is the lever
that changes the asymptotics (bytes scanned), and the only researched
lever large enough on its own to bring a ~700 ms signal inside a
250 ms total budget. Its recall cost is governed by the oversample
factor and must be proven per space (A and B have different
distributions; B's hash-ngram vectors are not a trained embedding and
may quantize differently — measure separately).

## 6. Lever 4 — parallel signal execution (necessary, not sufficient)

- **Arithmetic first (from the campaign's own warm numbers):**
  sequential sum ~1,940 ms; ideal threaded wall = max(770, 690, 480)
  + fusion/glue ~ **780-850 ms**. Threads alone give ~2.5x, not the
  ~8.4x the gate needs. Any plan that budgets "threads => 250 ms" is
  wrong on our own measurements.
- **GIL reality (Python 3.14, default GIL build — free-threading is an
  opt-in separate build per PEP 779):** blocking I/O (the Ollama
  embedding call) releases the GIL fully; numpy BLAS ops release it;
  CPython's sqlite3 wraps `sqlite3_step` in `Py_BEGIN_ALLOW_THREADS`,
  and both the vec0 KNN and the FTS5 MATCH execute inside `step`, so
  they *should* release it — **flagged as inference from CPython
  issue #3846 and the module's wrapping, not direct documentation of
  the extension; verify empirically with a 2-concurrent-KNN scaling
  test before relying on it.** Pure-Python bytecode does not
  parallelize under threads (measured non-issue here: the local
  embedder costs 0.05 ms per query, §1).
  Sources: https://docs.python.org/release/3.14.0rc2/whatsnew/3.14.html ,
  https://github.com/python/cpython/issues/48096 ,
  https://docs.python.org/3/faq/library.html
- **Architecture:** a persistent 3-worker `ThreadPoolExecutor`, one
  connection per thread (SQLite's rule; `THREADSAFE=1` serialized mode
  makes shared use safe but serial, which defeats the purpose), each
  connection opened inside its worker with the §3 PRAGMAs applied
  once. More workers than signals buys nothing and multiplies page
  caches. No published case study of parallel sqlite-vec + FTS5 from
  Python threads was found (flagged) — this needs our own measurement.
  Sources: https://www3.sqlite.org/threadsafe.html ,
  https://docs.python.org/3/library/sqlite3.html
- **Multiprocessing verdict:** only justified for GIL-bound Python
  work; our GIL-bound query-time work is 0.05 ms. Process pools add
  per-process extension loads, page caches, and failure handling on a
  per-chat-turn path. **Rejected for this campaign** unless a later
  measurement creates a GIL-bound stage worth >100 ms.
  Source: https://pythonspeed.com/articles/faster-multiprocessing-pickle/

## 7. Rescore mechanics — numpy batching (computed estimate)

Rescoring 200 candidates x 768 dims, float32, cosine via one matvec
(both sides pre-normalized): 153,600 multiply-adds (~0.31 MFLOP);
memory traffic 614,400 bytes of candidate matrix + 3 KB query. At a
conservative 20 GB/s that is ~0.03 ms of streaming and ~0.03 ms of
compute at 10 GFLOP/s; numpy dispatch overhead dominates and the whole
rescore is **<= ~1 ms** (computed estimate, first principles). The
design rule that makes this true: fetch candidate vectors in ONE SQL
query (`WHERE rowid IN (...)`) and build the matrix with a single
`np.frombuffer(..., dtype=float32).reshape(-1, dims)` — sqlite-vec
stores raw float32 blobs, so there is no per-element parsing. A Python
loop over candidates would forfeit this.
Source for numpy GIL behaviour: https://NumPy.org/devdocs/reference/thread_safety.html

## 8. Lever 5 — stop recounting the store on every query (+ caching)

- `_read_space_counts` costs **61.1 ms per retrieve** (measured, §1):
  a GROUP BY over 200k `vec_ids` rows. The counts change only on
  ingest/backfill/delete. Cache them per service instance keyed by a
  store generation (an ingest-maintained counter in the store's meta
  table, or file mtime+size as a cheap pre-check — mtime alone is
  fragile and must not be the sole correctness key). Expected saving:
  ~61 ms off every retrieve, today, with no quality change.
- **Query-embedding cache:** keyed by hash(normalized query text +
  model identity); independent of store state, so invalidation-free.
  Kills Vector A's HTTP round-trip on repeated queries. Its value
  depends on the unmeasured HTTP-vs-KNN split of Vector A's 770 ms
  and on real query repetition — both unmeasured (flagged); the
  profiler isolated KNN-only at ~1.88 s under contention, so at 100k
  the KNN dominates and this cache is a small-store / repeat-query
  win, not a gate lever.
- **Result cache:** keyed by (character, store generation, normalized
  query, depth/config), generation bumped transactionally at ingest —
  the standard version-keyed invalidation pattern. Worthwhile only
  after the gate is met by real retrieval speed; a cache must never
  be what makes the benchmark pass (the gate is `rag_retrieve`
  itself, warm, on the 100k store).
  Sources: https://ashishsrivastav.com/blog/caching-strategies-rag-pipelines ,
  https://www.onenoughtone.com/learn/hld-cache-invalidation-strategies/6

## 9. RRF depth — no published ablation; measure, don't assume

The original RRF paper (Cormack, Clarke & Buttcher, SIGIR 2009) fixes
k=60 and reports the choice "not critical" (MAP 0.2134-0.2147 across
k=20-90); it says nothing about truncating input lists.
**No published ablation of fused recall@8 vs per-signal depth
(50 -> 25 -> 15 -> 10) was found — flagged; any specific % claim would
be invented.** Exact arithmetic warns against casual cuts: a document
ranked 25th by all three signals scores 3 x 1/85 = 0.0353, more than
double a lone rank-1 hit (1/61 = 0.0164) — depth cuts delete exactly
the consensus candidates RRF exists to promote. Practice guidance
(Elasticsearch's `rank_window_size`; hybrid-search literature)
retrieves 50-100 per leg before fusing. And in this architecture
depth barely drives cost — the scans do — so depth cuts only pay
when they shrink the §5 coarse stage. Verdict: keep top-50 unless a
local golden-set ablation (fused recall@8 at depth 50 vs 25 vs 15 on
the 100k store) proves a cut free.
Sources: http://cormack.uwaterloo.ca/cormack/cormacksigir09-rrf.pdf ,
https://shounok.fyi/rag-retrieval-chunking-hybrid-search-reranking/

## 10. Correctness side-finding — distance metric semantics

vec0's default metric is L2; `distance_metric=cosine` is declared at
table creation. On **unnormalized** vectors the two rank differently;
on unit-normalized vectors they rank identically (||a-b||^2 =
2 - 2cos). Rúnmál's Ollama backend posts to the native `/api/embed`
endpoint (verified in `src/runmal/backends/embeddings.py`) and stores
results without further normalization; per the endpoint's documented
behaviour, `/api/embed` returns L2-normalized vectors (the legacy
`/api/embeddings` endpoint did not). So Vector A is *probably*
unit-norm and its L2 ranking *probably* equals cosine ranking — but
"probably" is not proof: the roadmap includes sampling stored vector
norms from the real store for both spaces. Vector B's hash-ngram
vectors are built in-tree and their norms vary by construction unless
the embedder normalizes (check `LocalEmbeddingBackend.embed_sync`);
for B, L2-vs-cosine ranking genuinely differs, and RRF consumes only
*ranks*, so any change here is a quality change to be golden-set
tested, never a silent "fix". Note also the adapter converts vec0's
L2 distance to a pseudo-score as `1.0 - distance`, which is not a
cosine value; harmless for RRF (ranks only), wrong if ever read as a
similarity — recorded here so nobody builds on it.
Sources: https://alexgarcia.xyz/sqlite-vec/features/knn.html ,
https://refusalrate.com/ollama-embeddings

## 11. ANN options — honest verdict against this architecture

Constraints: one SQLite file per character, park-never-delete, no
server, files are the isolation boundary.

- **sqlite-vec native ANN** (IVF/DiskANN/rescore indexing): exists only
  in v0.1.10 *alphas* (still fixing DiskANN bugs). Revisit at its 1.0;
  do not build on it now.
  Source: https://github.com/asg017/sqlite-vec/releases
- **hnswlib / FAISS / usearch sidecars:** 100k x 768 float32 = 307 MB
  raw vectors per character, plus graph overhead (~320 MB per loaded
  index) — multiplied by every character kept resident. Honest ONLY
  as a rebuildable, disposable cache file beside the SQLite file,
  lazily loaded per active character; breaks the architecture if it
  becomes a second source of truth. At 100k scale, §5's quantized
  scan is an in-file equivalent without the second format.
  Sources: https://www.azcunadynamics.com/blog/hnsw-index ,
  https://www.ssdnodes.com/learn/pgvector-hnsw-index-on-a-small-vps
- **LanceDB / DuckDB-VSS as primary stores:** a second engine and file
  format per character; forks the store and breaks single-file
  portability/park semantics. **Rejected.**
  Source: https://www.dreaming.press/posts/sqlite-vec-vs-lancedb-vs-qdrant-agent-memory.html

## 12. Priority stack (what the roadmap will do, in order)

1. **Measurement harness first** — reproduce the RAG-06 method as a
   reusable tool (same store, same queries, warm, p50/p95, per-signal
   split, load recorded), plus the two verify-once checks: stored
   vector norms (both spaces) and the 2-concurrent-KNN GIL scaling
   test.
2. **Cache/mmap PRAGMAs** on retrieve-path connections (cheapest
   experiment; possibly a large multiplier on both vec0 scans).
3. **FTS reconstruction** — `ORDER BY rank`, bare terms, rarity
   filtering via cached fts5vocab counts, metadata after LIMIT,
   one-off `'optimize'`. Quality proven by overlap@50 vs the current
   FTS on golden queries.
4. **Kill the per-query recount** — cached space counts keyed by a
   store generation (~61 ms, zero quality risk).
5. **Parallel signals** — persistent 3-thread pool, thread-local
   connections (only after the GIL scaling check passes).
6. **Two-stage vector retrieval** — quantized companion table per
   space (bit first candidate, int8 alternative), oversample 2-4x,
   one-fetch numpy rescore; per-space recall proven against exact
   top-50 on golden queries. This is the asymptotic lever.
7. **Depth ablation, then (only if still needed) caches** — RRF depth
   decided by golden-set evidence; embedding/result caches last and
   never as the gate's crutch.
8. **Gate run + full suite** — p95 < 250 ms on the real 100k store by
   the RAG-06 method, all RAG batteries green, zero new suite
   failures vs the known pre-existing families.

*End of research. Companion file: `docs/RAG_SPEED_ROADMAP.md`.*
