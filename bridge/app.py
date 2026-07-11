"""
lark-jenkins bridge
===================
A tiny standalone service: you type a command in a Lark group chat, this service
triggers the Jenkins pipeline (the `Jenkinsfile` in this repo) and replies to the
group with the build link/status.

Flow:
    You in Lark group ──► Lark Event Subscription ──► /lark/webhook (this service)
                                                        │
                                                        ▼
                        POST {JENKINS_URL}/job/{JOB}/buildWithParameters  (API token)
                                                        │
                                                        ▼
                            reply to the same group: "🚀 Build #42: <link>"

This runs on the BOT server (not the Jenkins server). It only makes an outbound
HTTPS call to the public Jenkins REST API. Nothing is installed on Jenkins.

Commands (default prefix "/"):
    /promote [branch] [key=value ...]   trigger the pipeline
    /status                             last build result of the job
    /help                               list commands

Authorization: only chat_ids in ALLOWED_CHAT_IDS (and, if set, open_ids in
ALLOWED_OPEN_IDS) may trigger builds. Leave ALLOWED_CHAT_IDS empty to allow any
chat the bot is in (NOT recommended for a prod-promotion bot).
"""

import os
import json
import base64
import hashlib
import logging
import re
import threading
import time
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote, urlsplit

import requests
from fastapi import FastAPI, Request, BackgroundTasks
from Crypto.Cipher import AES

import llm  # optional natural-language layer (Claude OAuth / API key / Groq)

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("lark-jenkins-bridge")

# ---------------------------------------------------------------------------
# Config (all from env / .env)
# ---------------------------------------------------------------------------
LARK_BASE = (os.getenv("LARK_OPEN_API_BASE") or "https://open-sg.larksuite.com/open-apis").strip().rstrip("/")
LARK_APP_ID = os.getenv("LARK_APP_ID", "").strip()
LARK_APP_SECRET = os.getenv("LARK_APP_SECRET", "").strip()
LARK_ENCRYPT_KEY = os.getenv("LARK_ENCRYPT_KEY", "").strip()
LARK_VERIFICATION_TOKEN = os.getenv("LARK_VERIFICATION_TOKEN", "").strip()

JENKINS_URL = (os.getenv("JENKINS_URL") or "").strip().rstrip("/")
JENKINS_USER = os.getenv("JENKINS_USER", "").strip()
JENKINS_TOKEN = os.getenv("JENKINS_TOKEN", "").strip()
JENKINS_JOB = os.getenv("JENKINS_JOB", "lark-ops-promote").strip()
# Set JENKINS_VERIFY_SSL=false to skip TLS cert verification when calling Jenkins
# (e.g. an expired/self-signed cert on an internal box). Only affects Jenkins calls.
JENKINS_VERIFY_SSL = (os.getenv("JENKINS_VERIFY_SSL", "true").strip().lower()
                      not in ("false", "0", "no", "off"))
if not JENKINS_VERIFY_SSL:
    try:
        import urllib3
        urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
    except Exception:
        pass

# GitHub (read-only) — lets the agent cross-check a build against the SOURCE repo it
# pulls from (e.g. "is build 73's commit still the dev HEAD?"). Public repo needs no
# token; set GITHUB_TOKEN only for a private repo or higher rate limits.
GITHUB_API = (os.getenv("GITHUB_API_BASE") or "https://api.github.com").strip().rstrip("/")
GITHUB_DEV_REPO = (os.getenv("GITHUB_DEV_REPO") or "Renzel025/lark-ops-ai-dev").strip().strip("/")
GITHUB_TOKEN = os.getenv("GITHUB_TOKEN", "").strip()

CMD_PREFIX = os.getenv("CMD_PREFIX", "/").strip() or "/"
# Dedicated bot: treat any non-slash message as a natural-language request (→ LLM).
NL_MODE = (os.getenv("NL_MODE", "1").strip().lower() not in ("0", "false", "no", "off"))

ALLOWED_CHAT_IDS = {c.strip() for c in (os.getenv("ALLOWED_CHAT_IDS") or "").split(",") if c.strip()}
ALLOWED_OPEN_IDS = {c.strip() for c in (os.getenv("ALLOWED_OPEN_IDS") or "").split(",") if c.strip()}

# Positional / key=value tokens the chat may set, mapped to real Jenkins param names.
# First bare positional token (no "=") is treated as the branch -> DEV_BRANCH.
PARAM_ALIASES = {
    "branch": "DEV_BRANCH",
    "dev_branch": "DEV_BRANCH",
    "prod_branch": "PROD_BRANCH",
    "tests": "RUN_LIVE_LARK_TESTS",       # tests=off -> false
    "conflict": "ON_CONFLICT",            # conflict=prefer-dev
    "strict_lint": "STRICT_LINT",
    "strict_typecheck": "STRICT_TYPECHECK",
}
# Bare defaults applied to every trigger unless overridden from chat.
DEFAULT_PARAMS = {"DEV_BRANCH": os.getenv("DEFAULT_DEV_BRANCH", "main").strip()}

app = FastAPI(title="lark-jenkins-bridge")

_HTTP = requests.Session()
_TIMEOUT = (5, 20)
_token_cache: Dict[str, Any] = {"token": "", "exp": 0}


# ---------------------------------------------------------------------------
# Lark helpers (mirrors lark-ops-ai conventions)
# ---------------------------------------------------------------------------
def decrypt_lark_event(encrypted_b64: str, encrypt_key: str) -> Dict[str, Any]:
    key = hashlib.sha256((encrypt_key or "").encode("utf-8")).digest()
    raw = base64.b64decode(encrypted_b64)
    cipher = AES.new(key, AES.MODE_CBC, iv=raw[:16])
    pt = cipher.decrypt(raw[16:])
    return json.loads(pt[:-pt[-1]].decode("utf-8"))


def get_tenant_token() -> str:
    """Cached tenant_access_token for this app."""
    now = int(time.time())
    if _token_cache["token"] and now < int(_token_cache["exp"]):
        return str(_token_cache["token"])
    if not LARK_APP_ID or not LARK_APP_SECRET:
        log.error("LARK_APP_ID / LARK_APP_SECRET not set")
        return ""
    try:
        r = _HTTP.post(
            f"{LARK_BASE}/auth/v3/tenant_access_token/internal",
            json={"app_id": LARK_APP_ID, "app_secret": LARK_APP_SECRET},
            timeout=_TIMEOUT,
        )
        data = r.json() if r.text else {}
        if data.get("code") != 0:
            log.error("Tenant token error: %s", data.get("msg"))
            return ""
        tok = (data.get("tenant_access_token") or "").strip()
        _token_cache.update(token=tok, exp=now + int(data.get("expire") or 3600) - 120)
        return tok
    except Exception as e:
        log.error("Tenant token fetch failed: %s", e)
        return ""


