"""
Optional LLM layer for the bridge: natural-language ops requests → Jenkins command.

Auth mirrors lark-ops-ai (subscription OAuth first, then API key, then Groq):
  1. ANTHROPIC_AUTH_TOKEN / CLAUDE_CODE_OAUTH_TOKEN  (from `claude setup-token`)
  2. Claude Code OAuth file ~/.claude/.credentials.json  (Pro/Max, auto-refresh)
  3. ANTHROPIC_API_KEY  (pay-as-you-go)
  4. GROQ_API_KEY  (fallback)

Subscription OAuth requires the Claude Code identity + beta headers (same as the CLI).
"""
import os
import json
import time
import logging
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

import requests

log = logging.getLogger("lark-jenkins-bridge")

ANTHROPIC_MESSAGES_URL = "https://api.anthropic.com/v1/messages"
ANTHROPIC_VERSION = "2023-06-01"
_CLAUDE_CODE_IDENTITY = "You are Claude Code, Anthropic's official CLI for Claude."
_OAUTH_DEFAULT_MODEL = "claude-haiku-4-5-20251001"
_OAUTH_TOKEN_URL = "https://console.anthropic.com/v1/oauth/token"
_CLAUDE_CODE_OAUTH_CLIENT_ID = "9d1c250a-e61b-44d9-88ed-5944d1962f5e"
_TIMEOUT = (5, 30)


# ---- OAuth credentials file (~/.claude/.credentials.json) -------------------
def _credentials_path() -> Path:
    raw = (os.getenv("CLAUDE_CREDENTIALS_PATH") or "").strip()
    return Path(raw).expanduser() if raw else Path.home() / ".claude" / ".credentials.json"


def _load_creds() -> Dict[str, Any]:
    p = _credentials_path()
    if not p.is_file():
        return {}
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _save_creds(d: Dict[str, Any]) -> None:
    p = _credentials_path()
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(d, indent=2), encoding="utf-8")
        try:
            p.chmod(0o600)
        except OSError:
            pass
    except OSError as e:
        log.warning("llm: save creds failed: %s", e)


def _expires_at(oauth: Dict[str, Any]) -> float:
    raw = oauth.get("expiresAt") or oauth.get("expires_at") or 0
    try:
        ts = float(raw)
    except (TypeError, ValueError):
        return 0.0
    return ts / 1000.0 if ts > 1e12 else ts  # some platforms store ms


def _refresh(oauth: Dict[str, Any]) -> Tuple[str, Dict[str, Any]]:
    refresh = (oauth.get("refreshToken") or oauth.get("refresh_token") or "").strip()
    if not refresh:
        return "", oauth
    try:
        r = requests.post(
            _OAUTH_TOKEN_URL,
            data={"grant_type": "refresh_token", "refresh_token": refresh,
                  "client_id": _CLAUDE_CODE_OAUTH_CLIENT_ID},
            headers={"content-type": "application/x-www-form-urlencoded"},
            timeout=_TIMEOUT,
        )
    except requests.RequestException as e:
        log.warning("llm: oauth refresh failed: %s", e)
        return "", oauth
    if r.status_code != 200:
        log.warning("llm: oauth refresh HTTP %s", r.status_code)
        return "", oauth
    try:
        body = r.json()
    except ValueError:
        return "", oauth
    access = (body.get("access_token") or "").strip()
    if not access:
        return "", oauth
    new = dict(oauth)
    new["accessToken"] = access
    if body.get("refresh_token"):
        new["refreshToken"] = str(body["refresh_token"]).strip()
    if body.get("expires_in") is not None:
        try:
            new["expiresAt"] = int(time.time()) + int(body["expires_in"])
        except (TypeError, ValueError):
            pass
    return access, new


def _oauth_file_token() -> str:
    creds = _load_creds()
    oauth = creds.get("claudeAiOauth")
    if not isinstance(oauth, dict):
        return ""
    access = (oauth.get("accessToken") or oauth.get("access_token") or "").strip()
    exp = _expires_at(oauth)
    stale = exp > 0 and time.time() >= (exp - 120)
    if access and not stale:
        return access
    new_access, new_oauth = _refresh(oauth)
    if not new_access:
        return access or ""
    creds["claudeAiOauth"] = new_oauth
    _save_creds(creds)
    log.info("llm: refreshed Claude OAuth access token")
    return new_access


