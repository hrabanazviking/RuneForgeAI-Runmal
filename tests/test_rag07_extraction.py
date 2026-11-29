"""RAG-07: extraction wire (D3 door 2) + pin RAG ingest + D7 migrator.

The wire: chats.service.append_message -- the canonical send road
every composed flow funnels through -- enqueues USER messages from
character chats on the ExtractionQueue (fire-and-forget). After the
queue drains, the FakeExtractor's candidates exist BOTH as
character-scoped memories (existing persist road, extractor
provenance + message source links) AND as documents in that
character's RAG file (source_kind="chat_extraction", extractor_json
honestly naming fake-rules-1). Non-character chats keep the legacy
behaviour exactly (no extraction, no RAG document).

Pin mirror: pin_message_to_memory in a character chat additionally
ingests the pinned content (source_kind="pin", pinned=True -> the
RAG-03 boost); unpin withdraws the pin-sourced document.

Migrator (D7): scope="character" main-DB memories are COPIED into
their character's RAG file (source_kind="legacy_memory"); other
scopes are not migrated; originals untouched; re-run is a no-op.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path

from runmal.characters import service as characters_svc
from runmal.chats import service as chats_svc
from runmal.db.base import create_db_engine, create_session_factory
from runmal.db.migrate import migrate_to_head
from runmal.db.models import User
from runmal.memory import extraction_wire
from runmal.memory import service as memory_svc
from runmal.memory.rag_service import RagService

FIXTURES = Path(__file__).parent / "fixtures" / "cards"
V2_CARD = json.loads((FIXTURES / "v2.json").read_text())


async def _env(tmp_path):
    db_path = tmp_path / "runmal.db"
    migrate_to_head(db_path)
    factory = create_session_factory(create_db_engine(db_path))
    async with factory() as session:
        user = User(name="rag07")
        session.add(user)
        await session.commit()
        uid = user.id
    return {"factory": factory, "db": db_path, "tmp": tmp_path, "uid": uid}


async def _character(env, name):
    card = copy.deepcopy(V2_CARD)
    card["name"] = name
    async with env["factory"]() as session:
        char = await characters_svc.create_character(session, env["uid"], card)
        return char.id


async def _chat(env, character_id=None):
    async with env["factory"]() as session:
        chat = await chats_svc.create_chat(
            session, env["uid"], title="rag07", character_id=character_id)
        return chat.id


async def _drain(env):
    async with env["factory"]() as session:
        await extraction_wire.drain(session)


def _rag(env):
    return RagService(env["tmp"], main_db_path=env["db"])


async def test_send_path_wire_character_chat(tmp_path):
    env = await _env(tmp_path)
    char_id = await _character(env, "Wire Witch")
    chat_id = await _chat(env, char_id)
    async with env["factory"]() as session:
        message = await chats_svc.append_message(
            session, env["uid"], chat_id, "user", "Volmarr lives in Bergen.")
        message_id = message.id
    await _drain(env)
    async with env["factory"]() as session:
        memories = await memory_svc.list_memories(session, env["uid"])
        extracted = [m for m in memories if "Bergen" in m.content]
        assert len(extracted) == 1
        mem = extracted[0]
        assert mem.scope == "character"
        assert mem.character_id == char_id
        assert mem.content == "Volmarr lives in Bergen."
        assert "fake-rules-1" in mem.extractor_json
        assert char_id in json.loads(mem.witnesses_json)
        sources = await memory_svc.list_sources(session, mem.id)
        assert [(s.source_kind, s.source_id) for s in sources] == [
            ("message", message_id)]
    docs = _rag(env).list_document_records(char_id)
    assert len(docs) == 1
    doc = docs[0]
    assert doc["source_kind"] == "chat_extraction"
    assert doc["source_id"] == message_id
    assert doc["extractor"]["version"] == "fake-rules-1"
    hits = _rag(env).search_fts(char_id, "Bergen")
    assert hits and "Volmarr lives in Bergen." in hits[0].text


async def test_send_path_wire_non_character_chat_is_legacy(tmp_path):
    env = await _env(tmp_path)
    chat_id = await _chat(env, None)
    async with env["factory"]() as session:
        await chats_svc.append_message(
            session, env["uid"], chat_id, "user", "Volmarr lives in Bergen.")
    await _drain(env)
    async with env["factory"]() as session:
        memories = await memory_svc.list_memories(session, env["uid"])
        assert memories == []
    assert not (env["tmp"] / "rag").exists()


async def test_pin_ingest_boost_and_unpin_mirror(tmp_path):
    env = await _env(tmp_path)
    char_id = await _character(env, "Pin Witch")
    chat_id = await _chat(env, char_id)
    async with env["factory"]() as session:
        message = await chats_svc.append_message(
            session, env["uid"], chat_id, "assistant",
            "The harbour bell rings twice at dawn over the fjord.")
        message_id = message.id
        memory = await chats_svc.pin_message_to_memory(
            session, env["uid"], chat_id, message_id)
        assert memory is not None
    svc = _rag(env)
    doc = svc.find_document_by_source(char_id, "pin", message_id)
    assert doc is not None and doc["pinned"] is True
    result = svc.rag_retrieve(char_id, "harbour bell dawn fjord")
    assert result.hits, "pinned document must be retrievable"
    hit = result.hits[0]
    assert hit.pinned is True and hit.pinned_bonus > 0
    async with env["factory"]() as session:
        removed = await chats_svc.unpin_message_from_memory(
            session, env["uid"], chat_id, message_id)
        assert removed is True
    assert svc.find_document_by_source(char_id, "pin", message_id) is None
    assert svc.rag_retrieve(char_id, "harbour bell dawn fjord").hits == ()


async def test_pin_in_chat_only_chat_keeps_legacy_behaviour(tmp_path):
    env = await _env(tmp_path)
    chat_id = await _chat(env, None)
    async with env["factory"]() as session:
        message = await chats_svc.append_message(
            session, env["uid"], chat_id, "assistant", "A plain note.")
        memory = await chats_svc.pin_message_to_memory(
            session, env["uid"], chat_id, message.id)
        assert memory is not None and memory.scope == "chat"
    assert not (env["tmp"] / "rag").exists()


async def test_migrator_copies_only_character_memories_idempotently(tmp_path):
    env = await _env(tmp_path)
    char_a = await _character(env, "Migra A")
    char_b = await _character(env, "Migra B")
    async with env["factory"]() as session:
        m1 = await memory_svc.create_memory(
            session, env["uid"], content="Asta keeps a silver astrolabe.",
            subject="Asta's astrolabe", scope="character", character_id=char_a)
        m2 = await memory_svc.create_memory(
            session, env["uid"], content="Bryn fears the north wind.",
            scope="character", character_id=char_b)
        await memory_svc.create_memory(
            session, env["uid"], content="User scope fact.",
            scope="user", character_id=char_a)
        await memory_svc.create_memory(
            session, env["uid"], content="Chat scope fact.", scope="chat")
        await memory_svc.create_memory(
            session, env["uid"], content="Witness scope fact.",
            scope="witnesses", witnesses=(char_a,))
        await session.commit()
        ids = (m1.id, m2.id)
    svc = _rag(env)
    result = svc.migrate_legacy_character_memories()
    assert result == {"migrated": 2, "characters": 2, "skipped": 0}
    docs_a = svc.list_document_records(char_a)
    docs_b = svc.list_document_records(char_b)
    assert len(docs_a) == 1 and len(docs_b) == 1
    assert docs_a[0]["source_kind"] == "legacy_memory"
    assert docs_a[0]["source_id"] == ids[0]
    assert docs_a[0]["title"] == "Asta's astrolabe"
    assert docs_b[0]["title"] == "Legacy memory"  # stated fallback
    async with env["factory"]() as session:
        for mid in ids:  # originals untouched
            assert await memory_svc.get_memory(session, env["uid"], mid) is not None
        assert len(await memory_svc.list_memories(session, env["uid"])) == 5
    again = svc.migrate_legacy_character_memories()
    assert again["migrated"] == 2
    assert len(svc.list_document_records(char_a)) == 1
    assert len(svc.list_document_records(char_b)) == 1
