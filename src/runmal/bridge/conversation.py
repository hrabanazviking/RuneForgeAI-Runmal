"""Bridge conversation-state API (S602, BRIDGE_PROTOCOL §3/§6/§7).

The bridge surface over the existing chat domain — no parallel store:

- **Read** returns the chat's state: metadata, the active persona, and
  the ordered messages with their speaker snapshots.
- **Turn writes** declare a speaker kind (`user` / `companion` /
  `environment`) mapped onto stored roles, with the bridge's provenance
  (bridge id, bridge-supplied timestamp, environment metadata) recorded
  in the chat's mutation event log. The server owns final IDs and
  ordering (protocol §6).
- **Generation** composes the prompt server-side from conversation
  state (persona system prompt from the active character's card slots,
  then history) and streams the generation service's normalized events;
  a cleanly finished turn is appended as the active persona. A
  cancelled or errored generation stores nothing.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from runmal.backends import default_profile
from runmal.backends import profiles as backend_profiles
from runmal.backends.base import ChatBackend
from runmal.backends.messages import ChatMessage
from runmal.cards import CardParseError, parse_json_card
from runmal.characters.service import get_character
from runmal.chats import service as chats
from runmal.chats import provenance as prov_mod
from runmal.chats import reasoning as reasoning_mod
from runmal.chats.service import chat_to_dict, message_to_dict
from runmal.db.models import Chat, Message
from runmal.generation import service as generation_service
from runmal.persona import build_slot_manifest, render_system_prompt

PROTOCOL_VERSION = "1"

SPEAKER_KIND_ROLES = {
    "user": "user",
    "companion": "assistant",
    "environment": "system",
}


async def get_state(session: AsyncSession, user_id: str, chat_id: str) -> dict | None:
    chat = await chats.get_chat(session, user_id, chat_id)
    if chat is None:
        return None
    history = await chats.get_history(session, user_id, chat_id) or []
    persona = None
    if chat.character_id:
        character = await get_character(session, user_id, chat.character_id)
        if character is not None:
            persona = {"character_id": character.id, "name": character.name}
    payload = chat_to_dict(chat, len(history))
    return {
        "protocol_version": PROTOCOL_VERSION,
        "chat": payload,
        "persona": persona,
        "messages": [message_to_dict(m) for m in history],
    }


async def append_turn(
    session: AsyncSession,
    user_id: str,
    bridge_id: str,
    chat_id: str,
    *,
    speaker_kind: str,
    content: str,
    speaker_id: str | None = None,
    speaker_name: str | None = None,
    bridge_timestamp: str | None = None,
    metadata: dict | None = None,
) -> Message:
    """Append one bridge-declared turn. KeyError: chat; ValueError: bad turn."""
    if speaker_kind not in SPEAKER_KIND_ROLES:
        raise ValueError(f"unknown speaker_kind: {speaker_kind!r}")
    chat = await chats.get_chat(session, user_id, chat_id)
    if chat is None:
        raise KeyError(chat_id)
    resolved_id, resolved_name = await _resolve_speaker(
        session, user_id, chat, speaker_kind, speaker_id, speaker_name
    )
    event_data = {
        "source": "bridge",
        "bridge_id": bridge_id,
        "speaker_kind": speaker_kind,
    }
    if bridge_timestamp is not None:
        event_data["bridge_timestamp"] = bridge_timestamp
    if metadata:
        event_data["metadata"] = metadata
    chat_row = await chats.get_chat(session, user_id, chat_id)
    record = prov_mod.build_record(
        origin_kind="bridge",
        origin={"bridge_id": bridge_id, "speaker_kind": speaker_kind},
        model=prov_mod.model_section(
            status="unknown" if speaker_kind == "companion"
            else "not_applicable"),
        preset=(await chats._preset_snapshot(session, user_id, chat_row)
                if chat_row is not None else prov_mod.preset_section()),
        lore=prov_mod.lore_section(status="not_applicable"),
        speaker={"speaker_id": resolved_id, "speaker_name": resolved_name},
    )
    message = await chats.append_message(
        session,
        user_id,
        chat_id,
        SPEAKER_KIND_ROLES[speaker_kind],
        content,
        speaker_id=resolved_id,
        speaker_name=resolved_name,
        event_data=event_data,
        provenance=record,
    )
    from runmal.bridge import outbox

    await outbox.record_event(
        session,
        chat_id,
        outbox.KIND_TURN_APPENDED,
        {
            "message_id": message.id,
            "role": message.role,
            "speaker_kind": speaker_kind,
            "bridge_id": bridge_id,
        },
    )
    return message


async def _resolve_speaker(
    session: AsyncSession,
    user_id: str,
    chat: Chat,
    speaker_kind: str,
    speaker_id: str | None,
    speaker_name: str | None,
) -> tuple[str | None, str | None]:
    if speaker_kind == "companion":
        target_id = speaker_id or chat.character_id
        if target_id is None:
            return None, speaker_name
        character = await get_character(session, user_id, target_id)
        if character is None:
            raise ValueError(f"unknown companion speaker: {target_id!r}")
        return character.id, speaker_name or character.name
    if speaker_id is not None:
        raise ValueError(f"speaker_id is only valid for companion turns, not {speaker_kind!r}")
    if speaker_kind == "environment":
        return None, speaker_name or "environment"
    return None, speaker_name


def persona_system_prompt(character, user_name: str = "User") -> str:
    """The persona's system prompt from its card slots (S110 manifest).

    ``user_name`` resolves the card's ``{{user}}`` macro (R-03): the
    persisted user name by the time :func:`compose_messages` calls
    this; the default ``"User"`` keeps direct callers on the pre-R-03
    behaviour.
    """
    try:
        card = parse_json_card(character.card_json.encode("utf-8"))
    except CardParseError:
        return ""
    return render_system_prompt(build_slot_manifest(card, user_name=user_name))


async def compose_messages(
    session: AsyncSession,
    user_id: str,
    chat: Chat,
    user_name: str | None = None,
) -> list[ChatMessage]:
    """Server-side prompt composition from conversation state (§7):
    persona system prompt first, then the stored history in order.

    ``user_name=None`` (the ordinary road) resolves ``{{user}}`` from
    the persisted R-03 user-name setting, defaulting to ``"User"``;
    an explicit value wins, for tests and future callers with their
    own resolution.
    """
    if user_name is None:
        from runmal.persona.user_settings import get_user_name

        user_name = get_user_name()
    messages: list[ChatMessage] = []
    character = None
    if chat.character_id:
        character = await get_character(session, user_id, chat.character_id)
        if character is not None:
            system_prompt = persona_system_prompt(character, user_name=user_name)
            if system_prompt:
                messages.append(ChatMessage(role="system", content=system_prompt))
    history = await chats.get_history(session, user_id, chat.id) or []
    # RAG-05 composition seam: the speaking character's retrieved
    # memory joins here -- the ONE composition every composed road
    # inherits (the /generate composed mode and the bridge stream
    # both call this function; continue/impersonate and the group
    # rooms call the same producer). Query = the latest user
    # message; the slot sits after the persona, before history
    # (its baseline position). No character / no store / no hits
    # / a retrieval failure all leave the composition unchanged.
    latest_user = next(
        (m.content for m in reversed(history) if m.role == "user"), "")
    if character is not None and latest_user:
        from runmal.memory import rag_compose

        comp = await rag_compose.composition_for_chat(
            session, user_id, chat, latest_user, character=character)
        if comp.slot is not None:
            messages.append(
                ChatMessage(role="system", content=comp.slot.content))
    messages.extend(ChatMessage(role=m.role, content=m.content) for m in history)
    return messages


async def resolve_chat_backend(session: AsyncSession, user_id: str, chat: Chat) -> ChatBackend:
    """Same resolution as the local /generate route: the chat's pinned
    backend profile when set, else the owner's default chat profile
    when one is named (W-12), else the offline fake default."""
    profile = await default_profile.resolve_effective_profile(
        session, user_id, chat)
    if profile is not None:
        return await backend_profiles.build_chat_backend(session, profile)
    return generation_service.default_backend()


async def stream_generation(
    session_factory: async_sessionmaker[AsyncSession],
    user_id: str,
    bridge_id: str,
    chat_id: str,
    request_id: str,
    *,
    idempotency_key: str | None = None,
) -> AsyncIterator[dict]:
    """Stream one bridge generation turn (protocol §7).

    Yields `turn_started`, the generation service's normalized events,
    and — only after a clean finish with text — `turn_stored` once the
    assistant message is persisted as the active persona.

    With an idempotency key (S610), a retry replays the stored
    terminal summary (turn_started + done + turn_stored) instead of
    generating — and persisting — a second turn. Token events are not
    part of the stored summary: a replay reports the outcome, it does
    not re-perform the stream.
    """
    from runmal.bridge import idempotency

    if idempotency_key is not None:
        async with session_factory() as session:
            row = await idempotency.lookup(
                session, bridge_id, idempotency.OP_GENERATE, idempotency_key
            )
        if row is not None:
            for event in json.loads(row.response_json).get("events", []):
                yield event
            return

    async with session_factory() as session:
        chat = await chats.get_chat(session, user_id, chat_id)
        if chat is None:
            yield {
                "type": "error",
                "code": "chat_not_found",
                "message": "chat not found",
                "retryable": False,
            }
            return
        backend = await resolve_chat_backend(session, user_id, chat)
        # FIX-STUB counterpart (W-10): the pinned-else-fake
        # resolution must never silently answer a bridge caller
        # with the fake default. A chat with no pin - or a pin
        # that no longer resolves - and no house default named
        # (W-12) has NO MIND on this road and generation refuses
        # honestly, storing nothing. A chat pinned to an explicit
        # fake-kind profile — or a fake-kind profile named as the
        # house default — is the demo choice (the profile exists,
        # so the choice was deliberate) and proceeds, disclosed by
        # turn_started's backend field.
        if backend.backend_key == "fake":
            # A fake backend is honest only when a fake-KIND profile
            # was deliberately chosen — as the chat's pin OR as the
            # house default (W-12). Anything else is the fall-through.
            profile = await default_profile.resolve_effective_profile(
                session, user_id, chat)
            if profile is None:
                yield {
                    "type": "error",
                    "code": "no_mind",
                    "message": "No mind is connected to this chat yet",
                    "retryable": False,
                }
                return
        messages = await compose_messages(session, user_id, chat)
        persona_id = chat.character_id
        persona_name = None
        if persona_id:
            character = await get_character(session, user_id, persona_id)
            persona_name = character.name if character is not None else None

    started = {
        "type": "turn_started",
        "request_id": request_id,
        "chat_id": chat_id,
        "backend": backend.backend_key,
    }
    yield started
    summary: list[dict] = [started]
    parts: list[str] = []
    reasoning_parts: list[str] = []
    finish: str | None = None
    saw_error = False
    async for event in generation_service.generate_events(
        request_id, messages=messages, backend=backend, chat_id=chat_id
    ):
        if event["type"] == "token":
            parts.append(event["text"])
        elif event["type"] == "reasoning":
            reasoning_parts.append(event["text"])
        elif event["type"] == "error":
            saw_error = True
        elif event["type"] == "done":
            finish = event.get("finish_reason")
            summary.append(event)
        yield event
    text = "".join(parts)
    if saw_error or finish in (None, "cancelled", "error") or not text:
        if finish == "cancelled":
            from runmal.bridge import outbox

            async with session_factory() as session:
                await outbox.record_event(
                    session,
                    chat_id,
                    outbox.KIND_GENERATION_CANCELLED,
                    {"request_id": request_id, "bridge_id": bridge_id},
                )
                await _store_summary(session, bridge_id, chat_id, idempotency_key, summary)
        return
    async with session_factory() as session:
        chat_row = await chats.get_chat(session, user_id, chat_id)
        backend_key, model_id = prov_mod.backend_model_fields(backend)
        profile_id, profile_name = (
            await chats._profile_snapshot(session, user_id, chat_row)
            if chat_row is not None else (None, None))
        record = prov_mod.build_record(
            origin_kind="bridge_generated",
            origin={"bridge_id": bridge_id},
            model=prov_mod.model_section(
                backend_key=backend_key, model_id=model_id,
                backend_profile_id=profile_id,
                backend_profile_name=profile_name),
            preset=(await chats._preset_snapshot(session, user_id, chat_row)
                    if chat_row is not None else prov_mod.preset_section()),
            lore=prov_mod.lore_section(
                status="not_run",
                reason="bridge generation composes persona + history "
                       "only; lore activation is not run on this road"),
            generation={"request_id": request_id},
            speaker={"speaker_id": persona_id, "speaker_name": persona_name},
        )
        reasoning_text = "".join(reasoning_parts)
        reasoning_record = reasoning_mod.build_record(
            status="recorded", text=reasoning_text) if reasoning_text             else reasoning_mod.build_record(status="not_present")
        message = await chats.append_message(
            session,
            user_id,
            chat_id,
            "assistant",
            text,
            speaker_id=persona_id,
            speaker_name=persona_name,
            event_data={
                "source": "bridge-generate",
                "bridge_id": bridge_id,
                "request_id": request_id,
            },
            provenance=record,
            reasoning=reasoning_record,
        )
        from runmal.bridge import outbox

        await outbox.record_event(
            session,
            chat_id,
            outbox.KIND_COMPANION_TURN_READY,
            {"message_id": message.id, "request_id": request_id, "bridge_id": bridge_id},
        )
        stored_event = {
            "type": "turn_stored",
            "request_id": request_id,
            "message_id": message.id,
        }
        summary.append(stored_event)
        await _store_summary(session, bridge_id, chat_id, idempotency_key, summary)
    yield stored_event


async def _store_summary(
    session: AsyncSession,
    bridge_id: str,
    chat_id: str,
    idempotency_key: str | None,
    summary: list[dict],
) -> None:
    """Persist a generation's terminal summary under its idempotency
    key (S610). No key -> nothing to store; a racing duplicate store
    loses silently to the first writer (the UNIQUE constraint is the
    arbiter, and both writers computed the same outcome)."""
    if idempotency_key is None:
        return
    from sqlalchemy.exc import IntegrityError

    from runmal.bridge import idempotency

    try:
        await idempotency.store(
            session,
            bridge_id,
            idempotency.OP_GENERATE,
            idempotency_key,
            idempotency.fingerprint(idempotency.OP_GENERATE, {"chat_id": chat_id}),
            200,
            {"events": summary},
        )
    except IntegrityError:
        await session.rollback()


def encode_sse(event: dict) -> str:
    return f"data: {json.dumps(event)}\n\n"
