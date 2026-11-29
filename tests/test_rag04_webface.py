"""RAG-04: webface write door + RAG panel.

The four engine routes of design D3 door 1
(POST/GET .../characters/{id}/rag/documents, GET .../rag/search,
DELETE .../rag/documents/{doc_id}), the one-transaction document
delete in rag_service, and the W-06 Memory tab's RAG panel
compositions. Engine half is hermetic: no embedding profile is
configured, so Vector A honestly reports not_indexed / degraded
and FTS + Vector B (in-tree local) carry retrieval - the REAL
Ollama road is proven by scripts/rag04_proof.py.

Auth law pinned here:
- no credential -> 401 on every route (require_local_auth).
- another owner's character -> 404 on read, write, search AND
  delete (the characters router's convention: a miss is a miss).
- a W-10 webface agent token (``rma_...``, digest-stored in the
  webface store) was refused on the engine write roads in RAG-04;
  RAG-08 deliberately changed that law for ONE road: a live token
  bound to the character's owner may POST documents (provenance
  kind="agent"; battery in test_rag08_agent.py). DELETE stays
  refused, and a token the engine cannot resolve (this module
  mints in a store the engine is not pointed at) is still refused
  on POST. On the webface panel roads an agent token is refused
  (401: not a session) - unchanged.
"""

from __future__ import annotations

import json
import sqlite3
import threading
from http.server import ThreadingHTTPServer
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from runmal.app import create_app
from runmal.auth import get_or_create_credential
from runmal.db.base import create_db_engine, create_session_factory
from runmal.db.migrate import migrate_to_head
from runmal.memory.rag_service import RagService
from runmal.webface import templates, w06
from runmal.webface.app import WebfaceApp, make_handler
from runmal.webface.security import hash_password
from runmal.webface.store import Store

FIXTURES = Path(__file__).parent / "fixtures" / "cards"
V2_CARD = json.loads((FIXTURES / "v2.json").read_text())
DOC_TEXT = ("The harbourmaster keeps a brass astrolabe hidden beneath "
            "the floorboards of the tide-watch hut, wrapped in "
            "oilcloth beside a bundle of pencilled charts.")


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("RUNMAL_DATA_DIR", str(tmp_path))
    db_path = tmp_path / "runmal.db"
    migrate_to_head(db_path)
    engine = create_db_engine(db_path)
    client = TestClient(create_app(create_session_factory(engine)))
    token = get_or_create_credential()
    client.headers.update({"Authorization": f"Bearer {token}"})
    created = client.post("/api/v1/characters", json={"card": V2_CARD}).json()
    return {"client": client, "char_id": created["id"], "tmp": tmp_path,
            "db_path": db_path, "token": token}


def _foreign_character(env) -> str:
    """A character owned by a DIFFERENT user, written straight to the DB."""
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


# ------------------------------------------------------------ routes + shapes


def test_routes_exist_and_are_shaped(env):
    spec = env["client"].get("/openapi.json").json()
    docs = spec["paths"]["/api/v1/characters/{character_id}/rag/documents"]
    assert "post" in docs and "get" in docs
    search = spec["paths"]["/api/v1/characters/{character_id}/rag/search"]
    assert "get" in search
    one = spec["paths"]["/api/v1/characters/{character_id}/rag/documents/{document_id}"]
    assert "delete" in one
    listed = env["client"].get(_rag(env, env["char_id"]) + "/documents")
    assert listed.status_code == 200
    body = listed.json()
    assert body["documents"] == [] and body["total"] == 0
    # No embedding profile configured in this hermetic env: the
    # panel's provider words must say so, honestly.
    assert body["embedding_words"] == (
        "Vector A: not configured \u2014 lexical + local signals only")
    assert body["vector_a"]["configured"] is False