def post_text_to_chat(chat_id: str, text: str) -> None:
    token = get_tenant_token()
    if not token:
        log.error("No tenant token; cannot reply to %s", chat_id)
        return
    try:
        r = _HTTP.post(
            f"{LARK_BASE}/im/v1/messages?receive_id_type=chat_id",
            headers={"Authorization": f"Bearer {token}"},
            json={"receive_id": chat_id, "msg_type": "text",
                  "content": json.dumps({"text": text}, ensure_ascii=False)},
            timeout=_TIMEOUT,
        )
        data = r.json() if r.text else {}
        if data.get("code") != 0:
            log.error("post_text_to_chat code=%s msg=%s", data.get("code"), data.get("msg"))
    except Exception as e:
        log.error("post_text_to_chat failed: %s", e)


def post_reply_in_thread(message_id: str, text: str) -> None:
    """Reply to a specific message, inside a thread (im/v1/messages/:id/reply)."""
    token = get_tenant_token()
    if not token or not message_id:
        return
    try:
        r = _HTTP.post(
            f"{LARK_BASE}/im/v1/messages/{quote(message_id, safe='')}/reply",
            headers={"Authorization": f"Bearer {token}"},
            json={"content": json.dumps({"text": text}, ensure_ascii=False),
                  "msg_type": "text", "reply_in_thread": True},
            timeout=_TIMEOUT,
        )
        data = r.json() if r.text else {}
        if data.get("code") != 0:
            log.error("reply code=%s msg=%s", data.get("code"), data.get("msg"))
    except Exception as e:
        log.error("post_reply_in_thread failed: %s", e)


def _say(chat_id: str, text: str, reply_to: str = "") -> None:
    """Reply in-thread when we know the triggering message; else post to the chat."""
    if reply_to:
        post_reply_in_thread(reply_to, text)
    else:
        post_text_to_chat(chat_id, text)


def post_reaction(message_id: str, emoji: str = "") -> None:
    """Add an emoji reaction to the user's message (im/v1/messages/:id/reactions).
    Needs scope im:message.reactions:write_only. emoji_type e.g. OnIt / OK / DONE / THUMBSUP."""
    if not message_id:
        return
    emoji = emoji or (os.getenv("REACT_EMOJI") or "OnIt").strip() or "OnIt"
    token = get_tenant_token()
    if not token:
        return
    try:
        r = _HTTP.post(
            f"{LARK_BASE}/im/v1/messages/{quote(message_id, safe='')}/reactions",
            headers={"Authorization": f"Bearer {token}"},
            json={"reaction_type": {"emoji_type": emoji}},
            timeout=_TIMEOUT,
        )
        data = r.json() if r.text else {}
        if data.get("code") != 0:
            log.warning("post_reaction code=%s msg=%s", data.get("code"), data.get("msg"))
    except Exception as e:
        log.error("post_reaction failed: %s", e)


def _card(title: str, color: str, body: str, buttons=None) -> Dict[str, Any]:
    elements: List[Dict[str, Any]] = [{"tag": "div", "text": {"tag": "lark_md", "content": body}}]
    if buttons:
        elements.append({"tag": "action", "actions": buttons})
    return {"config": {"wide_screen_mode": True},
            "header": {"title": {"tag": "plain_text", "content": title}, "template": color},
            "elements": elements}


def post_card(chat_id: str, card: Dict[str, Any], reply_to: str = "") -> bool:
    """Send an interactive card (in-thread if reply_to given). Returns True on success."""
    token = get_tenant_token()
    if not token:
        return False
    content = json.dumps(card, ensure_ascii=False)
    try:
        if reply_to:
            r = _HTTP.post(
                f"{LARK_BASE}/im/v1/messages/{quote(reply_to, safe='')}/reply",
                headers={"Authorization": f"Bearer {token}"},
                json={"content": content, "msg_type": "interactive", "reply_in_thread": True},
                timeout=_TIMEOUT,
            )
        else:
            r = _HTTP.post(
                f"{LARK_BASE}/im/v1/messages?receive_id_type=chat_id",
                headers={"Authorization": f"Bearer {token}"},
                json={"receive_id": chat_id, "msg_type": "interactive", "content": content},
                timeout=_TIMEOUT,
            )
        data = r.json() if r.text else {}
        if data.get("code") != 0:
            log.error("post_card code=%s msg=%s", data.get("code"), data.get("msg"))
            return False
        return True
    except Exception as e:
        log.error("post_card failed: %s", e)
        return False


_MENTION_RE = re.compile(r"@_(user|all)_\d+|@_all\b")


def extract_text(event: Dict[str, Any]) -> str:
    msg = (event.get("message") or {})
    if (msg.get("message_type") or msg.get("msg_type")) != "text":
        return ""
    try:
        content = json.loads(msg.get("content") or "{}")
    except Exception:
        return ""
    text = str(content.get("text") or "")
    return _MENTION_RE.sub("", text).strip()


# ---------------------------------------------------------------------------
# Jenkins helpers
# ---------------------------------------------------------------------------
def _jenkins_auth() -> Tuple[str, str]:
    return (JENKINS_USER, JENKINS_TOKEN)


def _job_path() -> str:
    """
    Build the job path, supporting nested folders. JENKINS_JOB may be a single name
    ("lark-ops-promote") or a folder path ("DEVOPS_CP/BOT_UPGRADE/p1p0_bot_update",
    optionally with the literal "job" separators already in it). Each real segment is
    prefixed with "job/" and URL-encoded individually.
    """
    segs = [s for s in JENKINS_JOB.strip("/").split("/") if s and s != "job"]
    return "/".join("job/" + quote(s) for s in segs)


def _rewrite_to_jenkins_base(url: str) -> str:
    """Jenkins builds URLs from its own 'Jenkins URL' config (often the wrong host/scheme).
    Rewrite them to use our reachable JENKINS_URL so the link the user sees actually works."""
    try:
        parts = urlsplit(url)
        if parts.path:
            return JENKINS_URL + parts.path
    except Exception:
        pass
    return url


def _jenkins_crumb() -> Dict[str, str]:
    """Best-effort CSRF crumb. API-token auth usually bypasses CSRF, so ignore failures."""
    try:
        r = _HTTP.get(f"{JENKINS_URL}/crumbIssuer/api/json", auth=_jenkins_auth(),
                      timeout=_TIMEOUT, verify=JENKINS_VERIFY_SSL)
        if r.ok:
            d = r.json()
            return {d["crumbRequestField"]: d["crumb"]}
    except Exception:
        pass
    return {}


def trigger_build(params: Dict[str, str]) -> Tuple[bool, str]:
    """POST buildWithParameters. Returns (ok, queue_url_or_error)."""
    if not (JENKINS_URL and JENKINS_USER and JENKINS_TOKEN):
        return False, "Jenkins is not configured (JENKINS_URL/USER/TOKEN)."
    url = f"{JENKINS_URL}/{_job_path()}/buildWithParameters"
    try:
        r = _HTTP.post(url, params=params, auth=_jenkins_auth(),
                       headers=_jenkins_crumb(), timeout=_TIMEOUT, verify=JENKINS_VERIFY_SSL)
    except Exception as e:
        return False, f"Jenkins request failed: {e}"
    if r.status_code in (200, 201):
        return True, r.headers.get("Location", "")  # queue item URL
    return False, f"Jenkins returned HTTP {r.status_code}: {(r.text or '')[:200]}"


