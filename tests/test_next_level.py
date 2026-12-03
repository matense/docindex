"""DocIndex next level: command palette (8.1) + backlinks/knowledge graph (8.2)."""

import importlib
import importlib.util
import json
import os
import sys

from app.extensions import db
from app.models import ChatConversation, ChatMessage, Drive, FileIndex, User

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _main_js():
    with open(os.path.join(REPO_ROOT, "app", "static", "js", "main.js"),
              encoding="utf-8") as fh:
        return fh.read()


def test_command_palette_markup_and_shortcuts(auth_client, app, user):
    """8.1: the shell ships the palette modal and main.js wires Ctrl+K."""
    html = auth_client.get("/").data.decode()
    assert 'id="cmd-palette-modal"' in html
    assert 'id="cmd-palette-input"' in html
    assert 'id="cmd-palette-results"' in html
    for tab in ("All", "Files", "Actions", "Drives"):
        assert tab in html
    src = _main_js()
    assert "cmd-palette-modal" in src
    assert "cmd-palette-input" in src
    # Ctrl+K / Cmd+K global handler (KeyK + ctrl/meta, layout-independent).
    assert "KeyK" in src
    # File results reuse the instant-search API; drives come from /api/drives.
    assert "/api/search" in src
    assert "/api/drives" in src
    # Built-in actions the palette must offer.
    for action in ("Ask AI about current file", "Toggle Light / Dark Theme",
                   "Switch Drive"):
        assert action in src


# ---------------------------------------------------------------------------
# 8.2: backlinks + knowledge graph
# ---------------------------------------------------------------------------


def _load_module(name):
    pkg_dir = os.path.join(REPO_ROOT, "modules", name)
    spec = importlib.util.spec_from_file_location(
        f"docindex_module_{name}",
        os.path.join(pkg_dir, "__init__.py"),
        submodule_search_locations=[pkg_dir])
    mod = importlib.util.module_from_spec(spec)
    sys.modules.setdefault(f"docindex_module_{name}", mod)
    spec.loader.exec_module(mod)
    return importlib.import_module(f"docindex_module_{name}.doc")


nb_doc = _load_module("notebooks")
dash_doc = _load_module("dashboards")
_auto_dir = os.path.join(REPO_ROOT, "modules", "automation")
_auto_spec = importlib.util.spec_from_file_location(
    "docindex_module_automation",
    os.path.join(_auto_dir, "__init__.py"),
    submodule_search_locations=[_auto_dir])
_auto_pkg = importlib.util.module_from_spec(_auto_spec)
sys.modules.setdefault("docindex_module_automation", _auto_pkg)
_auto_spec.loader.exec_module(_auto_pkg)
auto_models = importlib.import_module("docindex_module_automation.models")


def _nl_drive(app, user_id, name="Personal"):
    with app.app_context():
        d = Drive(name=name, user_id=user_id)
        db.session.add(d)
        db.session.commit()
        return d.id


def _nl_file(app, user_id, name, text=b"hello"):

    from app.services import file_service
    with app.app_context():
        user = db.session.get(User, user_id)

        class _Up:
            filename = name
            mimetype = "text/plain"

            def save(self, path):
                with open(path, "wb") as fh:
                    fh.write(text)

        stored = file_service.save_upload(_Up(), user)
        return stored.id


def test_backlinks_detects_notebook_dashboard_and_workflow_references(
        auth_client, app, user):
    drive_id = _nl_drive(app, user)
    fid = _nl_file(app, user, "target.txt")
    with app.app_context():
        user_obj = db.session.get(User, user)
        drive = db.session.get(Drive, drive_id)
        nb = nb_doc.create_notebook(
            user_obj, drive, "Refs",
            cells=[nb_doc.new_cell(
                "markdown", f"see the doc [target](file://{fid})")])
        dash = dash_doc.create_dashboard(user_obj, drive, "Board")
        dash_doc.attach_link(dash, fid)
        wf = auto_models.AutomationWorkflow(
            user_id=user, name="Flow", enabled=True,
            graph=json.dumps({"nodes": [
                {"id": "f", "type": "input.file",
                 "config": {"file_id": fid}}], "edges": []}))
        db.session.add(wf)
        conv = ChatConversation(user_id=user, title="Chat",
                                context=json.dumps(
                                    {"files": [{"id": fid}]}))
        db.session.add(conv)
        db.session.flush()
        db.session.add(ChatMessage(conversation_id=conv.id, role="user",
                                   content=f"read [t](file://{fid})"))
        db.session.commit()
        nb_id, dash_id, wf_id, conv_id = nb.id, dash.id, wf.id, conv.id
    resp = auth_client.get(f"/file/{fid}/backlinks")
    assert resp.status_code == 200
    data = resp.get_json()
    kinds = {(b["kind"], b["id"]) for b in data["backlinks"]}
    assert ("notebook", nb_id) in kinds
    assert ("dashboard", dash_id) in kinds
    assert ("workflow", wf_id) in kinds
    assert ("chat", conv_id) in kinds
    # Unrelated files report nothing.
    other = _nl_file(app, user, "lonely.txt")
    assert auth_client.get(f"/file/{other}/backlinks").get_json() == {
        "backlinks": []}
    # The file view hosts the panel hook.
    html = auth_client.get(f"/file/{fid}/view").data.decode()
    assert "backlinks" in html.lower()


def test_knowledge_graph_combines_links_tags_and_neighbors(
        auth_client, app, user):
    drive_id = _nl_drive(app, user)
    a = _nl_file(app, user, "a.txt")
    b = _nl_file(app, user, "b.txt")
    with app.app_context():
        user_obj = db.session.get(User, user)
        drive = db.session.get(Drive, drive_id)
        nb_doc.create_notebook(
            user_obj, drive, "Linker",
            cells=[nb_doc.new_cell("markdown", f"[b](file://{b})")])
        for fid, tags in ((a, ["proj", "shared"]), (b, ["shared"])):
            idx = FileIndex.query.filter_by(file_id=fid).one()
            idx.hashtags = json.dumps(tags)
            idx.status = "ok"
        db.session.commit()
    resp = auth_client.get("/api/knowledge-graph")
    assert resp.status_code == 200
    graph = resp.get_json()
    node_ids = {n["id"] for n in graph["nodes"]}
    assert {a, b} <= node_ids
    # Notebook linker doc is not a file node; the explicit edge lands on b.
    assert any(e["to"] == b and e["kind"] == "link" for e in graph["edges"])
    assert any(e["kind"] == "tag:shared" for e in graph["edges"]) \
        or any("shared" in (e.get("kind") or "") for e in graph["edges"])
