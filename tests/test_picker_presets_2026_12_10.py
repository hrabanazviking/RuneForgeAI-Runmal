"""2026-12-10 commission: model picker in EVERY chat view +
presets removed from the face (Volmarr: "fix it or remove it
completely" \u2014 the preset estate was one proof artifact and the
Generation tab was raw CRUD, so the face surface was removed;
engine preset data and contract untouched, merely dormant).

Unit half only: page/JS source assertions in the house idiom.
The live end-to-end proof is recorded in
MODEL_PICKER_RECORD_2026-12-10.md.
"""
from __future__ import annotations

from pathlib import Path

from runmal.webface import templates

REPO = Path(__file__).parent.parent
STATIC = REPO / "src" / "runmal" / "webface" / "static"
USER = {"username": "picker-test", "account_type": "member", "appearance": None}


def test_chat_page_has_model_picker_and_no_preset_picker():
    page = templates.chat_page(USER)
    assert 'id="model-select"' in page
    assert 'id="model-default"' in page
    assert "preset-select" not in page
    assert "preset-apply" not in page
    assert "Preset for the open chat" not in page


def test_no_generation_tab_or_page():
    assert "generation" not in templates.TAB_SLUGS
    assert not hasattr(templates, "generation_page")
    page = templates.chat_page(USER)
    assert 'href="/generation"' not in page
    assert ">Generation<" not in page


def test_groups_page_loads_picker_code():
    page = templates.groups_page(USER)
    assert "/static/groups.js" in page
    js = (STATIC / "groups.js").read_text()
    # The room picker: same words, same roads as the Chat tab picker.
    assert "roomModelRow" in js
    assert "/mind" in js
    assert "/backend-profile" in js
    assert "/webface/default-profile" in js
    assert "House default" in js
    assert "Pinned to this chat." in js
    assert "This chat rides the house default." in js
    assert "Make this the house default" in js


def test_chat_js_has_no_preset_roads():
    js = (STATIC / "chat.js").read_text()
    assert "preset" not in js
    assert "loadPresetQuickApply" not in js
    # The firstrun banner survived the preset removal.
    assert "checkFirstRun" in js


def test_generation_js_gone_and_no_preset_surface_anywhere():
    assert not (STATIC / "generation.js").exists()
    for name in ("chat.js", "groups.js", "library.js", "search.js"):
        assert "/webface/presets" not in (STATIC / name).read_text(), name
    assert "preset_bundle" not in templates.library_page(USER)


# ------------------------------------------------ Workstream Q
from runmal.webface.app import _visible_characters
from runmal.webface.store import Store


class _StubEngine:
    def __init__(self, rows):
        self._rows = rows

    def list_characters(self):
        return list(self._rows)

    def list_chats(self):
        return []


class _StubApp:
    def __init__(self, store, rows):
        self.store = store
        self.engine = _StubEngine(rows)


def test_character_ownership_scoping(tmp_path):
    # The house face is the one with the house owner's account.
    store = Store(tmp_path)
    volmarr = store.create_user("volmarr", "hash", "human")
    other = store.create_user("someoneelse", "hash", "human")
    rows = [{"id": "char-legacy", "name": "Legacy"}]
    app = _StubApp(store, rows)
    # Unclaimed characters are visible to NO account on the house face.
    assert _visible_characters(app, volmarr) == []
    assert _visible_characters(app, other) == []
    # Claimed by the evidence migration: his character is his alone.
    store.claim_character(volmarr["id"], "char-legacy")
    assert [r["id"] for r in _visible_characters(app, volmarr)] == ["char-legacy"]
    assert _visible_characters(app, other) == []
    # A character the other account creates is theirs alone.
    store.claim_character(other["id"], "char-new")
    app.engine._rows = rows + [{"id": "char-new", "name": "New"}]
    assert [r["id"] for r in _visible_characters(app, other)] == ["char-new"]
    assert [r["id"] for r in _visible_characters(app, volmarr)] == ["char-legacy"]


def test_no_house_account_means_unclaimed_visible(tmp_path):
    store = Store(tmp_path)
    solo = store.create_user("solo", "hash", "human")
    app = _StubApp(store, [{"id": "c1", "name": "One"}])
    assert [r["id"] for r in _visible_characters(app, solo)] == ["c1"]
    assert store.character_owner("c1") is None


def test_chat_gate_both_directions(tmp_path):
    from runmal.webface.app import _gate_denied, _visible_chats
    store = Store(tmp_path)
    volmarr = store.create_user("volmarr", "hash", "human")
    tester = store.create_user("w01proof", "hash", "human")
    store.claim_chat(tester["id"], "chat-test")
    store.claim_chat(volmarr["id"], "chat-his")
    app = _StubApp(store, [])
    # The test account cannot reach his chat by id; he cannot reach theirs.
    assert _gate_denied(app, tester, "/webface/chats/chat-his/messages")
    assert _gate_denied(app, tester, "/webface/chats/chat-his/send")
    assert not _gate_denied(app, tester, "/webface/chats/chat-test/messages")
    assert _gate_denied(app, volmarr, "/webface/chats/chat-test")
    assert not _gate_denied(app, volmarr, "/webface/chats/chat-his")
    # Unclaimed chats are denied to everyone on the house face.
    assert _gate_denied(app, volmarr, "/webface/chats/chat-unclaimed")
    # Lists show only the account's own chats.
    app.engine.list_chats = lambda: [
        {"id": "chat-test"}, {"id": "chat-his"}, {"id": "chat-unclaimed"}]
    assert [c["id"] for c in _visible_chats(app, tester)] == ["chat-test"]
    assert [c["id"] for c in _visible_chats(app, volmarr)] == ["chat-his"]