def resolve_build_url(queue_url: str, tries: int = 4, delay: float = 1.2) -> str:
    """Poll a queue item until Jenkins assigns a build number; return the build URL."""
    if not queue_url:
        return f"{JENKINS_URL}/{_job_path()}/"
    api = queue_url.rstrip("/") + "/api/json"
    for _ in range(tries):
        try:
            r = _HTTP.get(api, auth=_jenkins_auth(), timeout=_TIMEOUT, verify=JENKINS_VERIFY_SSL)
            if r.ok:
                ex = (r.json() or {}).get("executable") or {}
                if ex.get("url"):
                    return _rewrite_to_jenkins_base(str(ex["url"]))
        except Exception:
            pass
        time.sleep(delay)
    return f"{JENKINS_URL}/{_job_path()}/"


def last_build_status() -> str:
    if not (JENKINS_URL and JENKINS_USER and JENKINS_TOKEN):
        return "Jenkins is not configured."
    try:
        r = _HTTP.get(f"{JENKINS_URL}/{_job_path()}/lastBuild/api/json",
                      auth=_jenkins_auth(), timeout=_TIMEOUT, verify=JENKINS_VERIFY_SSL)
        if not r.ok:
            return f"Could not read status (HTTP {r.status_code})."
        d = r.json()
        n, building, result = d.get("number"), d.get("building"), d.get("result")
        state = "🔄 running" if building else {"SUCCESS": "✅ success",
                                              "FAILURE": "❌ failure",
                                              "ABORTED": "⏹️ aborted"}.get(result, result or "unknown")
        return f"Build #{n}: {state}\n{_rewrite_to_jenkins_base(d.get('url', ''))}"
    except Exception as e:
        return f"Status check failed: {e}"


# ---------------------------------------------------------------------------
# Build monitoring + prod-approval via chat (no manual Jenkins UI).
# All outbound: the bridge polls Jenkins and proceeds/aborts the input step.
# ---------------------------------------------------------------------------
_GATE_STAGE = os.getenv("APPROVAL_STAGE", "Approve prod deploy").strip()
_INPUT_ID = os.getenv("APPROVAL_INPUT_ID", "PromoteToProd").strip()
# Approving a PROD deploy must be EXPLICIT. A bare "yes"/"ok"/"oo"/"sige"/"go"/"no"
# is usually an answer to some OTHER question the bot just asked (e.g. "want to see the
# stages?") — treating those as approval silently promotes to prod. So only the card
# buttons or the explicit words below act on the gate; everything else flows to the agent.
_APPROVE_WORDS = {"approve", "approved", "aprub"}
_REJECT_WORDS = {"reject", "rejected", "cancel", "abort"}
_pending_lock = threading.Lock()
_pending_approvals: Dict[str, Dict[str, str]] = {}   # chat_id -> {build_url, input_id, reply_to}


def _build_state(build_url: str) -> Tuple[Optional[bool], Optional[str]]:
    """Return (building, result) for a build."""
    try:
        r = _HTTP.get(build_url.rstrip("/") + "/api/json?tree=building,result",
                      auth=_jenkins_auth(), timeout=_TIMEOUT, verify=JENKINS_VERIFY_SSL)
        if r.ok:
            d = r.json()
            return d.get("building"), d.get("result")
    except Exception:
        pass
    return None, None


def _wfapi_stages(build_url: str) -> List[Dict[str, Any]]:
    try:
        r = _HTTP.get(build_url.rstrip("/") + "/wfapi/describe",
                      auth=_jenkins_auth(), timeout=_TIMEOUT, verify=JENKINS_VERIFY_SSL)
        if r.ok:
            return (r.json() or {}).get("stages") or []
    except Exception:
        pass
    return []


def jenkins_input(build_url: str, input_id: str, approve: bool) -> Tuple[bool, str]:
    """Proceed (approve) or abort (reject) a pending input step."""
    verb = "proceedEmpty" if approve else "abort"
    url = f"{build_url.rstrip('/')}/input/{quote(input_id)}/{verb}"
    try:
        r = _HTTP.post(url, auth=_jenkins_auth(), headers=_jenkins_crumb(),
                       timeout=_TIMEOUT, verify=JENKINS_VERIFY_SSL)
    except Exception as e:
        return False, str(e)
    if r.status_code in (200, 201, 302):
        return True, ""
    return False, f"HTTP {r.status_code}: {(r.text or '')[:200]}"


def jenkins_console_tail(build_url: str, lines: int = 40, max_chars: int = 2500) -> str:
    """Last N lines of a build's console log (truncated for chat)."""
    if not build_url:
        return ""
    try:
        r = _HTTP.get(build_url.rstrip("/") + "/consoleText",
                      auth=_jenkins_auth(), timeout=_TIMEOUT, verify=JENKINS_VERIFY_SSL)
        if not r.ok:
            return ""
        tail = "\n".join((r.text or "").splitlines()[-lines:])
        return tail[-max_chars:] if len(tail) > max_chars else tail
    except Exception:
        return ""


def last_build_console() -> str:
    tail = jenkins_console_tail(f"{JENKINS_URL}/{_job_path()}/lastBuild/")
    return tail or "No logs available."


_notified_lock = threading.Lock()
_notified_finals: set = set()


def _notify_final(chat_id: str, result: str, build_url: str, reply_to: str = "") -> None:
    # Only announce the final result once per build (monitor + post-approve poller
    # both watch the same build and would otherwise both post "Done").
    with _notified_lock:
        if build_url in _notified_finals:
            return
        _notified_finals.add(build_url)
        if len(_notified_finals) > 500:
            _notified_finals.clear()
    msg = {"SUCCESS": "🚀 Done — deployed to prod!",
           "FAILURE": "❌ Pipeline failed.",
           "ABORTED": "⏹️ Build aborted."}.get(result, f"Result: {result}")
    tail = jenkins_console_tail(build_url)
    text = f"{msg}\n{build_url}" + (f"\n\n--- last log lines ---\n{tail}" if tail else "")
    color = {"SUCCESS": "green", "FAILURE": "red", "ABORTED": "grey"}.get(result, "blue")
    body = build_url + (f"\n\n**last log lines**\n{tail}" if tail else "")
    if not post_card(chat_id, _card(msg, color, body), reply_to):
        _say(chat_id, text, reply_to)


def _poll_final(build_url: str, chat_id: str, reply_to: str = "", tries: int = 90) -> None:
    for _ in range(tries):
        time.sleep(10)
        _building, result = _build_state(build_url)
        if result:
            _notify_final(chat_id, result, build_url, reply_to)
            return