def test_unauthenticated_refused_on_all_routes(env, tmp_path, monkeypatch):
    anon = TestClient(env["client"].app)  # same app, no bearer header
    base = _rag(env, env["char_id"])
    assert anon.get(base + "/documents").status_code == 401
    assert anon.get(base + "/search", params={"q": "astrolabe"}).status_code == 401
    assert anon.post(base + "/documents", json={"text": DOC_TEXT}).status_code == 401
    assert anon.delete(base + "/documents/whatever").status_code == 401


def test_other_owner_refused_read_write_search_delete(env):
    foreign = _foreign_character(env)
    base = _rag(env, foreign)
    assert env["client"].get(base + "/documents").status_code == 404
    assert env["client"].get(base + "/search", params={"q": "x"}).status_code == 404
    assert env["client"].post(base + "/documents", json={"text": DOC_TEXT}).status_code == 404
    assert env["client"].delete(base + "/documents/whatever").status_code == 404
    # and no store file was created for the foreign character
    assert not (env["tmp"] / "rag" / "foreign-char.db").exists()


# ------------------------------------------------------------ ingest/search/delete circuit


def test_post_ingests_and_search_finds_with_paths_and_degraded(env):
    base = _rag(env, env["char_id"])
    posted = env["client"].post(base + "/documents", json={
        "text": DOC_TEXT, "title": "Astrolabe note", "pinned": True})
    assert posted.status_code == 201
    record = posted.json()
    assert record["title"] == "Astrolabe note" and record["pinned"] is True
    assert record["chunk_count"] >= 1 and record["chunk_ids"]
    # Per-space outcome: Vector B (local) indexed it; Vector A is
    # named in not_indexed because no profile is configured here.
    assert any("hash-ngram" in key and count >= 1
               for key, count in record["space_counts"].items())
    assert any(n.startswith("vector_a:") for n in record["not_indexed"])
    listed = env["client"].get(base + "/documents").json()
    assert [d["id"] for d in listed["documents"]] == [record["id"]]
    found = env["client"].get(base + "/search", params={"q": "astrolabe floorboards"})
    assert found.status_code == 200
    result = found.json()
    assert result["hits"], "search must find the ingested chunk"
    hit = result["hits"][0]
    assert hit["document_id"] == record["id"]
    assert "fts" in hit["paths"]
    assert "vector_a" in result["degraded"]  # named, never hidden
    assert hit["pinned"] is True


def test_delete_removes_everywhere_and_only_on_explicit_delete(env):
    base = _rag(env, env["char_id"])
    record = env["client"].post(base + "/documents", json={
        "text": DOC_TEXT, "title": "Doomed"}).json()
    doc_id = record["id"]
    svc = RagService(env["tmp"], main_db_path=env["db_path"])
    counts_before = svc.space_counts(env["char_id"])
    assert counts_before and all(c >= 1 for c in counts_before.values())
    # Reads never delete: list + search leave the document standing.
    env["client"].get(base + "/documents")
    env["client"].get(base + "/search", params={"q": "astrolabe"})
    assert env["client"].get(base + "/documents").json()["total"] == 1
    deleted = env["client"].delete(base + f"/documents/{doc_id}")
    assert deleted.status_code == 200 and deleted.json()["deleted"] is True
    assert env["client"].get(base + "/documents").json()["total"] == 0
    result = env["client"].get(base + "/search", params={"q": "astrolabe"}).json()
    assert result["hits"] == []
    counts_after = svc.space_counts(env["char_id"])
    assert all(c == 0 for c in counts_after.values()), counts_after
    row = svc.get_registry_row(env["char_id"])
    assert row["document_count"] == 0 and row["chunk_count"] == 0
    assert json.loads(row["space_counts_json"])["documents"] == 0
    # A second delete is a 404, and the store file itself survives.
    assert env["client"].delete(base + f"/documents/{doc_id}").status_code == 404
    assert (env["tmp"] / "rag" / f"{env['char_id']}.db").exists()


