"""Per-character RAG HTTP doors (RAG-04 door 1, RAG-08 door 3 + stats).

Routes under ``/api/v1/characters/{character_id}/rag``:

- ``POST   .../rag/documents``                 ingest a document
- ``GET    .../rag/documents``                 the document list
- ``GET    .../rag/search?q=&limit=``          fused retrieval (RAG-03)
- ``GET    .../rag/stats``                     registry stats (RAG-08)
- ``DELETE .../rag/documents/{document_id}``   explicit user act only

Auth mirrors the memory router: the router is registered with the
app's local-auth dependency (local bearer credential or signed
browser session), and the character must belong to the
authenticated owner - resolved through the characters service,
whose miss (absent OR another owner's) is a 404 "character not
found", the characters router's convention.

THE AGENT DOOR (RAG-08, design D3 door 3): the POST documents road
additionally accepts a W-10 webface agent token as an alternative
credential. The pair shares state through the filesystem: the
webface store (``webface.db``) lives in the webface data dir
(``RUNMAL_WEBFACE_DATA_DIR`` or ``~/.local/share/runmal-webface``
- the webface's own resolution, mirrored in ``webface_data_dir``),
and the engine resolves a presented token through that store's own
``agent_for_token`` - the exact mechanism the W-10 ``/agent/v1``
door uses (digest lookup; revoked or unknown tokens resolve to
nothing and write nothing). A resolved token is bound by PATH and
OWNER: the ingest handler still resolves the character through the
owner-scoped characters service, so an agent token naming another
owner's character is refused (404) before any store file is
touched. The write is provenance-stamped: the document's
extractor carries ``kind="agent"`` plus the token's name/id and
its owning account name. Agent tokens open NOTHING else: DELETE
stays refused (403 by ``rag_agent_door``), every other RAG road
and every other engine route still requires local auth.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from runmal.auth import get_or_create_credential, verify_credential
from runmal.characters import service as characters_service
from runmal.db.deps import get_owner_id, get_session
from runmal.memory.rag_service import RagService

router = APIRouter(tags=["rag"])

#: Webface W-10 agent tokens carry this prefix (webface/store.py:
#: create_agent_token mints "rma_" + secret, digest-stored).
AGENT_TOKEN_PREFIX = "rma_"

_INGEST_PATH = re.compile(r"^/api/v1/characters/[^/]+/rag/documents$")


def webface_data_dir() -> Path:
    """The webface store's data dir - the webface's own resolution
    (``runmal.webface.__main__._default_data_dir``), mirrored here
    so the engine half of the pair reads the same store file."""
    override = os.environ.get("RUNMAL_WEBFACE_DATA_DIR")
    if override:
        return Path(override)
    return Path.home() / ".local" / "share" / "runmal-webface"


def _presented_bearer(request: Request) -> str:
    header = request.headers.get("authorization", "")
    if not header.lower().startswith("bearer "):
        return ""
    return header[7:].strip()


def resolve_agent_identity(request: Request) -> dict | None:
    """Resolve a presented webface agent token to its identity.

    Returns ``{token_id, token_name, account, webface_user_id}``
    for a LIVE token, else None (unknown, revoked, no webface
    store on this host, or the presented value is not an agent
    token at all). Resolution goes through the webface store's
    own ``agent_for_token`` - the W-10 door's mechanism - opened
    on the pair's shared store file. The result is cached on the
    request so the door guard and the ingest handler agree.
    """
    cached = getattr(request.state, "rag_agent", None)
    if cached is not None:
        return cached or None
    identity = None
    presented = _presented_bearer(request)
    if presented.startswith(AGENT_TOKEN_PREFIX):
        if not verify_credential(presented, get_or_create_credential()):
            db_path = webface_data_dir() / "webface.db"
            if db_path.is_file():
                try:
                    from runmal.webface.store import Store
                    found = Store(webface_data_dir()).agent_for_token(presented)
                except Exception:
                    found = None
                if found is not None:
                    view, user = found
                    identity = {
                        "token_id": view["id"],
                        "token_name": view["name"],
                        "account": user["username"],
                        "webface_user_id": user["id"],
                    }
    request.state.rag_agent = identity or False
    return identity


def rag_agent_door(request: Request) -> None:
    """The RAG-08 agent door guard (replaces RAG-04's flat refusal).

    - POST to the documents collection with a bearer carrying the
      agent prefix: the token is resolved through the webface
      store; a live token's identity is stashed on the request
      and the road's auth dependency (``require_rag_auth`` in
      app.py) admits it. An unknown or REVOKED token is refused
      403 here and writes nothing.
    - DELETE with an agent token: still refused 403 - deletes are
      an explicit user act, never an agent act.
    - Anything else (including the local credential itself, which
      is checked first so the owner is never refused): untouched.
    """
    method = request.method.upper()
    if method not in ("POST", "DELETE"):
        return
    presented = _presented_bearer(request)
    if not presented.startswith(AGENT_TOKEN_PREFIX):
        return
    if verify_credential(presented, get_or_create_credential()):
        return
    if method == "POST" and _INGEST_PATH.match(request.url.path):
        if resolve_agent_identity(request) is not None:
            return
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="agent token unknown or revoked - nothing was written",
        )
    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail="agent tokens can only ingest RAG documents (POST) - "
               "deletes and other writes stay with the user",
    )


#: RAG-04 name, kept as an alias: the guard's job changed from
#: flat refusal to the RAG-08 door, but the import surface stands.
reject_agent_token = rag_agent_door


class RagDocumentCreate(BaseModel):
    text: str = ""
    title: str = ""
    source_kind: str = ""
    source_id: str = ""
    pinned: bool = False


def _rag_service(session: AsyncSession) -> RagService:
    """The RAG service over the SAME database the app is serving.

    The store files live beside the served DB file (its parent is
    the data dir), so a pair served on a scratch data dir - tests,
    proof pairs - reads and writes exactly its own stores.
    """
    try:
        database = session.get_bind().url.database
    except Exception:
        database = None
    if database:
        db_path = Path(database)
        return RagService(db_path.parent, main_db_path=db_path)
    return RagService()


async def _owned_character(session: AsyncSession, owner_id: str, character_id: str):
    character = await characters_service.get_character(session, owner_id, character_id)
    if character is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND,
                            detail="character not found")
    return character


@router.post("/characters/{character_id}/rag/documents",
             status_code=status.HTTP_201_CREATED)
async def ingest_rag_document(
    character_id: str,
    body: RagDocumentCreate,
    request: Request,
    session: AsyncSession = Depends(get_session),
    owner_id: str = Depends(get_owner_id),
) -> dict:
    await _owned_character(session, owner_id, character_id)
    text = (body.text or "").strip()
    if not text:
        raise HTTPException(status_code=422, detail="text is required")
    agent = getattr(request.state, "rag_agent", None) or None
    service = _rag_service(session)
    if agent:
        # D3 door 3: provenance-stamped agent write. The owner
        # check above is the binding - a foreign character never
        # reaches ingest, so its store file is never touched.
        extractor = {
            "kind": "agent",
            "token_id": agent["token_id"],
            "token_name": agent["token_name"],
            "account": agent["account"],
            "source_kind": body.source_kind or "document",
            "source_id": body.source_id or "",
        }
        ingested = await asyncio.to_thread(
            service.ingest, character_id, text,
            body.source_kind or "document", body.source_id or "",
            body.title or "", pinned=bool(body.pinned),
            extractor=extractor)
    else:
        ingested = await asyncio.to_thread(
            service.ingest, character_id, text,
            body.source_kind or "document", body.source_id or "",
            body.title or "", pinned=bool(body.pinned))
    record = await asyncio.to_thread(
        service.get_document, character_id, ingested.document_id)
    if record is None:
        raise HTTPException(status_code=500, detail="ingested document not readable")
    record["space_counts"] = await asyncio.to_thread(
        service.chunk_space_counts, character_id, list(ingested.chunk_ids))
    record["store_space_counts"] = dict(ingested.space_counts)
    record["not_indexed"] = list(ingested.not_indexed)
    return record


@router.get("/characters/{character_id}/rag/documents")
async def list_rag_documents(
    character_id: str,
    session: AsyncSession = Depends(get_session),
    owner_id: str = Depends(get_owner_id),
) -> dict:
    await _owned_character(session, owner_id, character_id)
    service = _rag_service(session)
    documents = await asyncio.to_thread(service.list_document_records, character_id)
    space_counts = await asyncio.to_thread(service.space_counts, character_id)
    vector_a = await asyncio.to_thread(service.vector_a_status, character_id)
    registry = await asyncio.to_thread(service.get_registry_row, character_id)
    return {"character_id": character_id, "documents": documents,
            "total": len(documents), "space_counts": space_counts,
            "vector_a": vector_a, "embedding_words": vector_a["words"],
            "registry": registry}


@router.get("/characters/{character_id}/rag/search")
async def search_rag(
    character_id: str,
    q: str = Query(default=""),
    limit: int = Query(default=8, ge=1, le=50),
    session: AsyncSession = Depends(get_session),
    owner_id: str = Depends(get_owner_id),
) -> dict:
    await _owned_character(session, owner_id, character_id)
    service = _rag_service(session)
    result = await asyncio.to_thread(service.rag_retrieve, character_id, q, limit)
    return result.to_dict()


@router.get("/characters/{character_id}/rag/stats")
async def rag_stats(
    character_id: str,
    session: AsyncSession = Depends(get_session),
    owner_id: str = Depends(get_owner_id),
) -> dict:
    """Registry stats for ONE of the caller's own characters
    (RAG-08): the rag_stores row - path, status, document/chunk
    counts, per-space counts, schema version. Owner-scoped like
    every RAG road (a foreign character is a 404). A character
    with no store yet reports status "absent" with zero counts;
    the read never creates a store file."""
    await _owned_character(session, owner_id, character_id)
    service = _rag_service(session)
    row = await asyncio.to_thread(service.get_registry_row, character_id)
    if row is None:
        return {"character_id": character_id,
                "path": str(service.store_path(character_id)),
                "status": "absent", "document_count": 0,
                "chunk_count": 0, "space_counts": {},
                "schema_version": None, "created_at": None}
    try:
        counts = json.loads(row.get("space_counts_json") or "{}")
    except ValueError:
        counts = {}
    return {"character_id": row["character_id"], "path": row["path"],
            "status": row["status"],
            "document_count": row["document_count"],
            "chunk_count": row["chunk_count"],
            "space_counts": counts.get("spaces", {}),
            "schema_version": row["schema_version"],
            "created_at": row["created_at"]}


@router.delete("/characters/{character_id}/rag/documents/{document_id}")
async def delete_rag_document(
    character_id: str,
    document_id: str,
    session: AsyncSession = Depends(get_session),
    owner_id: str = Depends(get_owner_id),
) -> dict:
    await _owned_character(session, owner_id, character_id)
    service = _rag_service(session)
    deleted = await asyncio.to_thread(service.delete_document, character_id, document_id)
    if deleted is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND,
                            detail="rag document not found")
    return deleted