def _send_approval_prompt(chat_id: str, build_url: str, reply_to: str = "") -> None:
    base = {"build_url": build_url, "input_id": _INPUT_ID, "chat_id": chat_id, "reply_to": reply_to}
    buttons = [
        {"tag": "button", "text": {"tag": "plain_text", "content": "✅ Approve"},
         "type": "primary", "value": {**base, "act": "approve"}},
        {"tag": "button", "text": {"tag": "plain_text", "content": "❌ Reject"},
         "type": "danger", "value": {**base, "act": "reject"}},
    ]
    body = (f"Deployed to dev and tests passed.\n**Deploy to PROD?**\n{build_url}\n\n"
            "_or reply_ `approve` / `reject`")
    if not post_card(chat_id, _card("⏸️ Approve prod deploy?", "orange", body, buttons), reply_to):
        _say(chat_id, "⏸️ Deployed to dev and tests passed.\n"
                      "Deploy to PROD? — reply \"approve\" or \"reject\".\n" + build_url, reply_to)


def _ensure_build_url(build_url: str) -> str:
    """If build_url has no build number (resolve fell back to the job URL), get the
    real build URL from lastBuild — otherwise wfapi/api poll the wrong (job) endpoint."""
    if re.search(r"/\d+/?$", build_url or ""):
        return build_url
    try:
        r = _HTTP.get(f"{JENKINS_URL}/{_job_path()}/lastBuild/api/json?tree=url",
                      auth=_jenkins_auth(), timeout=_TIMEOUT, verify=JENKINS_VERIFY_SSL)
        if r.ok:
            u = (r.json() or {}).get("url")
            if u:
                return _rewrite_to_jenkins_base(u)
    except Exception:
        pass
    return build_url


def _monitor_build(build_url: str, chat_id: str, reply_to: str = "") -> None:
    """Poll a build: prompt for approval at the prod gate, and report the final result."""
    build_url = _ensure_build_url(build_url)
    log.info("monitor start build_url=%s", build_url)
    gate_notified = False
    logged_stages = False
    for _ in range(180):  # ~30 min to reach the gate / finish
        time.sleep(10)
        _building, result = _build_state(build_url)
        if result:
            _notify_final(chat_id, result, build_url, reply_to)
            with _pending_lock:
                _pending_approvals.pop(chat_id, None)
            return
        stages = _wfapi_stages(build_url)
        if stages and not logged_stages:
            log.info("monitor stages: %s", [(s.get("name"), s.get("status")) for s in stages])
            logged_stages = True
        if not gate_notified:
            for st in stages:
                if st.get("name") == _GATE_STAGE and (st.get("status") or "").upper() == "PAUSED_PENDING_INPUT":
                    with _pending_lock:
                        _pending_approvals[chat_id] = {"build_url": build_url,
                                                       "input_id": _INPUT_ID, "reply_to": reply_to}
                    _send_approval_prompt(chat_id, build_url, reply_to)
                    gate_notified = True
                    break
    # timed out; leave the pending approval so a later "approve" reply still works.


def _maybe_approval(text: str, chat_id: str, open_id: str, reply_to: str = "") -> bool:
    """If this chat has a pending prod approval and the reply is yes/no, act on it."""
    with _pending_lock:
        pend = _pending_approvals.get(chat_id)
    if not pend:
        return False
    words = _MENTION_RE.sub("", text or "").strip().lower().replace("!", " ").replace(".", " ").split()
    first = words[0] if words else ""
    if first not in _APPROVE_WORDS and first not in _REJECT_WORDS:
        return False
    if not _authorized(chat_id, open_id):
        _say(chat_id, "⛔ Not authorized to approve/reject.", reply_to)
        return True
    approve = first in _APPROVE_WORDS
    ok, err = jenkins_input(pend["build_url"], pend["input_id"], approve)
    with _pending_lock:
        _pending_approvals.pop(chat_id, None)
    if not ok:
        _say(chat_id, f"❌ Couldn't {'approve' if approve else 'reject'}: {err}", reply_to)
        return True
    if approve:
        _say(chat_id, "✅ Approved — deploying to prod now 🚀", reply_to)
        threading.Thread(target=_poll_final, args=(pend["build_url"], chat_id, reply_to), daemon=True).start()
    else:
        _say(chat_id, "⏹️ Cancelled the prod deploy.", reply_to)
    return True


# ---------------------------------------------------------------------------
# Command parsing
# ---------------------------------------------------------------------------
_TRUEISH = {"on": "true", "true": "true", "yes": "true", "1": "true"}
_FALSEISH = {"off": "false", "false": "false", "no": "false", "0": "false"}


def parse_command(text: str) -> Optional[Tuple[str, Dict[str, str]]]:
    """Return (action, jenkins_params) or None if not a command for us."""
    text = (text or "").strip()
    if not text.startswith(CMD_PREFIX):
        # Dedicated bot: a plain @mention message → the Jenkins agent (tools + reasoning).
        if NL_MODE and text:
            return ("agent", {"text": text})
        return None
    body = text[len(CMD_PREFIX):].strip()
    if not body:
        return None
    parts = body.split()
    action = parts[0].lower()
    rest = parts[1:]

    if action in ("promote", "build", "deploy"):
        params = dict(DEFAULT_PARAMS)
        for tok in rest:
            if "=" in tok:
                k, v = tok.split("=", 1)
                real = PARAM_ALIASES.get(k.strip().lower())
                if not real:
                    continue
                v = v.strip()
                if real in ("RUN_LIVE_LARK_TESTS", "STRICT_LINT", "STRICT_TYPECHECK"):
                    v = _TRUEISH.get(v.lower(), _FALSEISH.get(v.lower(), v))
                params[real] = v
            else:
                params["DEV_BRANCH"] = tok.strip()  # first bare token = branch
        return ("trigger", params)

    # Natural language: "/jenkins how long did build 33 run" -> Jenkins agent.
    if action in ("jenkins", "ask"):
        return ("agent", {"text": " ".join(rest)})

    if action == "status":
        return ("status", {})
    if action in ("logs", "log", "console"):
        return ("logs", {})
    if action in ("help", "?"):
        return ("help", {})
    return None


_REAL_PARAMS = {"DEV_BRANCH", "PROD_BRANCH", "RUN_LIVE_LARK_TESTS",
                "ON_CONFLICT", "STRICT_LINT", "STRICT_TYPECHECK"}


HELP_TEXT = (
    "🤖 Jenkins bot commands:\n"
    f"  {CMD_PREFIX}promote [branch] [key=value ...]  — run the pipeline\n"
    f"  {CMD_PREFIX}jenkins <natural language>        — describe it, AI figures it out\n"
    f"  {CMD_PREFIX}status                            — last build result\n"
    f"  {CMD_PREFIX}logs                              — last build console log\n"
    f"  {CMD_PREFIX}help                              — this help\n"
    "keys: branch, prod_branch, tests=off, conflict=prefer-dev, strict_lint=on, strict_typecheck=on\n"
    f"e.g.  {CMD_PREFIX}promote main tests=off conflict=prefer-dev\n"
    f"e.g.  {CMD_PREFIX}jenkins ideploy mo yung dev pero skip tests"
)


# ---------------------------------------------------------------------------
# Webhook
# ---------------------------------------------------------------------------
def _authorized(chat_id: str, open_id: str) -> bool:
    if ALLOWED_CHAT_IDS and chat_id not in ALLOWED_CHAT_IDS:
        return False
    if ALLOWED_OPEN_IDS and open_id not in ALLOWED_OPEN_IDS:
        return False
    return True


