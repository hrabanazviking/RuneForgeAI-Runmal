"""RAG-05: composition seam -- retrieval enters chat.

The producer (runmal.memory.rag_compose) feeds the taxonomy's
reserved memory_retrieved slot from the SPEAKING character's own
RAG store, under the D4 cap (800 tokens default, lowest fused
score drops first, drops trace-reported), rebuilt per turn in
group rooms, and wired into every composed generation road
(bridge compose_messages -- inherited by /generate composed mode
and the bridge stream -- plus continue/impersonate and the group
deepening turn). Hermetic: no embedding profile is configured,
so Vector A honestly degrades and FTS + Vector B carry retrieval
-- the REAL Ollama generation is proven by scripts/rag05_proof.py.
"""

from __future__ import annotations

import copy
import json
import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from runmal.app import create_app
from runmal.auth import get_or_create_credential
from runmal.bridge.conversation import compose_messages
from runmal.db.base import create_db_engine, create_session_factory
from runmal.db.migrate import migrate_to_head
from runmal.memory import rag_compose
from runmal.memory.rag_service import RagService
from runmal.prompt.inspect import inspect_prompt

FIXTURES = Path(__file__).parent / "fixtures" / "cards"
V2_CARD = json.loads((FIXTURES / "v2.json").read_text())

FACT_A = ("Asta's grandmother keeps a lighthouse whose flame burns "
          "cobalt blue every third night over the skerries.")
FACT_B = ("Bryn's uncle hides a silver sextant inside the hollow "
          "figurehead of the beached longship.")
QUERY_A = "tell me about the lighthouse flame your grandmother keeps"
QUERY_B = "tell me about the sextant your uncle hides"


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("RUNMAL_DATA_DIR", str(tmp_path))
    db_path = tmp_path / "runmal.db"
    migrate_to_head(db_path)
    engine = create_db_engine(db_path)
    factory = create_session_factory(engine)
    client = TestClient(create_app(factory))
    token = get_or_create_credential()
    client.headers.update({"Authorization": f"Bearer {token}"})
    client.get("/api/v1/characters")  # first call bootstraps the owner row
    conn = sqlite3.connect(db_path)
    try:
        owner = conn.execute("SELECT id FROM users LIMIT 1").fetchone()[0]
    finally:
        conn.close()
    return {"client": client, "tmp": tmp_path, "db_path": db_path,
            "factory": factory, "owner": owner}


def _character(env, name):
    card = copy.deepcopy(V2_CARD)
    card["name"] = name
    created = env["client"].post("/api/v1/characters", json={"card": card})
    assert created.status_code == 201, created.text
    return created.json()["id"]


def _chat(env, character_id=None):
    body = {"title": "rag05", "greeting_mode": "quiet"}
    if character_id:
        body["character_id"] = character_id
    created = env["client"].post("/api/v1/chats", json=body)
    assert created.status_code == 201, created.text
    return created.json()["id"]


def _say(env, chat_id, text):
    resp = env["client"].post(
        f"/api/v1/chats/{chat_id}/messages",
        json={"role": "user", "content": text})
    assert resp.status_code in (200, 201), resp.text
    return resp


def _svc(env):
    return RagService(env["tmp"], main_db_path=env["db_path"])


def _seed(env, character_id, text, title):
    return _svc(env).ingest(
        character_id, text, source_kind="document",
        source_id=title, title=title)


async def _composed(env, chat_id):
    from runmal.chats import service as chats_svc

    async with env["factory"]() as session:
        chat = await chats_svc.get_chat(session, env["owner"], chat_id)
        return await compose_messages(session, env["owner"], chat)


def _texts(messages):
    return [m.content for m in messages]


# ------------------------------------------------------------ producer


