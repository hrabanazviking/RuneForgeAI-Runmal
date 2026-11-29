#!/usr/bin/env python3
"""RAG-05 real proof: retrieval enters a REAL generation.

Surface driven: the engine's own composed generation path in
process -- TestClient against create_app on a SCRATCH data dir,
POST /api/v1/generate in composed mode (chat_id only), which
composes through bridge.conversation.compose_messages (the seam
RAG-05 wired) and streams from a REAL Ollama backend
(llama3.2:3b; base URL from the OLLAMA_HOST env var only --
never a literal in code).

Setup: a scratch character whose CARD and CHAT HISTORY contain
nothing about the seeded fact. The fact is ingested ONLY into
the character's per-character RAG store (rag_service.ingest).
The question's correct answer REQUIRES the seeded fact.

PASS requires BOTH:
1. the generated answer uses the fact (distinctive terms checked
   and printed), and
2. the product's own prompt trace (POST /debug/prompt-inspect,
   S214 machinery) shows the memory_retrieved slot included, and
   its preview payload carries the fact text.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src"))

FACT = ("Marla's grandmother keeps a lighthouse on the skerries whose "
        "flame burns cobalt blue every third night, lit from a brass "
        "lamp filled with seal oil.")
QUESTION = ("What colour is the flame in your grandmother's "
            "lighthouse, and how often does it burn that colour?")
TERMS = ("blue", "third")
CARD = {"spec": "chara_card_v2", "spec_version": "2.0",
        "data": {"name": "Marla Ragfive", "description": "A harbour "
                 "pilot who ferries mail between the islands.",
                 "personality": "Plain-spoken and helpful. Answer "
                 "questions directly, using everything in your "
                 "context, including any recalled memories.",
                 "scenario": "", "first_mes": "", "mes_example": "",
                 "creator_notes": "", "system_prompt": "You are Marla "
                 "Ragfive. When your context contains a passage "
                 "beginning 'Recalled from', those are your own true "
                 "memories: answer from them exactly and never "
                 "contradict them.",
                 "post_history_instructions": "", "alternate_greetings": [],
                 "tags": [], "creator": "rag05-proof",
                 "character_version": "", "extensions": {}}}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--data-dir", type=Path,
                    default=Path.home() / "rag-tmp" / "rag05-proof-data")
    ap.add_argument("--model", default="llama3.2:3b")
    args = ap.parse_args()
    base_url = os.environ.get("OLLAMA_HOST", "")
    if not base_url:
        print("FAIL: OLLAMA_HOST env var is required (the Ollama base "
              "URL lives in config/env, never in code)")
        return 1
    os.environ["RUNMAL_DATA_DIR"] = str(args.data_dir)
    args.data_dir.mkdir(parents=True, exist_ok=True)

    from fastapi.testclient import TestClient

    from runmal.app import create_app
    from runmal.auth import get_or_create_credential
    from runmal.db.base import create_db_engine, create_session_factory
    from runmal.db.migrate import migrate_to_head
    from runmal.memory.rag_service import RagService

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

    profile = client.post("/api/v1/backend-profiles", json={
        "name": "rag05-ollama", "chat_backend": "ollama",
        "chat_model": args.model, "config": {"base_url": base_url}})
    check("created REAL Ollama chat profile", profile.status_code in (200, 201),
          f"{profile.status_code} model={args.model}")
    profile_id = profile.json()["id"]
    created = client.post("/api/v1/characters", json={"card": CARD})
    check("created scratch character", created.status_code == 201, created.text[:120])
    char_id = created.json()["id"]
    card_text = json.dumps(CARD).lower()
    check("card contains NOTHING about the seeded fact",
          "lighthouse" not in card_text and "cobalt" not in card_text)
    chat = client.post("/api/v1/chats", json={
        "title": "rag05 proof", "character_id": char_id,
        "greeting_mode": "quiet"})
    check("created chat bound to the character", chat.status_code == 201, chat.text[:120])
    chat_id = chat.json()["id"]

    svc = RagService(args.data_dir, main_db_path=db_path)
    ingested = svc.ingest(char_id, FACT, source_kind="document",
                          source_id="grandmothers-lighthouse",
                          title="Grandmother's Lighthouse")
    check("seeded the character's RAG store (ingest)",
          len(ingested.chunk_ids) >= 1, f"chunks={len(ingested.chunk_ids)}")

    said = client.post(f"/api/v1/chats/{chat_id}/messages",
                       json={"role": "user", "content": QUESTION})
    check("appended the question as the latest user message",
          said.status_code in (200, 201), said.text[:120])
    print(f"question: {QUESTION}")

    answer_parts = []
    mode = backend_key = None
    with client.stream("POST", "/api/v1/generate", json={
            "chat_id": chat_id, "profile_id": profile_id}) as resp:
        mode = resp.headers.get("x-generation-mode")
        backend_key = resp.headers.get("x-backend-key")
        for line in resp.iter_lines():
            if not line.startswith("data:"):
                continue
            event = json.loads(line[5:])
            if event.get("type") == "token":
                answer_parts.append(event["text"])
            elif event.get("type") == "error":
                print(f"generation error event: {event}")
    answer = "".join(answer_parts)
    print(f"generation mode={mode} backend_key={backend_key}")
    print(f"answer: {answer}")
    check("generation was composed mode on the real ollama backend",
          mode == "composed" and backend_key == "ollama")
    for term in TERMS:
        check(f"answer uses the seeded fact (term {term!r})",
              term in answer.lower())

    trace = client.post("/api/v1/debug/prompt-inspect", json={
        "chat_id": chat_id, "messages": [QUESTION], "include_preview": True})
    check("prompt-inspect answered", trace.status_code == 200, trace.text[:120])
    result = trace.json()
    slot_rows = result["slots"]
    print("trace slot list:")
    for row in slot_rows:
        print(f"  {row['slot_id']} kind={row['kind']} status={row['status']} "
              f"tokens={row['tokens']} reason={row['reason']} "
              f"trigger={row['trigger']} provenance={row['provenance']}")
    memory_rows = [r for r in slot_rows if r["kind"] == "memory_retrieved"]
    included = [r for r in memory_rows if r["status"] == "included"]
    check("trace shows the memory_retrieved slot included", bool(included))
    if included:
        check("slot provenance names the road + the hit's document title",
              included[0]["provenance"].startswith(f"rag_retrieve:{char_id}")
              and "Grandmother's Lighthouse" in (included[0]["trigger"] or ""),
              f"provenance={included[0]['provenance']} trigger={included[0]['trigger']}")
    preview_text = json.dumps(result.get("prompt_preview") or {})
    excerpt_at = preview_text.find("cobalt blue")
    check("trace preview carries the seeded fact in the slot text",
          excerpt_at >= 0)
    if excerpt_at >= 0:
        print("slot excerpt (from prompt_preview): ..."
              + preview_text[max(0, excerpt_at - 120):excerpt_at + 120] + "...")
    print(f"{'PASS' if ok else 'FAIL'}: RAG-05 proof overall")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