def _do_trigger(params: Dict[str, str], chat_id: str, ack: Optional[str] = None,
                reply_to: str = "") -> None:
    summary = " ".join(f"{k}={v}" for k, v in params.items())
    _say(chat_id, ack or f"🚀 Triggering Jenkins ({summary}) ...", reply_to)
    ok, info = trigger_build(params)
    if not ok:
        _say(chat_id, f"❌ Could not start build.\n{info}", reply_to)
        return
    build_url = resolve_build_url(info, tries=12, delay=1.5)
    _say(chat_id, f"✅ Build started: {build_url}\nMonitoring it — I'll ping you when it's ready to approve. ⏳", reply_to)
    threading.Thread(target=_monitor_build, args=(build_url, chat_id, reply_to), daemon=True).start()


def _handle_command(action: str, params: Dict[str, str], chat_id: str,
                    reply_to: str = "", open_id: str = "") -> None:
    if action == "agent":
        _agent_answer(params.get("text", ""), chat_id, reply_to, open_id)
        return
    if action == "help":
        _say(chat_id, HELP_TEXT, reply_to)
        return
    if action == "status":
        _say(chat_id, last_build_status(), reply_to)
        return
    if action == "logs":
        _say(chat_id, last_build_console(), reply_to)
        return
    if action == "trigger":
        _do_trigger(params, chat_id, reply_to=reply_to)
        return
    if action == "llm":
        if not llm.available():
            _say(chat_id, "🤖 LLM not configured (set CLAUDE_CODE_OAUTH_TOKEN or GROQ_API_KEY).", reply_to)
            return
        intent = llm.interpret(params.get("text", "")) or {}
        act = (intent.get("action") or "").strip().lower()
        reply = (intent.get("reply") or "").strip()
        p = intent.get("params") or {}
        if act in ("", "none"):
            _say(chat_id, reply or "🤔 Hindi ko na-gets bilang Jenkins request. Subukan: 'ideploy mo yung main'.", reply_to)
            return
        if act == "status":
            if reply:
                _say(chat_id, reply, reply_to)
            _say(chat_id, last_build_status(), reply_to)
            return
        if act == "logs":
            if reply:
                _say(chat_id, reply, reply_to)
            _say(chat_id, last_build_console(), reply_to)
            return
        if act == "help":
            _say(chat_id, reply or HELP_TEXT, reply_to)
            return
        if act == "promote":
            jp = dict(DEFAULT_PARAMS)
            for k, v in p.items():
                if k in _REAL_PARAMS:
                    jp[k] = str(v)
            _do_trigger(jp, chat_id, ack=reply or None, reply_to=reply_to)
            return
        _say(chat_id, reply or f"🤔 Unknown action: {act}", reply_to)


# ---------------------------------------------------------------------------
# Agentic mode: Claude with Jenkins tools — answers questions AND performs actions.
# ---------------------------------------------------------------------------
def _fmt_ms(ms) -> str:
    try:
        s = int(ms) / 1000.0
    except (TypeError, ValueError):
        return "?"
    if s < 60:
        return f"{s:.0f}s"
    m, sec = divmod(int(s), 60)
    if m < 60:
        return f"{m}m {sec}s"
    h, m = divmod(m, 60)
    return f"{h}h {m}m"


def _build_url_for(ref) -> str:
    r = str(ref or "last").strip().lstrip("#").lower()
    if r.isdigit():
        return f"{JENKINS_URL}/{_job_path()}/{r}"
    return f"{JENKINS_URL}/{_job_path()}/lastBuild"


_COMMIT_UNDER_TEST_RE = re.compile(r"Commit under test:\s*([0-9a-f]{7,40})", re.IGNORECASE)


def _build_commit(build_url: str) -> Dict[str, str]:
    """Real git commit the build TESTED (the dev commit under promotion), authoritative.

    Preference order:
      1. The pipeline's own console marker `Commit under test: <sha>` (Jenkinsfile
         Checkout stage) — unambiguous, and unaffected by the later `git fetch prod`
         / merge in the Promote stage.
      2. The git plugin's BuildData (lastBuiltRevision) as a fallback.

    Returns {"sha": <full sha>, "branch": <name>} or {}. Never guess a commit — this
    is the only authoritative source the agent has (an LLM eyeballing the raw console
    misreads it)."""
    # 1. Explicit "Commit under test:" marker (near the top of the log, so read full text).
    try:
        r = _HTTP.get(build_url.rstrip("/") + "/consoleText",
                      auth=_jenkins_auth(), timeout=_TIMEOUT, verify=JENKINS_VERIFY_SSL)
        if r.ok:
            m = _COMMIT_UNDER_TEST_RE.search(r.text or "")
            if m:
                return {"sha": m.group(1), "branch": ""}
    except Exception:
        pass
    # 2. Fallback: git plugin BuildData. Prefer a revision on a dev branch (avoid the
    #    prod fetch's revision from the Promote stage) but accept the first if unsure.
    try:
        r = _HTTP.get(build_url.rstrip("/") +
                      "/api/json?tree=actions[lastBuiltRevision[SHA1,branch[name]]]",
                      auth=_jenkins_auth(), timeout=_TIMEOUT, verify=JENKINS_VERIFY_SSL)
        if r.ok:
            first: Dict[str, str] = {}
            for a in (r.json() or {}).get("actions") or []:
                rev = (a or {}).get("lastBuiltRevision") or {}
                sha = rev.get("SHA1")
                if not sha:
                    continue
                branches = rev.get("branch") or []
                name = branches[0].get("name") if branches else ""
                cand = {"sha": sha, "branch": name or ""}
                if not first:
                    first = cand
                if name and "prod" not in name.lower():
                    return cand
            return first
    except Exception:
        pass
    return {}


def _tool_get_build(inp: Dict[str, Any]) -> str:
    url = _build_url_for(inp.get("build"))
    try:
        r = _HTTP.get(url + "/api/json?tree=number,result,building,duration,estimatedDuration,timestamp,url",
                      auth=_jenkins_auth(), timeout=_TIMEOUT, verify=JENKINS_VERIFY_SSL)
        if not r.ok:
            return f"error: HTTP {r.status_code}"
        d = r.json()
        dur = (f"running (~{_fmt_ms(d.get('estimatedDuration'))} est)"
               if d.get("building") else _fmt_ms(d.get("duration")))
        commit = _build_commit(_rewrite_to_jenkins_base(d.get("url", "")) or url)
        out = {"number": d.get("number"), "result": d.get("result"),
               "building": d.get("building"), "duration": dur,
               "url": _rewrite_to_jenkins_base(d.get("url", ""))}
        if commit.get("sha"):
            out["commit"] = commit["sha"]
            out["commit_short"] = commit["sha"][:12]
            if commit.get("branch"):
                out["branch"] = commit["branch"]
        return json.dumps(out)
    except Exception as e:
        return f"error: {e}"


