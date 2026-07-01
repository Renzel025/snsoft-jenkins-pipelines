# ChatOps: control Jenkins from a Lark group chat

This document explains **what was built, why it's designed this way, and how it works** —
so anyone picking this up later understands the whole picture, not just the code.

Goal: **type a command in a Lark group → trigger the Jenkins pipeline** (this repo's
`Jenkinsfile`: dev → test → approve → promote to prod) → get the build link back in chat.

---

## 1. The design decision (why it looks like this)

We evaluated three ways to connect Lark chat to Jenkins.

### ❌ MCP (Model Context Protocol) — not the right tool here
MCP is how an **AI agent (client)** calls **tools (server)**. Two facts killed it for
an always-on group bot:

1. An MCP **server** never initiates — it waits to be called. It can't "listen" to a
   group chat and push messages to an agent. You'd still need a hosted agent + LLM +
   a message feed, which is *more* infrastructure, not less.
2. Per the official Lark MCP docs, **Lark is only an MCP _server_** (it exposes Lark's
   own APIs to agents like Claude/Cursor). The docs state: *"Agents can only call Lark
   tools, not connect external MCP servers as additional tools."* So a Lark bot **cannot**
   act as an MCP client that calls a "Jenkins MCP server." That path is unsupported.

MCP is fine if you want an AI to *use* Lark. It is the wrong shape for "chat command →
deterministic Jenkins trigger."

### ✅ Webhook + a small forwarding service — what we built
Lark's **Event Subscription** is purpose-built for "a bot reacts to group messages." The
dev bot already receives those events. We add a **separate, standalone service** that does
the Jenkins work, and the dev bot just **forwards** matching commands to it.

Why a *separate service* (not baked into the dev bot):
- **Not messy / optimized:** Jenkins logic stays out of the dev bot's codebase.
- **Isolated concerns:** the bridge can be restarted/updated without touching the bot.
- **One identity in chat:** it still replies as the dev bot (reuses the dev bot's Lark
  app credentials), and there's no second Lark app or second bot in the group.

---

## 2. Architecture

Two processes on the **same server** (the `lark-ops-ai-dev` box). Jenkins is a **separate**
server; the bridge only makes an outbound HTTPS REST call to it.

```
                 ┌──────────────────────── dev-bot server ────────────────────────┐
                 │                                                                 │
You in Lark      │   dev bot (lark-ops-ai-dev)            bridge (this repo)        │
group ──► Lark ─►│   /lark/webhook  ──forward──►  127.0.0.1:8010/command           │
   ▲             │   (existing, +15 lines)               │                         │
   │             │                                       │  buildWithParameters    │
   │ reply       │                                       ▼  (Jenkins API token)    │
   └─────────────┼──────────────────────────────►  Jenkins REST ───────────────┐  │
   (dev bot      │        (bridge replies to the group using dev-bot creds)     │  │
    Lark creds)  └──────────────────────────────────────────────────────────────┘ │
                 └─────────────────────────────────────────────────────────────────┘
                                                              Jenkins server (separate)
```

