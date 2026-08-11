#!/usr/bin/env python3
"""
Jenkins MCP server for the `DEVOPS_CP/BOT_UPGRADE/p1p0_bot_update` pipeline.

Exposes the SAME Jenkins REST calls the ChatOps bridge (`bridge/app.py`) uses, as
Model Context Protocol tools, so an AI assistant (Claude Code, etc.) can query build
status / console / stages / commits directly instead of cloning the dev repo and
re-running the gates by hand.

The read tools mirror `bridge/app.py` byte-for-byte in behaviour:
  _job_path (nested-folder jobs), API-token auth, `Commit under test:` marker parsing,
  wfapi/describe stages, and GitHub source-repo head/commit lookups.

Write tools (trigger a build / approve / reject a prod gate) are DISABLED by default —
this deploys to PROD. Set JENKINS_MCP_ALLOW_WRITES=1 to enable them.

Transport: MCP stdio — a newline-delimited JSON-RPC 2.0 loop implemented here directly,
so there is NO dependency on the `mcp` SDK (which needs Python 3.10+). This runs on the
Python 3.9 that the bridge/servers use. Only `requests` is required (python-dotenv optional).

Config comes from environment variables (same names as the bridge). If a `bridge/.env`
sits next to this repo it is auto-loaded, so the MCP reuses the bridge's creds with no
secret duplication. Override the env file with JENKINS_MCP_ENV_FILE.
"""
from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import quote, urlsplit

import requests

PROTOCOL_VERSION = "2025-06-18"


def _log(msg: str) -> None:
    """Diagnostics MUST go to stderr — stdout is the JSON-RPC channel."""
    print(f"[jenkins-mcp] {msg}", file=sys.stderr, flush=True)


# ---------------------------------------------------------------------------
# Config — reuse the bridge's env (bridge/.env auto-loaded if present)
# ---------------------------------------------------------------------------
def _load_env() -> None:
    try:
        from dotenv import load_dotenv
    except ImportError:
        return
    explicit = os.getenv("JENKINS_MCP_ENV_FILE")
    if explicit:
        load_dotenv(explicit, override=False)
        return
    here = Path(__file__).resolve().parent
    for cand in (here.parent / "bridge" / ".env", here / ".env"):
        if cand.is_file():
            load_dotenv(cand, override=False)


_load_env()

JENKINS_URL = (os.getenv("JENKINS_URL") or "").strip().rstrip("/")
JENKINS_USER = os.getenv("JENKINS_USER", "").strip()
JENKINS_TOKEN = os.getenv("JENKINS_TOKEN", "").strip()
JENKINS_JOB = os.getenv("JENKINS_JOB", "DEVOPS_CP/BOT_UPGRADE/p1p0_bot_update").strip()
JENKINS_VERIFY_SSL = (os.getenv("JENKINS_VERIFY_SSL", "true").strip().lower()
                      not in ("0", "false", "no", "off"))

GITHUB_API = (os.getenv("GITHUB_API_BASE") or "https://api.github.com").strip().rstrip("/")
GITHUB_DEV_REPO = (os.getenv("GITHUB_DEV_REPO") or "Renzel025/lark-ops-ai-dev").strip().strip("/")
GITHUB_TOKEN = os.getenv("GITHUB_TOKEN", "").strip()

ALLOW_WRITES = (os.getenv("JENKINS_MCP_ALLOW_WRITES", "0").strip().lower()
                in ("1", "true", "yes", "on"))
APPROVAL_STAGE = os.getenv("APPROVAL_STAGE", "Approve prod deploy").strip()
APPROVAL_INPUT_ID = os.getenv("APPROVAL_INPUT_ID", "PromoteToProd").strip()
DEFAULT_DEV_BRANCH = os.getenv("DEFAULT_DEV_BRANCH", "main").strip()

_HTTP = requests.Session()
_TIMEOUT = (5, 20)

if not JENKINS_VERIFY_SSL:
    try:
        import urllib3
        urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Jenkins helpers — mirror bridge/app.py
# ---------------------------------------------------------------------------
def _auth() -> Tuple[str, str]:
    return (JENKINS_USER, JENKINS_TOKEN)


def _configured() -> bool:
    return bool(JENKINS_URL and JENKINS_USER and JENKINS_TOKEN)


