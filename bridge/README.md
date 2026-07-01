# lark-jenkins bridge

A small **standalone** service: type a command in a Lark group → it triggers the
Jenkins pipeline (this repo's `Jenkinsfile`) and replies to the group with the build link.

It runs on the **same server** as the `lark-ops-ai-dev` bot, as its **own process**
(separate systemd unit, own port). The dev bot keeps its single Lark app + webhook and
just **forwards** Jenkins commands to this service over `localhost`. No 2nd Lark app,
no 2nd bot in the group — clean separation of code, one identity in chat.

```
You in group ─► Lark (dev bot app) ─► dev bot /lark/webhook  (existing)
                                        │  if text starts with /jenkins /promote /build /deploy
                                        ▼  POST http://127.0.0.1:8010/command
                                   THIS bridge  ─► Jenkins REST  ─► reply to the group
```

## Commands (in the group)

```
/promote [branch] [key=value ...]   run the pipeline
/status                             last build result
/help                               list commands

keys: branch, prod_branch, tests=off, conflict=prefer-dev, strict_lint=on, strict_typecheck=on
e.g.  /promote main tests=off conflict=prefer-dev
```

Only `ALLOWED_CHAT_IDS` (and, if set, `ALLOWED_OPEN_IDS`) may trigger builds.

---

## 1. Jenkins: create an API token

Jenkins → your user (top-right) → **Configure** → **API Token** → *Add new Token* → copy it.
That token + your username is what the bridge uses to call `buildWithParameters`.

## 2. Install on the dev-bot server

```bash
# on the lark-ops-ai-dev server
git clone https://github.com/<you>/snsoft-jenkins-pipelines.git /root/lark-jenkins-bridge
cd /root/lark-jenkins-bridge/bridge
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env    # fill it in (see below)
```

`.env` — reuse the **dev bot's** Lark app id/secret so replies come from the dev bot:

```
LARK_APP_ID=<same as dev bot>
LARK_APP_SECRET=<same as dev bot>
LARK_ENCRYPT_KEY=            # not needed on the /command path (dev bot already decrypts)
JENKINS_URL=https://ose-jenkinsaliyun.bewen.me
JENKINS_USER=<jenkins user>
JENKINS_TOKEN=<jenkins api token from step 1>
JENKINS_JOB=lark-ops-promote
ALLOWED_CHAT_IDS=oc_xxx      # your ops group chat_id (from dev bot logs)
```

## 3. Run it as its own service (port 8010, localhost only)

`/etc/systemd/system/lark-jenkins-bridge.service`:

```ini
[Unit]
Description=lark-jenkins bridge
After=network.target

[Service]
WorkingDirectory=/root/lark-jenkins-bridge/bridge
EnvironmentFile=/root/lark-jenkins-bridge/bridge/.env
ExecStart=/root/lark-jenkins-bridge/bridge/.venv/bin/python -m uvicorn app:app --host 127.0.0.1 --port 8010
Restart=always

[Install]
WantedBy=multi-user.target
```

```bash
systemctl daemon-reload
systemctl enable --now lark-jenkins-bridge
curl -s http://127.0.0.1:8010/healthz    # -> {"ok":true,...}
```

Bind to `127.0.0.1` — only the dev bot on the same box needs to reach it, so it stays
off the public internet.

## 4. Wire the dev bot to forward Jenkins commands

In `lark-ops-ai-dev/main.py`, add this helper near the top (after `log` is defined):

```python
# --- Jenkins ChatOps: forward commands to the local bridge service ---
JENKINS_BRIDGE_URL = os.getenv("JENKINS_BRIDGE_URL", "http://127.0.0.1:8010/command")
JENKINS_CMD_PREFIXES = ("/jenkins", "/promote", "/build", "/deploy")

def _maybe_forward_jenkins_cmd(text: str, chat_id: str, open_id: str) -> bool:
    t = (text or "").lstrip()
    if not any(t.startswith(p) for p in JENKINS_CMD_PREFIXES):
        return False
    try:
        requests.post(JENKINS_BRIDGE_URL,
                      json={"text": t, "chat_id": chat_id, "open_id": open_id},
                      timeout=3)
    except Exception as e:
        log.error("jenkins bridge forward failed: %s", e)
    return True  # handled — skip normal routing
```

Then, in the `im.message.receive_v1` text-message path (where `chat_id` and the message
text are known, **before** `process_message(...)`), add:

```python
if _maybe_forward_jenkins_cmd(text, chat_id, open_id):
    return  # a Jenkins command — the bridge handles it
```

That's the whole change on the dev bot: ~15 lines, no Jenkins logic in the bot itself.

## 5. Test

In the ops group:

```
/help
/status
/promote main tests=off
```

You should get replies from the dev bot with the build link.
