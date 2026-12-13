import os
import sys
import tempfile
from pathlib import Path

os.environ["DB_PATH"] = str(Path(tempfile.mkdtemp()) / "test.db")
os.environ["UPLOADS_DIR"] = str(Path(tempfile.mkdtemp()) / "uploads")
os.environ["BACKGROUND_JOBS"] = "0"
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest  # noqa: E402

from app import mcp_hub  # noqa: E402
from app.auth import hash_password  # noqa: E402
from app.db import init_db, run, tx  # noqa: E402


class FakeHub:
    """Stands in for the MCP servers: a tiny in-memory Jira + meeting source, recording every call."""

    def __init__(self):
        self.calls: list[tuple[str, str, dict]] = []
        self.issues: dict[str, dict] = {}
        self.comments: dict[str, list[dict]] = {}
        self.meetings: list[dict] = []
        self.transcripts: dict[str, dict] = {}
        self.fail_next: set[str] = set()
        self.n = 100

    async def call(self, server, tool, args=None, timeout=120):
        args = args or {}
        self.calls.append((server, tool, args))
        if tool in self.fail_next:
            self.fail_next.discard(tool)
            raise mcp_hub.ToolError(f"simulated {tool} failure")
        if tool == "jira_search":
            label = args["jql"].split('"')[1]
            return [{"key": k} for k, i in self.issues.items() if label in i.get("labels", [])]
        if tool == "jira_create_issue":
            self.n += 1
            key = f"CPR-{self.n}"
            self.issues[key] = {**args, "status": "To Do"}
            if "lose_create_response" in self.fail_next:  # Jira created it, but the reply never reached us
                self.fail_next.discard("lose_create_response")
                raise mcp_hub.ToolError("timeout waiting for Jira")
            return {"key": key, "id": str(self.n), "url": f"https://x/browse/{key}"}
        if tool == "jira_list_comments":
            return self.comments.get(args["key"], [])
        if tool == "jira_add_comment":
            self.comments.setdefault(args["key"], []).append({"body": args["body"]})
            return {"key": args["key"], "commentId": "1"}
        if tool == "jira_transition_issue":
            i = self.issues.setdefault(args["key"], {"status": "In Progress", "labels": []})
            if args["to_status"] == "Blocked":
                raise mcp_hub.ToolError("No transition to Blocked")
            changed = i["status"] != args["to_status"]
            i["status"] = args["to_status"]
            return {"key": args["key"], "changed": changed, "status": args["to_status"]}
        if tool == "jira_update_issue":
            return {"key": args["key"], "updated": True}
        if tool == "meetings_list":
            return {"meetings": self.meetings, "teams_configured": False, "errors": []}
        if tool == "meetings_get_transcript":
            return self.transcripts[args["id"]]
        if tool == "teams_send_notification":
            return {"delivered": False, "reason": "test"}
        if tool in ("jira_list_issues", "github_list_pull_requests", "github_list_commits", "github_list_issues"):
            return []
        raise AssertionError(f"unexpected tool {tool}")


@pytest.fixture()
def hub(monkeypatch):
    h = FakeHub()
    monkeypatch.setattr(mcp_hub, "call", h.call)
    return h


@pytest.fixture()
def project():
    """Fresh DB with one project, a PM, two members, a sponsor and some Jira / GitHub state."""
    init_db()
    with tx() as c:
        for t in ("notifications", "history", "drafts", "transcript_lines", "meetings", "action_items", "raid", "change_requests",
                  "minutes", "project_members", "sessions", "users", "projects", "jira_cache", "code_activity", "private_rules",
                  "skipped_meetings", "llm_usage", "forecasts"):
            c.execute(f"DELETE FROM {t}")
    pid = run("INSERT INTO projects(name, agreed_scope, jira_project_key, github_repo, meeting_keywords) VALUES (?,?,?,?,?)",
              "Customer Portal", "Login\nPassword reset\nDashboard", "CPR", "org/portal", "customer portal")
    users = {}
    for email, name, role, acct, aliases in [("pm@t.test", "Priya Shah", "pm", "acc-priya", "Priya"),
                                             ("sam@t.test", "Sam Lee", "member", "acc-sam", "Sam"),
                                             ("alex@t.test", "Alex Kim", "member", "acc-alex", "Alex"),
                                             ("jo@t.test", "Jordan Blake", "sponsor", None, "Jordan")]:
        users[role if role != "member" else name.split()[0].lower()] = run(
            "INSERT INTO users(email,name,role,password_hash,jira_account_id,aliases) VALUES (?,?,?,?,?,?)",
            email, name, role, hash_password("pw"), acct, aliases)
    for uid in users.values():
        run("INSERT INTO project_members(project_id,user_id) VALUES (?,?)", pid, uid)
    for key, summary, status, cat, assignee in [("CPR-1", "Login API", "In Progress", "indeterminate", "acc-sam"),
                                                 ("CPR-2", "Password reset flow", "In Progress", "indeterminate", "acc-alex"),
                                                 ("CPR-3", "Dashboard redesign", "To Do", "new", None)]:
        run("INSERT INTO jira_cache(project_id,key,summary,status,status_category,assignee_id,labels) VALUES (?,?,?,?,?,?,'[]')",
            pid, key, summary, status, cat, assignee)
    for ref, title, state in [("#11", "CPR-1 OAuth login", "merged"), ("#12", "CPR-2 password reset", "open")]:
        run("INSERT INTO code_activity(project_id,repo,kind,ref,title,state,jira_keys) VALUES (?,?,?,?,?,?,?)",
            pid, "org/portal", "pr", ref, title, state, f'["{title.split()[0]}"]')
    return {"id": pid, "users": users}