def _job_path() -> str:
    """Nested-folder-aware job path. JENKINS_JOB may be a single name or a folder path
    ('DEVOPS_CP/BOT_UPGRADE/p1p0_bot_update'); each real segment gets a 'job/' prefix."""
    segs = [s for s in JENKINS_JOB.strip("/").split("/") if s and s != "job"]
    return "/".join("job/" + quote(s) for s in segs)


def _rewrite_to_jenkins_base(url: str) -> str:
    """Jenkins builds URLs from its own configured host (often unreachable); rewrite to
    our reachable JENKINS_URL so links resolve."""
    try:
        parts = urlsplit(url)
        if parts.path:
            return JENKINS_URL + parts.path
    except Exception:
        pass
    return url


def _crumb() -> Dict[str, str]:
    try:
        r = _HTTP.get(f"{JENKINS_URL}/crumbIssuer/api/json", auth=_auth(),
                      timeout=_TIMEOUT, verify=JENKINS_VERIFY_SSL)
        if r.ok:
            d = r.json()
            return {d["crumbRequestField"]: d["crumb"]}
    except Exception:
        pass
    return {}


def _build_url_for(ref: Any) -> str:
    r = str(ref if ref is not None else "last").strip().lstrip("#").lower()
    if r.isdigit():
        return f"{JENKINS_URL}/{_job_path()}/{r}"
    return f"{JENKINS_URL}/{_job_path()}/lastBuild"


def _wfapi_stages(build_url: str) -> List[Dict[str, Any]]:
    try:
        r = _HTTP.get(build_url.rstrip("/") + "/wfapi/describe",
                      auth=_auth(), timeout=_TIMEOUT, verify=JENKINS_VERIFY_SSL)
        if r.ok:
            return (r.json() or {}).get("stages") or []
    except Exception:
        pass
    return []


def _console_tail(build_url: str, lines: int = 40, max_chars: int = 8000) -> str:
    if not build_url:
        return ""
    try:
        r = _HTTP.get(build_url.rstrip("/") + "/consoleText",
                      auth=_auth(), timeout=_TIMEOUT, verify=JENKINS_VERIFY_SSL)
        if not r.ok:
            return ""
        tail = "\n".join((r.text or "").splitlines()[-lines:])
        return tail[-max_chars:] if len(tail) > max_chars else tail
    except Exception:
        return ""


_COMMIT_UNDER_TEST_RE = re.compile(r"Commit under test:\s*([0-9a-f]{7,40})", re.IGNORECASE)


def _build_commit(build_url: str) -> Dict[str, str]:
    """The git commit a build actually TESTED (authoritative). Prefers the pipeline's own
    `Commit under test: <sha>` console marker; falls back to the git-plugin BuildData."""
    try:
        r = _HTTP.get(build_url.rstrip("/") + "/consoleText",
                      auth=_auth(), timeout=_TIMEOUT, verify=JENKINS_VERIFY_SSL)
        if r.ok:
            m = _COMMIT_UNDER_TEST_RE.search(r.text or "")
            if m:
                return {"sha": m.group(1), "branch": ""}
    except Exception:
        pass
    try:
        r = _HTTP.get(build_url.rstrip("/") +
                      "/api/json?tree=actions[lastBuiltRevision[SHA1,branch[name]]]",
                      auth=_auth(), timeout=_TIMEOUT, verify=JENKINS_VERIFY_SSL)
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


def _fmt_ms(ms: Any) -> str:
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


def _github_get(path: str) -> Tuple[Optional[Any], str]:
    headers = {"Accept": "application/vnd.github+json", "User-Agent": "jenkins-mcp"}
    if GITHUB_TOKEN:
        headers["Authorization"] = f"Bearer {GITHUB_TOKEN}"
    try:
        r = _HTTP.get(f"{GITHUB_API}/{path.lstrip('/')}", headers=headers, timeout=_TIMEOUT)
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


