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
