# AI Project Manager Agent

Reads project meeting transcripts, checks the team's Jira and GitHub, and drafts the updates a project manager would
write by hand: minutes and decisions, action items, risk / issue log entries, possible change requests, and status
changes to existing Jira work. The project manager approves, edits or rejects each draft; only then is Jira updated
and the people affected told. Every draft shows the exact transcript lines behind it.

**Demo (56 s, narrated):** [demo-video/ai-pm-agent-demo-narrated.mp4](demo-video/ai-pm-agent-demo-narrated.mp4)
(a silent cut is in the same folder). Recorded against live Jira Cloud and GitHub with the free Gemini model.

```
meeting source ──MCP──▶ ingest (privacy rules first) ──▶ AI extraction ──▶ code checks ──▶ review queue ──approve──▶ Jira (MCP) + Teams/app notifications
                                   Jira + GitHub (MCP, live sync) ──────────┘                                         └─▶ project record, history, forecast
```

## Run it

Requires [uv](https://docs.astral.sh/uv/) (it installs Python 3.11 and the dependencies).

```powershell
uv sync
copy .env.example .env      # then fill in the keys (see "Connect each system")
uv run python -m scripts.seed_test_env local    # creates the project, team and sign-ins (written to data/seed-credentials.txt)
uv run uvicorn app.main:app --port 8000
```

Open http://localhost:8000 and sign in with one of the accounts in `data/seed-credentials.txt`
(admin, project manager, two team members, sponsor).

Tests and the accuracy eval:

```powershell
uv run pytest                      # 29 tests, no AI calls, no network (Jira/meetings are faked at the MCP boundary)
uv run python -m eval.run_eval     # 3 test meetings with known answers, real AI calls (a few cents on Claude, free on Gemini)
uv run python -m eval.run_eval --replay   # re-score the cached AI output after changing the checks
```

Hosted demo: `render.yaml` deploys it to Render's free tier. Set the secrets from `.env` in the Render dashboard,
plus `DEMO_PASSWORD`, the one sign-in password for every demo account (`priya@pm-agent.test` is the project manager).
The free disk is wiped on restart, so `scripts/boot.py` recreates the sign-ins and the app re-syncs Jira and GitHub;
meetings brought in earlier are gone after a restart. The free tier sleeps when idle: the first visit takes ~30 s.

## Connect each system

All three connectors are MCP servers in `app/mcp_servers/`, started by the app over stdio
(`app/mcp_hub.py`). Each can also be run on its own: `uv run python -m app.mcp_servers.jira_server`.

| System | Env | Notes |
|---|---|---|
| AI | `ANTHROPIC_API_KEY` (or `ant auth login`) | Default Claude Opus 5.5 with structured outputs. Any OpenAI-compatible endpoint also works: set `LLM_PROVIDER=openai-compatible`, `LLM_BASE_URL`, `LLM_MODEL`, `LLM_API_KEY`. Free option used for testing: Gemini (`https://generativelanguage.googleapis.com/v1beta/openai`, model `gemini-flash-latest`, key from aistudio.google.com). For data that cannot leave the company, point it at a self-hosted endpoint (Ollama, vLLM, ...). |
| Jira Cloud | `JIRA_BASE_URL`, `JIRA_EMAIL`, `JIRA_API_TOKEN` | API token from id.atlassian.com → Security. Free plan is enough. Reads projects, issues, statuses, assignees; writes issues, transitions, comments. |
| Azure DevOps Boards (instead of Jira) | `TRACKER=azure-devops`, `AZDO_ORG_URL`, `AZDO_PAT` | PAT scopes: Work Items read & write, Project and Team read. Serves the same tools as the Jira connector, so nothing else changes: the project's tracker key is the Azure DevOps project name, work items appear as `AB#123` (the form Azure Boards uses to link commits and PRs), tags stand in for labels, state categories for status categories, and the user's email for the account id. Tested against a faked REST API, not yet against a live organisation. |
| GitHub | `GITHUB_TOKEN` | Read-only use by the agent (PRs, commits, issues). Work is linked to Jira by the issue key in PR title / branch / commit message. |
| Teams transcripts | `MS_TENANT_ID`, `MS_CLIENT_ID`, `MS_CLIENT_SECRET`, `MS_ORGANIZER_USER_ID` | Entra app with application permissions `OnlineMeetings.Read.All`, `OnlineMeetingTranscript.Read.All`, admin consent, and an application access policy granting the app access to the organiser's meetings. |
| Teams notifications | `TEAMS_WEBHOOK_URL` | A Teams Workflows "post to a channel when a webhook request is received" URL. |
| Recorded / uploaded audio | `DEEPGRAM_API_KEY` | Speech-to-text with speaker labels. |

### Test environment

```powershell
# 1. Create a free Jira Cloud site and a Scrum/Kanban project with key CPR (or set JIRA_PROJECT_KEY).
# 2. Create an empty GitHub repo and set TEST_GITHUB_REPO=owner/name (token needs write for seeding only).
uv run python -m scripts.seed_test_env jira     # 8 realistic issues, statuses and due dates (one already overdue)
uv run python -m scripts.seed_test_env github   # branches, commits and PRs that reference the issues: some merged, some open
```

The seeded data deliberately contains the situations the product must catch: a PR merged while Jira still says
To Do, an issue marked Done whose PR is still open, an overdue item, and work reported in meetings both truthfully
and prematurely. `demo/` holds three meeting transcripts (plain text and Teams VTT) to bring in through
**Meetings → Bring in meeting**.

## Meeting source used, and why

The build supports Teams (Graph transcripts API) and the three fallbacks. The live demo uses **uploaded transcripts**
(and the in-browser recorder when a Deepgram key is set) because Teams transcription needs a Microsoft 365 plan with
Teams Premium-level transcription and tenant admin consent for app-only transcript access, which a trial tenant does
not reliably give. Uploads go into the same folder the meetings MCP server reads, so everything after that point —
privacy check, linking, extraction, review, Jira — is the same code path as a Teams meeting.

## Assumptions

* One organisation, several projects. A meeting is linked to a project by keywords in its title (configurable per
  project), or explicitly when uploaded; unlinked meetings wait for a PM to link them.
* Sign-in is email + password with server-side sessions; roles (admin, PM, member, sponsor) are enforced on every API
  route, and people only see projects they are members of. Only PMs (and admins) approve.
* Meetings are in English.
* Team members are matched to meeting speakers by name and configured aliases, and to Jira by account id.
* Minutes and decisions are kept in the product's project record (and announced), not written to Jira, which has no
  natural home for them. Action items, risk/issue entries and change requests become Jira issues (labelled
  `action-item`, `raid-<type>`, `change-request`); status changes become transitions plus an evidence comment.
* "Blocked" is not a status in default Jira workflows: approving a Blocked status change adds the label `blocked` and a
  comment instead.
* A member's own one-tap status update is their own action, so it goes straight to Jira (no approval step).
* The forecast is deliberately simple and explainable: Jira throughput over the last 14 days projected over the
  remaining issues, compared with the project's target date.
* Company data is never used for training: the Claude API does not train on API data; self-hosting is supported
  where even that is not acceptable. **The test build ran on Google's free Gemini tier** (no API credit was
  available), which may use prompts to improve Google's products. That is fine for the made-up test meetings here and
  not for real company meetings: switch to the Claude API, a paid Gemini tier, or a self-hosted model first.

## Where things are

| | |
|---|---|
| `app/pipeline.py` | ingest, privacy, prompt, and the checks every AI item must pass before it becomes a draft |
| `app/review.py` | review queue, idempotent Jira write-back, notifications |
| `app/llm.py` | replaceable AI provider, schema validation, retries, cost recording |
| `app/schemas.py` | the structure the AI must return |
| `app/alerts.py` | deadline alerts and forecast |
| `app/mcp_servers/` | Jira, Azure DevOps Boards, GitHub and meetings MCP servers |
| `app/main.py` | HTTP API, role checks, background jobs |
| `public/` | the UI (no build step) |
| `eval/` | test meetings with known answers and the scorer |
