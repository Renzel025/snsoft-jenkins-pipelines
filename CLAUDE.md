# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this repo is

This repo (`snsoft-jenkins-pipelines`) holds **only the CI/CD control plane** for the
`lark-ops-ai` bot — it does not contain the bot's application code. Two independent artifacts:

1. **`Jenkinsfile`** — a declarative pipeline that tests the DEV bot repo and promotes the
   tested commit to the PROD bot repo, then deploys both servers.
2. **`bridge/`** — a standalone FastAPI service ("ChatOps bridge") that lets people trigger
   and approve that pipeline from a Lark group chat.

The Python code the pipeline actually tests/deploys (`main.py`, `p0_logic/`, `features/*/scripts/test_*.py`,
`requirements-dev.txt`, etc.) lives in the **DEV repo**, not here. Those paths only exist in the
Jenkins workspace after the "Checkout dev" stage.

- DEV repo (source of truth): `https://github.com/Renzel025/lark-ops-ai-dev.git`
- PROD repo (promotion target): `https://github.com/Renzel025/lark-ops-ai.git`

## The pipeline (`Jenkinsfile`)

Read the `Jenkinsfile` first and mirror its style (declarative blocks, `set -eu` shell,
`. "$VENV/bin/activate"` before python, exact credential IDs). Stage order:

1. **Checkout dev** → 2. **Setup python** (`python3.9 -m venv`, installs `p0_logic/requirements.txt`
   + `requirements-dev.txt`) → 3. **Tests** (parallel: `compileall` and `ruff check --select E9,F63,F7,F82`,
   both **hard gates**) → 4. **Promote dev → prod** (git merge of the tested SHA into prod's branch, then
   push) → 5. **Deploy to dev server** (ssh + `git pull` + `systemctl restart`) → 6. **Approve prod deploy**
   (`input` step, 24h timeout) → 7. **Deploy to prod server**.

Key behaviors:
- **Promotion is a MERGE**, not a force-push — prod keeps its own commits and gains dev's.
- **`ON_CONFLICT`** param: `fail` (default; abort and print conflicting files, nothing pushed) or
  `prefer-dev` (`git merge -X theirs`, auto-resolve to dev). The first promotion may conflict due to
  historical divergence — use `prefer-dev` or resolve by hand once.
- **`RUN_LIVE_LARK_TESTS`** (default false): runs `features/*/scripts/test_*.py` as **dry-run / read-only**
  (no `--post`), so nothing is sent to Lark groups. Requires the 6 Lark secrets via `withCredentials`.
- Deploy stages ssh as `ose@` to the DEV/PROD server IPs (hardcoded in `environment`) and restart the
  `lark-ops-ai` systemd unit.

**Credential IDs must match the `Jenkinsfile` exactly:** `prod-repo-push` (always required, push to prod),
`prod-server-ssh` (deploy stages), and — only if `RUN_LIVE_LARK_TESTS` — `lark-app-id`, `lark-app-secret`,
`lark-encrypt-key`, `incident-group-ids`, `groq-api-key`, `anthropic-api-key` (use **DEV** app values).

> The `docs/` pipeline reference is partly stale: it still describes Pyright / full-lint stages and
> `STRICT_LINT` / `STRICT_TYPECHECK` parameters that are **not** in the current `Jenkinsfile`. Treat the
> `Jenkinsfile` as the source of truth. (The bridge still parses those aliases for forward-compat.)

## The ChatOps bridge (`bridge/`)

A FastAPI app (`bridge/app.py`) that turns Lark chat messages into Jenkins REST calls. It runs on the
**bot server** (not the Jenkins server) as its own systemd unit, reusing the dev bot's Lark app credentials
so replies come from the existing bot — no second Lark app.

Two ways it receives messages (both end up in `_handle_command`):
- **`POST /command`** — the co-located dev bot forwards already-decrypted `{text, chat_id, open_id}` over localhost.
- **Lark long-connection (WebSocket)** — `_start_ws_client()` connects OUT to Lark on startup (default on
  when app creds exist; disable with `LARK_WS=0`). No public webhook needed. There is also a full
  `POST /lark/webhook` path (with AES decrypt + URL-verification handshake) for direct-webhook deployments.

