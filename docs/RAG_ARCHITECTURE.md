# Rúnmál RAG Architecture — as built (RAG campaign, RAG-01…RAG-08)

This document describes the per-character retrieval-augmented
memory system exactly as it stands at the close of the RAG
campaign (final slice RAG-08). It is the companion to
`MEMORY_ARCHITECTURE.md`, which covers the legacy memory
subsystem (scopes, extraction, hybrid retrieval); the RAG system
lives beside it and does not replace it.

## 1. Store layout + registry

- One SQLite file per character: `<engine-data-dir>/rag/<character_id>.db`.
  Isolation is physical first, logical second: a query opens one
  character's file, so it cannot return another character's chunk.
- Inside each file: `rag_documents` (id, character_id, source_kind,
  source_id, title, ingested_at, `extractor_json` — provenance is
  never optional — chunk geometry, pinned flag), `rag_chunks`
  (id, document_id, chunk_index, text, character_id — chunk text
  is the source of truth and is never deleted by re-embedding),
  one FTS5 table `rag_fts` over chunk text, and one `vec0` vector
  table per provenance space via the existing
  `SqliteVecVectorStore`.
- Chunking reuses `ingestion.chunk_text()`'s deterministic
  word-window discipline at 120 words / 20 overlap for RAG
  documents (per-ingest, recorded on the document row).
  Chat-derived memories keep 40/8 through the legacy road.
- The registry is the `rag_stores` table in the main DB
  (migration m0044): character_id, path, created_at,
  schema_version, status, document_count, chunk_count, and
  per-space counts (`space_counts_json`), rewritten from true
  store counts after every mutation. It is the only
  cross-reference between the main DB and the per-character files.
- Character deletion never deletes a RAG file: the file is parked
  (`<character_id>.db.parked`) and its registry row marked
  `parked`. Destruction is a human decision only.
- Registry read road (RAG-08): `GET /api/v1/characters/{id}/rag/stats`
  returns one character's registry row (path, status,
  document/chunk counts, per-space counts, schema_version),
  owner-scoped like every RAG road. A character with no store yet
  reports status `absent` with zero counts; the read never
  creates a store file.

## 2. Spaces & provenance (INV-019)

Retrieval computes three independent signals, all inside the
character's own file:

1. **Vector A** — `nomic-embed-text` via Ollama (768 dims), the
   primary neural signal, resolved through the existing
   backend-profile machinery (the character owner's embedding
   activation → profile → backend; base URL from profile config).
2. **Vector B** — the in-tree local provider (`local` /
   `hash-ngram-1`): a genuinely independent second space,
   different algorithm, zero download, zero VRAM, always
   available. It is lexical-semantic and is labelled as such in
   every trace (P-041 honesty law).
3. **Lexical** — FTS5 bm25 over `rag_fts`: exact-term recall
   (names, numbers, coined words) that neither embedder can be
   trusted with.

INV-019: **spaces never mix.** Every vector lives in exactly one
provenance space (provider/model/dims/version); a query runs per
space against that space's own table. A model added later gets
its OWN new space and backfills only that space (see §7).

