import base64
import hashlib
import hmac
import logging
import secrets
import threading
import time
from collections import deque

import requests
from flask import current_app

from ..models import AIConnection
from . import ai_usage_service
from .ssrf import url_block_reason as _ssrf_block_reason

_log = logging.getLogger(__name__)


class AIError(Exception):
    """Raised when the AI backend is unreachable or returns an error.

    ``status_code`` carries the HTTP status when the failure came from a
    non-200 provider response (e.g. 404 model-not-found, 429 rate limit),
    so callers can react to specific failures instead of parsing the message.
    """

    def __init__(self, message, status_code=None):
        super().__init__(message)
        self.status_code = status_code


def _guard_base_url(url):
    """Request-time SSRF re-check (DNS-rebinding window).

    The URL was validated when saved in AI Settings, but DNS may have
    changed since. User-configured URLs may be loopback/LAN (AI Settings
    allows any provider URL, flagship Ollama/LAN flows); cloud metadata,
    link-local, multicast, unspecified and reserved targets stay blocked.
    """
    reason = _ssrf_block_reason(url, allow_loopback=True,
                                allow_private=True)
    if reason is not None:
        raise AIError(
            f"AI backend URL refused (non-public address): {reason}")


# Sliding-window rate limiter: rate_key -> deque of request timestamps.
# In-memory is fine (single-process app); resets on restart.
_rate_windows = {}
_rate_lock = threading.Lock()


def _rate_slot(cfg, block=False):
    """Enforce the per-connection requests-per-minute limit (0 = unlimited).

    With block=True, sleep until a slot frees instead of raising — used by
    background jobs (bulk hashtag generation) so they self-throttle instead
    of failing. Shares the window with interactive requests, so both count
    towards the same per-connection limit.
    """
    limit = cfg.get("rate_limit_rpm")
    if not limit:
        return
    key = cfg.get("rate_key", "env")
    while True:
        with _rate_lock:
            window = _rate_windows.setdefault(key, deque())
            now = time.monotonic()
            while window and now - window[0] > 60:
                window.popleft()
            if len(window) < limit:
                window.append(now)
                return
            wait = 60 - (now - window[0]) + 0.1
        if not block:
            raise AIError(
                f"Rate limit reached for this connection ({limit} requests/minute). "
                f"Wait ~{int(wait) + 1}s or raise the limit in AI Settings.")
        time.sleep(wait)


def _env_config():
    cfg = current_app.config
    return {
        "enabled": cfg.get("AI_ENABLED", False),
        "base_url": (cfg.get("AI_BASE_URL") or "").rstrip("/"),
        "api_key": cfg.get("AI_API_KEY", ""),
        "model": cfg.get("AI_MODEL", ""),
        "vision_model": cfg.get("AI_VISION_MODEL") or cfg.get("AI_MODEL", ""),
        "embedding_model": (cfg.get("AI_EMBEDDING_MODEL") or "").strip(),
        "timeout": cfg.get("AI_REQUEST_TIMEOUT", 120),
        "max_steps": cfg.get("AI_MAX_STEPS", 16),
        "rate_limit_rpm": cfg.get("AI_RATE_LIMIT_RPM", 30),
        "history_messages": cfg.get("AI_HISTORY_MESSAGES", 20),
        "max_prompt_tokens": cfg.get("AI_MAX_PROMPT_TOKENS", 60_000),
        "streaming": cfg.get("AI_STREAMING", True),
        "rate_key": "env",
    }