def test_delete_document_service_level_single_store(env):
    svc = RagService(env["tmp"], main_db_path=env["db_path"])
    ingested = svc.ingest(env["char_id"], DOC_TEXT, "document", "", "Svc")
    assert svc.delete_document(env["char_id"], "no-such-doc") is None
    out = svc.delete_document(env["char_id"], ingested.document_id)
    assert out["deleted"] is True and out["chunk_count"] == len(ingested.chunk_ids)
    assert svc.list_documents(env["char_id"]) == []
    assert svc.search_fts(env["char_id"], "astrolabe") == []
    assert all(c == 0 for c in svc.space_counts(env["char_id"]).values())


# ------------------------------------------------------------ agent token law


def test_agent_token_refused_on_engine_write_roads(env, tmp_path):
    # RAG-08 NOTE: this module mints its token in a store under
    # tmp_path that the engine is NOT pointed at (no
    # RUNMAL_WEBFACE_DATA_DIR), so to the engine the token is
    # unknown and POST stays refused here. The bound-owner happy
    # path - engine pointed at the minting store - is pinned by
    # test_rag08_agent.py, where POST succeeds as an agent write.
    store = Store(tmp_path / "webface-store")
    user = store.create_user("volmarr", hash_password("long-enough-1"))
    from runmal.webface import w10
    _view, agent_token = w10.create_agent_token(store, user["id"], "Yrsa")
    assert agent_token.startswith("rma_")
    base = _rag(env, env["char_id"])
    headers = {"Authorization": f"Bearer {agent_token}"}
    posted = env["client"].post(base + "/documents", json={"text": DOC_TEXT}, headers=headers)
    assert posted.status_code in (401, 403)
    deleted = env["client"].delete(base + "/documents/whatever", headers=headers)
    assert deleted.status_code in (401, 403)
    # The refusal is the agent-token guard speaking, in words.
    assert posted.status_code == 403 and "agent" in posted.json()["detail"]
    # Nothing was written by the refused attempts.
    assert env["client"].get(base + "/documents").json()["total"] == 0


def test_agent_token_bound_owner_post_now_succeeds(env, tmp_path, monkeypatch):
    # RAG-08 deliberate law change: with the engine pointed at the
    # minting store (the pair's shared state), a live agent token
    # POSTing to the owner's own character SUCCEEDS, provenance-
    # stamped kind="agent" - while DELETE stays refused.
    face_dir = tmp_path / "webface-store"
    monkeypatch.setenv("RUNMAL_WEBFACE_DATA_DIR", str(face_dir))
    store = Store(face_dir)
    user = store.create_user("volmarr", hash_password("long-enough-1"))
    from runmal.webface import w10
    _view, agent_token = w10.create_agent_token(store, user["id"], "Yrsa")
    base = _rag(env, env["char_id"])
    headers = {"Authorization": f"Bearer {agent_token}"}
    posted = env["client"].post(base + "/documents", json={"text": DOC_TEXT}, headers=headers)
    assert posted.status_code == 201, posted.text
    assert posted.json()["extractor"]["kind"] == "agent"
    deleted = env["client"].delete(base + "/documents/whatever", headers=headers)
    assert deleted.status_code == 403
    assert env["client"].get(base + "/documents").json()["total"] == 1


# ------------------------------------------------------------ webface panel


class _PanelEngine:
    """Stands in for the engine HTTP API (never for a backend)."""

    def __init__(self):
        self.docs = []
        self.deleted = []

    def request(self, method, path, json_body=None, params=None, **kw):
        if method == "GET" and path.endswith("/rag/documents"):
            return {"documents": self.docs, "total": len(self.docs),
                    "space_counts": {}, "vector_a": {"configured": True,
                    "provider": "ollama", "model": "nomic-embed-text"},
                    "embedding_words": "Vector A: ollama / nomic-embed-text"}
        if method == "POST" and path.endswith("/rag/documents"):
            record = {"id": "doc-1", "title": json_body["title"],
                      "chunk_count": 2, "not_indexed": []}
            self.docs.append({"id": "doc-1", "title": json_body["title"],
                              "chunk_count": 2, "source_kind": "webface",
                              "pinned": json_body.get("pinned", False),
                              "ingested_at": "2026-11-29T00:00:00+00:00"})
            return record
        if method == "GET" and path.endswith("/rag/search"):
            return {"character_id": "c1", "query": params["q"],
                    "hits": [{"title": "Astrolabe note", "paths": ["vector_b", "fts"],
                              "score": 0.0328, "pinned": False,
                              "text": "The harbourmaster keeps a brass astrolabe"}],
                    "degraded": ["vector_a"]}
        if method == "DELETE" and "/rag/documents/" in path:
            self.deleted.append(path)
            return {"deleted": True}
        raise AssertionError(path)


