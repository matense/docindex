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