def config_for(user=None):
    """Resolve the AI config: the user's active connection wins, env fallback."""
    if user is not None:
        conn = AIConnection.query.filter_by(user_id=user.id, is_active=True).first()
        if conn:
            return {
                "enabled": True,
                "base_url": conn.base_url.rstrip("/"),
                "api_key": decrypt_api_key(conn.api_key or ""),
                "model": conn.model,
                "vision_model": conn.vision_model or conn.model,
                "embedding_model": ((conn.embedding_model or "")
                                    or current_app.config.get("AI_EMBEDDING_MODEL", "")
                                    or "").strip(),
                "timeout": current_app.config.get("AI_REQUEST_TIMEOUT", 120),
                # NULL on the connection falls back to the global default.
                "max_steps": conn.max_steps
                             or current_app.config.get("AI_MAX_STEPS", 16),
                # NULL falls back to the global default; 0 = unlimited.
                "rate_limit_rpm": (conn.rate_limit_rpm
                                   if conn.rate_limit_rpm is not None
                                   else current_app.config.get("AI_RATE_LIMIT_RPM", 30)),
                # NULL on the connection falls back to the global default.
                "history_messages": (conn.history_messages
                                     or current_app.config.get(
                                         "AI_HISTORY_MESSAGES", 20)),
                # NULL on the connection falls back to the global default.
                "max_prompt_tokens": (conn.max_prompt_tokens
                                      or current_app.config.get(
                                          "AI_MAX_PROMPT_TOKENS", 60_000)),
                "streaming": current_app.config.get("AI_STREAMING", True),
                "rate_key": f"conn:{conn.id}",
            }
    return _env_config()


def is_enabled(user=None):
    cfg = config_for(user)
    return cfg["enabled"] and bool(cfg["base_url"]) and bool(cfg["model"])


def _headers(cfg):
    headers = {"Content-Type": "application/json"}
    if cfg["api_key"]:
        headers["Authorization"] = f"Bearer {cfg['api_key']}"
    return headers


# HKDF domain separation: binds derived keys to this exact use so a key
# derived elsewhere (or for another purpose) can never open these rows.
_HKDF_INFO = b"docindex ai-service api-key v1"
_HKDF_SALT_LEN = 16


def _secret_bytes():
    try:
        from flask import current_app as _ca
        return (_ca.config.get("SECRET_KEY") or "").encode()
    except Exception:
        return b""


def _hkdf_key(secret, salt):
    """RFC 5869 HKDF-SHA256 (extract + single expand block, 32 bytes)."""
    prk = hmac.new(salt, secret, hashlib.sha256).digest()
    return hmac.new(prk, _HKDF_INFO + b"\x01", hashlib.sha256).digest()


def _fernet():
    """Legacy Fernet over SHA256(SECRET_KEY). Kept as the dual-read fallback
    so rows encrypted before the HKDF migration still open."""
    try:
        from cryptography.fernet import Fernet as _Fernet
        secret = _secret_bytes()
        if not secret:
            return None
        digest = hashlib.sha256(secret).digest()
        return _Fernet(base64.urlsafe_b64encode(digest))
    except Exception:
        return None


def _fernet_for_salt(salt):
    """HKDF-derived Fernet for one row's salt. None when unusable."""
    try:
        from cryptography.fernet import Fernet as _Fernet
        secret = _secret_bytes()
        if not secret or not salt:
            return None
        return _Fernet(base64.urlsafe_b64encode(_hkdf_key(secret, salt)))
    except Exception:
        return None


def is_hkdf_ciphertext(stored):
    """True when a stored value uses the HKDF (v2) envelope."""
    return bool(stored) and stored.startswith("enc:v2:")


def api_key_needs_rotation(stored):
    """Rotation-banner hook for the settings page: True when a stored key
    predates HKDF (legacy ciphertext or plaintext) and should be
    re-saved. Minimal predicate — no UI build."""
    if not stored:
        return False
    return not is_hkdf_ciphertext(stored)


def encrypt_api_key(plain):
    """Encrypt an API key for storage (enc:v2: envelope). Never returns
    plaintext silently — raises when crypto is unavailable."""
    plain = plain or ""
    if not plain or plain.startswith("enc:"):
        return plain
    try:
        salt = secrets.token_bytes(_HKDF_SALT_LEN)
        f = _fernet_for_salt(salt)
        if f is None:
            raise RuntimeError("API key encryption unavailable (SECRET_KEY unusable)")
        token = f.encrypt(plain.encode()).decode()
        return "enc:v2:" + base64.urlsafe_b64encode(salt).decode() + ":" + token
    except RuntimeError:
        raise
    except Exception as exc:
        raise RuntimeError(f"API key encryption failed: {exc}") from exc


