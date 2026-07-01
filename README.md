# lark-jenkins-ci

Standalone repo for the **Jenkins CI/CD** of the `lark-ops-ai` project.

Flow: develop in the **DEV** repo → click a Jenkins build → it **tests** the code →
on approval it **promotes (merges)** the tested commit into the **PROD** repo.

- **DEV repo:**  `https://github.com/Renzel025/lark-ops-ai-dev.git` (source of truth)
- **PROD repo:** `https://github.com/Renzel025/lark-ops-ai.git` (promotion target)

## Contents

| Path | Purpose |
|------|---------|
| `Jenkinsfile` | The declarative pipeline (dev → test → approve → merge into prod). |
| `docs/CI_JENKINS_PIPELINE.md` | Full pipeline reference + Jenkins job setup. |
| `docs/JENKINS_SETUP_HANDOFF.md` | Setup progress, current blocker, next steps. |
| `.claude/agents/jenkins-expert.md` | Claude Code subagent that is an expert on this pipeline. |

## Using this repo as the pipeline source

In the Jenkins job (**Pipeline script from SCM → Git**), point either at:
- this repo (`lark-jenkins-ci`) with **Script Path: `Jenkinsfile`**, **or**
- keep reading the `Jenkinsfile` from the DEV repo.

> Note: the pipeline installs `p0_logic/requirements.txt` and `requirements-dev.txt`
> and runs `features/*/scripts/test_*.py` — those files live in the **DEV** repo's
> checked-out workspace, not here. This repo just holds the pipeline definition,
> docs, and the Jenkins expert agent.

See `docs/CI_JENKINS_PIPELINE.md` for the stage-by-stage details and the required
Jenkins credentials.
