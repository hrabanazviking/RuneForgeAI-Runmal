"""RAG-07 (D3 door 2): the ExtractionQueue wired into the chat send path.

``chats.service.append_message`` is the ONE canonical service road
every user-message creation flows through -- the HTTP router
(``POST /chats/{id}/messages``), the bridge conversation road, the
continue/impersonate roads, scenarios, voice projection and quick
replies all call it -- so the wire lives there, once: when a USER
message lands in a chat bound to a character, a snapshot of it is
enqueued for extraction and the call returns immediately
(extraction.py's law: the reply path NEVER waits on extraction).
The worker persists candidates through the existing road
(``persist_candidates`` -> ``create_memory``) with
``scope="character"``, ``character_id`` = the chat's character and
``witnesses`` = the chat's participants, and ingests each candidate
into that character's RAG file (see extraction.py). Chats without a
character enqueue nothing -- their behaviour is exactly the legacy
one.

The queues live on ONE dedicated worker thread with its own event
loop, keyed by main DB file path. A request-scoped loop cannot own
the worker: a task created inside a request is cancelled when the
request's cancel scope closes (proven live against TestClient --
the first wire died exactly that way), so enqueue hands the job to
the worker loop thread-safely and the worker outlives every
request. The thread is a daemon: it is in-process machinery of the
engine, never a machine service, and it dies with the process.
Factories are built fresh from the DB path (never the caller's
session bind, which is tied to the request's connection), and the
RAG paths come from the same derivation the RAG router uses.
"""

from __future__ import annotations

import asyncio
import logging
import threading
from pathlib import Path
from types import SimpleNamespace

from sqlalchemy.ext.asyncio import AsyncSession

from runmal.memory.extraction import ExtractionJob, ExtractionQueue

log = logging.getLogger(__name__)

_lock = threading.Lock()
_loop: asyncio.AbstractEventLoop | None = None
_thread: threading.Thread | None = None
_queues: dict[str, ExtractionQueue] = {}  # owned by the worker loop


def _paths_from_session(session: AsyncSession):
    """(db_key, base_path, main_db_path) from a session's bind."""
    try:
        database = session.get_bind().url.database
    except Exception:
        database = None
    if not database:
        return None, None, None
    db_path = Path(database)
    return str(db_path), str(db_path.parent), str(db_path)


def _ensure_worker() -> asyncio.AbstractEventLoop:
    global _loop, _thread
    with _lock:
        if _loop is not None and _thread is not None and _thread.is_alive():
            return _loop
        _loop = asyncio.new_event_loop()
        _thread = threading.Thread(
            target=_loop.run_forever, name="runmal-extraction", daemon=True)
        _thread.start()
        return _loop


def _queue_in_loop(db_key: str) -> ExtractionQueue:
    """Worker-loop only: the queue for one main DB file."""
    queue = _queues.get(db_key)
    if queue is None:
        from runmal.db.base import create_db_engine, create_session_factory

        factory = create_session_factory(create_db_engine(Path(db_key)))
        queue = ExtractionQueue(factory)
        _queues[db_key] = queue
    return queue


def enqueue_user_message(
    session: AsyncSession,
    *,
    user_id: str,
    chat_id: str,
    character_id: str | None,
    message_id: str,
    content: str,
) -> bool:
    """Fire-and-forget enqueue of one user message for extraction.

    Returns True when handed to the worker. NEVER raises and never
    waits: the send path must not fail or block because extraction
    wiring did (a failure is logged).
    """
    if not character_id:
        return False
    try:
        db_key, base_path, main_db_path = _paths_from_session(session)
        if db_key is None:
            return False
        job = ExtractionJob(
            user_id=user_id,
            chat_id=chat_id,
            messages=[SimpleNamespace(id=message_id, content=content)],
            witnesses=tuple(p for p in (character_id, user_id) if p),
            scope="character",
            character_id=character_id,
            rag_base_path=base_path,
            rag_main_db_path=main_db_path,
        )
        loop = _ensure_worker()
        loop.call_soon_threadsafe(lambda: _queue_in_loop(db_key).enqueue(job))
        return True
    except Exception:  # noqa: BLE001 - the reply path never pays for this
        log.exception("extraction enqueue failed for chat %s", chat_id)
        return False


async def _drain_key(db_key: str) -> None:
    queue = _queues.get(db_key)
    if queue is not None:
        await queue.drain()


async def drain(session: AsyncSession) -> None:
    """Wait for the queue serving ``session``'s database (tests/proofs)."""
    db_key, _base, _main = _paths_from_session(session)
    if db_key is None or _loop is None:
        return
    future = asyncio.run_coroutine_threadsafe(_drain_key(db_key), _loop)
    await asyncio.wrap_future(future)


def stop_all() -> None:
    """Stop every queue's worker task (the daemon thread stays, idle)."""
    if _loop is None:
        return

    async def _stop() -> None:
        for queue in _queues.values():
            await queue.stop()
        _queues.clear()

    try:
        asyncio.run_coroutine_threadsafe(_stop(), _loop).result(timeout=10)
    except Exception:  # noqa: BLE001 - teardown best effort
        pass


__all__ = ["drain", "enqueue_user_message", "stop_all"]
