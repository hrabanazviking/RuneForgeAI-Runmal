#!/usr/bin/env python3
"""RAG-02 real proof: multi-space vector indexing against REAL Ollama.

Scratch data dir + scratch main DB. A scratch character is created
whose owner has an ollama/nomic-embed-text embedding profile
(profile rows are DATA in the scratch DB; the base URL comes from
the OLLAMA_HOST environment variable - no address is hardcoded).
One document is ingested through RagService (Vector A resolved
through the profile machinery, Vector B the in-tree local
provider). A paraphrase query sharing ZERO content words with the
document is embedded by the real backend and KNN-searched over
Vector A's space: the seeded chunk must be the top hit, while the
FTS path for the same query must return NOTHING.
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
import uuid
from datetime import UTC, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from runmal.backends.embeddings import EmbeddingProvenance  # noqa: E402
from runmal.db.migrate import migrate_to_head  # noqa: E402
from runmal.memory.rag_service import RagService  # noqa: E402

USER_ID = "rag02-proof-user"
CHAR_ID = "rag02-proof-scratch"
PROFILE_ID = "rag02-proof-profile"
DOC_TEXT = (
    "The harbourmaster keeps a brass astrolabe hidden beneath the "
    "floorboards of the tide-watch hut, wrapped in oilcloth beside "
    "a bundle of charts marked with pencilled soundings."
)
QUERY = "what navigation instrument is stashed under planks where sea is observed"
A_PROV = EmbeddingProvenance(provider="ollama", model="nomic-embed-text", dims=768, version="1")
B_KEY = "local|hash-ngram-1|256|1"
A_KEY = "ollama|nomic-embed-text|768|1"


def seed_main_db(main_db: Path, base_url: str) -> None:
    now = datetime.now(UTC).isoformat()
    conn = sqlite3.connect(main_db)
    try:
        conn.execute("INSERT INTO users(id, name, created_at) VALUES(?,?,?)", (USER_ID, "RAG02 Proof", now))
        conn.execute("INSERT INTO characters(id, user_id, name, card_json, created_at, version_no, content_hash, provenance_json) VALUES(?,?,?,?,?,?,?,?)", (CHAR_ID, USER_ID, "RAG02 Scratch", "{}", now, 1, "", "{}"))
        conn.execute("INSERT INTO backend_profiles(id, user_id, name, chat_backend, chat_model, embedding_backend, embedding_model, stt_ref, tts_ref, chat_secret_ref, embedding_secret_ref, config_json, created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)", (PROFILE_ID, USER_ID, "rag02-ollama", "fake", "", "ollama", "nomic-embed-text", "", "", "", "", json.dumps({"base_url": base_url}), now))
        conn.execute("INSERT INTO embedding_activation(user_id, profile_id, provenance_key, updated_at) VALUES(?,?,?,?)", (USER_ID, PROFILE_ID, "", now))
        conn.commit()
    finally:
        conn.close()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--data-dir", default=str(Path.home() / "rag-tmp" / "rag02-proof-data"))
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
    result = svc.ingest(CHAR_ID, DOC_TEXT, source_kind="document", source_id="astrolabe-1", title="Tide Watch Secret")
    ok = True
    passed = len(result.chunk_ids) == 1 and not result.not_indexed
    ok = ok and passed
    print(f"{'PASS' if passed else 'FAIL'}: ingest indexed Vector A with no skip recorded (not_indexed={list(result.not_indexed)}, space_counts={result.space_counts})")
    counts = svc.space_counts(CHAR_ID)
    passed = counts.get(A_KEY, 0) >= 1
    ok = ok and passed
    print(f"{'PASS' if passed else 'FAIL'}: Vector A space count >= 1 (count={counts.get(A_KEY)})")
    passed = counts.get(B_KEY, 0) >= 1
    ok = ok and passed
    print(f"{'PASS' if passed else 'FAIL'}: Vector B space count >= 1 for the same ingest (count={counts.get(B_KEY)})")
    hits = svc.search_vector(CHAR_ID, QUERY, provenance=A_PROV, limit=5)
    top = hits[0] if hits else None
    passed = top is not None and top.chunk_id == result.chunk_ids[0] and "astrolabe" in top.text
    ok = ok and passed
    print(f"{'PASS' if passed else 'FAIL'}: paraphrase KNN over Vector A top hit is the seeded chunk (hits={[(h.chunk_id[:8], round(h.score, 4)) for h in hits]}, top_text={top.text[:60]!r}...)" if top else "FAIL: paraphrase KNN over Vector A returned no hits")
    fts_hits = svc.search_fts(CHAR_ID, QUERY, limit=5)
    passed = fts_hits == []
    ok = ok and passed
    print(f"{'PASS' if passed else 'FAIL'}: FTS path empty for the same paraphrase query {QUERY!r} (hits={len(fts_hits)})")
    row = svc.get_registry_row(CHAR_ID)
    spaces = json.loads(row["space_counts_json"])["spaces"] if row else {}
    passed = spaces.get(A_KEY) == counts.get(A_KEY) and spaces.get(B_KEY) == counts.get(B_KEY) and A_KEY in spaces and B_KEY in spaces
    ok = ok and passed
    print(f"{'PASS' if passed else 'FAIL'}: registry space_counts_json names both spaces with true counts (spaces={spaces})")
    print(f"{'PASS' if ok else 'FAIL'}: RAG-02 proof overall")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