# ------------------------------------------------ Workstream R
def test_character_name_labels_not_assistant():
    js = (STATIC / "chat.js").read_text()
    assert "function speakerLabel" in js
    assert "msg.speaker_name" in js
    assert "role.textContent = speakerLabel(msg)" in js
    assert "role.textContent = msg.role" not in js
    assert "speakerLabel(m)" in js  # message-picker label
    vision = (STATIC / "vision.js").read_text()
    assert "visionSpeaker(m)" in vision
    assert '(m.role || "") + ": "' not in vision


# ------------------------------------------------ Workstream S
def test_profile_page_and_roster_navigation():
    page = templates.character_profile_page(USER, "char-1")
    assert 'data-character-id="char-1"' in page
    assert 'id="p-chat"' in page and 'id="rag-files"' in page
    assert "/static/profile.js" in page
    js = (STATIC / "characters.js").read_text()
    assert "goChat" in js and "/last-chat" in js
    assert "Profile" in js and '"/characters/" + card.id' in js
    prof = (STATIC / "profile.js").read_text()
    assert "/rag/files" in prof and "/rag/documents" in prof


# ------------------------------------------------ Workstream T
def test_extract_file_text_formats():
    from runmal.webface import w06
    text, kind = w06.extract_file_text(None, "notes.md", b"# Fact\nhello")
    assert text.startswith("# Fact") and kind == "file-text"
    text, kind = w06.extract_file_text(None, "data.bin", b"\\x00\\x01")
    assert text is None and "unsupported" in kind
    # A real PDF built in-test carries its text out.
    from pypdf import PdfWriter
    import io
    buf = io.BytesIO()
    w = PdfWriter()
    w.add_blank_page(200, 200)
    w.write(buf)
    text, kind = w06.extract_file_text(None, "blank.pdf", buf.getvalue())
    assert text is None and "no extractable text" in kind
    # An image with no answering captioner is a named failure.
    class _NoProfiles:
        def request(self, *a, **k):
            return []
    text, kind = w06.extract_file_text(_NoProfiles(), "pic.png", b"\\x89PNG")
    assert text is None and "no multimodal profile" in kind


# ------------------------------------------------ Workstream U
def test_persona_profiles_store(tmp_path):
    store = Store(tmp_path)
    user = store.create_user("persona-user", "hash", "human")
    p1 = store.create_persona(user["id"], "Captain", "bold", "char-a")
    p2 = store.create_persona(user["id"], "Scholar", "quiet", "char-b")
    assert [p["name"] for p in store.list_personas(user["id"])] == ["Captain", "Scholar"]
    assert store.persona_by_character(user["id"], "char-b")["id"] == p2["id"]
    store.set_default_persona_id(user["id"], p1["id"])
    assert store.get_default_persona_id(user["id"]) == p1["id"]
    store.update_persona(user["id"], p2["id"], "Scholar", "very quiet")
    assert store.get_persona(user["id"], p2["id"])["description"] == "very quiet"
    assert store.delete_persona(user["id"], p2["id"]) is True
    assert store.get_persona(user["id"], p2["id"]) is None
    # Another account cannot see or take the persona.
    other = store.create_user("intruder", "hash", "human")
    assert store.get_persona(other["id"], p1["id"]) is None
    assert store.list_personas(other["id"]) == []


def test_persona_picker_in_chat_view():
    page = templates.chat_page(USER)
    assert 'id="persona-select"' in page and 'id="model-select"' in page
    js = (STATIC / "chat.js").read_text()
    assert "loadPersonaPicker" in js and "persona-profile" in js
    assert "state.personaName" in js
    personas_page = templates.personas_page(USER)
    assert 'id="pu-list"' in personas_page and 'id="pu-default"' in personas_page
    prof_page = templates.persona_profile_page(USER, "pid-1")
    assert 'data-persona-id="pid-1"' in prof_page


# ------------------------------------------------ Workstream V
def test_chat_delete_surface(tmp_path):
    store = Store(tmp_path)
    user = store.create_user("deleter", "hash", "human")
    store.claim_chat(user["id"], "chat-x")
    assert store.chat_owner("chat-x") == user["id"]
    store.delete_chat_owner("chat-x")
    assert store.chat_owner("chat-x") is None
    js = (STATIC / "chat.js").read_text()
    assert "async function deleteChat" in js
    assert "window.confirm" in js
    assert 'id="a-delete"' in templates.chat_page(USER)