def test_slot_present_with_header_hit_and_provenance(env):
    a = _character(env, "Asta Ragfive")
    _seed(env, a, FACT_A, "Lighthouse Log")
    comp = rag_compose.build_retrieved_slot(
        a, "Asta Ragfive", QUERY_A, service=_svc(env))
    assert comp.slot is not None and comp.error is None
    assert comp.slot.kind == "memory_retrieved"
    assert comp.slot.content.startswith(
        "Recalled from Asta Ragfive's own memory:")
    assert "cobalt blue" in comp.slot.content
    # Trace payload carries provenance: the road + per-hit title.
    assert comp.slot.provenance.startswith(f"rag_retrieve:{a}")
    assert "Lighthouse Log" in comp.slot.trigger
    # No Vector A in this hermetic env: degraded names it, honestly.
    assert "vector_a" in comp.degraded
    assert "vector_a" in comp.slot.provenance


def test_slot_absent_no_file_and_empty_store(env):
    a = _character(env, "Asta Ragfive")
    comp = rag_compose.build_retrieved_slot(
        a, "Asta Ragfive", QUERY_A, service=_svc(env))
    assert comp.slot is None and comp.kept == ()
    # File exists but holds no chunks: still no slot, no error.
    svc = _svc(env)
    conn = svc._open_store(a)
    conn.close()
    comp = rag_compose.build_retrieved_slot(
        a, "Asta Ragfive", QUERY_A, service=svc)
    assert comp.slot is None and comp.error is None


def test_cap_drops_lowest_score_first(env):
    a = _character(env, "Asta Ragfive")
    docs = [
        ("lighthouse flame cobalt blue grandmother skerries beacon " * 3, "Top"),
        ("lighthouse flame grandmother beacon " * 3, "Middle"),
        ("lighthouse grandmother " * 3, "Lowest"),
    ]
    for text, title in docs:
        _seed(env, a, text, title)
    full = rag_compose.build_retrieved_slot(
        a, "Asta Ragfive", QUERY_A, service=_svc(env), cap=100000)
    assert full.slot is not None and len(full.kept) == 3
    capped = rag_compose.build_retrieved_slot(
        a, "Asta Ragfive", QUERY_A, service=_svc(env), cap=60)
    assert capped.dropped, "expected cap drops"
    kept_scores = [h.score for h in capped.kept]
    dropped_scores = [h.score for h in capped.dropped]
    assert kept_scores and max(dropped_scores) <= min(kept_scores)
    from runmal.tokens import estimate_tokens
    assert estimate_tokens(capped.slot.content) <= 60


def test_retrieval_failure_never_breaks_producer(env):
    def boom(character_id, query, limit):
        raise RuntimeError("store exploded")

    comp = rag_compose.build_retrieved_slot(
        "char-x", "X", "anything", retrieve=boom)
    assert comp.slot is None and comp.error and "store exploded" in comp.error


# ------------------------------------------------------------ composed road


async def test_composed_messages_carry_only_speakers_memory(env):
    a = _character(env, "Asta Ragfive")
    b = _character(env, "Bryn Ragfive")
    _seed(env, a, FACT_A, "Lighthouse Log")
    _seed(env, b, FACT_B, "Figurehead Note")
    chat_a = _chat(env, a)
    _say(env, chat_a, QUERY_A)
    texts_a = _texts(await _composed(env, chat_a))
    joined_a = "\n".join(texts_a)
    assert "Recalled from Asta Ragfive's own memory:" in joined_a
    assert "cobalt blue" in joined_a
    assert "silver sextant" not in joined_a  # B's fact never bleeds in
    chat_b = _chat(env, b)
    _say(env, chat_b, QUERY_B)
    joined_b = "\n".join(_texts(await _composed(env, chat_b)))
    assert "Recalled from Bryn Ragfive's own memory:" in joined_b
    assert "silver sextant" in joined_b
    assert "cobalt blue" not in joined_b


