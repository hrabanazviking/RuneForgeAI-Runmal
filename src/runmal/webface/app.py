"""Webface HTTP handler: account-first entry, tabbed shell, chat.

Routes (the webface's own surface — the engine gains none):
  GET  /                       account page (logged out) or -> /chat
  GET/POST /login, /register   (register auto-logs-in)
  POST /logout
  GET  /account                the Account tab
  GET  /chat                   the Chat tab
  GET  /<tab>                  honest "arrives in W-NN" pages
  GET  /static/webface.css, /static/chat.js
  GET  /webface/characters     engine character list (JSON)
  GET  /webface/chats          engine chat list (JSON)
  POST /webface/chats          create a chat bound to a character
  GET  /webface/chats/{id}/messages
  POST /webface/chats/{id}/send    the composed send-turn, SSE relay
  POST /webface/chats/{id}/cancel  stop the in-flight turn

Auth: pages redirect to / when logged out; the JSON/SSE roads answer
401 JSON. Sessions are the store's digest rows behind an HttpOnly
SameSite=Lax cookie.
"""
from __future__ import annotations

import json
import re
import uuid
from datetime import UTC, datetime
from http import HTTPStatus
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from . import stub_guard, templates, w02, w03, w04, w05, w06, w07, w08, w09, w10, w11
from .cards import import_report_words
from .engine import EngineError
from .security import hash_password, verify_password
from .store import SESSION_TTL_SECONDS

COOKIE_NAME = "webface_session"
STATIC_DIR = Path(__file__).parent / "static"
_USERNAME_RE = re.compile(r"^[A-Za-z0-9_.\-]{3,32}$")


class WebfaceApp:
    """Everything a request needs: the account store + engine client."""

    def __init__(self, store, engine):
        self.store = store
        self.engine = engine


def _fmt_ts(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=UTC).strftime(
        "%Y-%m-%d %H:%M UTC")


def _isolation_active(app: WebfaceApp) -> bool:
    """Full per-account isolation (Workstream Q sharpened,
    2026-12-10) binds on the house face — the deployment that
    has the house owner's account. Throwaway faces without that
    account (the test suite's fixtures) keep the old shared-pool
    behaviour, because their stub estates carry no ownership
    evidence at all."""
    return app.store.get_user_by_name("volmarr") is not None


def _owns(app: WebfaceApp, user, kind: str, oid: str) -> bool:
    if not _isolation_active(app):
        return True
    if not oid:
        return True
    owner = getattr(app.store, kind + "_owner")(str(oid))
    return owner is not None and user is not None and owner == user["id"]


def _gate_denied(app: WebfaceApp, user, path: str, chat_query: str = "") -> bool:
    """True when this road names a chat, group or character that
    belongs to another account (or to no account, on the house
    face): the face answers 404, as if it did not exist."""
    if not _isolation_active(app):
        return False
    m = re.fullmatch(r"/webface/chats/([^/]+)(?:/.*)?", path)
    if m and m.group(1) != "search":
        return not _owns(app, user, "chat", m.group(1))
    m = re.fullmatch(r"/webface/groups/([^/]+)(?:/.*)?", path)
    if m:
        return not _owns(app, user, "group", m.group(1))
    m = re.fullmatch(r"/webface/characters/([^/]+)(?:/.*)?", path)
    if m:
        return not _owns(app, user, "character", m.group(1))
    m = re.fullmatch(r"/webface/inspector/chats/([^/]+)(?:/.*)?", path)
    if m:
        return not _owns(app, user, "chat", m.group(1))
    if chat_query:
        return not _owns(app, user, "chat", chat_query)
    return False


def _visible_characters(app: WebfaceApp, user) -> list:
    """Per-account characters (Workstream Q): on the house face an
    account sees only characters claimed by it — characters
    created through the face are claimed by their creator, and
    the legacy estate was assigned by evidence in the 2026-12-10
    migration recorded in MODEL_PICKER_RECORD_2026-12-10.md.
    Unclaimed characters are visible to no one until the house
    owner rules on them."""
    rows = [r for r in app.engine.list_characters() if isinstance(r, dict)]
    if not _isolation_active(app):
        return rows
    uid = user["id"] if user else None
    return [r for r in rows
            if app.store.character_owner(str(r.get("id") or "")) == uid]


def _visible_chats(app: WebfaceApp, user) -> list:
    rows = [r for r in app.engine.list_chats() if isinstance(r, dict)]
    if not _isolation_active(app):
        return rows
    uid = user["id"] if user else None
    return [r for r in rows
            if app.store.chat_owner(str(r.get("id") or "")) == uid]