def _resolve_bearer() -> Tuple[str, str]:
    for name in ("ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN"):
        tok = (os.getenv(name) or "").strip()
        if tok:
            return tok, "auth_token"
    tok = _oauth_file_token()
    if tok:
        return tok, "oauth_file"
    return "", ""


# ---- Chat calls -------------------------------------------------------------
def _anthropic_chat(system: str, user: str, max_tokens: int = 512) -> str:
    bearer, _mode = _resolve_bearer()
    api_key = (os.getenv("ANTHROPIC_API_KEY") or "").strip()
    headers = {"anthropic-version": ANTHROPIC_VERSION, "content-type": "application/json"}
    if bearer:
        headers["authorization"] = f"Bearer {bearer}"
        headers["anthropic-beta"] = "oauth-2025-04-20,claude-code-20250219"
        headers["user-agent"] = "claude-cli/2.1.85 (external, lark-jenkins-bridge)"
        headers["x-app"] = "cli"
        model = (os.getenv("ANTHROPIC_OAUTH_MODEL") or os.getenv("ANTHROPIC_MODEL")
                 or _OAUTH_DEFAULT_MODEL).strip()
        system_field: Any = [{"type": "text", "text": _CLAUDE_CODE_IDENTITY},
                             {"type": "text", "text": system}]
    elif api_key:
        headers["x-api-key"] = api_key
        model = (os.getenv("ANTHROPIC_MODEL") or _OAUTH_DEFAULT_MODEL).strip()
        system_field = system
    else:
        return ""
    payload = {
        "model": model,
        "max_tokens": max(64, min(int(max_tokens), 1024)),
        "system": system_field,
        "messages": [{"role": "user", "content": user}],
    }
    try:
        r = requests.post(ANTHROPIC_MESSAGES_URL, headers=headers, json=payload, timeout=_TIMEOUT)
    except requests.RequestException as e:
        log.warning("llm: anthropic call failed: %s", e)
        return ""
    if r.status_code != 200:
        log.warning("llm: anthropic HTTP %s: %s", r.status_code, (r.text or "")[:300])
        return ""
    try:
        parts = (r.json() or {}).get("content") or []
        return "".join(p.get("text", "") for p in parts if isinstance(p, dict)).strip()
    except Exception:
        return ""


def _groq_chat(system: str, user: str, max_tokens: int = 512) -> str:
    key = (os.getenv("GROQ_API_KEY") or "").strip()
    if not key:
        return ""
    model = (os.getenv("GROQ_MODEL") or "llama-3.1-8b-instant").strip()
    try:
        r = requests.post(
            "https://api.groq.com/openai/v1/chat/completions",
            headers={"Authorization": f"Bearer {key}"},
            json={"model": model, "max_tokens": max_tokens,
                  "messages": [{"role": "system", "content": system},
                               {"role": "user", "content": user}]},
            timeout=_TIMEOUT,
        )
    except requests.RequestException as e:
        log.warning("llm: groq call failed: %s", e)
        return ""
    if r.status_code != 200:
        log.warning("llm: groq HTTP %s: %s", r.status_code, (r.text or "")[:300])
        return ""
    try:
        return (r.json()["choices"][0]["message"]["content"] or "").strip()
    except Exception:
        return ""


def available() -> bool:
    bearer, _ = _resolve_bearer()
    return bool(bearer or (os.getenv("ANTHROPIC_API_KEY") or "").strip()
                or (os.getenv("GROQ_API_KEY") or "").strip())


def chat(system: str, user: str, max_tokens: int = 512) -> str:
    out = _anthropic_chat(system, user, max_tokens)   # Claude (OAuth / API key) first
    return out or _groq_chat(system, user, max_tokens)  # Groq fallback


def anthropic_available() -> bool:
    bearer, _ = _resolve_bearer()
    return bool(bearer or (os.getenv("ANTHROPIC_API_KEY") or "").strip())


