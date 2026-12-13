"""MCP server for Jira Cloud (REST API v3), run over stdio.
Env: JIRA_BASE_URL, JIRA_EMAIL, JIRA_API_TOKEN
"""
import os
import re

import httpx
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

BASE = os.getenv("JIRA_BASE_URL", "").rstrip("/")
AUTH = (os.getenv("JIRA_EMAIL", ""), os.getenv("JIRA_API_TOKEN", ""))
FIELDS = ["summary", "status", "assignee", "duedate", "updated", "labels", "issuetype", "description"]

mcp = MCPServer("pm-agent-jira", version="1.0.0")


async def jira(method: str, path: str, body: dict | None = None) -> dict | list:
    if not BASE:
        raise ToolError("JIRA_BASE_URL is not set")
    async with httpx.AsyncClient(timeout=30) as h:
        r = await h.request(method, BASE + path, auth=AUTH, json=body, headers={"Accept": "application/json"})
    if r.status_code >= 400:
        raise ToolError(f"Jira {method} {path} -> {r.status_code}: {r.text[:500]}")
    return r.json() if r.content else {}


def adf(text: str) -> dict:
    """Plain text -> Atlassian Document Format."""
    paras = []
    for para in re.split(r"\n{2,}", text or ""):
        content = []
        for i, line in enumerate(para.split("\n")):
            if i:
                content.append({"type": "hardBreak"})
            if line:
                content.append({"type": "text", "text": line})
        paras.append({"type": "paragraph", "content": content})
    return {"type": "doc", "version": 1, "content": paras}


def adf_text(node) -> str:
    if not node:
        return ""
    if isinstance(node, str):
        return node
    if node.get("type") == "text":
        return node.get("text", "")
    if node.get("type") == "hardBreak":
        return "\n"
    inner = "".join(adf_text(c) for c in node.get("content", []))
    return inner + "\n" if node.get("type") == "paragraph" else inner


def slim(i: dict) -> dict:
    f = i["fields"]
    a = f.get("assignee")
    return {
        "key": i["key"],
        "summary": f.get("summary"),
        "status": (f.get("status") or {}).get("name"),
        "statusCategory": ((f.get("status") or {}).get("statusCategory") or {}).get("key"),  # new|indeterminate|done
        "assignee": {"accountId": a["accountId"], "displayName": a.get("displayName")} if a else None,
        "dueDate": f.get("duedate"),
        "updated": f.get("updated"),
        "labels": f.get("labels") or [],
        "type": (f.get("issuetype") or {}).get("name"),
        "description": adf_text(f.get("description")).strip()[:1000],
    }


async def _search(jql: str, max_results: int) -> list[dict]:
    out, token = [], None
    while True:
        body = {"jql": jql, "fields": FIELDS, "maxResults": min(100, max_results - len(out))}
        if token:
            body["nextPageToken"] = token
        r = await jira("POST", "/rest/api/3/search/jql", body)
        out += [slim(i) for i in r.get("issues", [])]
        token = r.get("nextPageToken")
        if not token or len(out) >= max_results:
            return out


@mcp.tool()
async def jira_list_issues(project_key: str, extra_jql: str = "", max_results: int = 200) -> list[dict]:
    """List issues in a Jira project, most recently updated first (optionally filtered with extra JQL)."""
    jql = f'project = "{project_key}"' + (f" AND ({extra_jql})" if extra_jql else "") + " ORDER BY updated DESC"
    return await _search(jql, max_results)


@mcp.tool()
async def jira_search(jql: str, max_results: int = 50) -> list[dict]:
    """Run a JQL search."""
    return await _search(jql, max_results)


@mcp.tool()
async def jira_get_issue(key: str) -> dict:
    """Get one issue by key."""
    return slim(await jira("GET", f"/rest/api/3/issue/{key}?fields={','.join(FIELDS)}"))


@mcp.tool()
async def jira_list_project_users(project_key: str) -> list[dict]:
    """Users who can be assigned issues in a project."""
    users = await jira("GET", f"/rest/api/3/user/assignable/search?project={project_key}&maxResults=200")
    return [{"accountId": u["accountId"], "displayName": u.get("displayName"), "email": u.get("emailAddress")}
            for u in users if u.get("accountType") == "atlassian"]