def _tool_get_commit(inp: Dict[str, Any]) -> str:
    commit = _build_commit(_build_url_for(inp.get("build")))
    if not commit.get("sha"):
        return "no commit recorded for this build (git plugin data unavailable)"
    return json.dumps({"commit": commit["sha"], "commit_short": commit["sha"][:12],
                       "branch": commit.get("branch", "")})


def _tool_get_stages(inp: Dict[str, Any]) -> str:
    stages = _wfapi_stages(_build_url_for(inp.get("build")))
    return json.dumps([{"name": s.get("name"), "status": s.get("status"),
                        "duration": _fmt_ms(s.get("durationMillis"))} for s in stages])


def _tool_get_console(inp: Dict[str, Any]) -> str:
    return jenkins_console_tail(_build_url_for(inp.get("build")),
                                lines=int(inp.get("lines") or 40)) or "no logs"


def _tool_list_builds(inp: Dict[str, Any]) -> str:
    count = max(1, min(int(inp.get("count") or 5), 20))
    try:
        r = _HTTP.get(f"{JENKINS_URL}/{_job_path()}/api/json?tree=builds[number,result,duration,building]{{0,{count}}}",
                      auth=_jenkins_auth(), timeout=_TIMEOUT, verify=JENKINS_VERIFY_SSL)
        if not r.ok:
            return f"error: HTTP {r.status_code}"
        builds = (r.json() or {}).get("builds") or []
        return json.dumps([{"number": b.get("number"), "result": b.get("result"),
                            "building": b.get("building"), "duration": _fmt_ms(b.get("duration"))}
                           for b in builds])
    except Exception as e:
        return f"error: {e}"


def _tool_promote(inp: Dict[str, Any], chat_id: str, reply_to: str, open_id: str) -> str:
    if not _authorized(chat_id, open_id):
        return "not authorized to trigger builds from this chat/user"
    params = dict(DEFAULT_PARAMS)
    if inp.get("branch"):
        params["DEV_BRANCH"] = str(inp["branch"])
    if str(inp.get("tests", "")).lower() in ("off", "false", "no"):
        params["RUN_LIVE_LARK_TESTS"] = "false"
    if inp.get("conflict"):
        params["ON_CONFLICT"] = str(inp["conflict"])
    ok, info = trigger_build(params)
    if not ok:
        return f"failed to trigger: {info}"
    build_url = resolve_build_url(info, tries=12, delay=1.5)
    threading.Thread(target=_monitor_build, args=(build_url, chat_id, reply_to), daemon=True).start()
    return f"triggered; monitoring started; the pipeline will ask for prod approval in chat. url={build_url}"


def _github_get(path: str, params: Optional[Dict[str, Any]] = None) -> Tuple[Optional[Any], str]:
    headers = {"Accept": "application/vnd.github+json", "User-Agent": "lark-jenkins-bridge"}
    if GITHUB_TOKEN:
        headers["Authorization"] = f"Bearer {GITHUB_TOKEN}"
    try:
        r = _HTTP.get(f"{GITHUB_API}/{path.lstrip('/')}", headers=headers,
                      params=params, timeout=_TIMEOUT)
    except Exception as e:
        return None, f"request failed: {e}"
    if r.status_code != 200:
        return None, f"HTTP {r.status_code}: {(r.text or '')[:150]}"
    try:
        return r.json(), ""
    except ValueError:
        return None, "bad json"


def _fmt_gh_commit(c: Dict[str, Any]) -> Dict[str, Any]:
    commit = c.get("commit") or {}
    author = commit.get("author") or {}
    lines = (commit.get("message") or "").strip().splitlines()
    sha = c.get("sha") or ""
    return {"sha": sha, "sha_short": sha[:12], "message": lines[0] if lines else "",
            "author": author.get("name", ""), "date": author.get("date", "")}


def _tool_get_repo_head(inp: Dict[str, Any]) -> str:
    """Latest commit on a branch of the source (dev) repo, straight from GitHub."""
    branch = str(inp.get("branch") or "main").strip() or "main"
    data, err = _github_get(f"repos/{GITHUB_DEV_REPO}/commits/{quote(branch, safe='')}")
    if err or not isinstance(data, dict):
        return f"error: {err or 'no data'}"
    return json.dumps({"repo": GITHUB_DEV_REPO, "branch": branch, **_fmt_gh_commit(data)})


def _tool_get_repo_commit(inp: Dict[str, Any]) -> str:
    """Details (message, author, date, files) of one commit in the source (dev) repo."""
    sha = str(inp.get("sha") or "").strip()
    if not sha:
        return "error: need a commit sha"
    data, err = _github_get(f"repos/{GITHUB_DEV_REPO}/commits/{quote(sha, safe='')}")
    if err or not isinstance(data, dict):
        return f"error: {err or 'no data'}"
    out = _fmt_gh_commit(data)
    out["repo"] = GITHUB_DEV_REPO
    out["files_changed"] = [f.get("filename") for f in (data.get("files") or [])][:20]
    return json.dumps(out)


_AGENT_TOOLS = [
    {"name": "get_build", "description": "Get one build's info: number, result, whether running, duration, url, and the git commit it built (commit/commit_short/branch). Use build='last' for the most recent, or a number like '33'.",
     "input_schema": {"type": "object", "properties": {"build": {"type": "string"}}, "required": ["build"]}},
    {"name": "get_commit", "description": "Get the exact git commit SHA (and branch) a build tested/deployed. Use this whenever the user asks which commit a build ran — never guess a SHA.",
     "input_schema": {"type": "object", "properties": {"build": {"type": "string"}}, "required": ["build"]}},
    {"name": "get_stages", "description": "Get a build's pipeline stages, each with status and duration.",
     "input_schema": {"type": "object", "properties": {"build": {"type": "string"}}, "required": ["build"]}},
    {"name": "get_console", "description": "Get the tail of a build's console log.",
     "input_schema": {"type": "object", "properties": {"build": {"type": "string"}, "lines": {"type": "integer"}}, "required": ["build"]}},
    {"name": "list_builds", "description": "List recent builds with number, result, duration.",
     "input_schema": {"type": "object", "properties": {"count": {"type": "integer"}}}},
    {"name": "get_repo_head", "description": "Latest commit on a branch of the SOURCE dev repo (from GitHub, not Jenkins). Use to check the current dev HEAD or whether a build's commit is up to date. Default branch 'main'.",
     "input_schema": {"type": "object", "properties": {"branch": {"type": "string"}}}},
    {"name": "get_repo_commit", "description": "Details of one commit in the SOURCE dev repo (message, author, date, files changed). Give the sha.",
     "input_schema": {"type": "object", "properties": {"sha": {"type": "string"}}, "required": ["sha"]}},
    {"name": "promote", "description": "Trigger the pipeline (test -> dev deploy -> prod approval). Optional: branch (default main), tests ('on'/'off'), conflict ('fail'/'prefer-dev').",
     "input_schema": {"type": "object", "properties": {"branch": {"type": "string"}, "tests": {"type": "string"}, "conflict": {"type": "string"}}}},
]

