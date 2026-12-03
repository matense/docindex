"""Neon V2 Block 2: Chat Windows V2 — parity, branch ids, module bridges."""

from pathlib import Path
from unittest.mock import patch

from app.extensions import db


def _read(rel):
    return (Path(__file__).resolve().parent.parent / rel).read_text(
        encoding="utf-8")


def _enable_ai(app):
    app.config["AI_ENABLED"] = True


def _answers(*texts):
    responses = iter([{"role": "assistant", "content": t} for t in texts])
    return lambda *a, **k: next(responses)


# ---------------------------------------------------------------------------
# Task 2.1: full-page parity (summarize button, wired chips, live sidebar)
# ---------------------------------------------------------------------------

def test_ai_page_has_summarize_btn_and_wired_suggestions(auth_client):
    html = auth_client.get("/search?mode=ai").data.decode()
    assert 'id="aip-summarize"' in html
    assert html.count("aip-suggestion") >= 4
    js = _read("app/static/js/ai_page.js")
    assert "aip-suggestion" in js  # chips fill the composer + submit
    assert "summarizeBtn" in js  # passed into the session view


def test_ai_sidebar_parity_active_delete_live(auth_client):
    js = _read("app/static/js/ai_page.js")
    # active conversation highlighted, hover delete, live refresh
    assert "ai-conv-row-active" in js
    assert "ai-conv-del" in js
    assert "docindex:chat-convs-changed" in js
    core = _read("app/static/js/ai_core.js")
    # the session announces create/delete/branch/summarize mutations
    assert "docindex:chat-convs-changed" in core

# ---------------------------------------------------------------------------
# Task 2.2: user_message_id on send + live footer order
# ---------------------------------------------------------------------------

def test_chat_post_returns_user_message_id_for_branching(auth_client, app):
    _enable_ai(app)
    with patch("app.services.ai_service.chat_completion",
               side_effect=_answers("hi there")):
        resp = auth_client.post("/ai/chat", json={"message": "hello ai"})
    assert resp.status_code == 200
    data = resp.get_json()
    assert isinstance(data.get("user_message_id"), int)
    with app.app_context():
        from app.models import ChatMessage
        msg = db.session.get(ChatMessage, data["user_message_id"])
        assert msg is not None and msg.role == "user"
    # the id is branch-usable immediately, no reload needed
    r2 = auth_client.post(
        f"/ai/conversations/{data['conversation_id']}/branch",
        json={"up_to_message_id": data["user_message_id"]})
    assert r2.status_code == 200


def test_live_bubble_footer_order_before_actions():
    core = _read("app/static/js/ai_core.js")
    body = core.split("function addMetaFooter")[1].split(
        "\n        function ")[0]
    assert "ai-msg-actions" in body
    assert "insertBefore" in body

# ---------------------------------------------------------------------------
# Task 2.3: real 1-click bridges (insert in notebook, pin to dashboard)
# ---------------------------------------------------------------------------

def _enable_modules(app, *names):
    from app.models import ModuleState
    with app.app_context():
        for n in names:
            db.session.add(ModuleState(name=n, enabled=True))
        db.session.commit()


def test_insert_in_notebook_bridge_creates_cell(auth_client, app, user):
    from app.models import StoredFile
    _enable_modules(app, "notebooks")
    auth_client.post("/drives/create", data={"name": "Personal"},
                     follow_redirects=True)
    r = auth_client.post("/ai/insert-in-notebook", json={
        "notebook_id": "new", "new_title": "From chat",
        "cell_type": "markdown", "content": "# hello from chat"})
    assert r.status_code == 200
    body = r.get_json()
    assert body["ok"] is True and body["cell_id"]
    with app.app_context():
        stored = db.session.get(StoredFile, body["file_id"])
        assert stored is not None and stored.extension == "pdocnb"
        from docindex_module_notebooks import doc as nb_doc
        assert any(c["id"] == body["cell_id"]
                   for c in nb_doc.load(stored)["cells"])
    r2 = auth_client.post("/ai/insert-in-notebook", json={
        "notebook_id": body["file_id"], "cell_type": "code",
        "content": "print(1)"})
    assert r2.status_code == 200
    assert r2.get_json()["file_id"] == body["file_id"]