def decrypt_api_key(stored):
    """Decrypt a stored key. Dual-read: HKDF rows first, legacy SHA-256
    rows second. Plaintext-looking rows pass through with a warning log
    (re-encrypted with HKDF on the next save — no lockout)."""
    if not stored:
        return ""
    if is_hkdf_ciphertext(stored):
        try:
            _salt_b64, _token = stored[len("enc:v2:"):].split(":", 1)
            f = _fernet_for_salt(base64.urlsafe_b64decode(_salt_b64.encode()))
            if f is None:
                return ""
            return f.decrypt(_token.encode()).decode()
        except Exception:
            return ""
    if stored.startswith("enc:"):
        try:
            f = _fernet()
            if f is None:
                return ""
            return f.decrypt(stored[4:].encode()).decode()
        except Exception:
            return ""
    _log.warning("Stored API key looks like plaintext; re-save to re-encrypt it")
    return stored


def chat_completion(messages, model=None, tools=None, tool_choice=None, config=None,
                    block=False):
    """Call an OpenAI-compatible /chat/completions endpoint.

    Returns the first choice's message dict. With block=True, wait for a
    rate-limit slot instead of raising when the per-minute limit is reached.
    """
    cfg = config or _env_config()
    if not (cfg["enabled"] and cfg["base_url"] and cfg["model"]):
        raise AIError("AI is not configured. Add a connection in AI Settings.")
    _guard_base_url(cfg["base_url"])

    payload = {"model": model or cfg["model"], "messages": messages}
    if tools:
        payload["tools"] = tools
        if tool_choice:
            payload["tool_choice"] = tool_choice

    _rate_slot(cfg, block=block)

    try:
        resp = requests.post(
            f"{cfg['base_url']}/chat/completions",
            json=payload,
            headers=_headers(cfg),
            timeout=cfg["timeout"],
            allow_redirects=False,
        )
    except requests.RequestException as exc:
        raise AIError(f"Cannot reach AI backend at {cfg['base_url']}: {exc}") from exc

    if resp.status_code in (301, 302, 303, 307, 308):
        resp.close()
        raise AIError("AI backend redirected the request — refusing to follow "
                      "redirects (SSRF guard). Check the base URL.")

    if resp.status_code == 429:
        retry = resp.headers.get("Retry-After")
        raise AIError(
            "The provider's rate limit was hit (HTTP 429)"
            + (f" — retry in ~{retry}s." if retry else ".")
            + " Lower your request rate or adjust the connection's requests/minute limit in AI Settings.",
            status_code=429)
    if resp.status_code != 200:
        raise AIError(f"AI backend returned {resp.status_code}: {resp.text[:300]}",
                      status_code=resp.status_code)

    try:
        data = resp.json()
        message = data["choices"][0]["message"]
        # Propagated so the agent loop can tell a truncated answer
        # (finish_reason="length") from a deliberate stop.
        message["finish_reason"] = data["choices"][0].get("finish_reason")
        # The provider's own token counts — the source of truth for usage
        # stats. Missing fields are estimated (chars//4) downstream.
        message["usage"] = ai_usage_service.normalize_usage(
            data.get("usage"), messages, message.get("content") or "")
        return message
    except (ValueError, KeyError, IndexError) as exc:
        raise AIError(f"Unexpected AI response format: {exc}") from exc