@mcp.tool()
async def jira_create_issue(project_key: str, summary: str, description: str = "", issue_type: str = "Task",
                            assignee_account_id: str = "", due_date: str = "", labels: list[str] | None = None) -> dict:
    """Create an issue. The agent puts an idempotency label on every issue it creates."""
    fields: dict = {
        "project": {"key": project_key}, "summary": summary[:250], "issuetype": {"name": issue_type},
        "description": adf(description), "labels": labels or [],
    }
    if assignee_account_id:
        fields["assignee"] = {"accountId": assignee_account_id}
    if due_date:
        fields["duedate"] = due_date
    try:
        r = await jira("POST", "/rest/api/3/issue", {"fields": fields})
    except ToolError as e:
        # Some projects hide due date / assignee on the create screen; retry without them rather than fail.
        if not re.search(r"duedate|assignee", str(e), re.I):
            raise
        fields.pop("duedate", None)
        fields.pop("assignee", None)
        r = await jira("POST", "/rest/api/3/issue", {"fields": fields})
    return {"key": r["key"], "id": r["id"], "url": f"{BASE}/browse/{r['key']}"}


@mcp.tool()
async def jira_get_transitions(key: str) -> list[dict]:
    """Workflow transitions available on an issue."""
    r = await jira("GET", f"/rest/api/3/issue/{key}/transitions")
    return [{"id": t["id"], "name": t["name"], "to": t["to"]["name"], "toCategory": t["to"]["statusCategory"]["key"]}
            for t in r["transitions"]]


@mcp.tool()
async def jira_transition_issue(key: str, to_status: str) -> dict:
    """Move an issue to the named status (or status category). No-op if it is already there."""
    cur = slim(await jira("GET", f"/rest/api/3/issue/{key}?fields=status"))
    want = to_status.lower()
    if (cur["status"] or "").lower() == want:
        return {"key": key, "changed": False, "status": cur["status"]}
    ts = (await jira("GET", f"/rest/api/3/issue/{key}/transitions"))["transitions"]
    cat = {"done": "done", "in progress": "indeterminate", "to do": "new"}.get(want)
    t = (next((t for t in ts if t["to"]["name"].lower() == want), None)
         or next((t for t in ts if t["name"].lower() == want), None)
         or (cat and next((t for t in ts if t["to"]["statusCategory"]["key"] == cat), None)))
    if not t:
        raise ToolError(f'No transition from "{cur["status"]}" to "{to_status}" on {key}. '
                           f"Available: {', '.join(t['to']['name'] for t in ts)}")
    await jira("POST", f"/rest/api/3/issue/{key}/transitions", {"transition": {"id": t["id"]}})
    return {"key": key, "changed": True, "from": cur["status"], "status": t["to"]["name"]}


@mcp.tool()
async def jira_add_comment(key: str, body: str) -> dict:
    """Add a comment to an issue."""
    r = await jira("POST", f"/rest/api/3/issue/{key}/comment", {"body": adf(body)})
    return {"key": key, "commentId": r["id"]}


@mcp.tool()
async def jira_list_comments(key: str) -> list[dict]:
    """Comments on an issue, as plain text."""
    r = await jira("GET", f"/rest/api/3/issue/{key}/comment?maxResults=100")
    return [{"id": c["id"], "author": (c.get("author") or {}).get("displayName"), "created": c["created"],
             "body": adf_text(c["body"]).strip()} for c in r["comments"]]


@mcp.tool()
async def jira_update_issue(key: str, due_date: str = "", add_labels: list[str] | None = None) -> dict:
    """Update the due date and/or add labels."""
    body: dict = {"fields": {}, "update": {}}
    if due_date:
        body["fields"]["duedate"] = due_date
    if add_labels:
        body["update"]["labels"] = [{"add": x} for x in add_labels]
    await jira("PUT", f"/rest/api/3/issue/{key}", body)
    return {"key": key, "updated": True}


if __name__ == "__main__":
    mcp.run("stdio")
