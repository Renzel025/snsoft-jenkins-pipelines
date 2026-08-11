# jenkins-mcp

An [MCP](https://modelcontextprotocol.io) server that exposes this repo's Jenkins pipeline
(`DEVOPS_CP/BOT_UPGRADE/p1p0_bot_update`) as tools, so Claude Code (or any MCP client) can
query build status, console logs, stages, and the tested commit **directly** — instead of
cloning the dev repo and re-running the gates by hand.

It reuses the exact Jenkins REST logic from the ChatOps bridge (`../bridge/app.py`):
nested-folder job path, API-token auth, the authoritative `Commit under test:` marker,
`wfapi/describe` stages, and GitHub source-repo lookups.

## Tools

Read-only (always on):

| Tool | What it does |
|---|---|
| `get_build(build="last")` | number, result, running?, duration, url, **and the git commit it built** |
| `get_commit(build="last")` | the exact SHA + branch a build tested (authoritative — never guessed) |
| `get_stages(build="last")` | each pipeline stage with status + duration |
| `get_console(build="last", lines=60)` | tail of the console log |
| `list_builds(count=5)` | recent builds, newest first |
| `get_repo_head(branch="main")` | current HEAD of the **source dev repo** (from GitHub) |
| `get_repo_commit(sha)` | message/author/date/files of a dev-repo commit |

Write (deploy to **PROD** — off unless `JENKINS_MCP_ALLOW_WRITES=1`):
`trigger_build`, `approve_prod` (requires `confirm="approve"` **and** the build actually
paused at the gate), `reject_prod`.

## Setup

```bash
cd jenkins-mcp
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
```

Config: the server **auto-loads `../bridge/.env`** if it exists, so if the bridge is already
configured on this box you need nothing else. Otherwise copy `.env.example` to `.env` and fill
it in (or point `JENKINS_MCP_ENV_FILE` at any env file). Real env vars always win.

Smoke-test it starts and lists its tools:

```bash
. .venv/bin/activate
python - <<'PY'
import asyncio, server
async def main():
    print(sorted(t.name for t in await server.mcp.list_tools()))
asyncio.run(main())
PY
```

## Register with Claude Code

Read-only (recommended), reusing `bridge/.env`:

```bash
claude mcp add jenkins -- /ABS/PATH/jenkins-mcp/.venv/bin/python /ABS/PATH/jenkins-mcp/server.py
```

Standalone (pass creds explicitly instead of relying on `bridge/.env`):

```bash
claude mcp add jenkins \
  -e JENKINS_URL=https://ose-jenkinsaliyun.bewen.me \
  -e JENKINS_USER=you -e JENKINS_TOKEN=xxxx \
  -e JENKINS_JOB=DEVOPS_CP/BOT_UPGRADE/p1p0_bot_update \
  -- /ABS/PATH/jenkins-mcp/.venv/bin/python /ABS/PATH/jenkins-mcp/server.py
```

To allow prod-deploy actions, add `-e JENKINS_MCP_ALLOW_WRITES=1` (leave it off unless you
mean it — these deploy to production).

Then in Claude Code: `/mcp` to confirm it connected, and ask e.g. *"what did build 94 do?"*
or *"is the dev HEAD ahead of the last successful build?"*.

## Notes

- **stdio transport** — Claude Code launches the process and talks over stdin/stdout. No port,
  no public webhook.
- Secrets stay in `bridge/.env` (git-ignored). This folder ships no secrets; `.env` here is
  git-ignored too.
- Lint with the same gates the pipeline uses: `ruff check --select E9,F63,F7,F82 server.py`.
