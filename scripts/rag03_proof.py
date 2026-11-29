#!/usr/bin/env python3
"""RAG-03 real proof: RRF fusion retrieval against REAL Ollama.

Scratch data dir + scratch main DB (profile rows are DATA in the
scratch DB; the Ollama base URL comes from the OLLAMA_HOST env var -
no address is hardcoded). Three documents are seeded so the signals
disagree on purpose:
- DECOY: stuffed with the query's exact terms, but about a decoy
  topic (a crossword anagram corner) -> the FTS-obvious answer.
- SEMANTIC: the astrolabe text - the real answer, sharing (almost)
  no content terms with the query -> the Vector-A-obvious answer.
- BOTH: genuinely about the topic AND sharing the query's terms ->
  ranked by all three signals.
The proof prints each signal's ranked list, hand-computes the RRF
table from those ranks (score = sum of 1/(60+rank)), and PASSes when
rag_retrieve's fused order + scores match the hand computation.
Then it re-runs retrieval with the Ollama profile REMOVED (a second
scratch main DB with no character/profile rows) and prints the
degraded result naming Vector A, with results still returned.
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from datetime import UTC, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from runmal.backends.embeddings import EmbeddingProvenance  # noqa: E402
from runmal.db.migrate import migrate_to_head  # noqa: E402
from runmal.lorebooks.vector_match import LocalEmbeddingBackend  # noqa: E402
from runmal.memory.rag_service import RRF_K, SIGNAL_LIMIT, RagService  # noqa: E402

USER_ID = "rag03-proof-user"
CHAR_ID = "rag03-proof-scratch"
PROFILE_ID = "rag03-proof-profile"
QUERY = "what navigation instrument is stashed under planks where sea is observed"
SEMANTIC_TEXT = (
    "The harbourmaster keeps a brass astrolabe hidden beneath the "
    "floorboards of the tide-watch hut, wrapped in oilcloth beside "
    "a bundle of charts marked with pencilled soundings."
)
DECOY_TEXT = (
    "Crossword anagram corner: what is stashed under planks where "
    "sea observed - what is stashed under planks where sea observed "
    "- navigation instrument navigation instrument; unscramble the "
    "puzzle words what is stashed under planks where sea observed "
    "navigation instrument in today's word-search grid game."
)
BOTH_TEXT = (
    "The astrolabe, a navigation instrument for reading the sea sun, "
    "is stashed under the planks of the tide-watch hut where the "
    "sea is observed each dawn by the harbourmaster's apprentice."
)
A_PROV = EmbeddingProvenance(provider="ollama", model="nomic-embed-text", dims=768, version="1")
B_PROV = LocalEmbeddingBackend().provenance


def seed_main_db(main_db: Path, base_url: str) -> None:
    now = datetime.now(UTC).isoformat()
    conn = sqlite3.connect(main_db)
    try:
        conn.execute("INSERT INTO users(id, name, created_at) VALUES(?,?,?)", (USER_ID, "RAG03 Proof", now))
        conn.execute("INSERT INTO characters(id, user_id, name, card_json, created_at, version_no, content_hash, provenance_json) VALUES(?,?,?,?,?,?,?,?)", (CHAR_ID, USER_ID, "RAG03 Scratch", "{}", now, 1, "", "{}"))
        conn.execute("INSERT INTO backend_profiles(id, user_id, name, chat_backend, chat_model, embedding_backend, embedding_model, stt_ref, tts_ref, chat_secret_ref, embedding_secret_ref, config_json, created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)", (PROFILE_ID, USER_ID, "rag03-ollama", "fake", "", "ollama", "nomic-embed-text", "", "", "", "", json.dumps({"base_url": base_url}), now))
        conn.execute("INSERT INTO embedding_activation(user_id, profile_id, provenance_key, updated_at) VALUES(?,?,?,?)", (USER_ID, PROFILE_ID, "", now))
        conn.commit()
    finally:
        conn.close()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--data-dir", default=str(Path.home() / "rag-tmp" / "rag03-proof-data"))
    args = ap.parse_args()
    base_url = os.environ.get("OLLAMA_HOST", "")
    if not base_url:
        print("FAIL: OLLAMA_HOST env var is required (the Ollama base URL lives in config/env, never in code)")
        return 1
    data_dir = Path(args.data_dir)
    data_dir.mkdir(parents=True, exist_ok=True)
    main_db = data_dir / "runmal.db"
    migrate_to_head(main_db)
    seed_main_db(main_db, base_url)
    svc = RagService(data_dir)
    labels = {}
    for source_id, text, title in (("semantic", SEMANTIC_TEXT, "Tide Watch Secret"), ("decoy", DECOY_TEXT, "Crossword Corner"), ("both", BOTH_TEXT, "Astrolabe Note")):
        result = svc.ingest(CHAR_ID, text, source_kind="document", source_id=source_id, title=title)
        assert len(result.chunk_ids) == 1 and not result.not_indexed, result
        labels[result.chunk_ids[0]] = source_id
    ok = True
    a_hits = svc.search_vector(CHAR_ID, QUERY, provenance=A_PROV, limit=SIGNAL_LIMIT)
    b_hits = svc.search_vector(CHAR_ID, QUERY, provenance=B_PROV, limit=SIGNAL_LIMIT)
    f_hits = svc.search_fts(CHAR_ID, QUERY, limit=SIGNAL_LIMIT)
    print(f"query: {QUERY!r}")
    for name, hits in (("vector_a", a_hits), ("vector_b", b_hits), ("fts", f_hits)):
        print(f"signal {name}: " + ", ".join(f"#{i + 1} {labels[h.chunk_id]}({h.chunk_id[:8]})" for i, h in enumerate(hits)))
    passed = bool(f_hits) and labels[f_hits[0].chunk_id] == "decoy"
    ok = ok and passed
    print(f"{'PASS' if passed else 'FAIL'}: FTS-obvious answer is the decoy (top={labels[f_hits[0].chunk_id] if f_hits else None})")
    passed = bool(a_hits) and labels[a_hits[0].chunk_id] in ("semantic", "both") and labels[a_hits[0].chunk_id] != "decoy"
    ok = ok and passed
    print(f"{'PASS' if passed else 'FAIL'}: Vector-A-obvious answer differs from FTS (top={labels[a_hits[0].chunk_id] if a_hits else None})")
    ranks = {}
    for signal, hits in (("vector_a", a_hits), ("vector_b", b_hits), ("fts", f_hits)):
        ranks[signal] = {h.chunk_id: i + 1 for i, h in enumerate(hits)}
    expected = {}
    for rmap in ranks.values():
        for chunk_id, rank in rmap.items():
            expected[chunk_id] = expected.get(chunk_id, 0.0) + 1.0 / (RRF_K + rank)
    print("hand-computed RRF table:")
    for chunk_id, score in sorted(expected.items(), key=lambda kv: (-kv[1], kv[0])):
        per = ", ".join(f"{s}={ranks[s].get(chunk_id)}" for s in ("vector_a", "vector_b", "fts"))
        print(f"  {labels[chunk_id]:9s} ({chunk_id[:8]}) score={score:.12f} ranks[{per}]")
    expected_order = sorted(expected, key=lambda c: (-expected[c], c))
    result = svc.rag_retrieve(CHAR_ID, QUERY, limit=8)
    print("rag_retrieve fused order:")
    for hit in result.hits:
        print(f"  {labels[hit.chunk_id]:9s} ({hit.chunk_id[:8]}) score={hit.score:.12f} paths={list(hit.paths)} ranks={hit.ranks}")
    print(f"degraded (full run): {list(result.degraded)}")
    passed = result.degraded == () and [h.chunk_id for h in result.hits] == expected_order and all(abs(h.score - expected[h.chunk_id]) < 1e-9 for h in result.hits)
    ok = ok and passed
    print(f"{'PASS' if passed else 'FAIL'}: fused order + scores match the hand-computed RRF table")
    both_id = next(cid for cid, lab in labels.items() if lab == "both")
    both_hit = next(h for h in result.hits if h.chunk_id == both_id)
    passed = both_hit.paths == ("vector_a", "vector_b", "fts")
    ok = ok and passed
    print(f"{'PASS' if passed else 'FAIL'}: the three-signal chunk 'both' is ranked by all three signals and fused at position {[h.chunk_id for h in result.hits].index(both_id) + 1} of {len(result.hits)}")
    # Degradation live: same store file, main DB with NO profile rows.
    empty_db = data_dir / "empty-main.db"
    migrate_to_head(empty_db)
    svc_deg = RagService(data_dir, main_db_path=empty_db)
    deg = svc_deg.rag_retrieve(CHAR_ID, QUERY, limit=8)
    print(f"degraded run (profile removed): degraded={list(deg.degraded)} hits={[labels[h.chunk_id] for h in deg.hits]}")
    passed = deg.degraded == ("vector_a",) and len(deg.hits) > 0
    ok = ok and passed
    print(f"{'PASS' if passed else 'FAIL'}: degradation names vector_a and B+FTS results are still returned")
    print(f"{'PASS' if ok else 'FAIL'}: RAG-03 proof overall")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