- **Lark → dev bot:** normal Event Subscription (needs the bot's public HTTPS webhook — already set up).
- **dev bot → bridge:** localhost POST, only for messages starting with `/jenkins`, `/promote`, `/build`, `/deploy`.
- **bridge → Jenkins:** outbound HTTPS `POST .../buildWithParameters` authed with a Jenkins API token.
- **bridge → group:** reply via Lark `im/v1/messages` using the dev bot's app token.

Nothing is installed on the Jenkins server. The only Jenkins-side setup is creating an **API token**.

---

## 3. Repository structure

The bridge lives in this repo (`snsoft-jenkins-pipelines`), the same repo that holds the
pipeline it triggers — all Jenkins-related things in one place.

```
snsoft-jenkins-pipelines/
├── Jenkinsfile                         # the pipeline the bridge triggers (dev→test→promote)
├── bridge/                             # ← the ChatOps service (this feature)
│   ├── app.py                          #   FastAPI service: webhook + /command + Jenkins calls
│   ├── requirements.txt                #   fastapi, uvicorn, requests, pycryptodome
│   ├── .env.example                    #   config template (Lark + Jenkins creds, allowlist)
│   └── README.md                       #   step-by-step setup + the dev-bot hook snippet
└── docs/
    ├── CHATOPS_LARK_JENKINS.md         #   ← this file (design + how it works)
    ├── CI_JENKINS_PIPELINE.md
    └── JENKINS_SETUP_HANDOFF.md
```

### What each part of `bridge/app.py` does
| Piece | Purpose |
|-------|---------|
| `decrypt_lark_event` | AES-CBC decrypt of Lark's encrypted events (mirrors the dev bot). Used only on the direct `/lark/webhook` path. |
| `get_tenant_token` | Cached `tenant_access_token` for the Lark app (so replies can be sent). |
| `post_text_to_chat` | Sends a text message back to the group via `im/v1/messages`. |
| `extract_text` / `_MENTION_RE` | Pulls the text out of a message event and strips `@mentions`. |
| `parse_command` | Turns `/promote main tests=off` into a Jenkins params dict. |
| `trigger_build` | `POST buildWithParameters` (with API token + best-effort CSRF crumb). |
| `resolve_build_url` | Polls the queue item to get the real build number/URL. |
| `last_build_status` | Reads `lastBuild/api/json` for `/status`. |
| `_authorized` | Enforces `ALLOWED_CHAT_IDS` / `ALLOWED_OPEN_IDS` before triggering. |
| `POST /lark/webhook` | Full Lark webhook (URL verification, decrypt, dispatch) — usable if the bridge ever gets its own Lark app. |
| `POST /command` | Lightweight forward endpoint the co-located dev bot calls (text already decrypted). **This is the path used in this deployment.** |
| `GET /healthz` | Liveness check. |

---

## 4. How a command flows (end to end)

1. You type `/promote main tests=off` in the ops group.
2. Lark delivers an `im.message.receive_v1` event to the **dev bot's** `/lark/webhook`.
3. The dev bot's hook sees the `/promote` prefix and **forwards** `{text, chat_id, open_id}`
   to `http://127.0.0.1:8010/command`, then returns (skips normal message routing).
4. The bridge `parse_command` → `{DEV_BRANCH: main, RUN_LIVE_LARK_TESTS: false}`.
5. `_authorized` checks the chat/user allowlist.
6. `trigger_build` calls Jenkins `buildWithParameters`; `resolve_build_url` waits for the build number.
7. The bridge replies to the group: `✅ Build started: <link>`.
8. Approvals (the pipeline's "Promote to prod?" gate) are done in Jenkins as usual.

---

## 5. Command reference

```
/promote [branch] [key=value ...]   run the pipeline (aliases: /build /deploy /jenkins)
/status                             last build result
/help                               list commands

keys:  branch, prod_branch, tests=off, conflict=prefer-dev, strict_lint=on, strict_typecheck=on
e.g.   /promote main tests=off conflict=prefer-dev
```

Keys map to `Jenkinsfile` parameters (`DEV_BRANCH`, `PROD_BRANCH`, `RUN_LIVE_LARK_TESTS`,
`ON_CONFLICT`, `STRICT_LINT`, `STRICT_TYPECHECK`).

---

## 6. Setup

Full step-by-step (Jenkins token, install, systemd unit, the dev-bot hook, test) lives in
[`bridge/README.md`](../bridge/README.md).

## 7. Security notes

- **Restrict triggers:** always set `ALLOWED_CHAT_IDS` (and ideally `ALLOWED_OPEN_IDS`) —
  this bot can promote to prod.
- **Bind localhost:** run the bridge on `127.0.0.1:8010`; only the dev bot needs it, so it
  stays off the public internet.
- **Secrets in `.env` only:** the Jenkins API token and Lark secret live in `bridge/.env`
  (git-ignored) — never in code or chat.
