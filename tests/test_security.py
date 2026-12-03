"""Neon V2 Block 1, Task 1.2: request-time SSRF re-validation.

User order (2026-11-29): the AI may connect to ANY URL the user puts in AI
Settings. So the guard below keeps the settings-time carve-outs
(allow_loopback=True, allow_private=True) at request time too — user LAN
URLs (Ollama/LM Studio) keep working — while cloud-metadata, link-local,
multicast, unspecified and reserved targets stay blocked, closing the
DNS-rebinding window between save-time validation and the actual request.
"""
import socket

import pytest

from app.services import ai_service


def _cfg():
    return {"enabled": True, "base_url": "http://provider.local",
            "model": "m", "api_key": "", "timeout": 5}


def _fake_dns(monkeypatch, ip):
    real = socket.getaddrinfo

    def fake(host, port, *args, **kwargs):
        if host == "provider.local":
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port))]
        return real(host, port, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", fake)


def test_ai_service_blocks_metadata_rebinding(monkeypatch):
    """A base_url valid at save time but resolving to cloud metadata at
    request time must be refused before any HTTP is issued."""
    _fake_dns(monkeypatch, "169.254.169.254")
    with pytest.raises(ai_service.AIError, match="non-public"):
        ai_service.chat_completion([{"role": "user", "content": "hi"}],
                                   config=_cfg())


def test_ai_service_stream_blocks_metadata_rebinding(monkeypatch):
    _fake_dns(monkeypatch, "169.254.169.254")
    gen = ai_service.chat_completion_stream(
        [{"role": "user", "content": "hi"}], config=_cfg())
    with pytest.raises(ai_service.AIError, match="non-public"):
        next(gen)


def test_ai_service_allows_user_lan_url_but_fails_on_connect(monkeypatch):
    """User-configured loopback/LAN URLs (AI Settings) still pass the guard;
    a dead backend then surfaces as a connection error, not a refusal."""
    _fake_dns(monkeypatch, "127.0.0.1")
    with pytest.raises(ai_service.AIError, match="Cannot reach"):
        ai_service.chat_completion([{"role": "user", "content": "hi"}],
                                   config=_cfg())


def test_embed_texts_blocks_metadata_rebinding(app, monkeypatch):
    from app.services import embedding_service
    _fake_dns(monkeypatch, "169.254.169.254")
    with app.app_context():
        monkeypatch.setitem(app.config, "AI_ENABLED", True)
        monkeypatch.setitem(app.config, "AI_BASE_URL",
                            "http://provider.local")
        monkeypatch.setitem(app.config, "AI_MODEL", "m")
        monkeypatch.setitem(app.config, "AI_EMBEDDING_MODEL", "emb")
        with pytest.raises(ai_service.AIError, match="non-public"):
            embedding_service.embed_texts(["hello"])
