"""Per-character RAG HTTP door (RAG-04, design D3 door 1).

Four routes under ``/api/v1/characters/{character_id}/rag`` - the
webface write door for a character's own RAG store:

- ``POST   .../rag/documents``                 ingest a document
- ``GET    .../rag/documents``                 the document list
- ``GET    .../rag/search?q=&limit=``          fused retrieval (RAG-03)
- ``DELETE .../rag/documents/{document_id}``   explicit user act only

Auth mirrors the memory router exactly: the router is registered
with the app's ``require_local_auth`` dependency (local bearer
credential or signed browser session), and the character must
belong to the authenticated owner - resolved through the
characters service, whose miss (absent OR another owner's) is a
404 "character not found", the characters router's convention.

Agent tokens (W-10): a webface agent token is NOT a session and
NOT the engine credential - it authenticates only the webface's
``/agent/v1`` roads via the webface store's digest lookup. It
therefore already fails ``require_local_auth`` here. As a second,
explicit lock on the WRITE roads of this slice (the agent door
for RAG is RAG-08, not this slice), ``reject_agent_token`` refuses
any presented bearer token carrying the webface agent-token
prefix (``rma_``, store.create_agent_token) with 403 - unless the
presented value IS the local credential itself, which is checked
first so the guard can never refuse the owner.
"""

from __future__ import annotations

import asyncio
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


def reject_agent_token(request: Request) -> None:
    """Refuse webface agent tokens on RAG write roads (RAG-04).

    The W-10 distinction: an agent token is a digest-stored
    webface-store token that opens ONLY /agent/v1 roads; it is
    not a session and not the engine credential. A bearer value
    with the agent prefix is refused here even before the general
    auth answer - an agent token must not gain RAG write access
    in this slice (the agent door is RAG-08). The local credential
    itself is exempted first, so the owner is never refused.
    """
    if request.method.upper() not in ("POST", "DELETE"):
        return
    header = request.headers.get("authorization", "")
    if not header.lower().startswith("bearer "):
        return
    presented = header[7:].strip()
    if not presented.startswith(AGENT_TOKEN_PREFIX):
        return
    if verify_credential(presented, get_or_create_credential()):
        return
    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail="agent tokens cannot write RAG documents in this slice",
    )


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
    session: AsyncSession = Depends(get_session),
    owner_id: str = Depends(get_owner_id),
) -> dict:
    await _owned_character(session, owner_id, character_id)
    text = (body.text or "").strip()
    if not text:
        raise HTTPException(status_code=422, detail="text is required")
    service = _rag_service(session)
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
