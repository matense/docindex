"""DocIndex next level: command palette (8.1) + backlinks/knowledge graph (8.2)."""

import os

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