Every document row carries provenance in `extractor_json`:
the writing door and the writer are always named — `document` /
`webface` for user writes, `chat_extraction` for the extraction
wire, `legacy_memory` for migrated rows, and `agent` (with the
token's id, name, and owning account) for agent-door writes.

## 3. Fusion — the RRF law, and the two-fusion-laws warning

The RAG path (`rag_retrieve()` in `memory/rag_service.py`) fuses
its three signals with **Reciprocal Rank Fusion**:
`score(d) = Σ_signals 1 / (60 + rank_signal(d))`, ranks taken per
signal over that signal's own top-50, deterministic chunk-id
tiebreak. Pinned documents get a fixed post-fusion bonus of
`PINNED_RRF_BONUS = 1/61` (one rank-1 RRF value), trace-visible
per hit. Every hit carries `paths` (which signals ranked it) and
per-signal ranks; the result carries `degraded` (see §8).

⚠️ **TWO FUSION LAWS EXIST IN THIS CODEBASE — DO NOT CONFLATE THEM.**
The legacy hybrid path (`memory/retrieval.py`, serving the
user/global/chat/witness scopes) fuses with a fixed **0.65/0.35
weighted sum** of raw scores. The RAG path uses **RRF over
ranks** because its signals' raw scores are incommensurable
across models — ranks are the common currency. Each law is
correct inside its own path; neither may be "unified" into the
other without a deliberate slice. Code and tests state which law
governs where they stand.

## 4. The three doors (design D3 — three doors, one service)

All writes converge on `memory/rag_service.py::ingest` → chunk →
document+chunks+FTS in one transaction → embed under EVERY
registered space → per-space vector inserts, idempotent by chunk
id. A chunk is searchable the moment its FTS row lands.

1. **Webface door (the user writes)** — RAG-04. Engine routes
   `POST/GET /api/v1/characters/{id}/rag/documents`,
   `GET …/rag/search`, `DELETE …/rag/documents/{doc_id}`
   (explicit user act only), owner-checked with the characters
   router's 404-on-foreign convention. The W-06 Memory tab's RAG
   panel rides these roads — the product's first memory WRITE
   surface, labelled as RAG (extracted memories stay read-only).
2. **Extraction door (the engine writes)** — RAG-07.
   `ExtractionQueue` is wired into the canonical send road
   (`chats/service.py::append_message`): candidates persist
   character-scoped with witnesses AND ingest into that
   character's RAG file (`source_kind="chat_extraction"`,
   extractor honestly naming `fake-rules-1` — the shipped
   extractor is the FakeExtractor until a real LLM extractor
   slice replaces it behind the same seam). Pin-to-memory mirrors
   into RAG with `pinned=True`; unpin/delete withdraws the
   pin-sourced document. The D7 legacy migrator copies
   `scope="character"` memories into their character's RAG file
   (`source_kind="legacy_memory"`), idempotently, originals
   untouched.
