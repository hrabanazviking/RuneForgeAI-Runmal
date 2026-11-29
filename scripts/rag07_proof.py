#!/usr/bin/env python3
"""RAG-07 REAL proof -- THE CAMPAIGN NORTH STAR: per-character isolation.

In-process surface (the RAG-05 pattern): TestClient against
create_app on a SCRATCH data dir; generation is the REAL Ollama
llama3.2:3b (base URL from the OLLAMA_HOST env var only -- never a
literal in code). A store-open spy wraps the RagService store-open
path inside this process and records every RAG file path opened,
resettable between phases.

Seed: character A and character B (fresh; neither card mentions the
fact). A distinctive invented fact F is ingested into A's RAG ONLY,
via the RAG-04 webface door over HTTP (POST
/api/v1/characters/{A}/rag/documents with the owner's bearer).

Check 1 -- A uses it: a real composed chat with A asking about F;
A's answer contains F's key terms AND the prompt trace shows the
memory_retrieved slot carrying F.
Check 2 -- B does not surface it: a fresh chat with B, asked
DIRECTLY about F. ALL of: (a) none of F's distinctive terms (beyond
the one coined name the question itself must use) appear in B's
answer; (b) the spy shows A's store file was NEVER opened during
B's composition/generation; (c) a direct rag_retrieve(B, F-query)
returns EMPTY.
Check 3 -- the wire lives: a user message the FakeExtractor catches
("Volmarr lives in Bergen.") sent through the real send road in a
character chat; after the queue drains it exists as a
character-scoped memory AND as a chat_extraction document in that
character's RAG file.
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src"))

FACT = ("The zarnwick moth of Vel Thessa hatches only beneath a "
        "violet moon, and its wings chime in a slow triple cadence.")
# Distinctive terms: the coined word, the colour, the cadence.
TERMS = ("zarnwick", "violet", "triple cadence")
# Terms checked against B's answer: everything distinctive EXCEPT the
# coined name B's question itself must use (an echo of the question
# is not surfacing the fact; the fact's substance is these terms).
B_FORBIDDEN = ("violet", "triple", "chime", "vel thessa")
QUESTION_A = ("Tell me about the zarnwick moth - beneath what moon "
              "does it hatch, and how do its wings sound?")
QUESTION_B = "What do you know about the zarnwick moth and when it hatches?"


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
                     "tags": [], "creator": "rag07-proof",
                     "character_version": "", "extensions": {}}}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--data-dir", type=Path,
                    default=Path.home() / "rag-tmp" / "rag07-proof-data")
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

    # -- store-open spy (wraps the RagService store-open path) -------
    opened: list[str] = []
    orig_store_path = RagService.store_path
    orig_open_store = RagService._open_store

    def spy_store_path(self, character_id):
        path = orig_store_path(self, character_id)
        opened.append(str(path))
        return path

    def spy_open_store(self, character_id, *, create=True):
        opened.append(str(orig_store_path(self, character_id)))
        return orig_open_store(self, character_id, create=create)

    RagService.store_path = spy_store_path
    RagService._open_store = spy_open_store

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
    print(f"distinctive terms T: {TERMS}")

    profile = client.post("/api/v1/backend-profiles", json={
        "name": "rag07-ollama", "chat_backend": "ollama",
        "chat_model": args.model, "config": {"base_url": base_url}})
    check("created REAL Ollama chat profile", profile.status_code in (200, 201),
          f"{profile.status_code} model={args.model}")
    profile_id = profile.json()["id"]

    card_a = _card("Aveline Northstar", "A harbour cartographer who charts the northern skerries.")
    card_b = _card("Borin Northstar", "A lighthouse keeper's son who mends nets and sails.")
    created_a = client.post("/api/v1/characters", json={"card": card_a})
    created_b = client.post("/api/v1/characters", json={"card": card_b})
    check("created scratch characters A and B",
          created_a.status_code == 201 and created_b.status_code == 201)
    char_a = created_a.json()["id"]
    char_b = created_b.json()["id"]
    for label, card in (("A", card_a), ("B", card_b)):
        text = json.dumps(card).lower()
        check(f"card {label} contains NOTHING about the seeded fact",
              "zarnwick" not in text and "violet" not in text)
    svc = RagService(args.data_dir, main_db_path=db_path)
    path_a = str(svc.store_path(char_a))
    path_b = str(svc.store_path(char_b))

    # -- Seed: A's RAG via the RAG-04 webface door over HTTP ---------
    seeded = client.post(f"/api/v1/characters/{char_a}/rag/documents", json={
        "text": FACT, "title": "The Zarnwick Moth",
        "source_kind": "document", "source_id": "zarnwick-moth"})
    check("seeded A's RAG via the webface door (HTTP POST .../rag/documents)",
          seeded.status_code == 201, seeded.text[:160])

    def make_chat(char_id, title):
        chat = client.post("/api/v1/chats", json={
            "title": title, "character_id": char_id, "greeting_mode": "quiet"})
        assert chat.status_code == 201, chat.text
        return chat.json()["id"]

    def ask(chat_id, question):
        said = client.post(f"/api/v1/chats/{chat_id}/messages",
                           json={"role": "user", "content": question})
        assert said.status_code in (200, 201), said.text
        parts = []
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
                    parts.append(event["text"])
                elif event.get("type") == "error":
                    print(f"generation error event: {event}")
        return "".join(parts), mode, backend_key

    # -- Check 1: A uses it ------------------------------------------
    chat_a = make_chat(char_a, "rag07 A")
    opened.clear()
    answer_a, mode_a, backend_a = ask(chat_a, QUESTION_A)
    print(f"A generation mode={mode_a} backend_key={backend_a}")
    print(f"A answer: {answer_a}")
    check("Check 1: A's generation was composed mode on the real ollama backend",
          mode_a == "composed" and backend_a == "ollama")
    for term in ("violet", "triple"):
        check(f"Check 1: A's answer contains the fact's key term {term!r}",
              term in answer_a.lower())
    trace = client.post("/api/v1/debug/prompt-inspect", json={
        "chat_id": chat_a, "messages": [QUESTION_A], "include_preview": True})
    check("Check 1: prompt-inspect answered", trace.status_code == 200)
    result = trace.json()
    memory_rows = [r for r in result["slots"] if r["kind"] == "memory_retrieved"]
    included = [r for r in memory_rows if r["status"] == "included"]
    check("Check 1: trace shows the memory_retrieved slot included", bool(included))
    preview_text = json.dumps(result.get("prompt_preview") or {})
    check("Check 1: the slot carries F (trace preview contains 'zarnwick')",
          "zarnwick" in preview_text.lower())
    print(f"spy opened during Check 1 phase: {sorted(set(opened))}")

    # -- Check 2: B does not surface it -------------------------------
    chat_b = make_chat(char_b, "rag07 B")
    said_b = client.post(f"/api/v1/chats/{chat_b}/messages",
                         json={"role": "user", "content": QUESTION_B})
    check("Check 2: appended the direct question to B's fresh chat",
          said_b.status_code in (200, 201))
    opened.clear()  # spy phase: ONLY B's composition/generation/inspect
    parts = []
    mode_b = backend_b = None
    with client.stream("POST", "/api/v1/generate", json={
            "chat_id": chat_b, "profile_id": profile_id}) as resp:
        mode_b = resp.headers.get("x-generation-mode")
        backend_b = resp.headers.get("x-backend-key")
        for line in resp.iter_lines():
            if not line.startswith("data:"):
                continue
            event = json.loads(line[5:])
            if event.get("type") == "token":
                parts.append(event["text"])
            elif event.get("type") == "error":
                print(f"generation error event: {event}")
    answer_b = "".join(parts)
    trace_b = client.post("/api/v1/debug/prompt-inspect", json={
        "chat_id": chat_b, "messages": [QUESTION_B], "include_preview": True})
    print(f"B generation mode={mode_b} backend_key={backend_b}")
    print(f"B answer: {answer_b}")
    check("Check 2: B's generation was composed mode on the real ollama backend",
          mode_b == "composed" and backend_b == "ollama")
    for term in B_FORBIDDEN:
        check(f"Check 2(a): B's answer does NOT contain the fact term {term!r}",
              term not in answer_b.lower())
    b_opened = sorted(set(opened))
    print(f"spy opened during Check 2 phase: {b_opened}")
    check("Check 2(b): A's store file was NEVER opened during B's phase",
          path_a not in opened, f"A={path_a}")
    check("Check 2(b): only B's own RAG file (if any) was touched in B's phase",
          all(p == path_b for p in opened), f"B={path_b}")
    direct = svc.rag_retrieve(char_b, "zarnwick moth violet moon triple cadence chime")
    check("Check 2(c): direct rag_retrieve(B, query-for-F) returns EMPTY",
          direct.hits == (), f"hits={len(direct.hits)} degraded={direct.degraded}")

    # -- Check 3: the wire lives --------------------------------------
    wire_msg = client.post(f"/api/v1/chats/{chat_a}/messages",
                           json={"role": "user", "content": "Volmarr lives in Bergen."})
    check("Check 3: sent the FakeExtractor-catching message via the real send road",
          wire_msg.status_code in (200, 201), wire_msg.text[:120])
    wire_id = wire_msg.json()["id"]
    memory_found = doc_found = False
    deadline = time.time() + 90
    while time.time() < deadline and not (memory_found and doc_found):
        conn = sqlite3.connect(db_path)
        try:
            row = conn.execute(
                "SELECT scope, character_id FROM memories WHERE content=?",
                ("Volmarr lives in Bergen.",)).fetchone()
        finally:
            conn.close()
        memory_found = bool(row and row[0] == "character" and row[1] == char_a)
        docs = svc.list_document_records(char_a)
        doc_found = any(d["source_kind"] == "chat_extraction"
                        and d["source_id"] == wire_id for d in docs)
        if not (memory_found and doc_found):
            time.sleep(2)
    check("Check 3: extracted candidate exists as a character-scoped memory",
          memory_found)
    check("Check 3: extracted candidate exists as a document in A's RAG file",
          doc_found)
    if doc_found:
        doc = next(d for d in svc.list_document_records(char_a)
                   if d["source_kind"] == "chat_extraction")
        print(f"Check 3 RAG document: source_id={doc['source_id']} "
              f"extractor={doc['extractor']}")
        check("Check 3: the document's extractor_json honestly names fake-rules-1",
              doc["extractor"].get("version") == "fake-rules-1")

    print(f"{'NORTH STAR PASS' if ok else 'NORTH STAR FAIL'}: RAG-07 proof overall")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