def test_insert_in_notebook_bridge_closed_when_disabled(auth_client, app):
    r = auth_client.post("/ai/insert-in-notebook", json={
        "notebook_id": "new", "cell_type": "markdown", "content": "x"})
    assert r.status_code in (400, 403)


def test_pin_to_dashboard_bridge_creates_card(auth_client, app, user):
    _enable_modules(app, "dashboards")
    auth_client.post("/drives/create", data={"name": "Personal"},
                     follow_redirects=True)
    r = auth_client.post("/ai/pin-to-dashboard", json={
        "dashboard_id": "new", "new_title": "From chat",
        "card_type": "markdown", "title": "Answer",
        "content": "# pinned answer"})
    assert r.status_code == 200
    body = r.get_json()
    assert body["ok"] is True and body["card_id"]
    with app.app_context():
        from app.models import StoredFile
        stored = db.session.get(StoredFile, body["file_id"])
        assert stored is not None and stored.extension == "pdash"
        from docindex_module_dashboards import doc as dash_doc
        assert any(c["id"] == body["card_id"]
                   for c in dash_doc.load(stored)["cards"])


def test_bridge_targets_lists_files(auth_client, app):
    _enable_modules(app, "notebooks", "dashboards")
    r = auth_client.get("/ai/bridge-targets")
    assert r.status_code == 200
    body = r.get_json()
    assert body["notebooks_enabled"] is True
    assert body["dashboards_enabled"] is True
    assert isinstance(body["notebooks"], list)
    assert isinstance(body["dashboards"], list)

def test_bridges_use_inline_popover_not_clipboard_redirect():
    core = _read("app/static/js/ai_core.js")
    assert "/ai/bridge-targets" in core
    assert "/ai/insert-in-notebook" in core
    assert "/ai/pin-to-dashboard" in core
    assert "ai-bridge-pop" in core

# ---------------------------------------------------------------------------
# Task 3.1 (Block 3): structured cell context for AI
# ---------------------------------------------------------------------------

def test_resolve_context_cell_includes_todo_table_chart_meta(auth_client, app, user):
    from docindex_module_notebooks import doc as nb_doc

    from app.models import Drive, ModuleState, User
    from app.routes import ai as ai_routes
    with app.app_context():
        db.session.add(ModuleState(name="notebooks", enabled=True))
        drive = Drive(name="Personal", user_id=user)
        db.session.add(drive)
        db.session.commit()
        user_obj = db.session.get(User, user)
        stored = nb_doc.create_notebook(user_obj, drive, "Ctx", cells=[
            nb_doc.new_cell("todo", "", {"items": [
                {"text": "buy milk", "done": True},
                {"text": "write report", "done": False}]}),
            nb_doc.new_cell("table", "", {"headers": ["a", "b"],
                                          "rows": [["1", "2"]]}),
            nb_doc.new_cell("chart", "", {"chart": {
                "kind": "bar", "title": "Sales",
                "labels": ["Q1", "Q2"],
                "datasets": [{"label": "S", "data": [3, 4]}]}}),
            nb_doc.new_cell("richtext", "<p>hi <b>there</b></p>"),
        ])
        fid = stored.id
        doc = nb_doc.load(stored)
        got = {}
        for cell in doc["cells"]:
            note, _info = ai_routes._resolve_context_cell(
                {"file_id": fid, "cell_id": cell["id"]}, user)
            got[cell["type"]] = note or ""
        assert "- [x] buy milk" in got["todo"]
        assert "- [ ] write report" in got["todo"]
        assert "a" in got["table"] and "1" in got["table"] and "2" in got["table"]
        assert "Sales" in got["chart"] and "Q1" in got["chart"]
        assert "hi there" in got["richtext"] and "<" not in got["richtext"]
        assert all(len(n) <= 2100 for n in got.values())