def test_panel_compositions_and_words():
    engine = _PanelEngine()
    view = w06.rag_documents(engine, "c1")
    assert view["embedding_words"] == "Vector A: ollama / nomic-embed-text"
    assert "not the extracted memories" in view["note"]
    out = w06.rag_ingest(engine, "c1", {"text": "hello", "title": "T"})
    assert out["document"]["id"] == "doc-1" and "Ingested" in out["words"]
    from runmal.webface.engine import EngineError
    with pytest.raises(EngineError):
        w06.rag_ingest(engine, "c1", {"text": "  "})
    found = w06.rag_search(engine, "c1", q="astrolabe")
    assert "via vector_b + fts" in found["lines"][0]
    assert found["degraded"] == ["vector_a"]
    assert "Degraded: vector_a" in found["degraded_words"]
    gone = w06.rag_delete(engine, "c1", "doc-1")
    assert gone["deleted"] is True and engine.deleted
    # The extracted-memory read-only law stands untouched.
    assert "no road to create, edit or delete" in w06.MEMORY_READ_ONLY_NOTE


def test_panel_template_and_js_carry_the_rag_card():
    page = templates.memory_page(
        {"username": "volmarr", "account_type": "human", "appearance": {}})
    for marker in ("rag-character", "rag-provider", "rag-docs",
                   "rag-title", "rag-text", "rag-ingest", "rag-q",
                   "rag-results", "Character RAG store"):
        assert marker in page
    js = (Path(__file__).parent.parent / "src" / "runmal" / "webface"
          / "static" / "memory.js").read_text()
    assert "rag/documents" in js and "rag/search" in js
    assert "window.confirm" in js  # delete asks first
    assert "embedding_words" in js or "rag-provider" in js


@pytest.fixture()
def face(tmp_path):
    store = Store(tmp_path / "webface-store")
    engine = _PanelEngine()
    server = ThreadingHTTPServer(
        ("127.0.0.1", 0), make_handler(WebfaceApp(store, engine)))
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    yield base, store, engine
    server.shutdown()


def test_panel_roads_are_session_only_agent_token_refused(face):
    base, store, engine = face
    with httpx.Client(base_url=base, follow_redirects=False, trust_env=False) as c:
        c.post("/register", data={"username": "volmarr", "password": "long-enough-1"})
        made = c.post("/account/agent-tokens", data={"name": "Yrsa"})
        import re as _re
        found = _re.findall(r"rma_[A-Za-z0-9_\-]+", made.text)
        assert found, "agent token plaintext is shown once at creation"
        agent_headers = {"Authorization": f"Bearer {found[0]}"}
        # Session road works for the signed-in human.
        ok = c.post("/webface/characters/c1/rag/documents",
                    json={"text": "hello", "title": "T"})
        assert ok.status_code == 201
        # An agent-token-only client (no session cookie) is refused.
        with httpx.Client(base_url=base, follow_redirects=False, trust_env=False) as agent_only:
            refused = agent_only.post(
                "/webface/characters/c1/rag/documents",
                headers=agent_headers, json={"text": "hello", "title": "T"})
            assert refused.status_code == 401
            refused_del = agent_only.delete(
                "/webface/characters/c1/rag/documents/doc-1", headers=agent_headers)
            assert refused_del.status_code == 401
        assert engine.deleted == []  # the refused delete never landed