Command surface (`parse_command`), prefix `/` by default:
- `/promote [branch] [key=value ...]` (aliases `/build`, `/deploy`) → triggers the pipeline. Keys map to
  Jenkinsfile params via `PARAM_ALIASES`; first bare token = `DEV_BRANCH`.
- `/jenkins <natural language>` / `/ask …`, and (when `NL_MODE=1`) **any** non-slash message → the **agentic**
  path: Claude with tools (`get_build`, `get_commit`, `get_stages`, `get_console`, `list_builds`, `promote`,
  plus `get_repo_head` / `get_repo_commit` which read the source dev repo from the GitHub API) answers
  questions and performs actions (`_agent_answer` loop in `app.py`). Commit lookups are authoritative
  (`_build_commit` parses the pipeline's `Commit under test:` marker) — the agent must never guess a SHA.
- `/status`, `/logs`, `/help`.

Notable design points:
- **Prod approval happens in chat.** After a build starts, `_monitor_build` polls `wfapi/describe`; when the
  "Approve prod deploy" stage hits `PAUSED_PENDING_INPUT` it posts an interactive card (Approve/Reject buttons)
  and registers a pending approval. A user clicks the button (`_on_card_action`) or replies `approve`/`reject`
  (`_maybe_approval`), which calls Jenkins `input/<id>/proceedEmpty|abort`. Approve/reject words include
  Tagalog (`oo`, `sige`, `hindi`, `wag`). Final result is announced once (`_notify_final`, deduped).
- **Authorization:** `_authorized` gates all triggers/approvals on `ALLOWED_CHAT_IDS` / `ALLOWED_OPEN_IDS`
  (empty = allow any chat — do not do this for this prod-promotion bot).
- **Dedup/stale guards:** `_is_duplicate` (message_id) and `_is_stale` (`MAX_MSG_AGE_SEC`) prevent Lark
  redelivery/replay from double-triggering. Slow work always runs in a background thread so the event ACKs fast.
- **`_job_path()`** supports nested Jenkins folder jobs (e.g. `DEVOPS_CP/BOT_UPGRADE/p1p0_bot_update`).
- **`_rewrite_to_jenkins_base()`** rewrites Jenkins-generated URLs (which use Jenkins's own configured host)
  to the reachable `JENKINS_URL` so chat links work.

### LLM auth (`bridge/llm.py`) — important, non-obvious

Auth precedence for Claude calls: `ANTHROPIC_AUTH_TOKEN` / `CLAUDE_CODE_OAUTH_TOKEN` (from `claude setup-token`)
→ OAuth credentials file `~/.claude/.credentials.json` (auto-refreshed) → `ANTHROPIC_API_KEY` → Groq fallback
(`GROQ_API_KEY`). **Subscription OAuth is the intended path** for this deployment — the plain API key does not
work for them. OAuth calls require the Claude Code identity system prompt + `anthropic-beta: oauth-2025-04-20,claude-code-20250219`
+ CLI user-agent headers (see `_anthropic_chat` / `messages_api`); do not strip these when editing.

### Running / working on the bridge

```bash
cd bridge
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env          # fill in Lark + Jenkins creds + ALLOWED_CHAT_IDS
uvicorn app:app --host 127.0.0.1 --port 8010   # or 8020 in current deployment
curl -s http://127.0.0.1:8010/healthz          # -> {"ok":true,...}
```

There is **no test suite** in this repo. To sanity-check bridge Python changes, lint with the same rules the
pipeline gates on: `ruff check --select E9,F63,F7,F82 bridge/` and `python -m compileall bridge/`.
Secrets live only in `bridge/.env` (git-ignored) — never in code or chat.

## Operating context / gotchas

- **Jenkins server:** Aliyun ECS (CentOS) at `https://ose-jenkinsaliyun.bewen.me/`. Mainland Aliyun ECS
  often **can't reach github.com** — diagnose with `git ls-remote <repo> HEAD` on the box; the standard fix
  is mirroring both repos to Gitee and using Gitee URLs.
- **Python:** the `Jenkinsfile` calls `python3.9`; verify the agent actually has it before relying on Setup.
- Use the **`jenkins-expert`** subagent (`.claude/agents/jenkins-expert.md`) for anything touching the
  pipeline — it knows this repo's conventions cold.
</content>
</invoke>
