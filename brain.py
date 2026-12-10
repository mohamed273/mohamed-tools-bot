"""Which model answers, and what happens when it will not.

The bot's brain used to be one keyless free endpoint with a 45 second cap on the
whole machine, which is why the sheet edits read like a primitive transform.
This module keeps that endpoint as the last resort and puts the free tiers that
are actually usable in front of it: Groq, then Gemini, then OpenRouter, and
pollinations last, so a quota on one never leaves him with no reply.

No new dependency: urllib, through the bot's own http_fetch so every request
keeps the proxy handling and the URL guard.
"""
import json
import logging
import os

log = logging.getLogger("bot")

# Order matters: the first one with a key answers, the next one covers its quota.
PROVIDERS = (
    # Gemini is first because his Google account already exists and needs no card:
    # Flash-Lite is the model with room in the free tier (reported 15 requests a
    # minute and 500 a day, against 5 a minute and 20 a day on plain Flash).
    {"name": "gemini", "kind": "gemini",
     "url": "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
     "env": "GEMINI_API_KEY", "model_env": "GEMINI_MODEL",
     "model": "gemini-3.5-flash-lite",
     "note": "\u0645\u062c\u0627\u0646\u064a\u060c 15 \u0637\u0644\u0628 \u0641\u064a "
             "\u0627\u0644\u062f\u0642\u064a\u0642\u0629 \u0648 500 \u0641\u064a "
             "\u0627\u0644\u064a\u0648\u0645"},
    {"name": "groq", "kind": "openai",
     "url": "https://api.groq.com/openai/v1/chat/completions",
     "env": "GROQ_API_KEY", "model_env": "GROQ_MODEL", "model": "openai/gpt-oss-120b",
     "note": "\u0645\u062c\u0627\u0646\u064a\u060c 30 \u0637\u0644\u0628 \u0641\u064a "
             "\u0627\u0644\u062f\u0642\u064a\u0642\u0629 \u0648 1000 \u0641\u064a "
             "\u0627\u0644\u064a\u0648\u0645"},
    {"name": "openrouter", "kind": "openai",
     "url": "https://openrouter.ai/api/v1/chat/completions",
     "env": "OPENROUTER_API_KEY", "model_env": "OPENROUTER_MODEL",
     "model": "nvidia/nemotron-3-ultra-550b-a55b:free",
     "note": "\u0645\u062c\u0627\u0646\u064a\u060c 20 \u0637\u0644\u0628 \u0641\u064a "
             "\u0627\u0644\u062f\u0642\u064a\u0642\u0629 \u0648 50 \u0641\u064a "
             "\u0627\u0644\u064a\u0648\u0645"},
    {"name": "pollinations", "kind": "openai",
     "url": "https://text.pollinations.ai/openai",
     "env": "", "model_env": "", "model": "openai",
     "note": "\u0645\u0646 \u063a\u064a\u0631 \u0645\u0641\u062a\u0627\u062d\u060c "
             "\u0637\u0644\u0628 \u0648\u0627\u062d\u062f \u0643\u0644 45 "
             "\u062b\u0627\u0646\u064a\u0629"},
)

MAX_TOKENS = 2000
_KEYS_FILE = ""
_FETCH = None
LAST_USED = ""


def configure(work_dir, fetch=None):
    """Called once at boot: where the keys live, and how we reach the network."""
    global _KEYS_FILE, _FETCH
    _KEYS_FILE = os.path.join(str(work_dir), "brain_keys.json") if work_dir else ""
    _FETCH = fetch


def _open(req, timeout):
    """One outbound call. The bot's http_fetch when it is wired, urllib otherwise."""
    if _FETCH is not None:
        return _FETCH(req, timeout=timeout)
    import urllib.request

    return urllib.request.urlopen(req, timeout=timeout)


def saved_keys():
    """Keys he pasted in the chat, kept on /data so a redeploy does not lose them."""
    if not _KEYS_FILE:
        return {}
    try:
        with open(_KEYS_FILE, encoding="utf-8") as fh:
            d = json.load(fh)
    except FileNotFoundError:
        return {}
    except Exception as e:  # noqa: BLE001
        log.warning("brain keys unreadable: %s", e)
        return {}
    return d if isinstance(d, dict) else {}


def save_key(name, value):
    """Store one key at 0600. An empty value deletes it."""
    if not _KEYS_FILE:
        raise RuntimeError("no store")
    d = saved_keys()
    value = (value or "").strip()
    if value:
        d[str(name)] = value
    else:
        d.pop(str(name), None)
    tmp = _KEYS_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(d, fh)
    try:
        os.chmod(tmp, 0o600)
    except Exception:  # noqa: BLE001
        pass
    os.replace(tmp, _KEYS_FILE)
    return bool(value)


# A key's shape names its provider. Every key AI Studio has issued since 28 May
# 2026 is an auth key shaped AQ.Ab8RN..., older ones start AIza, so both are
# Gemini, and anything that is not recognisably Groq or OpenRouter is taken as a
# Google key rather than refused.
KEY_PREFIXES = (("gsk_", "groq"), ("sk-or-", "openrouter"), ("AIza", "gemini"),
                ("AQ.", "gemini"))


