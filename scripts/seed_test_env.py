"""Build a realistic live test environment: Jira issues, GitHub branches / commits / pull requests that reference
them, and the local project, team and sign-ins. Safe to run more than once (it finds what it already made).

    uv run python -m scripts.seed_test_env local     # local users + project only
    uv run python -m scripts.seed_test_env jira      # issues in JIRA_PROJECT_KEY (the Jira project must exist)
    uv run python -m scripts.seed_test_env github    # commits + PRs in TEST_GITHUB_REPO (the repo must exist, token needs write)
    uv run python -m scripts.seed_test_env all

Generated sign-ins are written to data/seed-credentials.txt (git-ignored), never printed.
"""
import asyncio
import base64
import os
import secrets
import sys
import time
from datetime import date, timedelta
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from app import mcp_hub  # noqa: E402
from app.auth import hash_password  # noqa: E402
from app.config import ROOT, settings  # noqa: E402
from app.db import init_db, one, run  # noqa: E402

KEY = os.getenv("JIRA_PROJECT_KEY", "CPR")
REPO = os.getenv("TEST_GITHUB_REPO", "")
TODAY = date.today()

SCOPE = """Single sign-on login (OAuth) for customers
Password reset flow
Customer dashboard redesign
Email notifications service
Migration of customer records from the legacy CRM
Search API for orders
CSV export of order reports
WCAG 2.1 AA accessibility audit"""

# summary, target status, due date offset (days from today) or None, github: (branch, files, merge?)
ISSUES = [
    ("Login API with OAuth single sign-on", "In Progress", 5, ("feature/login-oauth", "merge")),
    ("Password reset flow", "In Progress", 3, ("feature/password-reset", "open")),
    ("Customer dashboard redesign", "To Do", 20, None),
    ("Email notifications service", "To Do", -2, None),  # already overdue -> deadline alert
    ("Migrate customer records from legacy CRM", "In Progress", 25, ("feature/crm-import", "commit")),
    ("WCAG accessibility audit", "To Do", 30, None),
    ("Search API for orders", "Done", -1, ("feature/order-search", "open")),  # Jira done but PR open -> mismatch
    ("CSV export of order reports", "To Do", 10, ("feature/csv-export", "merge")),  # merged but Jira To Do -> mismatch
]

TEAM = [  # name, role, aliases
    ("Admin", "admin", ""),
    ("Priya Shah", "pm", "Priya"),
    ("Sam Lee", "member", "Sam, Sammy"),
    ("Alex Kim", "member", "Alex"),
    ("Maria Garcia", "member", "Maria"),
    ("Jordan Blake", "sponsor", "Jordan"),
]