_AGENT_SYSTEM = (
    "You are the Jenkins ops agent for the pipeline 'DEVOPS_CP/BOT_UPGRADE/p1p0_bot_update' "
    "(it deploys the lark-ops-ai-dev bot: test -> deploy to dev -> approve -> deploy to prod). "
    "Use the tools to answer questions and perform actions — never invent data, always call a tool "
    "to get real values. NEVER guess or fabricate a git commit SHA: if the user asks which commit a "
    "build ran, call get_commit (or get_build) and report the exact SHA it returns; if none is "
    "returned, say the commit isn't recorded — do not make one up. "
    "You can also read the SOURCE dev repo directly from GitHub: get_repo_head (current "
    "commit on a dev branch) and get_repo_commit (details of a sha). Use these to compare "
    "what a build ran vs. the current dev HEAD (e.g. 'build 73 is N commits behind'). "
    "Build refs may be '#33' or '33'; 'last' means the most recent build. "
    "Be concise and reply in English. When you trigger a promote, tell the user the pipeline will "
    "ask for prod approval in chat (reply 'approve'/'reject')."
)


def _run_agent_tool(name: str, inp: Dict[str, Any], chat_id: str, reply_to: str, open_id: str) -> str:
    try:
        if name == "get_build":
            return _tool_get_build(inp)
        if name == "get_commit":
            return _tool_get_commit(inp)
        if name == "get_stages":
            return _tool_get_stages(inp)
        if name == "get_console":
            return _tool_get_console(inp)
        if name == "list_builds":
            return _tool_list_builds(inp)
        if name == "get_repo_head":
            return _tool_get_repo_head(inp)
        if name == "get_repo_commit":
            return _tool_get_repo_commit(inp)
        if name == "promote":
            return _tool_promote(inp, chat_id, reply_to, open_id)
    except Exception as e:
        return f"error running {name}: {e}"
    return f"unknown tool {name}"


def _agent_answer(user_text: str, chat_id: str, reply_to: str = "", open_id: str = "") -> None:
    if not llm.anthropic_available():
        _handle_command("llm", {"text": user_text}, chat_id, reply_to)  # simple fallback
        return
    messages: List[Dict[str, Any]] = [{"role": "user", "content": user_text}]
    for _ in range(6):
        resp = llm.messages_api(messages, system=_AGENT_SYSTEM, tools=_AGENT_TOOLS, max_tokens=1024)
        if not resp:
            _say(chat_id, "🤖 Sorry, I hit an error talking to the model.", reply_to)
            return
        content = resp.get("content") or []
        tool_uses = [b for b in content if isinstance(b, dict) and b.get("type") == "tool_use"]
        if resp.get("stop_reason") == "tool_use" and tool_uses:
            messages.append({"role": "assistant", "content": content})
            results = []
            for tu in tool_uses:
                out = _run_agent_tool(tu.get("name"), tu.get("input") or {}, chat_id, reply_to, open_id)
                results.append({"type": "tool_result", "tool_use_id": tu.get("id"), "content": out})
            messages.append({"role": "user", "content": results})
            continue
        text = "\n".join(b.get("text", "") for b in content
                         if isinstance(b, dict) and b.get("type") == "text").strip()
        _say(chat_id, text or "✅ done", reply_to)
        return
    _say(chat_id, "🤖 (stopped after too many steps)", reply_to)


@app.get("/healthz")
def healthz():
    return {"ok": True, "job": JENKINS_JOB}


@app.post("/command")
async def command(req: Request, background: BackgroundTasks):
    """
    Forward endpoint for the co-located dev bot. The dev bot's /lark/webhook
    detects a "/jenkins" / "/promote" message and POSTs the already-decrypted
    fields here (over localhost) instead of parsing Jenkins commands itself.

    Body: {"text": "/promote main", "chat_id": "oc_...", "open_id": "ou_..."}
    """
    try:
        data = await req.json()
    except Exception:
        return {"code": 400, "msg": "bad request"}
    text = _MENTION_RE.sub("", data.get("text") or "").strip()
    chat_id = (data.get("chat_id") or "").strip()
    open_id = (data.get("open_id") or "").strip()
    message_id = (data.get("message_id") or "").strip()
    if _maybe_approval(text, chat_id, open_id, message_id):
        return {"code": 0}
    parsed = parse_command(text)
    if not parsed or not chat_id:
        return {"code": 0}
    action, params = parsed
    if action in ("trigger", "llm") and not _authorized(chat_id, open_id):
        _say(chat_id, "⛔ Not authorized to trigger builds from this chat/user.", message_id)
        return {"code": 0}
    background.add_task(_handle_command, action, params, chat_id, message_id, open_id)
    return {"code": 0}


@app.post("/lark/webhook")
async def lark_webhook(req: Request, background: BackgroundTasks):
    try:
        body = await req.json()
    except Exception:
        return {"code": 400, "msg": "bad request"}

    if "encrypt" in body:
        if not LARK_ENCRYPT_KEY:
            return {"code": 400, "msg": "encrypted payload but no LARK_ENCRYPT_KEY"}
        try:
            body = decrypt_lark_event(body["encrypt"], LARK_ENCRYPT_KEY)
        except Exception as e:
            log.error("decrypt failed: %s", e)
            return {"code": 400, "msg": "decrypt failed"}

    # URL verification handshake (Lark console "Save").
    if body.get("type") == "url_verification":
        return {"challenge": body.get("challenge")}

    # Optional verification-token check (schema 1.0 token / 2.0 header.token).
    if LARK_VERIFICATION_TOKEN:
        tok = body.get("token") or ((body.get("header") or {}).get("token"))
        if tok and tok != LARK_VERIFICATION_TOKEN:
            log.warning("verification token mismatch; ignoring event")
            return {"code": 0}

    header = body.get("header") or {}
    event = body.get("event") or {}
    event_type = header.get("event_type") or body.get("event", {}).get("type") or ""

    if event_type == "im.message.receive_v1":
        text = extract_text(event)
        msg = event.get("message") or {}
        if _is_stale(msg.get("create_time") or "") or _is_duplicate(msg.get("message_id") or ""):
            return {"code": 0}
        chat_id = msg.get("chat_id") or ""
        message_id = msg.get("message_id") or ""
        sender = ((event.get("sender") or {}).get("sender_id") or {})
        open_id = sender.get("open_id") or ""
        if _maybe_approval(text, chat_id, open_id, message_id):
            return {"code": 0}
        parsed = parse_command(text)
        if not parsed:
            return {"code": 0}
        action, params = parsed
        if action in ("trigger", "llm") and not _authorized(chat_id, open_id):
            _say(chat_id, "⛔ Not authorized to trigger builds from this chat/user.", message_id)
            return {"code": 0}
        post_reaction(message_id)
        background.add_task(_handle_command, action, params, chat_id, message_id, open_id)
        return {"code": 0}

    return {"code": 0}


# ---------------------------------------------------------------------------
# Lark long-connection (WebSocket) — no public webhook needed.
# The bridge connects OUT to Lark and receives im.message.receive_v1 events.
# Enable it by setting LARK_WS=1 (default on when app creds exist).
# ---------------------------------------------------------------------------
_seen_lock = threading.Lock()
_seen_ids: List[str] = []
_seen_set: set = set()


