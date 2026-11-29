#!/usr/bin/env python3
"""RAG-08 REAL proof -- the agent door (D3 door 3) + campaign close.

In-process surface (the RAG-05/07 pattern): TestClient against
create_app on a SCRATCH data dir; generation is the REAL Ollama
llama3.2:3b (base URL from the OLLAMA_HOST env var only -- never a
literal in code). The webface store lives in a scratch dir named
by RUNMAL_WEBFACE_DATA_DIR -- the pair's shared state -- and the
agent token is minted through the product's own road
(webface w10.create_agent_token over the store), then revoked
through the store's own revocation.

Cast: character A belongs to the pair's owner. Character B
belongs to ANOTHER owner (written straight to the DB, the
rag04/rag08 test pattern) and is seeded with its own RAG document
through the service, so B's store file exists and can be hashed.

Checks:
1. Agent-token POST over HTTP to A's documents road lands in A's
   store (owner GET documents/search shows it) with extractor
   provenance kind="agent".
2. The fact SURFACES in A's next real chat: composed generation
   answering about it, with the memory_retrieved slot carrying it
   in the trace.
3. The same token POSTing to B's road is REFUSED, and B's store
   file is byte-unchanged (sha256 before == after, both printed).
4. After revocation, a POST to A is refused and nothing new is
   written.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sqlite3
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src"))

FACT = ("The quilven beetle of Oss Fenn glows amber over black "
        "water, and it taps the reed stems in a soft quintet rhythm.")
TERMS = ("quilven", "amber", "quintet")
QUESTION_A = ("Tell me about the quilven beetle - what colour does "
              "it glow, and how does it tap the reed stems?")


def _card(name, description):
    return {"spec": "chara_card_v2", "spec_version": "2.0",
            "data": {"name": name, "description": description,
                     "personality": "Plain-spoken and helpful. Answer "
                     "questions directly, using everything in your "
                     "context, including any recalled memories. If you "
                     "do not know something, say so plainly.",
                     "scenario": "", "first_mes": "", "mes_example": "",
                     "creator_notes": "", "system_prompt": f"You are {name}. "
                     "When your context contains a passage beginning "
                     "'Recalled from', those are your own true memories: "
                     "answer from them exactly and never contradict them.",
                     "post_history_instructions": "", "alternate_greetings": [],
                     "tags": [], "creator": "rag08-proof",
                     "character_version": "", "extensions": {}}}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--data-dir", type=Path,
                    default=Path.home() / "rag-tmp" / "rag08-proof-data")
    ap.add_argument("--model", default="llama3.2:3b")
    args = ap.parse_args()
    base_url = os.environ.get("OLLAMA_HOST", "")
    if not base_url:
        print("FAIL: OLLAMA_HOST env var is required (the Ollama base "
              "URL lives in config/env, never in code)")
        return 1
    os.environ["RUNMAL_DATA_DIR"] = str(args.data_dir)
    face_dir = args.data_dir / "webface"
    os.environ["RUNMAL_WEBFACE_DATA_DIR"] = str(face_dir)
    args.data_dir.mkdir(parents=True, exist_ok=True)

    from fastapi.testclient import TestClient

    from runmal.app import create_app
    from runmal.auth import get_or_create_credential
    from runmal.db.base import create_db_engine, create_session_factory
    from runmal.db.migrate import migrate_to_head
    from runmal.memory.rag_service import RagService
    from runmal.webface import w10
    from runmal.webface.security import hash_password
    from runmal.webface.store import Store

    db_path = args.data_dir / "runmal.db"
    migrate_to_head(db_path)
    client = TestClient(create_app(create_session_factory(
        create_db_engine(db_path))))
    token = get_or_create_credential()
    client.headers.update({"Authorization": f"Bearer {token}"})
    client.get("/api/v1/characters")
    ok = True

    def check(label, passed, detail=""):
        nonlocal ok
        ok = ok and bool(passed)
        print(f"{'PASS' if passed else 'FAIL'}: {label}" + (f" -- {detail}" if detail else ""))

    print(f"fact F: {FACT}")

    profile = client.post("/api/v1/backend-profiles", json={
        "name": "rag08-ollama", "chat_backend": "ollama",
        "chat_model": args.model, "config": {"base_url": base_url}})
    check("created REAL Ollama chat profile", profile.status_code in (200, 201),
          f"{profile.status_code} model={args.model}")
    profile_id = profile.json()["id"]

    created_a = client.post("/api/v1/characters", json={
        "card": _card("Celandine Moss", "A fen warden who catalogues marsh insects.")})
    check("created character A (owner's own)", created_a.status_code == 201)
    char_a = created_a.json()["id"]

    # Character B: ANOTHER owner's, straight to the DB; seeded via
    # the service so its store file exists for hashing.
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("INSERT INTO users(id, name, created_at) "
                     "VALUES('other-owner', 'Other', '2026-01-01T00:00:00+00:00')")
        conn.execute(
            "INSERT INTO characters(id, user_id, name, card_json, created_at, "
            "version_no, content_hash, provenance_json) VALUES('foreign-char-b', "
            "'other-owner', 'Foreign B', '{}', '2026-01-01T00:00:00+00:00', 1, '', '{}')")
        conn.commit()
    finally:
        conn.close()
    char_b = "foreign-char-b"
    svc = RagService(args.data_dir, main_db_path=db_path)
    svc.ingest(char_b, "B keeps a private ledger of fen tolls, bound in grey cloth.",
               "document", "b-seed", "B seed")
    path_b = svc.store_path(char_b)
    hash_before = hashlib.sha256(path_b.read_bytes()).hexdigest()
    print(f"B store file: {path_b}")
    print(f"B sha256 BEFORE: {hash_before}")
    check("character B (foreign owner) seeded; store file exists", path_b.is_file())

    # -- Mint a REAL agent token through the product's own road ---
    store = Store(face_dir)
    user = store.create_user("volmarr", hash_password("long-enough-1"))
    view, agent_token = w10.create_agent_token(store, user["id"], "Yrsa")
    check("minted a REAL agent token via w10.create_agent_token",
          agent_token.startswith("rma_"), f"token name={view['name']} id={view['id']}")
    agent_headers = {"Authorization": f"Bearer {agent_token}"}
    road_a = f"/api/v1/characters/{char_a}/rag/documents"

    # -- Check 1: agent POST lands in A with agent provenance -----
    posted = client.post(road_a, json={"text": FACT, "title": "The Quilven Beetle"},
                         headers=agent_headers)
    check("agent-token POST to A's documents road accepted",
          posted.status_code == 201, f"status {posted.status_code}: {posted.text[:160]}")
    record = posted.json() if posted.status_code == 201 else {}
    extractor = record.get("extractor") or {}
    check("document provenance is kind='agent' with the token's identity",
          extractor.get("kind") == "agent" and extractor.get("token_name") == "Yrsa",
          json.dumps(extractor))
    listed = client.get(road_a)
    check("owner GET documents shows the agent-written document in A's store",
          listed.status_code == 200 and
          [d["id"] for d in listed.json()["documents"]] == [record.get("id")])
    found = client.get(f"/api/v1/characters/{char_a}/rag/search",
                       params={"q": "quilven beetle amber"})
    check("owner GET search finds the agent-written document",
          found.status_code == 200 and bool(found.json()["hits"]),
          f"hits={len(found.json()['hits']) if found.status_code == 200 else '?'}")

    # -- Check 2: the fact surfaces in A's next real chat ---------
    chat = client.post("/api/v1/chats", json={
        "title": "rag08 A", "character_id": char_a, "greeting_mode": "quiet"})
    check("created a chat with A", chat.status_code == 201)
    chat_a = chat.json()["id"]
    said = client.post(f"/api/v1/chats/{chat_a}/messages",
                       json={"role": "user", "content": QUESTION_A})
    check("appended the question via the real send road",
          said.status_code in (200, 201))
    parts = []
    mode = backend_key = None
    with client.stream("POST", "/api/v1/generate", json={
            "chat_id": chat_a, "profile_id": profile_id}) as resp:
        mode = resp.headers.get("x-generation-mode")
        backend_key = resp.headers.get("x-backend-key")
        for line in resp.iter_lines():
            if not line.startswith("data:"):
                continue
            event = json.loads(line[5:])
            if event.get("type") == "token":
                parts.append(event["text"])
            elif event.get("type") == "error":
                print(f"generation error event: {event}")
    answer_a = "".join(parts)
    print(f"A generation mode={mode} backend_key={backend_key}")
    print(f"A answer: {answer_a}")
    check("A's generation was composed mode on the real ollama backend",
          mode == "composed" and backend_key == "ollama")
    for term in ("amber", "quintet"):
        check(f"A's answer contains the agent-written fact's key term {term!r}",
              term in answer_a.lower())
    trace = client.post("/api/v1/debug/prompt-inspect", json={
        "chat_id": chat_a, "messages": [QUESTION_A], "include_preview": True})
    check("prompt-inspect answered", trace.status_code == 200)
    result = trace.json() if trace.status_code == 200 else {}
    memory_rows = [r for r in result.get("slots", []) if r["kind"] == "memory_retrieved"]
    included = [r for r in memory_rows if r["status"] == "included"]
    check("trace shows the memory_retrieved slot included", bool(included))
    preview_text = json.dumps(result.get("prompt_preview") or {})
    check("the slot carries the agent-written fact (preview contains 'quilven')",
          "quilven" in preview_text.lower())

    # -- Check 3: same token against B refused; B byte-unchanged --
    refused = client.post(f"/api/v1/characters/{char_b}/rag/documents",
                          json={"text": FACT, "title": "Intrusion"},
                          headers=agent_headers)
    check("same agent token POST to foreign B's road REFUSED",
          refused.status_code in (401, 403, 404), f"status {refused.status_code}")
    hash_after = hashlib.sha256(path_b.read_bytes()).hexdigest()
    print(f"B sha256 AFTER:  {hash_after}")
    check("B's store file is byte-unchanged (sha256 before == after)",
          hash_after == hash_before, f"before={hash_before} after={hash_after}")

    # -- Check 4: revoke -> POST to A refused, nothing new --------
    revoked = store.revoke_agent_token(user["id"], view["id"])
    check("revoked the token through the store's own revocation", revoked is True)
    total_before = client.get(road_a).json()["total"]
    again = client.post(road_a, json={"text": "A second secret the revoked token must never land."},
                        headers=agent_headers)
    check("revoked token POST to A REFUSED", again.status_code in (401, 403),
          f"status {again.status_code}")
    total_after = client.get(road_a).json()["total"]
    check("nothing new was written by the revoked token",
          total_after == total_before, f"total before={total_before} after={total_after}")

    print("RAG-08 PROOF: " + ("ALL PASS" if ok else "FAILURES PRESENT"))
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