def chat_completion_stream(messages, model=None, tools=None, tool_choice=None,
                           config=None, block=False):
    """Streaming variant of chat_completion (SSE, OpenAI-compatible).

    Yields:
      ("token", text)     — content deltas as they arrive
      ("reasoning", text) — reasoning_content/reasoning deltas (thinking models)
      ("done", message)   — final assembled message, same shape as
                            chat_completion's return value (always last)

    Raises AIError on connection/HTTP errors. If the stream dies mid-way
    without [DONE] but content was already received, the accumulated message
    is returned as "done"; if nothing was received, AIError is raised (the
    caller may then retry with the non-streaming chat_completion).
    """
    import json as _json

    cfg = config or _env_config()
    if not (cfg["enabled"] and cfg["base_url"] and cfg["model"]):
        raise AIError("AI is not configured. Add a connection in AI Settings.")
    _guard_base_url(cfg["base_url"])

    payload = {"model": model or cfg["model"], "messages": messages,
               "stream": True,
               # Ask for the server-sent usage block in the final chunk
               # (OpenAI/OpenRouter/DeepSeek/Kimi-style). Providers that
               # ignore it simply never send usage — the estimator covers it.
               "stream_options": {"include_usage": True}}
    if tools:
        payload["tools"] = tools
        if tool_choice:
            payload["tool_choice"] = tool_choice

    _rate_slot(cfg, block=block)

    def _post(pl):
        try:
            return requests.post(
                f"{cfg['base_url']}/chat/completions",
                json=pl,
                headers=_headers(cfg),
                timeout=cfg["timeout"],
                allow_redirects=False,
                stream=True,
            )
        except requests.RequestException as exc:
            raise AIError(
                f"Cannot reach AI backend at {cfg['base_url']}: {exc}") from exc

    resp = _post(payload)
    if (resp.status_code == 400 and "stream_options" in resp.text[:500]
            and "stream_options" in payload):
        # Strict provider that rejects the usage request: retry once without
        # it (usage then falls back to estimation).
        resp.close()
        del payload["stream_options"]
        resp = _post(payload)

    if resp.status_code in (301, 302, 303, 307, 308):
        resp.close()
        raise AIError("AI backend redirected the request — refusing to follow "
                      "redirects (SSRF guard). Check the base URL.")

    if resp.status_code == 429:
        resp.close()
        retry = resp.headers.get("Retry-After")
        raise AIError(
            "The provider's rate limit was hit (HTTP 429)"
            + (f" — retry in ~{retry}s." if retry else ".")
            + " Lower your request rate or adjust the connection's requests/minute limit in AI Settings.",
            status_code=429)
    if resp.status_code != 200:
        excerpt = resp.text[:300]
        resp.close()
        raise AIError(f"AI backend returned {resp.status_code}: {excerpt}",
                      status_code=resp.status_code)

    content_parts = []
    reasoning_parts = []
    tool_calls = {}  # index -> {"id", "type", "function": {"name", "arguments"}}
    got_anything = False
    finish_reason = None
    stream_usage = None

    try:
        # Iterate raw bytes and decode as UTF-8 explicitly — SSE servers often
        # omit the charset header and requests would otherwise decode deltas
        # as latin-1, mangling non-ASCII text ("análise" → "anÃ¡lise").
        for raw in resp.iter_lines():
            if not raw:
                continue  # keep-alive / blank separator lines
            if isinstance(raw, bytes):
                raw = raw.decode("utf-8", errors="replace")
            line = raw.strip()
            if not line.startswith("data:"):
                continue
            data_str = line[5:].strip()
            if data_str == "[DONE]":
                break
            try:
                chunk = _json.loads(data_str)
            except ValueError:
                continue  # tolerate junk lines from proxies
            # Usage may arrive in a final chunk with no (or empty)
            # choices when the provider honors
            # stream_options.include_usage — keep the last one seen.
            if isinstance(chunk.get("usage"), dict):
                stream_usage = chunk["usage"]
            choices = chunk.get("choices") or []
            if not choices:
                continue
            delta = choices[0].get("delta") or {}
            got_anything = True
            # The final chunk usually carries finish_reason ("stop", "length",
            # "tool_calls") — keep the last one seen.
            if choices[0].get("finish_reason"):
                finish_reason = choices[0]["finish_reason"]

            piece = delta.get("content")
            if piece:
                content_parts.append(piece)
                yield ("token", piece)

            think = delta.get("reasoning_content") or delta.get("reasoning")
            if think:
                reasoning_parts.append(think)
                yield ("reasoning", think)

            for tc in delta.get("tool_calls") or []:
                slot = tool_calls.setdefault(
                    tc.get("index", 0),
                    {"id": "", "type": "function",
                     "function": {"name": "", "arguments": ""}})
                if tc.get("id"):
                    slot["id"] = tc["id"]
                fn = tc.get("function") or {}
                if fn.get("name"):
                    slot["function"]["name"] += fn["name"]
                if fn.get("arguments"):
                    slot["function"]["arguments"] += fn["arguments"]
    except requests.RequestException as exc:
        if not got_anything:
            raise AIError(
                f"Lost connection to AI backend at {cfg['base_url']}: {exc}") from exc
        # Mid-stream drop with partial content: fall through and finish with
        # what we have — better than killing the answer entirely.
    finally:
        resp.close()

    if not got_anything:
        raise AIError("AI backend closed the stream without any content.")

    message = {"role": "assistant", "content": "".join(content_parts)}
    if finish_reason:
        message["finish_reason"] = finish_reason
    if reasoning_parts:
        message["reasoning_content"] = "".join(reasoning_parts)
    if tool_calls:
        message["tool_calls"] = [tool_calls[i] for i in sorted(tool_calls)]
    # Provider counts win; anything missing is estimated (chars//4).
    message["usage"] = ai_usage_service.normalize_usage(
        stream_usage, messages, "".join(content_parts))
    yield ("done", message)


