# Memory Status Conformance — Rúnmál (schema v1.0, Strix Study F4b)

Producer: `runmal-memory-status-reporter`, implemented by
`scripts/memory_status_report.py` (stdlib only, read-only by
construction: reads /proc, writes only stdout; never starts or
restarts Rúnmál). Schema: `docs/MEMORY_STATUS_SCHEMA_v1.md` in the
RuneForgeAI-MimirAlloc repo (Strix Study slice F1). Pattern: the
HugrGate reporter of slice F2 and the SnowFall reporter of slice F3,
adapted to Rúnmál's own surfaces.

## What Rúnmál actually exposes

- **Processes.** Entry points (pyproject `[project.scripts]`):
  `runmal` (the engine: `runmal serve`, FastAPI/uvicorn, default port
  8098 per `runmal.__main__:DEFAULT_PORT`), `runmal-webface`
  (`python -m runmal.webface`), `runmal-launcher`. Engine and webface
  are independent roots — siblings under the user systemd instance in
  the reference deployment (`docs/systemd/runmal.service` is the
  documented unit shape) — so the reporter observes ONE tree per run,
  rooted at `--pid`, at the engine port's listener, or at a cmdline
  tree root, hard-capped at 32 processes (§2.8 bound declared here).
- **Per-process RSS** from `/proc/<pid>/status` VmRSS, emitted as
  `resident_estimate_bytes` with `resident_estimate_is_estimate: true`
  at every appearance — the declared §2.4 subset is
  `resident_estimate` only; Rúnmál keeps none of the seven counters.
- **HTTP status surfaces: no memory counters.** `GET /healthz`
  returns {status, version}; the auth-gated `GET /api/v1/status`
  returns {status, version, auth} (`src/runmal/app.py`). The reporter
  is /proc-only by necessity, not by preference; this absence is
  declared in `declared_absences`.
- **Memory subsystem counters: ABSENT.** `src/runmal/memory/` (RAG
  service, sqlite-vec vector store, nucleus, graph, consolidation)
  keeps its counters in-process and in its SQLite data directory. No
  /proc, socket, or HTTP surface exposes document counts, index
  sizes, or cache sizes for a running engine. Data-directory file
  sizes are filesystem facts about files, not observations of the
  process, and are not emitted; configuration values are not
  observations either.
- **Token budget governor: no schema surface.** The governor
  (`src/runmal/prompt/governor.py`) budgets prompt TOKENS and trims
  prompt slots by declared policy. Tokens are not bytes, trimming is
  not admission, and its counts are not emitted here.
- **Backends: consumer observations only.** Inference and embedding
  backends (Ollama, Aesir, OpenAI-compatible endpoints) are external
  HTTP services Rúnmál consumes. The reporter emits the tree's
  established outbound TCP connections as `backend_observations`
  (`relationship: "consumer_observation"`, well-known ports
  labelled: 8098 runmal_engine, 11434 ollama_default). No connection
  open at sample time → no observation; a configured endpoint is
  never dressed up as a live one. Config files and process
  environments are not read.
- **Boot identity:** `boot_id` verbatim (string) from
  `/proc/sys/kernel/random/boot_id`. The uint64 `boot_generation`
  lease field is ABSENT — no lease-carrying surface exists.
- **Freshness:** `source_sequence` = host monotonic sample instant
  (ms), with `sampled_at_monotonic_ms` and
  `snapshot_flags: ["approximate"]` on every snapshot.
- **Platform observations:** host MemTotal/MemAvailable
  (`/proc/meminfo`) and memory PSI (`/proc/pressure/memory`), each
  source-labelled. These are host observations, never Rúnmál's bytes.
- **Field count:** top-level scalar fields, ≤ 64 (§2.8); the live
  count is emitted as `field_count`.

## Declared absences (§2.2/§2.4–§2.7)

Lease identity (boot/controller generation, owner-scope lease,
nonce), freshness window, the six accounting states other than
`resident_estimate`, HTTP status memory counters, memory-subsystem
counters, the token budget governor, pressure rung, byte-class table
(and therefore no grand total anywhere — RSS estimates, fdinfo client
totals, and connection observations are separate labelled evidence
sets, never summed), reclaim/trim counters, fence counters,
retirement counters, op-rate counters, GPU circuit state, and
backend internals. Each is named in the emitted `declared_absences`
list (18 entries).

## Refusals

Rúnmál issues no memory refusals: `refusals: []` with
`refusal_capability: "absent_no_memory_admission"`. Two refusal-shaped
surfaces exist and are deliberately NOT re-labelled as schema
refusals: the client-side Aesir admission check
(`src/runmal/backends/aesir.py:check_admission`) bounds a chat
payload against a *consumed backend's* context admission (at most
131072 bytes of messages, 64 KiB per message text field) and raises
`ContextOverflow` in-process — it is a consumer-side payload bound,
not this process's memory admission, and it produces no refusal
object any external observer can read; and the token governor's slot
trims, which are prompt composition, not memory. The consumer-side
helpers (`classify_refusal`, `accepts_schema_version`) implement
§1/§3: unknown category → `state_error` with the original `reason`
preserved; unrecognised major version rejected as `state_error`,
never downgraded; unknown fields ignored.

## Conformance

Fixture tests (`tests/test_memory_status_report.py`, synthetic /proc
trees, the repo's pytest convention) cover shape/estimate labelling,
the memory-subsystem and governor absences, consumer-only backend
observations (listener sockets excluded), both discovery roads, the
webface as its own tree, the wake-helper exclusion, the
missing-process error, and the three refusal rules. Live conformance
was run read-only against the already-running engine and webface on
the deployment host (no service was started or restarted for this
slice); see the slice record (Strix Study F4b) for the live numbers
and the item-by-item checklist.