def messages_api(messages, system=None, tools=None, max_tokens=1024):
    """Raw Claude Messages API call (OAuth or API key) supporting tool use.
    Returns the parsed JSON response dict, or None on failure."""
    bearer, _mode = _resolve_bearer()
    api_key = (os.getenv("ANTHROPIC_API_KEY") or "").strip()
    headers = {"anthropic-version": ANTHROPIC_VERSION, "content-type": "application/json"}
    if bearer:
        headers["authorization"] = f"Bearer {bearer}"
        headers["anthropic-beta"] = "oauth-2025-04-20,claude-code-20250219"
        headers["user-agent"] = "claude-cli/2.1.85 (external, lark-jenkins-bridge)"
        headers["x-app"] = "cli"
        model = (os.getenv("ANTHROPIC_OAUTH_MODEL") or os.getenv("ANTHROPIC_MODEL")
                 or _OAUTH_DEFAULT_MODEL).strip()
        sys_field = [{"type": "text", "text": _CLAUDE_CODE_IDENTITY}]
        if system:
            sys_field.append({"type": "text", "text": system})
    elif api_key:
        headers["x-api-key"] = api_key
        model = (os.getenv("ANTHROPIC_MODEL") or _OAUTH_DEFAULT_MODEL).strip()
        sys_field = system or ""
    else:
        return None
    payload = {"model": model, "max_tokens": max(256, min(int(max_tokens), 4096)),
               "messages": messages}
    if sys_field:
        payload["system"] = sys_field
    if tools:
        payload["tools"] = tools
    try:
        r = requests.post(ANTHROPIC_MESSAGES_URL, headers=headers, json=payload, timeout=(5, 60))
    except requests.RequestException as e:
        log.warning("messages_api failed: %s", e)
        return None
    if r.status_code != 200:
        log.warning("messages_api HTTP %s: %s", r.status_code, (r.text or "")[:400])
        return None
    try:
        return r.json()
    except ValueError:
        return None


# ---- Intent parsing ---------------------------------------------------------
_SYSTEM = """You translate a DevOps chat request into a Jenkins pipeline command.
Actions:
- "promote": run the pipeline. Optional params: DEV_BRANCH (git branch), RUN_LIVE_LARK_TESTS
  ("true"/"false"), ON_CONFLICT ("fail"/"prefer-dev"), STRICT_LINT ("true"/"false"),
  STRICT_TYPECHECK ("true"/"false").
- "status": report the last build result.
- "logs": show the console log of the last build.
- "help": show help.
- "none": the message is NOT a Jenkins/build request.

IMPORTANT about DEV_BRANCH: the only real git branch is "main". The words "dev",
"development", or "dev environment" refer to the source repo/environment, NOT a branch —
never set DEV_BRANCH to "dev". Only set DEV_BRANCH when the user explicitly names a real
git branch; otherwise omit it (the pipeline defaults to main).

Reply with ONLY a compact JSON object (no prose, no code fences) with keys "action",
"params", and "reply". "reply" is a SHORT, friendly, 1-sentence acknowledgement to send
back to the user. ALWAYS write "reply" in ENGLISH (may include an emoji), regardless of
the language the user used. Examples:
"ideploy mo yung dev, skip tests" -> {"action":"promote","params":{"RUN_LIVE_LARK_TESTS":"false"},"reply":"Got it — kicking off the pipeline on main (tests skipped) 🚀"}
"promote branch release-2" -> {"action":"promote","params":{"DEV_BRANCH":"release-2"},"reply":"On it — promoting the release-2 branch 🚀"}
"ano na status ng build" -> {"action":"status","params":{},"reply":"Checking the latest build 👀"}
"show me the logs" -> {"action":"logs","params":{},"reply":"Pulling the latest build logs 📜"}
"kumusta" -> {"action":"none","params":{},"reply":"Hi! I'm the Jenkins bot — just tell me to deploy or check a build 🙂"}"""


def interpret(text: str) -> Optional[Dict[str, Any]]:
    """Return {"action": ..., "params": {...}} or None on failure."""
    raw = chat(_SYSTEM, text, max_tokens=256).strip()
    if not raw:
        return None
    if raw.startswith("```"):
        raw = raw.strip("`")
        if raw[:4].lower() == "json":
            raw = raw[4:]
        raw = raw.strip()
    try:
        obj = json.loads(raw)
    except Exception:
        i, j = raw.find("{"), raw.rfind("}")
        if i >= 0 and j > i:
            try:
                obj = json.loads(raw[i:j + 1])
            except Exception:
                return None
        else:
            return None
    return obj if isinstance(obj, dict) else None