def seed_local(password: str = ""):
    """password: one shared sign-in password (hosted demo); otherwise a random one per account."""
    init_db()
    creds_file = ROOT / "data" / "seed-credentials.txt"
    lines = []
    for name, role, aliases in TEAM:
        email = f"{name.split()[0].lower()}@pm-agent.test"
        if one("SELECT 1 FROM users WHERE email=?", email):
            continue
        pw = password or secrets.token_urlsafe(9)
        run("INSERT INTO users(email,name,role,password_hash,aliases) VALUES (?,?,?,?,?)", email, name, role, hash_password(pw), aliases)
        lines.append(f"{role:8} {email:28} {pw}")
    p = one("SELECT id FROM projects WHERE name='Customer Portal'")
    pid = p["id"] if p else run(
        "INSERT INTO projects(name,agreed_scope,jira_project_key,github_repo,meeting_keywords,start_date,target_date) VALUES (?,?,?,?,?,?,?)",
        "Customer Portal", SCOPE, KEY, REPO or None, "customer portal, portal sync, portal standup",
        (TODAY - timedelta(days=30)).isoformat(), (TODAY + timedelta(days=45)).isoformat())
    for u in [r for r in [one("SELECT id FROM users WHERE email=?", f"{n.split()[0].lower()}@pm-agent.test") for n, role, _ in TEAM if role != "admin"] if r]:
        run("INSERT OR IGNORE INTO project_members(project_id,user_id) VALUES (?,?)", pid, u["id"])
    if lines and not password:  # a shared password is set by the operator; nothing to record
        with creds_file.open("a", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
    print(f"local: project {pid}, {len(lines)} new sign-ins" + ("" if password else f" written to {creds_file}"))


async def seed_jira():
    if not settings.jira_base_url:
        sys.exit("Set JIRA_BASE_URL, JIRA_EMAIL, JIRA_API_TOKEN in .env first")
    users = await mcp_hub.call("jira", "jira_list_project_users", {"project_key": KEY})
    me = next((u for u in users if (u.get("email") or "").lower() == settings.jira_email.lower()), users[0] if users else None)
    if me:  # map the PM to the Jira account used for the test, so assignments and alerts reach someone real
        run("UPDATE users SET jira_account_id=? WHERE role='pm'", me["accountId"])
    for i, (summary, status, due, _) in enumerate(ISSUES, 1):
        label = f"seed-{i}"
        found = await mcp_hub.call("jira", "jira_search", {"jql": f'project = "{KEY}" AND labels = "{label}"', "max_results": 1})
        if found:
            key = found[0]["key"]
        else:
            r = await mcp_hub.call("jira", "jira_create_issue", {
                "project_key": KEY, "summary": summary, "issue_type": settings.jira_issue_type, "labels": [label],
                "description": f"Deliverable: {summary}.", "due_date": (TODAY + timedelta(days=due)).isoformat() if due is not None else "",
                "assignee_account_id": me["accountId"] if me and i % 2 else ""})
            key = r["key"]
        if status != "To Do":
            await mcp_hub.call("jira", "jira_transition_issue", {"key": key, "to_status": status})
        print(f"jira: {key} {summary} -> {status}")
    await mcp_hub.close_all()


def seed_github():
    if not (REPO and settings.github_token):
        sys.exit("Set TEST_GITHUB_REPO (owner/name, must exist) and GITHUB_TOKEN with write access")
    h = httpx.Client(base_url=f"https://api.github.com/repos/{REPO}", timeout=30,
                     headers={"Authorization": f"Bearer {settings.github_token}", "Accept": "application/vnd.github+json"})
    repo = h.get(f"https://api.github.com/repos/{REPO}").raise_for_status().json()  # h.get("") adds a trailing slash -> 404
    base = repo["default_branch"]
    if h.get(f"/git/ref/heads/{base}").status_code == 409 or h.get("/commits").status_code == 409:
        put_file(h, "README.md", "# Customer Portal\n", "Initial commit", base)
    issues = {r[0]: f"{KEY}-{i}" for i, r in enumerate(ISSUES, 1)}  # assumes the project's first issues are the seeded ones
    resolved = resolve_keys()
    for summary, _status, _due, gh in ISSUES:
        if not gh:
            continue
        key = resolved.get(summary) or issues[summary]
        branch, action = gh
        sha = h.get(f"/git/ref/heads/{base}").raise_for_status().json()["object"]["sha"]
        if h.get(f"/git/ref/heads/{branch}").status_code == 404:
            h.post("/git/refs", json={"ref": f"refs/heads/{branch}", "sha": sha}).raise_for_status()
        slug = branch.split("/")[-1]
        put_file(h, f"src/{slug}.py", f'"""{summary} ({key})."""\n\n\ndef handler():\n    return "{slug}"\n',
                 f"{key} {summary.lower()}", branch)
        if action == "commit":
            continue
        prs = h.get("/pulls", params={"state": "all", "head": f"{REPO.split('/')[0]}:{branch}"}).json()
        pr = prs[0] if prs else h.post("/pulls", json={"title": f"{key} {summary}", "head": branch, "base": base,
                                                       "body": f"Implements {key}."}).raise_for_status().json()
        if action == "merge" and not pr.get("merged_at") and pr["state"] == "open":
            time.sleep(2)
            h.put(f"/pulls/{pr['number']}/merge", json={"merge_method": "squash"}).raise_for_status()
        print(f"github: {branch} -> PR #{pr['number']} {action}")


def resolve_keys() -> dict:
    async def go():
        out = {}
        for i, (summary, *_rest) in enumerate(ISSUES, 1):
            r = await mcp_hub.call("jira", "jira_search", {"jql": f'project = "{KEY}" AND labels = "seed-{i}"', "max_results": 1})
            if r:
                out[summary] = r[0]["key"]
        await mcp_hub.close_all()
        return out
    try:
        return asyncio.run(go()) if settings.jira_base_url else {}
    except Exception:  # noqa: BLE001
        return {}


def put_file(h: httpx.Client, path: str, content: str, message: str, branch: str):
    cur = h.get(f"/contents/{path}", params={"ref": branch})
    body = {"message": message, "content": base64.b64encode(content.encode()).decode(), "branch": branch}
    if cur.status_code == 200:
        if base64.b64decode(cur.json()["content"]).decode() == content:
            return
        body["sha"] = cur.json()["sha"]
    h.put(f"/contents/{path}", json=body).raise_for_status()


if __name__ == "__main__":
    what = sys.argv[1] if len(sys.argv) > 1 else "all"
    if what in ("local", "all"):
        seed_local()
    if what in ("jira", "all"):
        asyncio.run(seed_jira())
    if what in ("github", "all"):
        seed_github()