def list_models(base_url, api_key):
    """Fetch available model ids from the provider. Returns (ok, models_or_error)."""
    cfg = {"base_url": base_url.rstrip("/"), "api_key": api_key or "", "timeout": 15}
    try:
        resp = requests.get(f"{cfg['base_url']}/models",
                            headers=_headers(cfg), timeout=cfg["timeout"],
                            allow_redirects=False)
    except requests.RequestException as exc:
        return False, f"Cannot reach {cfg['base_url']}: {exc}"
    if resp.status_code in (301, 302, 303, 307, 308):
        return False, "Provider redirected — refusing to follow (check base URL)."
    if resp.status_code != 200:
        return False, f"Provider returned {resp.status_code}: {resp.text[:200]}"
    try:
        models = sorted(m["id"] for m in resp.json().get("data", []) if m.get("id"))
    except ValueError:
        return False, "Provider did not return a valid model list."
    return True, models


def test_connection(base_url, api_key):
    """Ping the provider's /models endpoint. Returns (ok, message)."""
    ok, result = list_models(base_url, api_key)
    if not ok:
        return False, result
    if result:
        return True, "Connected. Models: " + ", ".join(result[:8])
    return True, "Connected."


def caption_image(path, config=None, block=False, instruction=None,
                  user=None):
    """Generate a searchable caption for an image via a vision model.

    With block=True, wait for a rate-limit slot instead of raising when the
    connection's per-minute limit is reached (user-initiated requests).
    ``instruction`` replaces the default caption prompt (automation's
    Caption-image node lets the user steer the description).
    ``user`` (when given) attributes the token spend to usage stats.

    Images are downscaled to ~1024px before base64 (16MB -> ~21MB JSON
    otherwise): cheaper, faster, fewer timeouts.
    """
    cfg = config or _env_config()
    try:
        import io as _io

        from PIL import Image
        with Image.open(path) as img:
            img.thumbnail((1024, 1024))
            if img.mode in ("RGBA", "P", "LA"):
                img = img.convert("RGB")
            buf = _io.BytesIO()
            img.save(buf, "JPEG", quality=85)
            b64 = base64.b64encode(buf.getvalue()).decode("ascii")
        mime = "image/jpeg"
    except Exception:
        with open(path, "rb") as fh:
            b64 = base64.b64encode(fh.read()).decode("ascii")
        ext = path.rsplit(".", 1)[-1].lower()
        mime = {"jpg": "image/jpeg", "jpeg": "image/jpeg"}.get(ext, f"image/{ext}")

    messages = [
        {
            "role": "user",
            "content": [
                {
                    "type": "text",
                    "text": (instruction or (
                        "Describe this image in detail so it can be found via text "
                        "search. Mention objects, people, scenes, colors, any visible "
                        "text, and the overall context. Answer with the caption only."
                    )),
                },
                {
                    "type": "image_url",
                    "image_url": {"url": f"data:{mime};base64,{b64}"},
                },
            ],
        }
    ]
    message = chat_completion(messages, model=cfg["vision_model"], config=cfg,
                              block=block)
    if user is not None:
        ai_usage_service.record_usage(
            user.id, message.get("usage"),
            model=cfg.get("vision_model"), kind="caption")
    return (message.get("content") or "").strip()