# ---------------------------------------------------------------------------
# Tool implementations — each takes an args dict, returns a text string.
# ---------------------------------------------------------------------------
def _tool_get_build(a: Dict[str, Any]) -> str:
    if not _configured():
        return "error: Jenkins not configured (set JENKINS_URL/JENKINS_USER/JENKINS_TOKEN)"
    url = _build_url_for(a.get("build"))
    try:
        r = _HTTP.get(url + "/api/json?tree=number,result,building,duration,estimatedDuration,timestamp,url",
                      auth=_auth(), timeout=_TIMEOUT, verify=JENKINS_VERIFY_SSL)
        if not r.ok:
            return f"error: HTTP {r.status_code}"
        d = r.json()
        dur = (f"running (~{_fmt_ms(d.get('estimatedDuration'))} est)"
               if d.get("building") else _fmt_ms(d.get("duration")))
        commit = _build_commit(_rewrite_to_jenkins_base(d.get("url", "")) or url)
        out: Dict[str, Any] = {"number": d.get("number"), "result": d.get("result"),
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


def _tool_get_commit(a: Dict[str, Any]) -> str:
    if not _configured():
        return "error: Jenkins not configured"
    commit = _build_commit(_build_url_for(a.get("build")))
    if not commit.get("sha"):
        return "no commit recorded for this build (marker/git-plugin data unavailable)"
    return json.dumps({"commit": commit["sha"], "commit_short": commit["sha"][:12],
                       "branch": commit.get("branch", "")})


def _tool_get_stages(a: Dict[str, Any]) -> str:
    if not _configured():
        return "error: Jenkins not configured"
    stages = _wfapi_stages(_build_url_for(a.get("build")))
    return json.dumps([{"name": s.get("name"), "status": s.get("status"),
                        "duration": _fmt_ms(s.get("durationMillis"))} for s in stages])


def _tool_get_console(a: Dict[str, Any]) -> str:
    if not _configured():
        return "error: Jenkins not configured"
    return _console_tail(_build_url_for(a.get("build")),
                         lines=max(1, int(a.get("lines") or 60))) or "no logs"


def _tool_list_builds(a: Dict[str, Any]) -> str:
    if not _configured():
        return "error: Jenkins not configured"
    count = max(1, min(int(a.get("count") or 5), 20))
    try:
        r = _HTTP.get(f"{JENKINS_URL}/{_job_path()}/api/json?tree=builds[number,result,duration,building]{{0,{count}}}",
                      auth=_auth(), timeout=_TIMEOUT, verify=JENKINS_VERIFY_SSL)
        if not r.ok:
            return f"error: HTTP {r.status_code}"
        builds = (r.json() or {}).get("builds") or []
        return json.dumps([{"number": b.get("number"), "result": b.get("result"),
                            "building": b.get("building"), "duration": _fmt_ms(b.get("duration"))}
                           for b in builds])
    except Exception as e:
        return f"error: {e}"


def _tool_get_repo_head(a: Dict[str, Any]) -> str:
    branch = str(a.get("branch") or "main").strip() or "main"
    data, err = _github_get(f"repos/{GITHUB_DEV_REPO}/commits/{quote(branch, safe='')}")
    if err or not isinstance(data, dict):
        return f"error: {err or 'no data'}"
    return json.dumps({"repo": GITHUB_DEV_REPO, "branch": branch, **_fmt_gh_commit(data)})


def _tool_get_repo_commit(a: Dict[str, Any]) -> str:
    sha = str(a.get("sha") or "").strip()
    if not sha:
        return "error: need a commit sha"
    data, err = _github_get(f"repos/{GITHUB_DEV_REPO}/commits/{quote(sha, safe='')}")
    if err or not isinstance(data, dict):
        return f"error: {err or 'no data'}"
    out = _fmt_gh_commit(data)
    out["repo"] = GITHUB_DEV_REPO
    out["files_changed"] = [f.get("filename") for f in (data.get("files") or [])][:20]
    return json.dumps(out)


def _tool_trigger_build(a: Dict[str, Any]) -> str:
    if not _configured():
        return "error: Jenkins not configured"
    params: Dict[str, str] = {"DEV_BRANCH": (str(a.get("branch") or "").strip() or DEFAULT_DEV_BRANCH)}
    if str(a.get("tests", "")).lower() in ("off", "false", "no"):
        params["RUN_LIVE_LARK_TESTS"] = "false"
    if str(a.get("conflict") or "").strip():
        params["ON_CONFLICT"] = str(a["conflict"]).strip()
    url = f"{JENKINS_URL}/{_job_path()}/buildWithParameters"
    try:
        r = _HTTP.post(url, params=params, auth=_auth(), headers=_crumb(),
                       timeout=_TIMEOUT, verify=JENKINS_VERIFY_SSL)
    except Exception as e:
        return f"error: request failed: {e}"
    if r.status_code in (200, 201):
        return json.dumps({"ok": True, "queue": r.headers.get("Location", ""), "params": params})
    return f"error: HTTP {r.status_code}: {(r.text or '')[:200]}"


def _tool_approve_prod(a: Dict[str, Any]) -> str:
    if not _configured():
        return "error: Jenkins not configured"
    if str(a.get("confirm") or "").strip().lower() != "approve":
        return "refused: pass confirm='approve' to deploy to PROD (deliberate safety gate)"
    build = a.get("build")
    if build is None or str(build).strip() == "":
        return "refused: specify the build number to approve"
    build_url = _build_url_for(build)
    paused = any(s.get("name") == APPROVAL_STAGE
                 and (s.get("status") or "").upper() == "PAUSED_PENDING_INPUT"
                 for s in _wfapi_stages(build_url))
    if not paused:
        return f"refused: build {build} is not paused at '{APPROVAL_STAGE}' (nothing to approve)"
    u = f"{build_url.rstrip('/')}/input/{quote(APPROVAL_INPUT_ID)}/proceedEmpty"
    try:
        r = _HTTP.post(u, auth=_auth(), headers=_crumb(), timeout=_TIMEOUT, verify=JENKINS_VERIFY_SSL)
    except Exception as e:
        return f"error: {e}"
    return ("approved: proceeding to prod deploy" if r.status_code in (200, 201, 302)
            else f"error: HTTP {r.status_code}: {(r.text or '')[:200]}")


def _tool_reject_prod(a: Dict[str, Any]) -> str:
    if not _configured():
        return "error: Jenkins not configured"
    build = a.get("build")
    if build is None or str(build).strip() == "":
        return "refused: specify the build number to reject"
    build_url = _build_url_for(build)
    u = f"{build_url.rstrip('/')}/input/{quote(APPROVAL_INPUT_ID)}/abort"
    try:
        r = _HTTP.post(u, auth=_auth(), headers=_crumb(), timeout=_TIMEOUT, verify=JENKINS_VERIFY_SSL)
    except Exception as e:
        return f"error: {e}"
    return ("rejected: prod deploy aborted" if r.status_code in (200, 201, 302)
            else f"error: HTTP {r.status_code}: {(r.text or '')[:200]}")


_BUILD_PROP = {"build": {"type": "string", "description": "'last' or a build number like '94'"}}

TOOLS: List[Dict[str, Any]] = [
    {"name": "get_build",
     "description": "One build's info: number, result, whether running, duration, url, and the git commit it built (commit/commit_short/branch). build='last' for the most recent, or a number like '94'.",
     "inputSchema": {"type": "object", "properties": dict(_BUILD_PROP)},
     "handler": _tool_get_build},
    {"name": "get_commit",
     "description": "The exact git commit SHA (and branch) a build tested/deployed, from the pipeline's authoritative 'Commit under test:' marker. Use this whenever you need the commit a build ran — never guess a SHA.",
     "inputSchema": {"type": "object", "properties": dict(_BUILD_PROP)},
     "handler": _tool_get_commit},
    {"name": "get_stages",
     "description": "A build's pipeline stages, each with status and duration.",
     "inputSchema": {"type": "object", "properties": dict(_BUILD_PROP)},
     "handler": _tool_get_stages},
    {"name": "get_console",
     "description": "The tail of a build's console log.",
     "inputSchema": {"type": "object", "properties": {**_BUILD_PROP,
                     "lines": {"type": "integer", "description": "how many trailing lines (default 60)"}}},
     "handler": _tool_get_console},
    {"name": "list_builds",
     "description": "Recent builds with number, result, whether running, duration (newest first).",
     "inputSchema": {"type": "object", "properties": {
         "count": {"type": "integer", "description": "how many (1-20, default 5)"}}},
     "handler": _tool_list_builds},
    {"name": "get_repo_head",
     "description": "Latest commit on a branch of the SOURCE dev repo (from GitHub, not Jenkins). Use to check the current dev HEAD or whether a build's commit is behind. Default branch 'main'.",
     "inputSchema": {"type": "object", "properties": {
         "branch": {"type": "string", "description": "dev branch (default 'main')"}}},
     "handler": _tool_get_repo_head},
    {"name": "get_repo_commit",
     "description": "Details of one commit in the SOURCE dev repo (message, author, date, files changed).",
     "inputSchema": {"type": "object", "properties": {
         "sha": {"type": "string", "description": "full or short commit SHA"}}, "required": ["sha"]},
     "handler": _tool_get_repo_commit},
]

_WRITE_TOOLS: List[Dict[str, Any]] = [
    {"name": "trigger_build",
     "description": "WRITE (deploys to PROD after approval). Trigger the pipeline: test -> deploy dev -> approve -> deploy prod. Optional: branch (default main), tests ('on'/'off'), conflict ('fail'/'prefer-dev').",
     "inputSchema": {"type": "object", "properties": {
         "branch": {"type": "string"}, "tests": {"type": "string"}, "conflict": {"type": "string"}}},
     "handler": _tool_trigger_build},
    {"name": "approve_prod",
     "description": "WRITE (DEPLOYS TO PROD). Approve the paused prod-deploy input step for a build. Requires confirm='approve' AND the build must actually be paused at the gate.",
     "inputSchema": {"type": "object", "properties": {**_BUILD_PROP,
                     "confirm": {"type": "string", "description": "must be 'approve'"}},
                     "required": ["build", "confirm"]},
     "handler": _tool_approve_prod},
    {"name": "reject_prod",
     "description": "WRITE. Abort the paused prod-deploy input step for a build (do NOT deploy to prod).",
     "inputSchema": {"type": "object", "properties": dict(_BUILD_PROP), "required": ["build"]},
     "handler": _tool_reject_prod},
]

if ALLOW_WRITES:
    TOOLS = TOOLS + _WRITE_TOOLS

_HANDLERS: Dict[str, Callable[[Dict[str, Any]], str]] = {t["name"]: t["handler"] for t in TOOLS}


# ---------------------------------------------------------------------------
# Minimal MCP stdio JSON-RPC 2.0 loop (no `mcp` SDK — works on Python 3.9)
# ---------------------------------------------------------------------------
def _result(rid: Any, result: Any) -> Dict[str, Any]:
    return {"jsonrpc": "2.0", "id": rid, "result": result}


def _error(rid: Any, code: int, message: str) -> Dict[str, Any]:
    return {"jsonrpc": "2.0", "id": rid, "error": {"code": code, "message": message}}


def _handle(msg: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    method = msg.get("method")
    rid = msg.get("id")
    is_notification = "id" not in msg

    if method == "initialize":
        client_ver = ((msg.get("params") or {}).get("protocolVersion")) or PROTOCOL_VERSION
        return _result(rid, {
            "protocolVersion": client_ver,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": "jenkins-mcp", "version": "1.0.0"},
        })

    if method in ("notifications/initialized", "initialized"):
        return None  # notification, no response

    if method == "ping":
        return _result(rid, {})

    if method == "tools/list":
        return _result(rid, {"tools": [{"name": t["name"], "description": t["description"],
                                        "inputSchema": t["inputSchema"]} for t in TOOLS]})

    if method == "tools/call":
        params = msg.get("params") or {}
        name = params.get("name")
        args = params.get("arguments") or {}
        handler = _HANDLERS.get(name)
        if handler is None:
            return _error(rid, -32602, f"unknown tool: {name}")
        try:
            text = handler(args)
        except Exception as e:  # never crash the loop on one bad call
            _log(f"tool {name} raised: {e}")
            return _result(rid, {"content": [{"type": "text", "text": f"error running {name}: {e}"}],
                                 "isError": True})
        return _result(rid, {"content": [{"type": "text", "text": text}]})

    if is_notification:
        return None
    return _error(rid, -32601, f"method not found: {method}")


def main() -> None:
    _log(f"start: job={JENKINS_JOB!r} url={JENKINS_URL or '(unset)'} "
         f"writes={'ON' if ALLOW_WRITES else 'off'} tools={len(TOOLS)}")
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            _log("dropped non-JSON line")
            continue
        try:
            resp = _handle(msg)
        except Exception as e:
            _log(f"handler error: {e}")
            resp = _error(msg.get("id"), -32603, f"internal error: {e}")
        if resp is not None:
            sys.stdout.write(json.dumps(resp) + "\n")
            sys.stdout.flush()


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
