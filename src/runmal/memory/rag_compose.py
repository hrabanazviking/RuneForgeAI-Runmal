"""RAG-05 composition seam: retrieval enters chat.

The producer that feeds the prompt taxonomy's reserved
``memory_retrieved`` slot (recon R4: the slot, its governor
``memory`` section and the S214 trace's MEMORY_KINDS all existed
with NO producer). Before a chat generation is composed, the
speaking character's OWN RAG store is queried with the latest
user message and the fused hits render as ONE slot:

    Recalled from <character name>'s own memory:
    - <hit text>
    - ...

Scoping law (D5): retrieval runs against THE SPEAKING
CHARACTER'S file only -- ``rag_retrieve`` takes the character id
as a required argument and opens only that character's file, so
another character's chunk cannot surface. Group chats rebuild
the slot per turn for that turn's speaker. A chat with no
character, a character with no store file, or an empty result
produces NO slot and composition is unchanged.

Budget: the slot is capped at :data:`MEMORY_RETRIEVED_TOKEN_CAP`
tokens (the D4 default of 800). Hits arrive fused-score
descending; when the rendered slot exceeds the cap the LOWEST
scored hits drop first. Drops are never silent: the caller gets
them on the returned composition, the inspector turns each into
a discarded trace row with reason :data:`CAP_DROP_REASON`, and
the live roads log them. The slot kind maps to the governor's
existing ``memory`` section (prompt/governor.py), so a declared
budget policy trims it under the existing trim order like any
other memory slot. The cap is a documented module constant:
the codebase has no global settings home for prompt caps (the
governor's caps are per-request policy data), so no config
surface is invented here.

Degradation: a degraded ``rag_retrieve`` result (some signals
did not run) still composes from the surviving signals, with
the degraded signal names carried in the slot provenance. A
``rag_retrieve`` that RAISES never breaks a generation: the
producer catches, omits the slot, and records the failure on
the returned composition (the inspector surfaces it as a
discarded trace row with reason
:data:`RETRIEVAL_FAILED_REASON`; the live roads log it).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path

from runmal.memory.rag_service import RagService
from runmal.prompt.slots import Slot, make_slot
from runmal.tokens import estimate_tokens

log = logging.getLogger(__name__)

#: D4 token cap for the memory_retrieved slot (see module docstring).
MEMORY_RETRIEVED_TOKEN_CAP = 800
#: D4 retrieval limit: hits requested per composition.
RETRIEVAL_LIMIT = 8
#: Trace discard reason for hits dropped by the token cap.
CAP_DROP_REASON = "rag_token_cap"
#: Trace discard reason recorded when retrieval itself failed.
RETRIEVAL_FAILED_REASON = "rag_retrieval_failed"


@dataclass(frozen=True)
class RetrievedComposition:
    """The producer's result: the slot (or None) plus its audit.

    ``kept`` / ``dropped`` are RagFusedHit rows in fused-score
    order; ``degraded`` names the signals that did not run;
    ``error`` is the retrieval failure text when retrieval raised
    (slot is None then, and composition must proceed without it).
    """

    slot: Slot | None = None
    kept: tuple = ()
    dropped: tuple = ()
    degraded: tuple = ()
    error: str | None = None

    @property
    def text(self) -> str | None:
        return self.slot.content if self.slot is not None else None


def header_for(character_name: str) -> str:
    """The slot header, naming the road (D4)."""
    return f"Recalled from {character_name}'s own memory:"


def render_hits(hits, character_name: str) -> str:
    lines = [header_for(character_name)]
    lines.extend(f"- {hit.text}" for hit in hits)
    return "\n".join(lines)


def build_retrieved_slot(
    character_id: str | None,
    character_name: str,
    query: str,
    *,
    service: RagService | None = None,
    base_path=None,
    cap: int = MEMORY_RETRIEVED_TOKEN_CAP,
    limit: int = RETRIEVAL_LIMIT,
    retrieve=None,
) -> RetrievedComposition:
    """Query ONE character's store and render the memory_retrieved slot.

    ``retrieve`` is the test seam: a callable with rag_retrieve's
    shape ``(character_id, query, limit)``. Synchronous by design
    -- rag_retrieve is synchronous file work (its Vector A embed
    bridges its own event loop exactly as ingest does).
    """
    if not character_id or not query or not query.strip():
        return RetrievedComposition()
    svc = service or RagService(base_path)
    fn = retrieve or svc.rag_retrieve
    try:
        result = fn(character_id, query, limit)
    except Exception as exc:  # retrieval must never break a generation
        log.warning(
            "rag_retrieve failed for character %s; composing without "
            "the memory_retrieved slot: %s", character_id, exc)
        return RetrievedComposition(error=f"{type(exc).__name__}: {exc}")
    degraded = tuple(result.degraded)
    if not result.hits:
        return RetrievedComposition(degraded=degraded)
    kept = list(result.hits)  # fused-score descending (rag_retrieve's order)
    dropped: list = []
    while kept and estimate_tokens(render_hits(kept, character_name)) > cap:
        dropped.append(kept.pop())  # lowest fused score drops first
    if dropped:
        log.info(
            "memory_retrieved cap %s dropped %s hit(s) for character %s: %s",
            cap, len(dropped), character_id,
            [hit.chunk_id for hit in dropped])
    if not kept:
        return RetrievedComposition(dropped=tuple(dropped), degraded=degraded)
    titles: list[str] = []
    for hit in kept:
        if hit.title and hit.title not in titles:
            titles.append(hit.title)
    provenance = f"rag_retrieve:{character_id}"
    if degraded:
        provenance += f"|degraded:{','.join(degraded)}"
    slot = make_slot(
        "memory_retrieved", "system", render_hits(kept, character_name),
        id=f"memory_retrieved/{character_id}",
        provenance=provenance,
        trigger="; ".join(titles),
    )
    return RetrievedComposition(
        slot=slot, kept=tuple(kept), dropped=tuple(dropped), degraded=degraded)


def service_for_session(session) -> RagService:
    """The RAG service over the SAME database the app is serving
    (the rag_router._rag_service road: store files live beside
    the served DB file, so a scratch pair reads its own stores)."""
    try:
        database = session.get_bind().url.database
    except Exception:
        database = None
    if database:
        db_path = Path(database)
        return RagService(db_path.parent, main_db_path=db_path)
    return RagService()


async def composition_for_chat(
    session, user_id: str, chat, query: str, *, character=None, service=None,
) -> RetrievedComposition:
    """The producer for a stored chat: resolves the chat's speaking
    character and builds its slot. No character -> empty result."""
    if chat is None or not getattr(chat, "character_id", None):
        return RetrievedComposition()
    if character is None:
        from runmal.characters.service import get_character

        character = await get_character(session, user_id, chat.character_id)
    if character is None:
        return RetrievedComposition()
    return build_retrieved_slot(
        character.id, character.name, query,
        service=service or service_for_session(session))


def insert_into_chat_messages(messages, text: str):
    """Splice retrieved text into a ChatMessage list: right after
    the persona system prompt when one leads, else first -- the
    slot's baseline position (after persona, before history)."""
    from runmal.backends.messages import ChatMessage

    out = list(messages)
    index = 1 if out and out[0].role == "system" else 0
    out.insert(index, ChatMessage(role="system", content=text))
    return out
