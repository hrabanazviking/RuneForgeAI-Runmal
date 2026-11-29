"""RAG-08: the agent door (D3 door 3) + registry stats road.

The engine POST .../rag/documents road accepts a W-10 webface
agent token as an alternative credential, resolved through the
webface store the pair shares (RUNMAL_WEBFACE_DATA_DIR points the
engine at the same store file the tokens were minted in - the
pair's filesystem sharing). Law pinned here:

- bound owner: a live token POSTs to a character owned by the
  pair's owner -> 201, and the document's extractor provenance
  carries kind="agent" + the token's name/id + account.
- path/owner binding: the same token POSTing to ANOTHER owner's
  character -> refused (404) and that character's store file is
  never created.
- revoked token -> refused, nothing written. Unknown token ->
  refused, nothing written.
- ingest ONLY: agent DELETE still refused; an agent token on the
  RAG read roads and on non-RAG engine routes gets no door.
- stats road: owner-scoped per-character registry stats; a
  foreign character is a 404; an agent token gets no stats door.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from runmal.app import create_app
from runmal.auth import get_or_create_credential
from runmal.db.base import create_db_engine, create_session_factory
from runmal.db.migrate import migrate_to_head
from runmal.webface import w10
from runmal.webface.security import hash_password
from runmal.webface.store import Store

FIXTURES = Path(__file__).parent / "fixtures" / "cards"
V2_CARD = json.loads((FIXTURES / "v2.json").read_text())
AGENT_TEXT = ("The tide clerk moors a copper skiff named Petrel "
              "beneath the north pier at low water.")


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("RUNMAL_DATA_DIR", str(tmp_path))
    face_dir = tmp_path / "webface-store"
    monkeypatch.setenv("RUNMAL_WEBFACE_DATA_DIR", str(face_dir))
    db_path = tmp_path / "runmal.db"
    migrate_to_head(db_path)
    engine = create_db_engine(db_path)
    client = TestClient(create_app(create_session_factory(engine)))
    token = get_or_create_credential()
    client.headers.update({"Authorization": f"Bearer {token}"})
    created = client.post("/api/v1/characters", json={"card": V2_CARD}).json()
    store = Store(face_dir)
    user = store.create_user("volmarr", hash_password("long-enough-1"))
    view, agent_token = w10.create_agent_token(store, user["id"], "Yrsa")
    return {"client": client, "char_id": created["id"], "tmp": tmp_path,
            "db_path": db_path, "token": token, "store": store,
            "user": user, "agent_token": agent_token,
            "agent_view": view}


def _foreign_character(env) -> str:
    conn = sqlite3.connect(env["db_path"])
    try:
        conn.execute("INSERT INTO users(id, name, created_at) "
                     "VALUES('other-owner', 'Other', '2026-01-01T00:00:00+00:00')")
        conn.execute(
            "INSERT INTO characters(id, user_id, name, card_json, created_at, "
            "version_no, content_hash, provenance_json) VALUES('foreign-char', "
            "'other-owner', 'Foreign', '{}', '2026-01-01T00:00:00+00:00', 1, '', '{}')")
        conn.commit()
    finally:
        conn.close()
    return "foreign-char"


def _rag(env, char_id):
    return f"/api/v1/characters/{char_id}/rag"


def _agent_headers(env):
    return {"Authorization": f"Bearer {env['agent_token']}"}


def test_bound_owner_agent_post_succeeds_with_agent_provenance(env):
    base = _rag(env, env["char_id"])
    posted = env["client"].post(base + "/documents", json={
        "text": AGENT_TEXT, "title": "Petrel note"}, headers=_agent_headers(env))
    assert posted.status_code == 201, posted.text
    record = posted.json()
    assert record["extractor"]["kind"] == "agent"
    assert record["extractor"]["token_name"] == "Yrsa"
    assert record["extractor"]["token_id"] == env["agent_view"]["id"]
    assert record["extractor"]["account"] == "volmarr"
    # It really landed in the owner's store, readable by the owner.
    listed = env["client"].get(base + "/documents").json()
    assert [d["id"] for d in listed["documents"]] == [record["id"]]
    found = env["client"].get(base + "/search", params={"q": "copper skiff Petrel"})
    assert found.status_code == 200 and found.json()["hits"]


def test_agent_post_to_foreign_character_refused_and_no_store_file(env):
    foreign = _foreign_character(env)
    posted = env["client"].post(_rag(env, foreign) + "/documents",
                                 json={"text": AGENT_TEXT},
                                 headers=_agent_headers(env))
    assert posted.status_code == 404, posted.text
    assert not (env["tmp"] / "rag" / "foreign-char.db").exists()


def test_revoked_token_refused_and_writes_nothing(env):
    env["store"].revoke_agent_token(env["user"]["id"], env["agent_view"]["id"])
    base = _rag(env, env["char_id"])
    posted = env["client"].post(base + "/documents", json={"text": AGENT_TEXT},
                                 headers=_agent_headers(env))
    assert posted.status_code in (401, 403), posted.text
    assert env["client"].get(base + "/documents").json()["total"] == 0
    assert not (env["tmp"] / "rag" / f"{env['char_id']}.db").exists()


def test_unknown_token_refused_and_writes_nothing(env):
    base = _rag(env, env["char_id"])
    headers = {"Authorization": "Bearer rma_no_such_token_0123456789"}
    posted = env["client"].post(base + "/documents", json={"text": AGENT_TEXT},
                                 headers=headers)
    assert posted.status_code in (401, 403), posted.text
    assert env["client"].get(base + "/documents").json()["total"] == 0
    assert not (env["tmp"] / "rag" / f"{env['char_id']}.db").exists()


def test_agent_delete_still_refused(env):
    base = _rag(env, env["char_id"])
    record = env["client"].post(base + "/documents", json={
        "text": AGENT_TEXT}, headers=_agent_headers(env)).json()
    deleted = env["client"].delete(base + f"/documents/{record['id']}",
                                    headers=_agent_headers(env))
    assert deleted.status_code in (401, 403), deleted.text
    assert env["client"].get(base + "/documents").json()["total"] == 1


def test_agent_token_gets_no_other_door(env):
    base = _rag(env, env["char_id"])
    headers = _agent_headers(env)
    # RAG read roads stay local-auth only for agent tokens.
    assert env["client"].get(base + "/documents", headers=headers).status_code in (401, 403)
    assert env["client"].get(base + "/search", params={"q": "skiff"},
                              headers=headers).status_code in (401, 403)
    assert env["client"].get(base + "/stats", headers=headers).status_code in (401, 403)
    # Non-RAG engine routes are unchanged for agent tokens.
    assert env["client"].get("/api/v1/characters", headers=headers).status_code == 401
    assert env["client"].post("/api/v1/characters", json={"card": V2_CARD},
                               headers=headers).status_code in (401, 403)


def test_stats_road_owner_scoped(env):
    base = _rag(env, env["char_id"])
    absent = env["client"].get(base + "/stats")
    assert absent.status_code == 200
    body = absent.json()
    assert body["character_id"] == env["char_id"] and body["status"] == "absent"
    assert body["document_count"] == 0 and body["chunk_count"] == 0
    assert not (env["tmp"] / "rag" / f"{env['char_id']}.db").exists()
    env["client"].post(base + "/documents", json={"text": AGENT_TEXT},
                        headers=_agent_headers(env))
    stats = env["client"].get(base + "/stats").json()
    assert stats["status"] == "active"
    assert stats["document_count"] == 1 and stats["chunk_count"] >= 1
    assert stats["schema_version"] == 1
    assert stats["path"].endswith(f"rag/{env['char_id']}.db")
    assert any("hash-ngram" in key and count >= 1
               for key, count in stats["space_counts"].items())
    foreign = _foreign_character(env)
    assert env["client"].get(_rag(env, foreign) + "/stats").status_code == 404
    anon = TestClient(env["client"].app)
    assert anon.get(base + "/stats").status_code == 401