3. **Agent door (agents write, ingest only)** — RAG-08. The same
   POST documents road accepts a W-10 webface agent token
   (`rma_…`, digest-stored) as an alternative credential. The
   pair shares state through the filesystem: the engine resolves
   the token through the webface store's own `agent_for_token`
   (the W-10 `/agent/v1` door's mechanism), opened on the shared
   `webface.db` in the webface data dir
   (`RUNMAL_WEBFACE_DATA_DIR` or `~/.local/share/runmal-webface`
   — the webface's own resolution). Binding is by PATH and
   OWNER: the character in the path is still resolved through
   the owner-scoped characters service, so a token naming
   another owner's character is refused before that character's
   store file is touched, and no cross-character agent write
   exists. The write is provenance-stamped
   `extractor.kind="agent"` with the token's id/name and its
   owning account. A revoked or unknown token writes nothing.
   Agent tokens open nothing else: DELETE stays refused (403),
   and every other engine route — including the RAG read roads —
   still requires local auth.

## 5. Composition seam (design D4)

Before composition, the chat's character + the latest user
message form the query; `rag_retrieve(character_id, query,
limit=8)` runs scoped to THE CHAT'S CHARACTER ONLY; hits render
as ONE `memory_retrieved` slot (header: "Recalled from
<character>'s own memory:") in the existing prompt taxonomy, so
the Prompt Trace / Inspector shows it with no inspector changes.
The producer (`memory/rag_compose.py`) is wired identically into
every composed path: bridge conversation compose (covers
`/generate` composed + bridge streaming), chats
continue/impersonate, groupchat deepening, and prompt/inspect.
Group chats rebuild the slot per turn for the SPEAKING character
only. The slot obeys the governor's `memory` budget: a token cap
of 800 drops lowest-RRF hits first, and every drop is
trace-reported (reason `rag_token_cap`), never silent. Retrieval
failure omits the slot and is trace/log visible, never fatal.

## 6. Isolation model + the north-star result

- Physical: separate file per character — a query cannot return
  another character's chunk because that chunk is not in the
  opened file.
- Namespace: every chunk/document row carries `character_id`
  denormalised, asserted equal to the file's owner on ingest.
- Logical: `rag_retrieve` takes `character_id` as a required,
  non-defaulted argument — there is no "all characters" call
  shape in the API. The legacy-scope path keeps its S407
  pre-score eligibility untouched.
- **North-star proof (RAG-07, scripts/rag07_proof.py, 24 PASS /
  0 FAIL, real Ollama llama3.2:3b):** character A, seeded via
  the webface door with an invented fact (the zarnwick moth),
  answered from it in real composed generation with the
  `memory_retrieved` slot in the trace; character B, asked
  directly, surfaced none of the fact's substance, A's store
  file was spy-verified NEVER opened during B's phase, and a
  direct `rag_retrieve` against B's store for A's fact returned
  empty.

## 7. Endless mechanics (design D6)

- No caps by design: no max-documents/chunks constants gate
  ingest anywhere in the RAG path (audited at grep level in
  RAG-06; every limit constant is a retrieval knob or chunking
  geometry). Growth is disk-bound only.
- Incremental everything: ingest embeds only new chunks. A model
  added later backfills ONLY its own space via the per-file
  `rag_reembedding_jobs` ledger (chunk-id order, cursor persisted
  per batch, resumable after a kill, replace-per-chunk
  idempotent, completed re-run is a no-op); the old space keeps
  serving until the new space's job completes — spaces
  accumulate, they do not replace.
- Deletes tombstone in one transaction: document + chunks + FTS
  rows + vectors in every space, registry counts rewritten true.
  User-initiated deletes only.
- `VACUUM` exists only as the explicit `vacuum_store`
  maintenance op — never automatic, never in the chat path
  (grep-proven: no caller in any ingest/retrieve/chat path).
- Retrieval cost is O(index): vec0 KNN + FTS5 MATCH with LIMIT;
  the only in-RAM structures are the query vector and the top-k
  candidate set.

## 8. Degradation contract

Inherited from `embed_or_fallback` (S304/S311): if Ollama is
unreachable or no embedding profile is configured, Vector A
drops out and fusion runs on B + FTS with the result's
`degraded` field NAMING the missing signal (`vector_a`) — never
a crash, never a silently-thinner result presented as full. A
chunk with no entry in a space simply has no rank from that
signal. Every hit's `paths` say exactly which signals ranked it.

## 9. The RAG-06 latency finding — stated plainly

The design's scale budget was **p95 < 250 ms** for
`rag_retrieve` at 100,000 chunks. **It was NOT met, by roughly
8×.** Measured on purplelongship (scripts/rag06_proof.py;
100,000-chunk store, 691.6 MB on disk, all three signals indexed
for all 100k chunks):

- `rag_retrieve` **p50 = 2,056.9 ms, p95 = 2,105.2 ms** at 100k chunks.
- Per-signal warm costs at 100k: FTS ≈ 480 ms, Vector B KNN
  ≈ 690 ms, Vector A KNN ≈ 770 ms — summed sequentially.
- Retrieval RAM was flat: ~86 MB peak RSS at 1k and at 100k
  chunks alike (the O(index) memory claim held; the latency
  claim did not).

The machinery is index-based throughout (no table scans).
Closing the gap is per-signal cost work — parallel signal
execution, vec0 tuning, narrower FTS — named here as a FUTURE
slice. This is the campaign's one unmet gate, recorded, not
papered over. Also noted at RAG-06: backfill write throughput is
dominated by the store's per-vector commit; a batched-commit
insert path would roughly halve backfill time (Vector A backfill
measured 9.1 ms/chunk).

### §9 update — RAG SPEED RUN close (SPD-07, 2026-11-29): the gate is MET

This update supersedes the "future slice" outlook above; nothing
above is removed — it stands as the RAG-06 record. The RAG SPEED
RUN campaign (SPD-00…SPD-07; `docs/RAG_SPEED_ROADMAP.md`) closed
the gap with per-signal cost work on the same 100k store, by the
same RAG-06 method (5 warm-up + 120 distinct queries, limit=8).

Mechanisms now in production:

- **SPD-01 read-path tuning:** `mmap_size` / `cache_size` /
  `temp_store=MEMORY` PRAGMAs applied to the connections the
  retrieve path opens.
- **SPD-02 counts cache:** store counts served from a cache on
  the retrieve path instead of being recounted per call.
- **SPD-03 FTS reconstruction:** the FTS query path rebuilt,
  with a rarity filter and `optimize_store` maintenance
  (FTS 348 → 140 ms class).
- **SPD-04 parallel signals:** the three signals execute
  concurrently on a persistent 3-thread pool; end-to-end is the
  slowest signal + ~33 ms, semantics unchanged, determinism
  proven 120/120.
- **SPD-05 two-stage int8 quantized retrieval:** a derived
  per-space int8 quantized index (held in the derived-index
  registry, rebuildable from the exact vectors) produces coarse
  candidates and the exact vectors rescore them; when the
  derived index is absent or stale the retrieve falls back to
  the exact path — the fallback discipline is part of the
  mechanism, not an error. Recall vs exact: Vector A 1.0000,
  Vector B 0.9998.
- **SPD-06 depth ablation:** `SIGNAL_LIMIT` **stays 50**. Depth
  25 bought ~6% latency but failed the recall bar (mean fused
  overlap@8 0.8667 against the required ≥ 0.99, top-1 changed
  on 103/120 queries), so no depth cut was taken.

Formal gate run (SPD-07, `scripts/rag_speed_bench.py`,
2026-11-29; log `~/rag-speed-tmp/spd07_gate_bench.log`):
loadavg 1.31 / 2.14 / 2.71 at start, MemAvailable ~32.98 GB,
store file 799,035,392 B, both spaces indexed at 100,000 chunks.

- End-to-end **p50 = 229.5 ms, p95 = 238.2 ms, max = 243.7 ms**
  — **BUDGET p95 < 250 ms: MET.**
- Per-signal medians (limit=50): FTS 138.4 ms, Vector B
  115.9 ms, Vector A 180.5 ms.
- Stretch ambition p50 < 100 ms: **NOT met** (229.5 ms),
  recorded honestly; it was an ambition, never the gate.

The before/after arc: RAG-06 baseline p50 2,056.9 / p95
2,105.2 ms → SPD-07 gate p50 229.5 / p95 238.2 ms (≈ 8.8× on
p95) — no result cache as the mechanism, the store unshrunk,
the query set unweakened.

## 10. The mxbai non-decision

A second NEURAL space was designed as a candidate only:
`mxbai-embed-large` (~0.67 GB, 1024 dims) registering as Vector
B′ in its own provenance space. **It was never pulled.** The
pull was flagged as a slice-level decision inside RAG-04 and was
NOT taken; the campaign banks without Vector B′. The multi-model
claim as built rests on A (neural) + B (local lexical-semantic,
honestly labelled) + FTS — three independent signals, two
embedding spaces. Pulling mxbai remains an open decision for a
future slice, not a silent assumption anywhere in this system.

## 11. Campaign census (measured, RAG-08)

OpenAPI census of the engine app, measured at each banking:

| Point | Paths | Operations | Delta |
|---|---|---|---|
| Pristine baseline e11c729 (pre-RAG) | 358 | 453 | — |
| After RAG-04 (doors 1 routes) | 361 | 457 | +3 paths / +4 ops |
| After RAG-08 (stats road) | 362 | 458 | +1 path / +1 op |

RAG-01/02/03/05/06/07 added zero routes. (The 354-path figure in
older pins was already stale before RAG — the Amendment-1/2 era
voice + image roads took the true count to 358 on pristine
e11c729.) Campaign total: **+4 paths / +5 operations over the
true baseline.**