_MAX_MSG_AGE = int(os.getenv("MAX_MSG_AGE_SEC", "120"))


def _is_stale(create_time_ms: str) -> bool:
    """True if the message is older than MAX_MSG_AGE — guards against Lark replaying
    old messages on reconnect/restart (phantom triggers)."""
    try:
        ts = int(create_time_ms) / 1000.0
    except (TypeError, ValueError):
        return False  # unknown timestamp → don't skip
    return (time.time() - ts) > _MAX_MSG_AGE


def _is_duplicate(message_id: str) -> bool:
    """True if this message_id was already handled (guards against Lark redelivery)."""
    if not message_id:
        return False
    with _seen_lock:
        if message_id in _seen_set:
            return True
        _seen_set.add(message_id)
        _seen_ids.append(message_id)
        if len(_seen_ids) > 1000:  # bound memory
            for old in _seen_ids[:500]:
                _seen_set.discard(old)
            del _seen_ids[:500]
    return False


def _ws_dispatch(text: str, chat_id: str, open_id: str, message_id: str = "") -> None:
    if _is_duplicate(message_id):
        log.info("LARK_WS skip duplicate message_id=%s", message_id)
        return
    if _maybe_approval(text, chat_id, open_id, message_id):
        return
    text = _MENTION_RE.sub("", text or "").strip()
    parsed = parse_command(text)
    if not parsed or not chat_id:
        return
    action, params = parsed
    log.info("LARK_WS cmd action=%s chat_id=%s open_id=%s text=%r", action, chat_id, open_id, text)
    if action in ("trigger", "llm") and not _authorized(chat_id, open_id):
        _say(chat_id, "⛔ Not authorized to trigger builds from this chat/user.", message_id)
        return
    post_reaction(message_id)  # 👍 acknowledge the user's message
    _handle_command(action, params, chat_id, message_id, open_id)


def _on_card_action(data) -> None:
    """Handle Approve/Reject button clicks from an interactive card."""
    try:
        ev = getattr(data, "event", None)
        action = getattr(ev, "action", None)
        value = getattr(action, "value", None)
        if isinstance(value, str):
            try:
                value = json.loads(value)
            except Exception:
                value = {}
        value = value or {}
        act = value.get("act")
        if act not in ("approve", "reject"):
            return
        build_url = value.get("build_url") or ""
        input_id = value.get("input_id") or _INPUT_ID
        chat_id = value.get("chat_id") or ""
        reply_to = value.get("reply_to") or ""
        open_id = ""
        op = getattr(ev, "operator", None)
        for attr in ("open_id", "union_id", "user_id"):
            open_id = getattr(op, attr, "") or open_id
            if open_id:
                break
        if not _authorized(chat_id, open_id):
            _say(chat_id, "⛔ Not authorized to approve/reject.", reply_to)
            return
        approve = act == "approve"
        ok, err = jenkins_input(build_url, input_id, approve)
        with _pending_lock:
            _pending_approvals.pop(chat_id, None)
        if not ok:
            _say(chat_id, f"❌ Couldn't {act}: {err}", reply_to)
            return
        if approve:
            _say(chat_id, "✅ Approved — deploying to prod now 🚀", reply_to)
            threading.Thread(target=_poll_final, args=(build_url, chat_id, reply_to), daemon=True).start()
        else:
            _say(chat_id, "⏹️ Cancelled the prod deploy.", reply_to)
    except Exception as e:
        log.error("card action error: %s", e)


def _start_ws_client() -> None:
    if (os.getenv("LARK_WS", "1").strip().lower() in ("0", "false", "no", "off")):
        return
    if not (LARK_APP_ID and LARK_APP_SECRET):
        log.warning("LARK_WS: no app creds; long-connection disabled")
        return
    try:
        import threading
        import lark_oapi as lark
    except Exception as e:
        log.warning("LARK_WS: lark_oapi not installed; long-connection disabled: %s", e)
        return

    def _on_message(data) -> None:
        try:
            msg = data.event.message
            if (getattr(msg, "message_type", "") or "") != "text":
                return
            if _is_stale(getattr(msg, "create_time", "") or ""):
                log.info("LARK_WS skip stale message_id=%s", getattr(msg, "message_id", ""))
                return
            content = json.loads(getattr(msg, "content", "") or "{}")
            chat_id = getattr(msg, "chat_id", "") or ""
            message_id = getattr(msg, "message_id", "") or ""
            open_id = ""
            try:
                open_id = data.event.sender.sender_id.open_id or ""
            except Exception:
                pass
            # Run the slow work (LLM, Jenkins, replies) in the background so this
            # handler returns immediately and ACKs the event — otherwise Lark
            # redelivers after ~1 min and the command runs twice.
            threading.Thread(
                target=_ws_dispatch,
                args=(str(content.get("text") or ""), chat_id, open_id, message_id),
                daemon=True,
            ).start()
        except Exception as e:
            log.error("LARK_WS message handler error: %s", e)

    def _noop(_data) -> None:
        return None

    builder = lark.EventDispatcherHandler.builder("", "").register_p2_im_message_receive_v1(_on_message)
    # Silence "processor not found" ERRORs for events we receive but don't act on.
    for _m in ("register_p2_im_message_reaction_created_v1",
               "register_p2_im_message_reaction_deleted_v1",
               "register_p2_im_chat_member_bot_added_v1",
               "register_p2_im_chat_member_bot_deleted_v1"):
        _fn = getattr(builder, _m, None)
        if callable(_fn):
            builder = _fn(_noop)
    # Register the card button (Approve/Reject) handler if the SDK supports it via events.
    _card_registered = False
    for _cm in ("register_p2_card_action_trigger", "register_p2_card_action_trigger_v1",
                "register_p2_application_bot_menu_v6"):
        _cfn = getattr(builder, _cm, None)
        if callable(_cfn):
            try:
                builder = _cfn(_on_card_action)
                _card_registered = True
                log.info("LARK_WS: card action handler registered via %s", _cm)
                break
            except Exception:
                pass
    if not _card_registered:
        log.warning("LARK_WS: card-action handler not registered — Approve/Reject buttons may "
                    "not work via WebSocket; the 'approve'/'reject' text reply still works.")
    handler = builder.build()
    # International Lark = larksuite; set LARK_DOMAIN env to override (e.g. Feishu).
    domain = (os.getenv("LARK_WS_DOMAIN") or "https://open.larksuite.com").strip()
    client = lark.ws.Client(
        LARK_APP_ID, LARK_APP_SECRET,
        event_handler=handler, domain=domain, log_level=lark.LogLevel.INFO,
    )
    def _run() -> None:
        # Give this thread its own asyncio loop so the ws client doesn't collide
        # with uvicorn's running loop ("event loop is already running").
        try:
            import asyncio
            asyncio.set_event_loop(asyncio.new_event_loop())
        except Exception:
            pass
        client.start()

    threading.Thread(target=_run, daemon=True, name="lark-ws").start()
    log.info("LARK_WS: long-connection client started (domain=%s)", domain)


@app.on_event("startup")
def _on_startup() -> None:
    _start_ws_client()