def make_handler(app: WebfaceApp):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        server_version = "RunmalWebface/1.0"

        # -- plumbing -----------------------------------------------------

        def log_message(self, format, *args):  # noqa: A002 - stdlib name
            pass  # quiet: no request lines (and never any credential)

        def _send(self, status, body: bytes, content_type,
                  extra_headers=None, set_cookie=None):
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            if set_cookie:
                self.send_header("Set-Cookie", set_cookie)
            for key, value in (extra_headers or {}).items():
                self.send_header(key, value)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def _html(self, status, page, set_cookie=None):
            self._send(status, page.encode("utf-8"),
                       "text/html; charset=utf-8", set_cookie=set_cookie)

        def _json(self, status, payload):
            self._send(status, json.dumps(payload).encode("utf-8"),
                       "application/json")

        def _redirect(self, location, set_cookie=None):
            self._send(HTTPStatus.SEE_OTHER, b"",
                       "text/plain; charset=utf-8",
                       extra_headers={"Location": location},
                       set_cookie=set_cookie)

        def _read_body(self) -> bytes:
            length = int(self.headers.get("Content-Length") or 0)
            return self.rfile.read(length) if length > 0 else b""

        def _form(self) -> dict:
            raw = self._read_body().decode("utf-8", "replace")
            return {k: v[0] for k, v in parse_qs(raw).items()}

        def _json_body(self) -> dict:
            cached = getattr(self, "_json_cache", None)
            if cached is not None:
                return cached
            raw = self._read_body()
            payload: dict = {}
            if raw:
                try:
                    parsed = json.loads(raw.decode("utf-8"))
                    if isinstance(parsed, dict):
                        payload = parsed
                except ValueError:
                    payload = {}
            self._json_cache = payload
            return payload

        def _session_token(self):
            cookie = SimpleCookie(self.headers.get("Cookie") or "")
            morsel = cookie.get(COOKIE_NAME)
            return morsel.value if morsel else None

        def _user(self):
            token = self._session_token()
            if not token:
                return None
            user = app.store.user_for_session(token)
            if user is not None:
                # W-09: the account's appearance rides the
                # user dict so the layout applies it on
                # every page.
                user["appearance"] = w09.get_appearance(
                    app.store, user["id"])
            return user

        def _session_cookie(self, token: str) -> str:
            return (f"{COOKIE_NAME}={token}; Path=/; HttpOnly; "
                    f"SameSite=Lax; Max-Age={SESSION_TTL_SECONDS}")

        def _clear_cookie(self) -> str:
            return f"{COOKIE_NAME}=; Path=/; HttpOnly; SameSite=Lax; Max-Age=0"

        def _require_user_page(self):
            user = self._user()
            if user is None:
                self._redirect("/")
            return user

        def _require_user_api(self):
            user = self._user()
            if user is None:
                self._json(401, {"error": "not signed in"})
            return user

        # -- GET ------------------------------------------------------------

        def do_GET(self):  # noqa: N802 - stdlib name
            self._json_cache = None
            path = urlparse(self.path).path
            if path.startswith("/agent/v1/"):
                return self._agent_get(path)
            if path == "/recover":
                if self._user() is not None:
                    return self._redirect("/chat")
                return self._html(200, templates.recover_page())
            if path == "/":
                if self._user() is not None:
                    return self._redirect("/chat")
                return self._html(200, templates.landing_page())
            if path == "/login":
                if self._user() is not None:
                    return self._redirect("/chat")
                return self._html(200, templates.login_page())
            if path == "/register":
                if self._user() is not None:
                    return self._redirect("/chat")
                return self._html(200, templates.register_page())
            if path in ("/static/webface.css", "/static/chat.js",
                    "/static/characters.js", "/static/profile.js", "/static/library.js",
                    "/static/groups.js", "/static/connections.js",
                    "/static/personas.js", "/static/persona.js", "/static/lorebooks.js",
                    "/static/memory.js", "/static/scenarios.js",
                    "/static/inspector.js", "/static/tools.js",
                    "/static/voice.js", "/static/vision.js",
                    "/static/backups.js", "/static/plugins.js",
                    "/static/bridge.js", "/static/appearance.js",
                    "/static/search.js",
                    "/static/pwtoggle.js", "/static/entrybox.js"):
                return self._static(path)
            if path == "/chat":
                user = self._require_user_page()
                if user is not None:
                    return self._html(200, templates.chat_page(user))
                return
            if path == "/groups":
                user = self._require_user_page()
                if user is not None:
                    return self._html(200, templates.groups_page(user))
                return
            if path == "/characters":
                user = self._require_user_page()
                if user is not None:
                    return self._html(200, templates.characters_page(user))
                return
            pmatch = re.fullmatch(r"/characters/([^/]+)", path)
            if pmatch:
                user = self._require_user_page()
                if user is not None:
                    if not _owns(app, user, "character", pmatch.group(1)):
                        return self._html(404, templates.layout(
                            "Not found", "<section class=\"card\"><h1>Not found</h1></section>", user=user))
                    return self._html(200, templates.character_profile_page(
                        user, pmatch.group(1)))
                return
            if path == "/connections":
                user = self._require_user_page()
                if user is not None:
                    return self._html(200, templates.connections_page(user))
                return
                return
            pmat = re.fullmatch(r"/personas/([^/]+)", path)
            if pmat:
                user = self._require_user_page()
                if user is not None:
                    if app.store.get_persona(user["id"], pmat.group(1)) is None:
                        return self._html(404, templates.layout(
                            "Not found", "<section class=\"card\"><h1>Not found</h1></section>", user=user))
                    return self._html(200, templates.persona_profile_page(
                        user, pmat.group(1)))
                return
            if path == "/personas":
                user = self._require_user_page()
                if user is not None:
                    return self._html(200, templates.personas_page(user))
                return
            if path == "/lorebooks":
                user = self._require_user_page()
                if user is not None:
                    return self._html(200, templates.lorebooks_page(user))
                return
            if path == "/memory":
                user = self._require_user_page()
                if user is not None:
                    return self._html(200, templates.memory_page(user))
                return
            if path == "/scenarios":
                user = self._require_user_page()
                if user is not None:
                    return self._html(200, templates.scenarios_page(user))
                return
            if path == "/inspector":
                user = self._require_user_page()
                if user is not None:
                    return self._html(200, templates.inspector_page(user))
                return
            if path == "/tools":
                user = self._require_user_page()
                if user is not None:
                    return self._html(200, templates.tools_page(user))
                return
            if path == "/voice":
                user = self._require_user_page()
                if user is not None:
                    return self._html(200, templates.voice_page(user))
                return
            if path == "/vision":
                user = self._require_user_page()
                if user is not None:
                    return self._html(200, templates.vision_page(user))
                return
            if path == "/backups":
                user = self._require_user_page()
                if user is not None:
                    return self._html(200, templates.backups_page(user))
                return
            if path == "/plugins":
                user = self._require_user_page()
                if user is not None:
                    return self._html(200, templates.plugins_page(user))
                return
            if path == "/bridge":
                user = self._require_user_page()
                if user is not None:
                    return self._html(200, templates.bridge_page(user))
                return
            if path == "/appearance":
                user = self._require_user_page()
                if user is not None:
                    return self._html(200, templates.appearance_page(user))
                return
            if path == "/firstrun":
                user = self._require_user_page()
                if user is not None:
                    return self._html(200, templates.firstrun_page(user))
                return
            if path == "/library":
                user = self._require_user_page()
                if user is not None:
                    return self._html(200, templates.library_page(user))
                return
            if path == "/account":
                user = self._require_user_page()
                if user is None:
                    return
                row = app.store.session_row(self._session_token() or "")
                expires = _fmt_ts(row["expires"]) if row else "unknown"
                return self._html(
                    200, templates.account_page(
                        user, expires,
                        data=w10.account_data(app.store, user)))
            if path.startswith("/webface/"):
                return self._api_get(path)
            slug = path.lstrip("/")
            if slug in templates.PENDING:
                user = self._require_user_page()
                if user is not None:
                    return self._html(200, templates.pending_page(user, slug))
                return
            return self._json(404, {"error": "no such page"})

        def _static(self, path):
            name = path.rsplit("/", 1)[-1]
            file_path = STATIC_DIR / name
            if not file_path.is_file():
                return self._json(404, {"error": "no such file"})
            content_type = ("text/css; charset=utf-8" if name.endswith(".css")
                            else "text/javascript; charset=utf-8")
            self._send(200, file_path.read_bytes(), content_type,
                       extra_headers={"Cache-Control": "no-cache"})

        def _send_bytes(self, status, data, content_type, filename=None):
            extra = {}
            if filename:
                extra["Content-Disposition"] = (
                    f'attachment; filename="{filename}"')
            self._send(status, data, content_type, extra_headers=extra)

        def _multipart(self):
            body = self._read_body()
            return w02.parse_multipart(
                body, self.headers.get("Content-Type") or "")

        def _api_get(self, path):
            user = self._require_user_api()
            if user is None:
                return
            query = parse_qs(urlparse(self.path).query)
            def q1(name, default=""):
                values = query.get(name)
                return values[0] if values else default
            try:
                if _gate_denied(app, user, path, q1("chat_id")):
                    return self._json(404, {"error": "not found"})
                if path == "/webface/characters":
                    return self._json(200, _visible_characters(app, user))
                if path == "/webface/chats":
                    return self._json(200, _visible_chats(app, user))
                match = re.fullmatch(r"/webface/characters/([^/]+)/last-chat", path)
                if match:
                    mine = [c for c in _visible_chats(app, user)
                            if c.get("character_id") == match.group(1)]
                    mine.sort(key=lambda c: str(c.get("created_at") or ""),
                              reverse=True)
                    return self._json(200, {
                        "chat_id": mine[0]["id"] if mine else None,
                        "title": mine[0].get("title") if mine else None})
                match = re.fullmatch(r"/webface/chats/([^/]+)/messages", path)
                if match:
                    return self._json(
                        200, app.engine.list_messages(match.group(1)))
                match = re.fullmatch(r"/webface/chats/([^/]+)/mind", path)
                if match:
                    return self._json(200, stub_guard.chat_mind(
                        app.engine, match.group(1)))
                match = re.fullmatch(r"/webface/groups/([^/]+)/mind", path)
                if match:
                    return self._json(200, stub_guard.room_mind(
                        app.engine, match.group(1)))
                if path == "/webface/library/cards":
                    params = {"tag_mode": "any", "sort": "name",
                              "limit": 200, "offset": 0,
                              "favourites_only": q1("favourites_only", "false")}
                    if q1("q"):
                        params["q"] = q1("q")
                    tags = query.get("tag") or []
                    if tags:
                        params["tag"] = tags
                    return self._json(200, app.engine.request(
                        "GET", "/api/v1/library/cards", params=params))
                if path == "/webface/library/tags":
                    return self._json(200, app.engine.request(
                        "GET", "/api/v1/library/tags"))
                if path == "/webface/lorebooks":
                    return self._json(200, app.engine.request(
                        "GET", "/api/v1/lorebooks"))
                if path == "/webface/chats/search":
                    params = {"q": q1("q"), "limit": 20}
                    if q1("chat_id"):
                        params["chat_id"] = q1("chat_id")
                    hits = app.engine.request(
                        "GET", "/api/v1/chats/search", params=params)
                    if _isolation_active(app) and isinstance(hits, list):
                        hits = [h for h in hits if isinstance(h, dict)
                                and app.store.chat_owner(
                                    str(h.get("chat_id") or h.get("id") or "")) == user["id"]]
                    return self._json(200, hits)
                match = re.fullmatch(
                    r"/webface/chats/([^/]+)/pinned", path)
                if match:
                    return self._json(200, app.engine.request(
                        "GET", f"/api/v1/chats/{match.group(1)}"
                        "/pinned-messages"))
                match = re.fullmatch(
                    r"/webface/chats/([^/]+)/authors-note", path)
                if match:
                    return self._json(200, app.engine.request(
                        "GET", f"/api/v1/chats/{match.group(1)}"
                        "/authors-note"))
                match = re.fullmatch(
                    r"/webface/chats/([^/]+)/checkpoints", path)
                if match:
                    return self._json(200, app.engine.request(
                        "GET", f"/api/v1/chats/{match.group(1)}"
                        "/checkpoints"))
                match = re.fullmatch(r"/webface/chats/([^/]+)/undo", path)
                if match:
                    return self._json(200, app.engine.request(
                        "GET", f"/api/v1/chats/{match.group(1)}/undo"))
                if path == "/webface/groups":
                    grows = app.engine.request("GET", "/api/v1/groups")
                    if _isolation_active(app) and isinstance(grows, list):
                        grows = [g for g in grows if isinstance(g, dict)
                                 and app.store.group_owner(
                                     str(g.get("id") or "")) == user["id"]]
                    return self._json(200, grows)
                match = re.fullmatch(r"/webface/groups/([^/]+)", path)
                if match:
                    return self._json(200, app.engine.request(
                        "GET", f"/api/v1/groups/{match.group(1)}"))
                match = re.fullmatch(
                    r"/webface/groups/([^/]+)/messages", path)
                if match:
                    rows = app.engine.request(
                        "GET", f"/api/v1/groups/{match.group(1)}/messages")
                    rows = rows if isinstance(rows, list) else []
                    return self._json(200, {
                        "messages": rows,
                        "lines": w03.transcript_lines(rows)})
                match = re.fullmatch(
                    r"/webface/groups/([^/]+)/deepening", path)
                if match:
                    return self._json(200, app.engine.request(
                        "GET", f"/api/v1/groups/{match.group(1)}/deepening"))
                match = re.fullmatch(
                    r"/webface/groups/([^/]+)/presence", path)
                if match:
                    rows = app.engine.request(
                        "GET", f"/api/v1/groups/{match.group(1)}/presence")
                    rows = rows if isinstance(rows, list) else []
                    return self._json(200, {
                        "records": rows, "lines": w03.presence_words(rows)})
                match = re.fullmatch(
                    r"/webface/groups/([^/]+)/members/([^/]+)/peek", path)
                if match:
                    peek = app.engine.request(
                        "GET", f"/api/v1/groups/{match.group(1)}/members"
                        f"/{match.group(2)}/peek")
                    peek = peek if isinstance(peek, dict) else {}
                    return self._json(200, {
                        "peek": peek, "words": w03.peek_words(peek)})
                match = re.fullmatch(
                    r"/webface/groups/([^/]+)/members/([^/]+)/digest", path)
                if match:
                    digest = app.engine.request(
                        "GET", f"/api/v1/groups/{match.group(1)}/members"
                        f"/{match.group(2)}/digest")
                    digest = digest if isinstance(digest, dict) else {}
                    return self._json(200, {
                        "digest": digest, "words": w03.digest_words(digest)})
                if path == "/webface/profiles":
                    rows = app.engine.request("GET", "/api/v1/backend-profiles")
                    rows = rows if isinstance(rows, list) else []
                    return self._json(200,
                        [w04.public_profile(r) for r in rows if isinstance(r, dict)])
                match = re.fullmatch(r"/webface/profiles/([^/]+)/probe", path)
                if match:
                    return self._json(200, w04.probe(app.engine, match.group(1)))
                if path == "/webface/firstrun/status":
                    return self._json(200, w04.first_run_status(app.engine))
                if path == "/webface/firstrun/options":
                    options = [{
                        "kind": o.kind, "title": o.title,
                        "blurb": o.blurb,
                        "profile_name": o.profile_name,
                        "needs_api_key": o.needs_api_key,
                        "needs_base_url": o.needs_base_url,
                        "default_base_url": o.default_base_url,
                        "default_model": o.default_model}
                        for o in w04.BACKEND_OPTIONS]
                    return self._json(200, options)
                if path == "/webface/persona-profiles":
                    return self._json(200, {
                        "personas": app.store.list_personas(user["id"]),
                        "default_persona_id":
                            app.store.get_default_persona_id(user["id"])})
                match = re.fullmatch(
                    r"/webface/chats/([^/]+)/persona-profile", path)
                if match:
                    view = w05.persona_view(app.engine, match.group(1))
                    persona = None
                    via = ""
                    eng = view.get("persona") if isinstance(view, dict) else None
                    if isinstance(eng, dict) and eng.get("character_id"):
                        persona = app.store.persona_by_character(
                            user["id"], str(eng["character_id"]))
                        via = "chat" if persona else ""
                        if persona is None:
                            persona = {"id": None, "name": eng.get("name"),
                                       "character_id": eng["character_id"]}
                            via = "chat"
                    if persona is None:
                        dp = app.store.get_default_persona_id(user["id"])
                        if dp:
                            persona = app.store.get_persona(user["id"], dp)
                            via = "default" if persona else ""
                    return self._json(200, {
                        "persona": persona, "via": via,
                        "engine_persona": eng})
                if path == "/webface/persona/user-name":
                    return self._json(200, w05.user_name_state(app.engine))
                match = re.fullmatch(
                    r"/webface/chats/([^/]+)/persona", path)
                if match:
                    return self._json(200, w05.persona_view(
                        app.engine, match.group(1)))
                if path == "/webface/memories":
                    return self._json(200, w06.list_memories(
                        app.engine, q=q1("q"), state=q1("state") or None,
                        kind=q1("kind") or None))
                match = re.fullmatch(r"/webface/memories/([^/]+)", path)
                if match:
                    return self._json(200, w06.memory_detail(
                        app.engine, match.group(1)))
                match = re.fullmatch(
                    r"/webface/characters/([^/]+)/rag/documents", path)
                if match:
                    return self._json(200, w06.rag_documents(
                        app.engine, match.group(1)))
                match = re.fullmatch(
                    r"/webface/characters/([^/]+)/rag/search", path)
                if match:
                    try:
                        rag_limit = int(q1("limit", "8") or 8)
                    except ValueError:
                        rag_limit = 8
                    return self._json(200, w06.rag_search(
                        app.engine, match.group(1), q=q1("q"),
                        limit=max(1, min(50, rag_limit))))
                if path == "/webface/scenarios":
                    return self._json(200, w06.list_scenarios(
                        app.engine, q=q1("q"),
                        favourites_only=q1("favourites_only") == "true"))
                if path == "/webface/scenarios/editor-model":
                    return self._json(200, w06.editor_model())
                if path == "/webface/scenarios/bindings":
                    return self._json(200, w06.list_bindings(app.engine))
                match = re.fullmatch(
                    r"/webface/scenarios/([^/]+)/export-file", path)
                if match:
                    fmt = q1("format", "native") or "native"
                    env = app.engine.request(
                        "GET", f"/api/v1/scenarios/{match.group(1)}/export",
                        params={"format": fmt})
                    doc = env.get("file") if isinstance(env, dict) else {}
                    return self._send_bytes(
                        200, json.dumps(doc).encode(), "application/json",
                        filename=f"runmal-scenario-{match.group(1)}.json")
                match = re.fullmatch(r"/webface/scenarios/([^/]+)", path)
                if match:
                    return self._json(200, w06.scenario_detail(
                        app.engine, match.group(1)))
                match = re.fullmatch(
                    r"/webface/inspector/chats/([^/]+)/messages/([^/]+)/provenance", path)
                if match:
                    return self._json(200, w07.message_provenance(
                        app.engine, match.group(1), match.group(2)))
                match = re.fullmatch(r"/webface/inspector/chats/([^/]+)", path)
                if match:
                    return self._json(200, w07.inspector_documents(
                        app.engine, match.group(1)))
                if path == "/webface/tools/macros":
                    return self._json(200, w07.list_macros(app.engine))
                if path == "/webface/tools/variables":
                    return self._json(200, w07.list_variables(app.engine))
                if path == "/webface/voice/overview":
                    return self._json(200, w08.voice_overview(app.engine))
                if path == "/webface/voice/service-voices":
                    return self._json(200, w08.list_service_voices(app.engine))
                match = re.fullmatch(
                    r"/webface/characters/([^/]+)/voice", path)
                if match:
                    return self._json(200, w08.character_voice(
                        app.engine, match.group(1)))
                match = re.fullmatch(r"/webface/voice/sessions", path)
                if match:
                    return self._json(200, w08.list_sessions(
                        app.engine, q1("chat_id")))
                match = re.fullmatch(
                    r"/webface/voice/sessions/([^/]+)/latency", path)
                if match:
                    return self._json(200, w08.session_latency(
                        app.engine, match.group(1)))
                match = re.fullmatch(
                    r"/webface/voice/sessions/([^/]+)/live", path)
                if match:
                    return self._json(200, w08.live_status(
                        app.engine, match.group(1)))
                match = re.fullmatch(r"/webface/voice/sessions/([^/]+)", path)
                if match:
                    return self._json(200, w08.session_detail(
                        app.engine, match.group(1)))
                if path == "/webface/vision/providers":
                    return self._json(200, w08.providers_view(app.engine))
                match = re.fullmatch(r"/webface/vision/attachments", path)
                if match:
                    return self._json(200, w08.list_attachments(
                        app.engine, q1("chat_id")))
                match = re.fullmatch(
                    r"/webface/vision/attachments/([^/]+)/content", path)
                if match:
                    data, ctype = app.engine.request_bytes(
                        "GET", f"/api/v1/vision/attachments"
                        f"/{match.group(1)}/content")
                    return self._send_bytes(200, data, ctype)
                match = re.fullmatch(
                    r"/webface/vision/attachments/([^/]+)/thumbnail", path)
                if match:
                    data, ctype = app.engine.request_bytes(
                        "GET", f"/api/v1/vision/attachments"
                        f"/{match.group(1)}/thumbnail")
                    return self._send_bytes(200, data, ctype)
                match = re.fullmatch(r"/webface/vision/descriptions", path)
                if match:
                    return self._json(200, w08.list_descriptions(
                        app.engine, q1("chat_id")))
                match = re.fullmatch(r"/webface/vision/watch-folders", path)
                if match:
                    return self._json(200, w08.list_watch_folders(
                        app.engine, q1("chat_id")))
                match = re.fullmatch(
                    r"/webface/vision/watch-folders/([^/]+)/ingested", path)
                if match:
                    return self._json(200, w08.list_watch_ingested(
                        app.engine, match.group(1)))
                # ---- W-09 backups / plugins / search / bridge / appearance ----
                if path == "/webface/backups":
                    return self._json(200, w09.list_backups(app.engine))
                if path == "/webface/backups/download":
                    data, filename = w09.backup_download(
                        app.engine, q1("name"))
                    return self._send_bytes(
                        200, data, "application/octet-stream",
                        filename=filename)
                if path == "/webface/plugins":
                    return self._json(200, w09.plugins_overview(app.engine))
                match = re.fullmatch(r"/webface/plugins/([^/]+)", path)
                if match:
                    return self._json(200, w09.plugin_detail(
                        app.engine, match.group(1)))
                if path == "/webface/library-search":
                    return self._json(200, w09.search_library(
                        app.engine, q1("q"), q1("chat_id"), q1("kind")))
                if path == "/webface/bridge/credentials":
                    return self._json(200, w09.list_credentials(app.engine))
                # ---- W-11 drafts (session-only roads) ----
                if path == "/webface/drafts":
                    return self._json(200, w11.list_drafts(
                        app.store, user["id"]))
                if path == "/webface/draft":
                    return self._json(200, w11.get_draft(
                        app.store, user["id"], q1("key")))
                if path == "/webface/appearance":
                    prefs = w09.get_appearance(app.store, user["id"])
                    return self._json(200, {
                        "appearance": prefs,
                        "words": w09.appearance_words(prefs),
                        "note": w09.APPEARANCE_STORE_NOTE})
                if path == "/webface/lorebooks/schema":
                    return self._json(200, w05.census(app.engine))
                match = re.fullmatch(
                    r"/webface/lorebooks/([^/]+)/export", path)
                if match:
                    doc = app.engine.request(
                        "GET", f"/api/v1/lorebooks/{match.group(1)}/export")
                    return self._send_bytes(
                        200, json.dumps(doc).encode(),
                        "application/json",
                        filename=f"runmal-lorebook-{match.group(1)}.json")
                match = re.fullmatch(
                    r"/webface/lorebooks/([^/]+)/pack", path)
                if match:
                    doc = app.engine.request(
                        "GET", f"/api/v1/lorebooks/{match.group(1)}/pack")
                    return self._send_bytes(
                        200, json.dumps(doc).encode(),
                        "application/json",
                        filename=f"runmal-lorebook-pack-{match.group(1)}.json")
                match = re.fullmatch(r"/webface/lorebooks/([^/]+)", path)
                if match:
                    return self._json(200, w05.book_detail(
                        app.engine, match.group(1)))
                if path == "/webface/user-name":
                    return self._json(200, app.engine.request("GET", "/api/v1/user-name"))
                match = re.fullmatch(
                    r"/webface/characters/([^/]+)/editor", path)
                if match:
                    return self._json(
                        200, w02.editor_bundle(app.engine, match.group(1)))
                match = re.fullmatch(
                    r"/webface/characters/([^/]+)/export", path)
                if match:
                    cid = match.group(1)
                    text = w02.export_text(app.engine, cid)
                    return self._send_bytes(
                        200, text.encode(), "application/json",
                        filename=f"runmal-character-{cid}.json")
                match = re.fullmatch(
                    r"/webface/characters/([^/]+)/avatar", path)
                if match:
                    data, ctype = app.engine.request_bytes(
                        "GET", f"/api/v1/characters/{match.group(1)}/avatar")
                    return self._send_bytes(200, data, ctype)
                match = re.fullmatch(
                    r"/webface/characters/([^/]+)/assets/([^/]+)/content", path)
                if match:
                    data, ctype = app.engine.request_bytes(
                        "GET", f"/api/v1/characters/{match.group(1)}"
                        f"/assets/{match.group(2)}/content")
                    return self._send_bytes(200, data, ctype)
            except EngineError as exc:
                return self._json(exc.status, {"error": exc.message})
            return self._json(404, {"error": "no such road"})

        def _api_write(self, method):
            """W-02 write roads (POST/PUT/PATCH/DELETE under /webface/)."""
            path = urlparse(self.path).path
            # Drain the request body up front (cached for the
            # branches): a body left unread corrupts the next
            # request on this keep-alive connection - including
            # an UNAUTHENTICATED write's body, which is why the
            # drain runs BEFORE the auth check (W-11 find: an
            # anon PUT left its body in the stream and the next
            # request parsed as garbage). Multipart roads read
            # their own body via _multipart().
            if not (path.endswith("/imports") or path.endswith("/import") or "/avatar" in path
                    or path.endswith("/assets") or path.endswith("/rag/files")
                    or path.endswith("/vision/attachments")):
                self._json_body()
            user = self._require_user_api()
            if user is None:
                return
            if _gate_denied(app, user, path):
                return self._json(404, {"error": "not found"})
            try:
                # ---- Workstream V: whole-chat delete ----
                match = re.fullmatch(r"/webface/chats/([^/]+)", path)
                if match and method == "DELETE":
                    gone = app.engine.request(
                        "DELETE", f"/api/v1/chats/{match.group(1)}")
                    app.store.delete_chat_owner(match.group(1))
                    return self._json(200, gone if isinstance(gone, dict)
                                      else {"deleted": True})
                # ---- W-03 chat actions ----
                match = re.fullmatch(
                    r"/webface/chats/([^/]+)/messages/([^/]+)", path)
                if match and method == "PATCH":
                    body = self._json_body()
                    content = str(body.get("content") or "").strip()
                    if not content:
                        return self._json(422, {
                            "error": "a message cannot be emptied by editing"})
                    return self._json(200, app.engine.request(
                        "PATCH", f"/api/v1/chats/{match.group(1)}/messages"
                        f"/{match.group(2)}", json_body={"content": content}))
                if match and method == "DELETE":
                    return self._json(200, app.engine.request(
                        "DELETE", f"/api/v1/chats/{match.group(1)}/messages"
                        f"/{match.group(2)}"))
                match = re.fullmatch(
                    r"/webface/chats/([^/]+)/messages/([^/]+)/swipes", path)
                if match and method == "POST":
                    body = self._json_body()
                    content = str(body.get("content") or "").strip()
                    if not content:
                        return self._json(422, {
                            "error": "a swipe alternate cannot be empty"})
                    return self._json(200, app.engine.request(
                        "POST", f"/api/v1/chats/{match.group(1)}/messages"
                        f"/{match.group(2)}/swipes",
                        json_body={"content": content}))
                match = re.fullmatch(
                    r"/webface/chats/([^/]+)/messages/([^/]+)/swipes/select",
                    path)
                if match and method == "POST":
                    body = self._json_body()
                    payload = {}
                    if body.get("action"):
                        payload["action"] = str(body["action"])
                    if body.get("index") is not None:
                        payload["index"] = int(body["index"])
                    return self._json(200, app.engine.request(
                        "POST", f"/api/v1/chats/{match.group(1)}/messages"
                        f"/{match.group(2)}/swipes/select", json_body=payload))
                match = re.fullmatch(
                    r"/webface/chats/([^/]+)/messages/([^/]+)/swipes/(\d+)",
                    path)
                if match and method == "DELETE":
                    return self._json(200, app.engine.request(
                        "DELETE", f"/api/v1/chats/{match.group(1)}/messages"
                        f"/{match.group(2)}/swipes/{match.group(3)}"))
                match = re.fullmatch(
                    r"/webface/chats/([^/]+)/messages/([^/]+)/pin", path)
                if match and method in ("POST", "DELETE"):
                    return self._json(200, w03.set_pinned(
                        app.engine, match.group(1), match.group(2),
                        pinned=(method == "POST")))
                match = re.fullmatch(r"/webface/chats/([^/]+)/branches", path)
                if match and method == "POST":
                    body = self._json_body()
                    payload = {}
                    if body.get("message_id"):
                        payload["message_id"] = str(body["message_id"])
                    if body.get("name"):
                        payload["name"] = str(body["name"])
                    branched = app.engine.request(
                        "POST", f"/api/v1/chats/{match.group(1)}/branches",
                        json_body=payload)
                    if isinstance(branched, dict) and branched.get("id"):
                        app.store.claim_chat(
                            user["id"], str(branched["id"]))
                    return self._json(200, branched)
                match = re.fullmatch(
                    r"/webface/chats/([^/]+)/authors-note", path)
                if match and method == "POST":
                    return self._json(200, w03.save_authors_note(
                        app.engine, match.group(1), self._json_body()))
                match = re.fullmatch(r"/webface/chats/([^/]+)/continue", path)
                if match and method == "POST":
                    blocked = stub_guard.blocked_chat_payload(
                        app.engine, match.group(1))
                    if blocked is not None:
                        return self._json(409, {
                            "error": blocked["words"], "no_mind": blocked})
                    body = self._json_body()
                    payload = {"mode": str(body.get("mode") or "auto")}
                    if body.get("instruction"):
                        payload["instruction"] = str(body["instruction"])
                    return self._json(200, app.engine.request(
                        "POST", f"/api/v1/chats/{match.group(1)}/continue",
                        json_body=payload))
                match = re.fullmatch(
                    r"/webface/chats/([^/]+)/impersonate", path)
                if match and method == "POST":
                    blocked = stub_guard.blocked_chat_payload(
                        app.engine, match.group(1))
                    if blocked is not None:
                        return self._json(409, {
                            "error": blocked["words"], "no_mind": blocked})
                    body = self._json_body()
                    payload = {}
                    if body.get("instruction"):
                        payload["instruction"] = str(body["instruction"])
                    return self._json(200, app.engine.request(
                        "POST", f"/api/v1/chats/{match.group(1)}/impersonate",
                        json_body=payload))
                match = re.fullmatch(
                    r"/webface/chats/([^/]+)/impersonate/(accept|discard)", path)
                if match and method == "POST":
                    body = self._json_body()
                    payload = {}
                    if match.group(2) == "accept":
                        content = str(body.get("content") or "").strip()
                        if not content:
                            return self._json(422, {
                                "error": "an accepted impersonation "
                                         "cannot be empty"})
                        payload["content"] = content
                    if body.get("draft_id"):
                        payload["draft_id"] = str(body["draft_id"])
                    return self._json(200, app.engine.request(
                        "POST", f"/api/v1/chats/{match.group(1)}/impersonate"
                        f"/{match.group(2)}", json_body=payload))
                match = re.fullmatch(
                    r"/webface/chats/([^/]+)/checkpoints", path)
                if match and method == "POST":
                    body = self._json_body()
                    payload = {}
                    if body.get("name"):
                        payload["name"] = str(body["name"])
                    return self._json(200, app.engine.request(
                        "POST", f"/api/v1/chats/{match.group(1)}/checkpoints",
                        json_body=payload))
                match = re.fullmatch(
                    r"/webface/chats/([^/]+)/checkpoints/([^/]+)/restore", path)
                if match and method == "POST":
                    body = self._json_body()
                    payload = {}
                    if body.get("name"):
                        payload["name"] = str(body["name"])
                    return self._json(200, app.engine.request(
                        "POST", f"/api/v1/chats/{match.group(1)}/checkpoints"
                        f"/{match.group(2)}/restore", json_body=payload))
                match = re.fullmatch(
                    r"/webface/chats/([^/]+)/checkpoints/([^/]+)", path)
                if match and method == "DELETE":
                    return self._json(200, app.engine.request(
                        "DELETE", f"/api/v1/chats/{match.group(1)}/checkpoints"
                        f"/{match.group(2)}"))
                match = re.fullmatch(r"/webface/chats/([^/]+)/undo", path)
                if match and method == "POST":
                    return self._json(200, app.engine.request(
                        "POST", f"/api/v1/chats/{match.group(1)}/undo",
                        json_body={}))
                # ---- W-03 groups ----
                if method == "POST" and path == "/webface/groups":
                    body = self._json_body()
                    name = str(body.get("name") or "").strip()
                    members = body.get("member_character_ids")
                    members = ([str(m) for m in members]
                               if isinstance(members, list) else [])
                    if not name:
                        return self._json(422, {"error": "the room needs a name"})
                    if not members:
                        return self._json(422, {
                            "error": "tick at least one character for the roster"})
                    if any(not _owns(app, user, "character", m) for m in members):
                        return self._json(404, {"error": "not found"})
                    group = app.engine.request(
                        "POST", "/api/v1/groups", json_body={
                            "name": name, "member_character_ids": members})
                    if isinstance(group, dict) and group.get("id"):
                        app.store.claim_group(user["id"], str(group["id"]))
                        if group.get("chat_id"):
                            app.store.claim_chat(
                                user["id"], str(group["chat_id"]))
                    return self._json(200, group)
                match = re.fullmatch(r"/webface/groups/([^/]+)", path)
                if match and method == "PATCH":
                    body = self._json_body()
                    payload = {}
                    for key in ("name", "speaker_policy", "speaker_config"):
                        if key in body:
                            payload[key] = body[key]
                    return self._json(200, app.engine.request(
                        "PATCH", f"/api/v1/groups/{match.group(1)}",
                        json_body=payload))
                if match and method == "DELETE":
                    return self._json(200, app.engine.request(
                        "DELETE", f"/api/v1/groups/{match.group(1)}"))
                match = re.fullmatch(
                    r"/webface/groups/([^/]+)/messages", path)
                if match and method == "POST":
                    body = self._json_body()
                    content = str(body.get("content") or "").strip()
                    if not content:
                        return self._json(422, {"error": "write something first"})
                    return self._json(200, app.engine.request(
                        "POST", f"/api/v1/groups/{match.group(1)}/messages",
                        json_body={"speaker": "user", "content": content}))
                match = re.fullmatch(
                    r"/webface/groups/([^/]+)/members", path)
                if match and method == "POST":
                    body = self._json_body()
                    return self._json(200, app.engine.request(
                        "POST", f"/api/v1/groups/{match.group(1)}/members",
                        json_body={"character_id": str(
                            body.get("character_id") or "")}))
                match = re.fullmatch(
                    r"/webface/groups/([^/]+)/members/([^/]+)", path)
                if match and method == "PATCH":
                    body = self._json_body()
                    payload = {}
                    if body.get("talkativeness") is not None:
                        payload["talkativeness"] = float(body["talkativeness"])
                    if body.get("muted") is not None:
                        payload["muted"] = bool(body["muted"])
                    return self._json(200, app.engine.request(
                        "PATCH", f"/api/v1/groups/{match.group(1)}/members"
                        f"/{match.group(2)}", json_body=payload))
                if match and method == "DELETE":
                    return self._json(200, app.engine.request(
                        "DELETE", f"/api/v1/groups/{match.group(1)}/members"
                        f"/{match.group(2)}"))
                match = re.fullmatch(
                    r"/webface/groups/([^/]+)/members/([^/]+)/override", path)
                if match and method == "PATCH":
                    return self._json(200, app.engine.request(
                        "PATCH", f"/api/v1/groups/{match.group(1)}/members"
                        f"/{match.group(2)}/override",
                        json_body=self._json_body()))
                match = re.fullmatch(
                    r"/webface/groups/([^/]+)/members/([^/]+)/(leave|return)",
                    path)
                if match and method == "POST":
                    payload = {} if match.group(3) == "return" else None
                    result = app.engine.request(
                        "POST", f"/api/v1/groups/{match.group(1)}/members"
                        f"/{match.group(2)}/{match.group(3)}",
                        json_body=payload)
                    if match.group(3) == "return":
                        # The engine's return road IS the digest
                        # delivery (the standalone preview only
                        # answers while the member is away).
                        digest = result if isinstance(result, dict) else {}
                        return self._json(200, {
                            "digest": digest,
                            "words": w03.digest_words(digest)})
                    return self._json(200, result)
                match = re.fullmatch(
                    r"/webface/groups/([^/]+)/deepening", path)
                if match and method == "PUT":
                    gid = match.group(1)
                    stored = app.engine.request(
                        "GET", f"/api/v1/groups/{gid}/deepening")
                    stored = stored if isinstance(stored, dict) else {}
                    body = self._json_body()
                    document = w03.compose_deepening(
                        stored,
                        generation_mode=str(body.get("generation_mode") or "swap"),
                        allow_self_responses=bool(body.get("allow_self_responses")),
                        auto_enabled=bool(body.get("auto_enabled")),
                        auto_max_turns=int(body.get("auto_max_turns", 3)),
                        join_prefix=str(body.get("join_prefix") or ""),
                        join_suffix=str(body.get("join_suffix") or ""),
                        scenario_override=str(body.get("scenario_override") or ""))
                    saved = app.engine.request(
                        "PUT", f"/api/v1/groups/{gid}/deepening",
                        json_body=document)
                    return self._json(200, {
                        "deepening": saved,
                        "group": app.engine.request(
                            "GET", f"/api/v1/groups/{gid}")})
                match = re.fullmatch(r"/webface/groups/([^/]+)/(next|run)", path)
                if match and method == "POST":
                    body = self._json_body()
                    if body.get("generate"):
                        blocked = stub_guard.blocked_room_payload(
                            app.engine, match.group(1))
                        if blocked is not None:
                            return self._json(409, {
                                "error": blocked["words"],
                                "no_mind": blocked})
                    if match.group(2) == "next":
                        payload = {"generate": bool(body.get("generate"))}
                        if body.get("user_text"):
                            payload["user_text"] = str(body["user_text"])
                        if body.get("manual_speaker_id"):
                            payload["manual_speaker_id"] = str(
                                body["manual_speaker_id"])
                        result = app.engine.request(
                            "POST", f"/api/v1/groups/{match.group(1)}/next",
                            json_body=payload)
                        result = result if isinstance(result, dict) else {}
                        return self._json(200, {
                            "result": result, "words": w03.turn_words(result)})
                    payload = {"turns": int(body.get("turns", 1)),
                               "generate": bool(body.get("generate"))}
                    result = app.engine.request(
                        "POST", f"/api/v1/groups/{match.group(1)}/run",
                        json_body=payload)
                    result = result if isinstance(result, dict) else {}
                    return self._json(200, {
                        "result": result, "words": w03.run_words(result)})
                # ---- W-04 connections ----
                if method == "POST" and path == "/webface/profiles":
                    return self._json(200, w04.save_profile(app.engine, None, self._json_body()))
                match = re.fullmatch(r"/webface/profiles/([^/]+)", path)
                if match and method == "PATCH":
                    return self._json(200,
                        w04.save_profile(app.engine, match.group(1), self._json_body()))
                if match and method == "DELETE":
                    return self._json(200,
                        app.engine.request("DELETE", f"/api/v1/backend-profiles/{match.group(1)}"))
                match = re.fullmatch(r"/webface/chats/([^/]+)/backend-profile", path)
                if match and method == "POST":
                    body = self._json_body()
                    pid = body.get("profile_id")
                    return self._json(200,
                        app.engine.request("POST",
                            f"/api/v1/chats/{match.group(1)}/backend-profile",
                                json_body={"profile_id": str(pid) if pid else None}))
                if method == "POST" and path == "/webface/default-profile":
                    # W-12: name (or clear) the house default profile.
                    body = self._json_body()
                    pid = body.get("profile_id")
                    if pid:
                        return self._json(200,
                            app.engine.request("PUT",
                                "/api/v1/backend-profiles/default",
                                json_body={"profile_id": str(pid)}))
                    return self._json(200,
                        app.engine.request("DELETE",
                            "/api/v1/backend-profiles/default"))
                # ---- Workstream U persona profiles ----
                if method == "POST" and path == "/webface/persona-profiles":
                    body = self._json_body()
                    name = str(body.get("name") or "").strip()
                    if not name:
                        return self._json(422, {"error": "the persona needs a name"})
                    desc = str(body.get("description") or "")
                    mask = w02.create_character(app.engine, {
                        "name": name, "description": desc,
                        "personality": desc})
                    if isinstance(mask, dict) and mask.get("id"):
                        app.store.claim_character(user["id"], str(mask["id"]))
                    persona = app.store.create_persona(
                        user["id"], name, desc, str(mask.get("id") or ""))
                    return self._json(201, persona)
                if method == "PUT" and path == "/webface/persona-profiles/default":
                    body = self._json_body()
                    pid = body.get("persona_id")
                    if pid and app.store.get_persona(user["id"], str(pid)) is None:
                        return self._json(404, {"error": "not found"})
                    app.store.set_default_persona_id(
                        user["id"], str(pid) if pid else None)
                    return self._json(200, {
                        "default_persona_id":
                            app.store.get_default_persona_id(user["id"])})
                match = re.fullmatch(r"/webface/persona-profiles/([^/]+)", path)
                if match and method == "PATCH":
                    body = self._json_body()
                    persona = app.store.get_persona(user["id"], match.group(1))
                    if persona is None:
                        return self._json(404, {"error": "not found"})
                    name = str(body.get("name") or persona["name"]).strip()
                    desc = str(body.get("description")
                               if body.get("description") is not None
                               else persona["description"])
                    updated = app.store.update_persona(
                        user["id"], match.group(1), name, desc)
                    try:
                        w02.save_character(app.engine, persona["character_id"],
                                           {"name": name, "description": desc,
                                            "personality": desc})
                    except EngineError:
                        pass
                    return self._json(200, updated)
                if match and method == "DELETE":
                    gone = app.store.delete_persona(user["id"], match.group(1))
                    if not gone:
                        return self._json(404, {"error": "not found"})
                    if app.store.get_default_persona_id(user["id"]) == match.group(1):
                        app.store.set_default_persona_id(user["id"], None)
                    return self._json(200, {"deleted": True})
                match = re.fullmatch(
                    r"/webface/chats/([^/]+)/persona-profile", path)
                if match and method == "POST":
                    body = self._json_body()
                    pid = body.get("persona_id")
                    if not pid:
                        return self._json(200, w05.set_persona(
                            app.engine, match.group(1), None))
                    persona = app.store.get_persona(user["id"], str(pid))
                    if persona is None:
                        return self._json(404, {"error": "not found"})
                    return self._json(200, w05.set_persona(
                        app.engine, match.group(1), persona["character_id"]))
                # ---- W-05 personas ----
                if method == "PUT" and path == "/webface/persona/user-name":
                    body = self._json_body()
                    return self._json(200, w05.set_user_name(
                        app.engine, str(body.get("user_name") or ""),
                        clear=bool(body.get("clear"))))
                match = re.fullmatch(
                    r"/webface/chats/([^/]+)/persona", path)
                if match and method == "POST":
                    body = self._json_body()
                    return self._json(200, w05.set_persona(
                        app.engine, match.group(1),
                        body.get("character_id")))
                # ---- RAG-04 RAG panel writes (session-only roads:
                # _require_user_api above has already answered 401
                # for anything that is not a signed-in session - a
                # W-10 agent token is not a session and opens no
                # road here; the agent RAG door is RAG-08) ----
                match = re.fullmatch(
                    r"/webface/characters/([^/]+)/rag/documents", path)
                if match and method == "POST":
                    return self._json(201, w06.rag_ingest(
                        app.engine, match.group(1), self._json_body()))
                match = re.fullmatch(
                    r"/webface/characters/([^/]+)/rag/files", path)
                if match and method == "POST":
                    _fields, files = self._multipart()
                    if not files:
                        return self._json(422, {"error": "pick at least one file"})
                    results = [w06.rag_ingest_file(
                        app.engine, match.group(1), name, data)
                        for _f, name, data in files]
                    return self._json(200, {"results": results})
                match = re.fullmatch(
                    r"/webface/characters/([^/]+)/rag/documents/([^/]+)", path)
                if match and method == "DELETE":
                    return self._json(200, w06.rag_delete(
                        app.engine, match.group(1), match.group(2)))
                # ---- W-06 scenarios ----
                if method == "POST" and path == "/webface/scenarios":
                    return self._json(200, w06.save_scenario(
                        app.engine, None, self._json_body()))
                if method == "POST" and path == "/webface/scenarios/import-check":
                    body = self._json_body()
                    return self._json(200, w06.check_import(
                        app.engine, body.get("document")))
                if method == "POST" and path == "/webface/scenarios/export":
                    body = self._json_body()
                    return self._json(200, w06.export_document(
                        app.engine, body.get("definition") or {},
                        str(body.get("format") or "native")))
                match = re.fullmatch(r"/webface/scenarios/([^/]+)", path)
                if match and method == "PUT":
                    return self._json(200, w06.save_scenario(
                        app.engine, match.group(1), self._json_body()))
                if match and method == "DELETE":
                    return self._json(200, w06.delete_scenario(
                        app.engine, match.group(1)))
                match = re.fullmatch(
                    r"/webface/scenarios/([^/]+)/duplicate", path)
                if match and method == "POST":
                    return self._json(200, w06.duplicate_scenario(
                        app.engine, match.group(1)))
                match = re.fullmatch(
                    r"/webface/scenarios/([^/]+)/favourite", path)
                if match and method == "PUT":
                    body = self._json_body()
                    return self._json(200, w06.set_favourite(
                        app.engine, match.group(1),
                        bool(body.get("is_favourite"))))
                match = re.fullmatch(r"/webface/scenarios/([^/]+)/tags", path)
                if match and method == "PUT":
                    body = self._json_body()
                    tags = body.get("tags")
                    return self._json(200, w06.set_tags(
                        app.engine, match.group(1), tags or []))
                match = re.fullmatch(r"/webface/scenarios/([^/]+)/apply", path)
                if match and method == "POST":
                    body = self._json_body()
                    return self._json(200, w06.apply_scenario(
                        app.engine, match.group(1),
                        str(body.get("character_id") or "")))
                match = re.fullmatch(
                    r"/webface/scenarios/bindings/([^/]+)", path)
                if match and method == "DELETE":
                    return self._json(200, w06.unbind_scenario(
                        app.engine, match.group(1)))
                # ---- W-08 voice ----
                if method == "PUT" and path == "/webface/voice/roles":
                    body = self._json_body()
                    return self._json(200, w08.set_role(
                        app.engine, str(body.get("role") or ""),
                        str(body.get("device_id") or "")))
                match = re.fullmatch(
                    r"/webface/voice/backends/([^/]+)/([^/]+)/install", path)
                if match and method == "POST":
                    return self._json(200, w08.install_backend(
                        app.engine, match.group(1), match.group(2)))
                if method == "PUT" and path == "/webface/voice/defaults":
                    return self._json(200, w08.set_defaults(
                        app.engine, self._json_body()))
                if method == "POST" and path == "/webface/voice/service-voices":
                    fields, files = self._multipart()
                    if not files:
                        return self._json(422, {
                            "error": "pick a reference audio file"})
                    _f, _name, data = files[0]
                    return self._json(201, w08.register_service_voice(
                        app.engine, fields.get("name", ""),
                        fields.get("transcript", ""), data))
                match = re.fullmatch(
                    r"/webface/characters/([^/]+)/voice", path)
                if match and method == "PUT":
                    body = self._json_body()
                    return self._json(200, w08.set_character_voice(
                        app.engine, match.group(1),
                        str(body.get("voice_id") or "")))
                match = re.fullmatch(
                    r"/webface/characters/([^/]+)/audition", path)
                if match and method == "POST":
                    body = self._json_body()
                    return self._json(200, w08.character_audition(
                        app.engine, match.group(1),
                        str(body.get("text") or "")))
                if method == "POST" and path == "/webface/voice/sessions":
                    body = self._json_body()
                    return self._json(200, w08.start_session(
                        app.engine, str(body.get("chat_id") or ""),
                        bool(body.get("auto_project"))))
                match = re.fullmatch(
                    r"/webface/voice/sessions/([^/]+)/stop", path)
                if match and method == "POST":
                    body = self._json_body()
                    return self._json(200, w08.stop_session(
                        app.engine, match.group(1),
                        str(body.get("note") or "")))
                match = re.fullmatch(
                    r"/webface/voice/sessions/([^/]+)/turns", path)
                if match and method == "POST":
                    return self._json(200, w08.record_turn(
                        app.engine, match.group(1), self._json_body()))
                match = re.fullmatch(
                    r"/webface/voice/sessions/([^/]+)/project", path)
                if match and method == "POST":
                    return self._json(200, w08.project_session(
                        app.engine, match.group(1)))
                match = re.fullmatch(
                    r"/webface/voice/sessions/([^/]+)/live/start", path)
                if match and method == "POST":
                    return self._json(200, w08.live_start(
                        app.engine, match.group(1)))
                match = re.fullmatch(
                    r"/webface/voice/sessions/([^/]+)/live/speak", path)
                if match and method == "POST":
                    body = self._json_body()
                    return self._json(200, w08.live_speak(
                        app.engine, match.group(1),
                        str(body.get("text") or "")))
                match = re.fullmatch(
                    r"/webface/voice/sessions/([^/]+)/live/interrupt", path)
                if match and method == "POST":
                    return self._json(200, w08.live_interrupt(
                        app.engine, match.group(1)))
                match = re.fullmatch(
                    r"/webface/voice/sessions/([^/]+)/live/stop", path)
                if match and method == "POST":
                    return self._json(200, w08.live_stop(
                        app.engine, match.group(1)))
                if method == "POST" and path == "/webface/voice/transcribe":
                    return self._json(422, w08.transcribe_attempt(
                        self._json_body()))
                # ---- W-08 vision ----
                if method == "POST" and path == "/webface/vision/attachments":
                    fields, files = self._multipart()
                    if not files:
                        return self._json(422, {
                            "error": "pick a picture file"})
                    _f, name, data = files[0]
                    return self._json(200, w08.attach_image(
                        app.engine, fields.get("chat_id", ""), name, data,
                        message_id=fields.get("message_id") or None,
                        describe=fields.get("describe") == "true",
                        question=fields.get("question", "")))
                match = re.fullmatch(
                    r"/webface/vision/attachments/([^/]+)", path)
                if match and method == "DELETE":
                    return self._json(200, w08.delete_attachment(
                        app.engine, match.group(1)))
                if method == "POST" and path == "/webface/vision/describe":
                    return self._json(200, w08.describe(
                        app.engine, self._json_body()))
                match = re.fullmatch(
                    r"/webface/vision/descriptions/([^/]+)", path)
                if match and method == "DELETE":
                    return self._json(200, w08.delete_description(
                        app.engine, match.group(1)))
                if method == "POST" and path == "/webface/vision/watch-folders":
                    return self._json(200, w08.create_watch_folder(
                        app.engine, self._json_body()))
                match = re.fullmatch(
                    r"/webface/vision/watch-folders/([^/]+)/scan", path)
                if match and method == "POST":
                    return self._json(200, w08.scan_watch_folder(
                        app.engine, match.group(1), self._json_body()))
                match = re.fullmatch(
                    r"/webface/vision/watch-folders/([^/]+)", path)
                if match and method == "PATCH":
                    return self._json(200, w08.update_watch_folder(
                        app.engine, match.group(1), self._json_body()))
                if match and method == "DELETE":
                    return self._json(200, w08.delete_watch_folder(
                        app.engine, match.group(1)))
                # ---- W-07 inspector trace + tools ----
                match = re.fullmatch(r"/webface/inspector/chats/([^/]+)/trace", path)
                if match and method == "POST":
                    return self._json(200, w07.inspector_trace(
                        app.engine, match.group(1)))
                if method == "POST" and path == "/webface/tools/macros/expand":
                    return self._json(200, w07.expand_macros(
                        app.engine, self._json_body()))
                if method == "POST" and path == "/webface/tools/resolve":
                    return self._json(200, w07.resolve_variables(
                        app.engine, self._json_body()))
                if method == "POST" and path == "/webface/tools/compose":
                    return self._json(200, w07.compose_preview(
                        app.engine, self._json_body()))
                # ---- W-09 writes ----
                if method == "POST" and path == "/webface/backups":
                    body = self._json_body()
                    return self._json(200, w09.create_backup(
                        app.engine, bool(body.get("full"))))
                if method == "POST" and path == "/webface/backups/stage":
                    body = self._json_body()
                    return self._json(200, w09.stage_backup(
                        app.engine, str(body.get("name") or ""),
                        bool(body.get("full"))))
                if method == "POST" and path == "/webface/backups/import":
                    body = self._json_body()
                    return self._json(200, w09.import_archive(
                        app.engine, str(body.get("path") or ""),
                        body.get("confirm") is True))
                if method == "POST" and path == "/webface/plugins/install/preview":
                    return self._json(200, w09.install_preview(
                        app.engine, self._json_body()))
                if method == "POST" and path == "/webface/plugins/install":
                    return self._json(200, w09.install_plugin(
                        app.engine, self._json_body()))
                match = re.fullmatch(
                    r"/webface/plugins/([^/]+)/update", path)
                if match and method == "POST":
                    return self._json(200, w09.update_plugin(
                        app.engine, match.group(1), self._json_body()))
                match = re.fullmatch(
                    r"/webface/plugins/([^/]+)/(enable|disable|acknowledge)", path)
                if match and method == "POST":
                    return self._json(200, w09.plugin_action(
                        app.engine, match.group(1), match.group(2)))
                match = re.fullmatch(
                    r"/webface/plugins/([^/]+)/uninstall", path)
                if match and method == "POST":
                    body = self._json_body()
                    return self._json(200, w09.uninstall_plugin(
                        app.engine, match.group(1),
                        body.get("confirm") is True))
                match = re.fullmatch(
                    r"/webface/plugins/([^/]+)/settings/delete", path)
                if match and method == "POST":
                    body = self._json_body()
                    return self._json(200, w09.delete_plugin_settings(
                        app.engine, match.group(1),
                        body.get("confirm") is True))
                match = re.fullmatch(
                    r"/webface/plugins/([^/]+)/settings", path)
                if match and method == "POST":
                    body = self._json_body()
                    return self._json(200, w09.save_plugin_settings(
                        app.engine, match.group(1), body.get("values")))
                if method == "POST" and path == "/webface/bridge/credentials":
                    return self._json(200, w09.create_credential(
                        app.engine, self._json_body()))
                match = re.fullmatch(
                    r"/webface/bridge/credentials/([^/]+)/revoke", path)
                if match and method == "POST":
                    body = self._json_body()
                    return self._json(200, w09.revoke_credential(
                        app.engine, match.group(1),
                        body.get("confirm") is True))
                # ---- W-11 drafts (session-only roads) ----
                if method in ("POST", "PUT") and path == "/webface/draft":
                    body = self._json_body()
                    ok, payload = w11.save_draft(
                        app.store, user["id"], body.get("key"),
                        body.get("text"))
                    return self._json(200 if ok else 422, payload)
                if method == "DELETE" and path == "/webface/draft":
                    body = self._json_body()
                    key = body.get("key")
                    if not key:
                        qs = parse_qs(urlparse(self.path).query)
                        key = (qs.get("key") or [None])[0]
                    return self._json(200, w11.retire_draft(
                        app.store, user["id"], key))
                if method in ("POST", "PUT") and path == "/webface/appearance":
                    prefs = w09.set_appearance(
                        app.store, user["id"], self._json_body())
                    return self._json(200, {
                        "appearance": prefs,
                        "words": w09.appearance_words(prefs)})
                if method == "POST" and path == "/webface/appearance/reset":
                    prefs = w09.reset_appearance(app.store, user["id"])
                    return self._json(200, {
                        "appearance": prefs,
                        "words": w09.appearance_words(prefs)})
                # ---- W-05 lorebooks ----
                if method == "POST" and path == "/webface/lorebooks":
                    return self._json(200, w05.save_book(
                        app.engine, None, self._json_body()))
                if method == "POST" and path == "/webface/lorebooks/import":
                    body = self._json_body()
                    return self._json(200, w05.import_book(
                        app.engine, body.get("document")))
                if method == "POST" and path == "/webface/lorebooks/import-pack":
                    body = self._json_body()
                    return self._json(200, w05.import_pack(
                        app.engine, body.get("document"),
                        str(body.get("on_conflict") or "create_new")))
                if method == "POST" and path == "/webface/lorebooks/pack/inspect":
                    body = self._json_body()
                    return self._json(200, w05.inspect_pack(
                        app.engine, body.get("document")))
                if method == "POST" and path == "/webface/lorebooks/upgrade/inspect":
                    body = self._json_body()
                    return self._json(200, w05.inspect_upgrade(
                        app.engine, body.get("document")))
                if method == "POST" and path == "/webface/lorebooks/upgrade":
                    body = self._json_body()
                    return self._json(200, w05.upgrade_book(
                        app.engine, body.get("document")))
                match = re.fullmatch(r"/webface/lorebooks/([^/]+)", path)
                if match and method == "PATCH":
                    return self._json(200, w05.save_book(
                        app.engine, match.group(1), self._json_body()))
                if match and method == "DELETE":
                    return self._json(200, w05.delete_book(
                        app.engine, match.group(1)))
                match = re.fullmatch(
                    r"/webface/lorebooks/([^/]+)/entries", path)
                if match and method == "POST":
                    return self._json(200, w05.save_entry(
                        app.engine, match.group(1), None,
                        self._json_body()))
                match = re.fullmatch(
                    r"/webface/lorebooks/([^/]+)/entries/([^/]+)", path)
                if match and method == "PATCH":
                    return self._json(200, w05.save_entry(
                        app.engine, match.group(1), match.group(2),
                        self._json_body()))
                if match and method == "DELETE":
                    return self._json(200, w05.delete_entry(
                        app.engine, match.group(1), match.group(2)))
                match = re.fullmatch(
                    r"/webface/lorebooks/([^/]+)/scope", path)
                if match and method == "PUT":
                    return self._json(200, w05.assign_scope(
                        app.engine, match.group(1), self._json_body()))
                if match and method == "DELETE":
                    query = parse_qs(urlparse(self.path).query)
                    kind = (query.get("scope_kind") or [""])[0]
                    owner = (query.get("owner_id") or [None])[0]
                    return self._json(200, w05.unassign_scope(
                        app.engine, match.group(1), kind, owner))
                match = re.fullmatch(
                    r"/webface/lorebooks/([^/]+)/preview", path)
                if match and method == "POST":
                    body = self._json_body()
                    msgs = body.get("messages")
                    msgs = msgs if isinstance(msgs, list) else []
                    return self._json(200, w05.preview_book(
                        app.engine, match.group(1), msgs))
                match = re.fullmatch(
                    r"/webface/chats/([^/]+)/lore-preview", path)
                if match and method == "POST":
                    body = self._json_body()
                    msgs = body.get("messages")
                    msgs = msgs if isinstance(msgs, list) else []
                    return self._json(200, w05.preview_chat(
                        app.engine, match.group(1), msgs))
                # ---- W-04 first-run ----
                if method == "POST" and path == "/webface/firstrun/connect":
                    body = self._json_body()
                    return self._json(200,
                        w04.connect_mind(app.engine, body,
                            draft_id=str(body.get("draft_id") or "")))
                if method == "POST" and path == "/webface/firstrun/prove":
                    body = self._json_body()
                    return self._json(200, w04.probe(app.engine, str(body.get("profile_id") or "")))
                if method == "POST" and path == "/webface/firstrun/meet":
                    body = self._json_body()
                    character = w04.meet_someone(app.engine, body)
                    if isinstance(character, dict) and character.get("id"):
                        app.store.claim_character(
                            user["id"], str(character["id"]))
                    greeted = w04.open_greeted_chat(app.engine, str(character.get("id") or ""),
                        profile_id=str(body.get("profile_id") or ""))
                    gchat = greeted.get("chat") if isinstance(greeted, dict) else None
                    if isinstance(gchat, dict) and gchat.get("id"):
                        app.store.claim_chat(user["id"], str(gchat["id"]))
                    return self._json(200, {"character": character, **greeted})
                if method == "POST" and path == "/webface/firstrun/import":
                    _fields, files = self._multipart()
                    if not files:
                        return self._json(422, {"error": "pick a card file"})
                    report = app.engine.request("POST", "/api/v1/library/imports",
                        files=[("files", (name, data)) for _f, name, data in files],
                            data={"dry_run": "false"})
                    return self._json(200,
                        import_report_words(report if isinstance(report, dict) else {}))
                if method == "PUT" and path == "/webface/user-name":
                    body = self._json_body()
                    return self._json(200,
                        w04.set_user_name(app.engine, str(body.get("user_name") or "")))
                if method == "POST" and path == "/webface/characters":
                    created = w02.create_character(
                        app.engine, self._json_body())
                    if isinstance(created, dict) and created.get("id"):
                        app.store.claim_character(
                            user["id"], str(created["id"]))
                    return self._json(200, created)
                if method == "POST" and path == "/webface/library/imports":
                    _fields, files = self._multipart()
                    if not files:
                        return self._json(422, {"error": "pick at least one card file"})
                    report = app.engine.request(
                        "POST", "/api/v1/library/imports",
                        files=[("files", (name, data))
                               for _f, name, data in files],
                        data={"dry_run": "false"})
                    return self._json(200, import_report_words(
                        report if isinstance(report, dict) else {}))
                match = re.fullmatch(
                    r"/webface/characters/([^/]+)", path)
                if match and method == "PATCH":
                    return self._json(200, w02.save_character(
                        app.engine, match.group(1), self._json_body()))
                match = re.fullmatch(
                    r"/webface/characters/([^/]+)/(duplicate|restore)", path)
                if match and method == "POST":
                    return self._json(200, app.engine.request(
                        "POST", f"/api/v1/characters/{match.group(1)}"
                        f"/{match.group(2)}", json_body={}))
                match = re.fullmatch(r"/webface/characters/([^/]+)", path)
                if match and method == "DELETE":
                    return self._json(200, app.engine.request(
                        "DELETE", f"/api/v1/characters/{match.group(1)}"))
                match = re.fullmatch(
                    r"/webface/characters/([^/]+)/versions/(\d+)/restore", path)
                if match and method == "POST":
                    return self._json(200, w02.restore_version(
                        app.engine, match.group(1), int(match.group(2))))
                match = re.fullmatch(
                    r"/webface/characters/([^/]+)/avatar", path)
                if match and method == "POST":
                    _fields, files = self._multipart()
                    if not files:
                        return self._json(422, {"error": "pick an avatar file"})
                    _f, name, data = files[0]
                    return self._json(200, app.engine.request(
                        "POST", f"/api/v1/characters/{match.group(1)}/avatar",
                        files=[("file", (name, data))]))
                match = re.fullmatch(
                    r"/webface/characters/([^/]+)/assets", path)
                if match and method == "POST":
                    fields, files = self._multipart()
                    if not files:
                        return self._json(422, {"error": "pick an asset file"})
                    _f, name, data = files[0]
                    return self._json(200, app.engine.request(
                        "POST", f"/api/v1/characters/{match.group(1)}/assets",
                        files=[("file", (name, data))],
                        data={"kind": fields.get("kind", "embedded"),
                              "name": fields.get("name", name)}))
                match = re.fullmatch(
                    r"/webface/characters/([^/]+)/binding", path)
                if match and method in ("PUT", "PATCH", "DELETE"):
                    road = f"/api/v1/characters/{match.group(1)}/lorebook-binding"
                    if method == "DELETE":
                        return self._json(200, app.engine.request("DELETE", road))
                    return self._json(200, app.engine.request(
                        method, road, json_body=self._json_body()))
                match = re.fullmatch(
                    r"/webface/library/cards/([^/]+)/(tags|favourite)", path)
                if match and method == "PUT":
                    return self._json(200, app.engine.request(
                        "PUT", f"/api/v1/library/cards/{match.group(1)}"
                        f"/{match.group(2)}", json_body=self._json_body()))
            except EngineError as exc:
                return self._json(exc.status, {"error": exc.message})
            return self._json(404, {"error": "no such road"})

        def do_PUT(self):  # noqa: N802 - stdlib name
            self._json_cache = None
            return self._api_write("PUT")

        def do_PATCH(self):  # noqa: N802 - stdlib name
            self._json_cache = None
            return self._api_write("PATCH")

        def do_DELETE(self):  # noqa: N802 - stdlib name
            self._json_cache = None
            return self._api_write("DELETE")


        # -- POST -------------------------------------------------------------

        def do_POST(self):  # noqa: N802 - stdlib name
            self._json_cache = None
            path = urlparse(self.path).path
            if path.startswith("/agent/v1/"):
                return self._agent_post(path)
            if path == "/register":
                return self._register()
            if path == "/login":
                return self._login()
            if path == "/recover":
                return self._recover()
            if path == "/account/password":
                return self._change_password()
            if path == "/account/recovery-codes":
                return self._gen_recovery_codes()
            if path == "/account/sign-out-everywhere":
                return self._sign_out_everywhere()
            if path == "/account/agent-tokens":
                return self._create_agent_token()
            match = re.fullmatch(
                r"/account/agent-tokens/([0-9]+)/revoke", path)
            if match:
                return self._revoke_agent_token(int(match.group(1)))
            if path == "/logout":
                token = self._session_token()
                if token:
                    app.store.delete_session(token)
                return self._redirect("/", set_cookie=self._clear_cookie())
            if path == "/webface/chats":
                return self._create_chat()
            match = re.fullmatch(r"/webface/chats/([^/]+)/send", path)
            if match:
                return self._send_turn(match.group(1))
            match = re.fullmatch(r"/webface/chats/([^/]+)/regenerate", path)
            if match:
                return self._regenerate(match.group(1))
            match = re.fullmatch(r"/webface/chats/([^/]+)/cancel", path)
            if match:
                return self._cancel(match.group(1))
            if path.startswith("/webface/"):
                return self._api_write("POST")
            return self._json(404, {"error": "no such road"})

        # -- W-10 account hardening ----------------------------------

        def _account_page(self, user, **kw):
            row = app.store.session_row(self._session_token() or "")
            expires = _fmt_ts(row["expires"]) if row else "unknown"
            return self._html(200, templates.account_page(
                user, expires,
                data=w10.account_data(app.store, user), **kw))

        def _change_password(self):
            form = self._form()
            user = self._require_user_page()
            if user is None:
                return
            ok, words = w10.change_password(
                app.store, user, form.get("current_password") or "",
                form.get("new_password") or "")
            if ok:
                return self._redirect("/", set_cookie=self._clear_cookie())
            return self._account_page(user, flash=words, flash_err=True)

        def _gen_recovery_codes(self):
            self._form()
            user = self._require_user_page()
            if user is None:
                return
            codes = w10.generate_recovery_codes(app.store, user["id"])
            return self._account_page(user, codes_once=codes)

        def _sign_out_everywhere(self):
            self._form()
            user = self._require_user_page()
            if user is None:
                return
            app.store.close_all_sessions(user["id"])
            return self._redirect("/", set_cookie=self._clear_cookie())

        def _create_agent_token(self):
            form = self._form()
            user = self._require_user_page()
            if user is None:
                return
            view, result = w10.create_agent_token(
                app.store, user["id"], form.get("name") or "")
            if view is None:
                return self._account_page(user, flash=result, flash_err=True)
            return self._account_page(user, token_once=result)

        def _revoke_agent_token(self, token_id):
            self._form()
            user = self._require_user_page()
            if user is None:
                return
            app.store.revoke_agent_token(user["id"], token_id)
            return self._redirect("/account")

        def _recover(self):
            form = self._form()
            ok, words = w10.recover_account(
                app.store, form.get("username") or "",
                form.get("code") or "", form.get("new_password") or "")
            if ok:
                return self._html(200, templates.login_page(note=words))
            return self._html(200, templates.recover_page(words))

        # -- W-10 agent door ------------------------------------------

        def _agent_auth(self):
            """(token view, user) for a live agent Bearer token,
            else None (the caller answers 401). An agent token is
            NOT a session and opens no account road."""
            header = self.headers.get("Authorization") or ""
            if not header.startswith("Bearer "):
                return None
            return app.store.agent_for_token(header[len("Bearer "):].strip())

        def _agent_get(self, path):
            auth = self._agent_auth()
            if auth is None:
                return self._json(401, {"error": "agent token missing, invalid, or revoked"})
            view, user = auth
            try:
                if path == "/agent/v1/whoami":
                    return self._json(200, {
                        "agent": view["name"], "token_id": view["id"],
                        "account": user["username"],
                        "scope": "characters: talk to characters only; "
                                 "this token does not administer the account"})
                if path == "/agent/v1/characters":
                    return self._json(200, app.engine.list_characters())
                if path == "/agent/v1/chats":
                    return self._json(200, app.engine.list_chats())
                match = re.fullmatch(r"/agent/v1/chats/([^/]+)/messages", path)
                if match:
                    return self._json(200, app.engine.list_messages(match.group(1)))
            except EngineError as exc:
                return self._json(exc.status, {"error": exc.message})
            return self._json(404, {"error": "no such agent road"})

        def _agent_post(self, path):
            auth = self._agent_auth()
            if auth is None:
                return self._json(401, {"error": "agent token missing, invalid, or revoked"})
            view, user = auth
            body = self._json_body()
            try:
                if path == "/agent/v1/chats":
                    character_id = str(body.get("character_id") or "").strip()
                    if not character_id:
                        return self._json(422, {"error": "a chat is always bound to a character"})
                    chat = app.engine.create_chat(
                        character_id=character_id,
                        title=str(body.get("title") or ""))
                    return self._json(200, chat)
                match = re.fullmatch(r"/agent/v1/chats/([^/]+)/send", path)
                if match:
                    payload = w10.agent_send(
                        app.engine, match.group(1),
                        str(body.get("content") or ""))
                    return self._json(200, payload)
            except EngineError as exc:
                return self._json(exc.status, {"error": exc.message})
            return self._json(404, {"error": "no such agent road"})

        def _register(self):
            form = self._form()
            username = (form.get("username") or "").strip()
            password = form.get("password") or ""
            if not _USERNAME_RE.match(username):
                return self._html(200, templates.register_page(
                    "Usernames are 3–32 letters, digits, '.', '_' or '-'."))
            if len(password) < 8:
                return self._html(200, templates.register_page(
                    "Passwords need at least 8 characters."))
            user = app.store.create_user(username, hash_password(password))
            if user is None:
                return self._html(200, templates.register_page(
                    "That username is taken."))
            token = app.store.create_session(user["id"])
            return self._redirect("/chat", set_cookie=self._session_cookie(token))

        def _login(self):
            form = self._form()
            username = (form.get("username") or "").strip()
            password = form.get("password") or ""
            user = app.store.get_user_by_name(username)
            if user is None or not verify_password(password, user["pass_hash"]):
                return self._html(200, templates.login_page(
                    "Username or password did not match."))
            token = app.store.create_session(user["id"])
            return self._redirect("/chat", set_cookie=self._session_cookie(token))

        def _create_chat(self):
            user = self._require_user_api()
            if user is None:
                return
            body = self._json_body()
            character_id = str(body.get("character_id") or "").strip()
            if not character_id:
                return self._json(
                    422, {"error": "a chat is always bound to a character"})
            if not _owns(app, user, "character", character_id):
                return self._json(404, {"error": "not found"})
            try:
                chat = app.engine.create_chat(
                    character_id=character_id,
                    title=str(body.get("title") or ""))
            except EngineError as exc:
                return self._json(exc.status, {"error": exc.message})
            # W-12: a new chat starts pinned to the house default
            # when one is named, so it opens with a mind already
            # chosen. A failed pin never fails the creation — the
            # engine's default fallback still answers the chat, and
            # the mind line says which road it took.
            if isinstance(chat, dict) and chat.get("id"):
                try:
                    default = stub_guard.get_default_profile(app.engine)
                except EngineError:
                    default = None
                if default and not chat.get("backend_profile_id"):
                    try:
                        pinned = app.engine.request(
                            "POST",
                            f"/api/v1/chats/{chat['id']}/backend-profile",
                            json_body={"profile_id": str(default["id"])})
                        if isinstance(pinned, dict):
                            chat = pinned
                    except EngineError:
                        pass
            if isinstance(chat, dict) and chat.get("id"):
                app.store.claim_chat(user["id"], str(chat["id"]))
                dp = app.store.get_default_persona_id(user["id"])
                if dp:
                    persona = app.store.get_persona(user["id"], dp)
                    if persona:
                        try:
                            w05.set_persona(app.engine, str(chat["id"]),
                                            persona["character_id"])
                        except EngineError:
                            pass
            return self._json(200, chat)

        def _cancel(self, chat_id):
            user = self._require_user_api()
            if user is None:
                return
            if not _owns(app, user, "chat", chat_id):
                return self._json(404, {"error": "not found"})
            body = self._json_body()
            request_id = str(body.get("request_id") or "").strip()
            if not request_id:
                return self._json(422, {"error": "request_id is required"})
            try:
                cancelled = app.engine.cancel_generate(request_id)
            except EngineError as exc:
                return self._json(exc.status, {"error": exc.message})
            return self._json(200, {"cancelled": cancelled})

        def _regenerate(self, chat_id):
            """Regenerate, the desktop's lossless composition as SSE:
            journaled-delete the last assistant reply, stream a fresh
            composed turn, land only on a clean finish; on any other
            ending restore the old reply (undo journal first,
            re-append fallback) and say so in words."""
            user = self._require_user_api()
            if user is None:
                return
            if not _owns(app, user, "chat", chat_id):
                return self._json(404, {"error": "not found"})
            body = self._json_body()
            request_id = str(body.get("request_id") or "").strip() \
                or uuid.uuid4().hex
            try:
                mind = stub_guard.chat_mind(app.engine, chat_id)
            except EngineError as exc:
                return self._json(exc.status, {"error": exc.message})
            if mind["state"] == "none":
                # FIX-STUB pre-guard: nothing set aside, nothing generated.
                self.close_connection = True
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("X-Request-ID", request_id)
                self.end_headers()
                self.wfile.write(
                    f"data: {json.dumps(mind['no_mind'])}\n\n".encode())
                self.wfile.flush()
                return
            try:
                old = w03.regenerate_plan(app.engine, chat_id)
                deleted = app.engine.request(
                    "DELETE",
                    f"/api/v1/chats/{chat_id}/messages/{old['id']}")
                if not (isinstance(deleted, dict) and deleted.get("deleted")):
                    return self._json(502, {
                        "error": "the last reply could not be set aside"})
            except EngineError as exc:
                return self._json(exc.status, {"error": exc.message})
            self.close_connection = True
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("X-Request-ID", request_id)
            self.end_headers()

            def emit(payload):
                line = f"data: {json.dumps(payload)}\n\n"
                self.wfile.write(line.encode("utf-8"))
                self.wfile.flush()

            text_parts: list[str] = []
            done_clean = False
            saw_error = False
            stubbed = False
            try:
                for kind, event in app.engine.stream_generate(
                        chat_id, request_id):
                    if kind == "started":
                        if (event.get("backend_key")
                                == stub_guard.FAKE_BACKEND_KIND
                                and mind["state"] != "demo"):
                            # FIX-STUB safety net: a fake stream for
                            # a chat that is not explicitly Demo must
                            # never land — cancel it and say so.
                            stubbed = True
                            try:
                                app.engine.cancel_generate(request_id)
                            except EngineError:
                                pass
                            emit(stub_guard.no_mind_payload(mind))
                            break
                        emit({"type": "started",
                              "backend_key": event.get("backend_key", ""),
                              "mode": event.get("mode", ""),
                              "request_id": request_id})
                        continue
                    emit(event)
                    if kind == "token":
                        text = event.get("text")
                        if isinstance(text, str):
                            text_parts.append(text)
                    elif kind == "done":
                        done_clean = True
                    elif kind == "error":
                        saw_error = True
            except EngineError as exc:
                saw_error = True
                try:
                    emit({"type": "error", "message": exc.message})
                except OSError:
                    pass
            reply = "".join(text_parts)
            if stubbed:
                restored = w03.restore_reply(app.engine, chat_id, old)
                if not restored:
                    emit({"type": "error",
                          "message": "the fake stream was refused and "
                                     "the previous reply could NOT be "
                                     "restored"})
                return
            if done_clean and not saw_error and reply:
                try:
                    saved = app.engine.append_message(
                        chat_id, "assistant", reply)
                    emit({"type": "landed", "message": saved})
                except EngineError as exc:
                    emit({"type": "error",
                          "message": f"reply could not be saved: {exc.message}"})
                return
            restored = w03.restore_reply(app.engine, chat_id, old)
            emit({"type": "restored", "restored": restored,
                  "message": ("the regenerated stream did not finish "
                              "cleanly, so the previous reply was "
                              "restored" if restored else
                              "the regenerated stream did not finish "
                              "cleanly and the previous reply could "
                              "NOT be restored")})

        def _send_turn(self, chat_id):
            """The composed send-turn, relayed as SSE.

            Desktop discipline (chat_logic.send_turn): the request id
            is fixed first, the user message lands, the composed
            stream runs, and the assistant message lands ONLY on a
            clean done — an errored or stopped stream lands no reply
            and the terminal SSE event says so.
            """
            user = self._require_user_api()
            if user is None:
                return
            if not _owns(app, user, "chat", chat_id):
                return self._json(404, {"error": "not found"})
            body = self._json_body()
            content = str(body.get("content") or "").strip()
            if not content:
                return self._json(422, {"error": "write a message first"})
            request_id = str(body.get("request_id") or "").strip() \
                or uuid.uuid4().hex
            try:
                mind = stub_guard.chat_mind(app.engine, chat_id)
            except EngineError as exc:
                return self._json(exc.status, {"error": exc.message})
            if mind["state"] == "none":
                # FIX-STUB pre-guard: user message NOT appended, nothing generated.
                self.close_connection = True
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("X-Request-ID", request_id)
                self.end_headers()
                self.wfile.write(
                    f"data: {json.dumps(mind['no_mind'])}\n\n".encode())
                self.wfile.flush()
                return
            try:
                app.engine.append_message(chat_id, "user", content)
            except EngineError as exc:
                return self._json(exc.status, {"error": exc.message})
            # SSE from here on; the connection closes at stream end.
            self.close_connection = True
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("X-Request-ID", request_id)
            self.end_headers()

            def emit(payload):
                line = f"data: {json.dumps(payload)}\n\n"
                self.wfile.write(line.encode("utf-8"))
                self.wfile.flush()

            text_parts: list[str] = []
            done_clean = False
            saw_error = False
            stubbed = False
            try:
                for kind, event in app.engine.stream_generate(
                        chat_id, request_id):
                    if kind == "started":
                        if (event.get("backend_key")
                                == stub_guard.FAKE_BACKEND_KIND
                                and mind["state"] != "demo"):
                            # FIX-STUB safety net: a fake stream for
                            # a chat that is not explicitly Demo must
                            # never land — cancel it and say so.
                            stubbed = True
                            try:
                                app.engine.cancel_generate(request_id)
                            except EngineError:
                                pass
                            emit(stub_guard.no_mind_payload(mind))
                            break
                        emit({"type": "started",
                              "backend_key": event.get("backend_key", ""),
                              "mode": event.get("mode", ""),
                              "request_id": request_id})
                        continue
                    emit(event)
                    if kind == "token":
                        text = event.get("text")
                        if isinstance(text, str):
                            text_parts.append(text)
                    elif kind == "done":
                        done_clean = True
                    elif kind == "error":
                        saw_error = True
            except EngineError as exc:
                saw_error = True
                try:
                    emit({"type": "error", "message": exc.message})
                except OSError:
                    pass
            reply = "".join(text_parts)
            if done_clean and not saw_error and not stubbed and reply:
                try:
                    saved = app.engine.append_message(
                        chat_id, "assistant", reply)
                    emit({"type": "landed", "message": saved})
                except EngineError as exc:
                    emit({"type": "error",
                          "message": f"reply could not be saved: {exc.message}"})
            elif not saw_error and not stubbed:
                emit({"type": "error",
                      "message": "the stream ended without a clean done; "
                                 "no reply was saved"})

    return Handler