def provider_for_key(key):
    """The provider a pasted key belongs to, or "" when it cannot be a key at all."""
    k = (key or "").strip()
    if not k or len(k) < 20 or any(c.isspace() for c in k):
        return ""
    for prefix, name in KEY_PREFIXES:
        if k.startswith(prefix):
            return name
    return "gemini"  # a Google AI Studio key in a shape I have not seen yet


def model_of(provider):
    """The model id to ask for: the environment can override the built-in default."""
    env = provider.get("model_env") or ""
    if env:
        chosen = (os.environ.get(env) or "").strip()
        if chosen:
            return chosen
    return provider["model"]


def _key(provider):
    env = provider.get("env") or ""
    if not env:
        return ""
    v = (os.environ.get(env) or "").strip()
    if v:
        return v
    return str(saved_keys().get(provider["name"]) or "").strip()


def status():
    """What the /brain screen shows: every provider, and whether it can answer."""
    out = []
    for p in PROVIDERS:
        out.append({"name": p["name"], "model": model_of(p),
                    "ready": bool(_key(p)) or not p.get("env"),
                    "note": p["note"]})
    return out


def _is_quota(code, body):
    low = (body or "").lower()
    if code in (402, 429, 503):
        return True
    return any(w in low for w in ("quota", "rate limit", "ratelimit", "free_limit",
                                  "resource_exhausted", "too many requests"))


def _body(p, key, system, user):
    if p["kind"] == "gemini":
        return json.dumps({
            "systemInstruction": {"parts": [{"text": system}]},
            "contents": [{"role": "user", "parts": [{"text": user}]}],
            "generationConfig": {"maxOutputTokens": MAX_TOKENS, "temperature": 0.2},
        }).encode()
    return json.dumps({
        "model": model_of(p), "temperature": 0.2, "max_tokens": MAX_TOKENS,
        "messages": [{"role": "system", "content": system},
                     {"role": "user", "content": user}],
    }).encode()


def _headers(p, key):
    """Gemini takes its key in x-goog-api-key on the native endpoint, the rest as a bearer.

    The native route is the only one that accepts an AQ. key: Google's
    OpenAI-compatible /v1beta/openai route refuses it.
    """
    h = {"Content-Type": "application/json", "User-Agent": "NagyTools/1.0"}
    if not p.get("env"):
        return h
    if p["kind"] == "gemini":
        h["x-goog-api-key"] = key
    else:
        h["Authorization"] = "Bearer " + key
    if p["name"] == "openrouter":
        h["HTTP-Referer"] = "https://t.me/NagyToolsBot"
        h["X-Title"] = "NagyTools"
    return h


def _text(p, data):
    if p["kind"] == "gemini":
        cands = data.get("candidates") or []
        parts = ((cands[0] or {}).get("content") or {}).get("parts") or []
        return "".join(str(x.get("text") or "") for x in parts).strip()
    return str(data["choices"][0]["message"]["content"] or "").strip()


def _call(p, key, system, user, timeout):
    import urllib.error
    import urllib.request

    url = p["url"].format(model=model_of(p))
    req = urllib.request.Request(url, data=_body(p, key, system, user),
                                 headers=_headers(p, key))
    try:
        with _open(req, timeout) as resp:
            raw = resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        txt = e.read().decode("utf-8", "replace")[:400]
        # an invalid AQ. key comes back 401 UNAUTHENTICATED, not 400: the status
        # and the body both go to the log so a bad key is never a guess.
        log.warning("brain %s http %s :: %s", p["name"], e.code, txt)
        if _is_quota(e.code, txt):
            raise RuntimeError("limit")
        if e.code in (401, 403):
            raise RuntimeError("auth %s" % e.code)
        raise RuntimeError("http %s" % e.code)
    except Exception as e:  # noqa: BLE001
        raise RuntimeError("net %s" % e)
    try:
        data = json.loads(raw)
    except ValueError:
        raise RuntimeError("bad json")
    try:
        text = _text(p, data)
    except (KeyError, IndexError, TypeError, AttributeError):
        raise RuntimeError("bad reply")
    if not text:
        raise RuntimeError("empty reply")
    return text


def chat(system, user, timeout=70, providers=None):
    """The best available answer, or RuntimeError('limit') when every free tier is spent.

    A provider with no key is skipped. A provider that is rate limited, refuses
    the key or times out is skipped too, and the next one is asked, so one bad
    tier never becomes "no reply" for him.
    """
    global LAST_USED
    quota = False
    last = "no provider"
    for p in (providers if providers is not None else PROVIDERS):
        key = _key(p)
        if p.get("env") and not key:
            continue
        try:
            text = _call(p, key, system, user, timeout)
        except RuntimeError as e:
            msg = str(e)
            log.warning("brain %s skipped: %s", p["name"], msg)
            if msg == "limit":
                quota = True
            last = "%s %s" % (p["name"], msg)
            continue
        if text:
            LAST_USED = p["name"]
            return text
    raise RuntimeError("limit" if quota else "no brain: %s" % last)