async def test_composed_no_character_and_no_store_unchanged(env):
    plain = _chat(env, None)
    _say(env, plain, QUERY_A)
    joined = "\n".join(_texts(await _composed(env, plain)))
    assert "Recalled from" not in joined
    a = _character(env, "Asta Ragfive")  # character, but no store file
    chat_a = _chat(env, a)
    _say(env, chat_a, QUERY_A)
    joined_a = "\n".join(_texts(await _composed(env, chat_a)))
    assert "Recalled from" not in joined_a


async def test_composed_survives_retrieval_failure(env, monkeypatch):
    a = _character(env, "Asta Ragfive")
    _seed(env, a, FACT_A, "Lighthouse Log")
    chat_a = _chat(env, a)
    _say(env, chat_a, QUERY_A)

    def boom(self, character_id, query, limit=8):
        raise RuntimeError("store exploded")

    monkeypatch.setattr(RagService, "rag_retrieve", boom)
    messages = await _composed(env, chat_a)  # must not raise
    joined = "\n".join(_texts(messages))
    assert "Recalled from" not in joined
    assert QUERY_A in joined  # history itself still composes


# ------------------------------------------------------------ trace / inspector


async def test_trace_shows_slot_and_cap_drops(env):
    a = _character(env, "Asta Ragfive")
    filler = "lighthouse flame cobalt grandmother beacon skerries " * 12
    for i in range(8):
        _seed(env, a, filler + f" volume {i}", f"Log {i}")
    async with env["factory"]() as session:
        result = await inspect_prompt(
            session, env["owner"], character_id=a, messages=[QUERY_A])
    assert result is not None
    memory_rows = [s for s in result["slots"] if s["kind"] == "memory_retrieved"]
    included = [s for s in memory_rows if s["status"] == "included"]
    dropped = [s for s in memory_rows
               if s["status"] == "discarded" and s["reason"] == "rag_token_cap"]
    assert included, result["slots"]
    assert dropped, "cap drops must be visible in the trace"
    assert any("Log " in s["provenance"] for s in dropped)
    assert result["memory_slots"]  # the S214 memory view knows the slot
    assert any(s["kind"] == "memory_retrieved" for s in result["memory_slots"])


async def test_trace_records_retrieval_failure(env, monkeypatch):
    a = _character(env, "Asta Ragfive")
    _seed(env, a, FACT_A, "Lighthouse Log")

    def boom(self, character_id, query, limit=8):
        raise RuntimeError("store exploded")

    monkeypatch.setattr(RagService, "rag_retrieve", boom)
    async with env["factory"]() as session:
        result = await inspect_prompt(
            session, env["owner"], character_id=a, messages=[QUERY_A])
    assert result is not None  # inspection still composes
    failed = [s for s in result["slots"]
              if s["kind"] == "memory_retrieved"
              and s["reason"] == "rag_retrieval_failed"]
    assert failed


# ------------------------------------------------------------ group per-turn


def test_group_turn_rebuilds_slot_per_speaker(env):
    client = env["client"]
    a = _character(env, "Asta Ragfive")
    b = _character(env, "Bryn Ragfive")
    _seed(env, a, FACT_A, "Lighthouse Log")
    _seed(env, b, FACT_B, "Figurehead Note")
    group = client.post("/api/v1/groups", json={
        "name": "Ragfive Hall", "member_character_ids": [a, b]})
    assert group.status_code == 201, group.text
    gid = group.json()["id"]
    upd = client.patch(f"/api/v1/groups/{gid}",
                       json={"speaker_policy": "manual"})
    assert upd.status_code == 200, upd.text
    for speaker, own, other in ((a, "cobalt blue", "silver sextant"),
                                (b, "silver sextant", "cobalt blue")):
        resp = client.post(f"/api/v1/groups/{gid}/next", json={
            "user_text": "What do you remember? lighthouse sextant grandmother uncle",
            "manual_speaker_id": speaker, "generate": True})
        assert resp.status_code == 200, resp.text
        prompt = resp.json()["prompt"]
        joined = "\n".join(m["content"] for m in prompt)
        assert "Recalled from" in joined
        assert own in joined
        assert other not in joined
