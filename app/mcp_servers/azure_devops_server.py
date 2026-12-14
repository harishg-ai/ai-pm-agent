"""MCP server for Azure DevOps Boards (REST API 7.1), run over stdio.
Env: AZDO_ORG_URL (https://dev.azure.com/<org>), AZDO_PAT (scope: Work Items read & write; Project and Team read)

It exposes the same tool contract as jira_server.py (same tool names, arguments and result shapes), so the rest of
the app works unchanged when TRACKER=azure-devops. Mapping:
  issue key        -> "AB#<work item id>" (the same form Azure Boards uses to link commits and PRs)
  project key      -> Azure DevOps project name
  labels           -> tags
  status category  -> state category (Proposed=new, InProgress/Resolved=indeterminate, Completed/Removed=done)
  assignee id      -> the user's unique name (email), which Azure DevOps accepts for assignment
  jira_search      -> supports the `labels = "x"` form the agent uses for idempotency checks
"""
import html
import os
import re
from urllib.parse import quote

import httpx
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

ORG = os.getenv("AZDO_ORG_URL", "").rstrip("/")
AUTH = ("", os.getenv("AZDO_PAT", ""))
API = "api-version=7.1"
FIELDS = ["System.Id", "System.Title", "System.State", "System.AssignedTo", "System.ChangedDate", "System.Tags",
          "System.WorkItemType", "System.Description", "System.TeamProject",
          "Microsoft.VSTS.Scheduling.DueDate", "Microsoft.VSTS.Scheduling.TargetDate"]
DUE_FIELD = "Microsoft.VSTS.Scheduling.DueDate"
CATEGORY = {"Proposed": "new", "InProgress": "indeterminate", "Resolved": "indeterminate",
            "Completed": "done", "Removed": "done"}
_NAME_GUESS = {"new": "new", "to do": "new", "proposed": "new", "approved": "new",
               "done": "done", "closed": "done", "removed": "done", "completed": "done"}

mcp = MCPServer("pm-agent-azure-devops", version="1.0.0")
transport: httpx.AsyncBaseTransport | None = None  # tests swap in httpx.MockTransport
_states: dict[tuple[str, str], list[dict]] = {}


async def azdo(method: str, path: str, body=None, patch: bool = False) -> dict | list:
    if not ORG:
        raise ToolError("AZDO_ORG_URL is not set")
    sep = "&" if "?" in path else "?"
    url = f"{ORG}{path}" + ("" if "api-version=" in path else f"{sep}{API}")
    headers = {"Accept": "application/json",
               "Content-Type": "application/json-patch+json" if patch else "application/json"}
    async with httpx.AsyncClient(timeout=30, transport=transport) as h:
        r = await h.request(method, url, auth=AUTH, json=body, headers=headers)
    if r.status_code >= 400:
        raise ToolError(f"Azure DevOps {method} {path} -> {r.status_code}: {r.text[:500]}")
    return r.json() if r.content else {}


def wid(key: str) -> int:
    m = re.fullmatch(r"(?:AB#)?(\d+)", str(key).strip())
    if not m:
        raise ToolError(f"Not an Azure DevOps work item key: {key!r} (expected AB#123)")
    return int(m.group(1))


def to_html(text: str) -> str:
    return "<br>".join(html.escape(line) for line in (text or "").split("\n"))


def to_text(markup: str | None) -> str:
    s = re.sub(r"(?i)<br\s*/?>|</p>|</div>|</li>", "\n", markup or "")
    return html.unescape(re.sub(r"<[^>]+>", "", s)).strip()


def tags_of(raw: str | None) -> list[str]:
    return [t.strip() for t in (raw or "").split(";") if t.strip()]


async def states(project: str, wtype: str) -> list[dict]:
    if (project, wtype) not in _states:
        try:
            r = await azdo("GET", f"/{quote(project)}/_apis/wit/workitemtypes/{quote(wtype)}/states")
            _states[(project, wtype)] = r.get("value", [])
        except ToolError:
            _states[(project, wtype)] = []
    return _states[(project, wtype)]


async def category(project: str, wtype: str, state: str | None) -> str:
    for s in await states(project, wtype):
        if s["name"] == state:
            return CATEGORY.get(s.get("category"), "indeterminate")
    return _NAME_GUESS.get((state or "").lower(), "indeterminate")


async def slim(w: dict) -> dict:
    f = w["fields"]
    a = f.get("System.AssignedTo")
    due = f.get(DUE_FIELD) or f.get("Microsoft.VSTS.Scheduling.TargetDate")
    return {
        "key": f"AB#{w['id']}",
        "summary": f.get("System.Title"),
        "status": f.get("System.State"),
        "statusCategory": await category(f.get("System.TeamProject", ""), f.get("System.WorkItemType", ""),
                                         f.get("System.State")),
        "assignee": {"accountId": a.get("uniqueName"), "displayName": a.get("displayName")} if isinstance(a, dict) else None,
        "dueDate": due[:10] if due else None,
        "updated": f.get("System.ChangedDate"),
        "labels": tags_of(f.get("System.Tags")),
        "type": f.get("System.WorkItemType"),
        "description": to_text(f.get("System.Description"))[:1000],
    }


async def _get(ids: list[int]) -> list[dict]:
    out = []
    for i in range(0, len(ids), 200):
        r = await azdo("POST", "/_apis/wit/workitemsbatch", {"ids": ids[i:i + 200], "fields": FIELDS})
        out += [await slim(w) for w in r.get("value", [])]
    order = {n: k for k, n in enumerate(ids)}
    return sorted(out, key=lambda x: order.get(wid(x["key"]), 0))


async def _wiql(where: str, max_results: int, project: str | None = None) -> list[dict]:
    q = f"SELECT [System.Id] FROM WorkItems WHERE {where} ORDER BY [System.ChangedDate] DESC"
    path = (f"/{quote(project)}" if project else "") + f"/_apis/wit/wiql?$top={max_results}"
    r = await azdo("POST", path, {"query": q})
    return await _get([w["id"] for w in r.get("workItems", [])][:max_results])


def _lit(s: str) -> str:
    return "'" + s.replace("'", "''") + "'"


@mcp.tool()
async def jira_list_issues(project_key: str, extra_jql: str = "", max_results: int = 200) -> list[dict]:
    """List work items in an Azure DevOps project, most recently changed first. extra_jql is not supported here."""
    if extra_jql:
        raise ToolError("extra_jql filters are not supported by the Azure DevOps connector")
    return await _wiql(f"[System.TeamProject] = {_lit(project_key)} AND [System.State] <> 'Removed'", max_results,
                       project_key)


@mcp.tool()
async def jira_search(jql: str, max_results: int = 50) -> list[dict]:
    """Search work items. Supports the forms the agent uses: labels = "tag" (matches a tag) and key = AB#123."""
    if m := re.fullmatch(r'\s*labels\s*=\s*"([^"]+)"\s*', jql):
        return await _wiql(f"[System.Tags] CONTAINS {_lit(m.group(1))}", max_results)
    if m := re.fullmatch(r"\s*key\s*=\s*(\S+)\s*", jql):
        return await _get([wid(m.group(1))])
    raise ToolError(f"Unsupported query for Azure DevOps: {jql}")


@mcp.tool()
async def jira_get_issue(key: str) -> dict:
    """Get one work item by key (AB#123)."""
    return await slim(await azdo("GET", f"/_apis/wit/workitems/{wid(key)}?fields={','.join(FIELDS)}"))


@mcp.tool()
async def jira_list_project_users(project_key: str) -> list[dict]:
    """Members of the project's teams, who can be assigned work items."""
    teams = (await azdo("GET", f"/_apis/projects/{quote(project_key)}/teams?api-version=7.1-preview.3")).get("value", [])
    seen: dict[str, dict] = {}
    for t in teams:
        r = await azdo("GET", f"/_apis/projects/{quote(project_key)}/teams/{t['id']}/members?api-version=7.1-preview.2")
        for m in r.get("value", []):
            ident = m.get("identity") or {}
            if ident.get("uniqueName") and not ident.get("isContainer"):
                seen[ident["uniqueName"]] = {"accountId": ident["uniqueName"], "displayName": ident.get("displayName"),
                                             "email": ident["uniqueName"]}
    return list(seen.values())


@mcp.tool()
async def jira_create_issue(project_key: str, summary: str, description: str = "", issue_type: str = "Task",
                            assignee_account_id: str = "", due_date: str = "", labels: list[str] | None = None) -> dict:
    """Create a work item. The agent puts an idempotency tag on every item it creates."""
    ops = [{"op": "add", "path": "/fields/System.Title", "value": summary[:250]},
           {"op": "add", "path": "/fields/System.Description", "value": to_html(description)}]
    if labels:
        ops.append({"op": "add", "path": "/fields/System.Tags", "value": "; ".join(labels)})
    if assignee_account_id:
        ops.append({"op": "add", "path": "/fields/System.AssignedTo", "value": assignee_account_id})
    if due_date:
        ops.append({"op": "add", "path": f"/fields/{DUE_FIELD}", "value": due_date})
    path = f"/{quote(project_key)}/_apis/wit/workitems/${quote(issue_type)}"
    try:
        r = await azdo("POST", path, ops, patch=True)
    except ToolError as e:
        # Some process templates have no due date on this type, or the assignee is not a project member;
        # create the item without them rather than fail the approval.
        if not re.search(r"DueDate|AssignedTo|identity", str(e), re.I):
            raise
        r = await azdo("POST", path, [o for o in ops if not o["path"].endswith(("DueDate", "AssignedTo"))], patch=True)
    return {"key": f"AB#{r['id']}", "id": str(r["id"]), "url": f"{ORG}/{quote(project_key)}/_workitems/edit/{r['id']}"}


@mcp.tool()
async def jira_get_transitions(key: str) -> list[dict]:
    """States the work item can be moved to (Azure DevOps allows any state of its type)."""
    w = await azdo("GET", f"/_apis/wit/workitems/{wid(key)}?fields=System.TeamProject,System.WorkItemType")
    f = w["fields"]
    return [{"id": s["name"], "name": s["name"], "to": s["name"], "toCategory": CATEGORY.get(s.get("category"), "indeterminate")}
            for s in await states(f["System.TeamProject"], f["System.WorkItemType"])]


@mcp.tool()
async def jira_transition_issue(key: str, to_status: str) -> dict:
    """Move a work item to the named state (or category: To Do / In Progress / Done). No-op if already there."""
    w = await azdo("GET", f"/_apis/wit/workitems/{wid(key)}?fields=System.State,System.TeamProject,System.WorkItemType")
    f = w["fields"]
    cur, want = f.get("System.State"), to_status.lower()
    if (cur or "").lower() == want:
        return {"key": key, "changed": False, "status": cur}
    sts = await states(f["System.TeamProject"], f["System.WorkItemType"])
    cat = {"done": "Completed", "in progress": "InProgress", "to do": "Proposed"}.get(want)
    t = (next((s for s in sts if s["name"].lower() == want), None)
         or (cat and next((s for s in sts if s.get("category") == cat), None)))
    if not t:
        raise ToolError(f'No state "{to_status}" for {key}. Available: {", ".join(s["name"] for s in sts)}')
    if t["name"] == cur:
        return {"key": key, "changed": False, "status": cur}
    await azdo("PATCH", f"/_apis/wit/workitems/{wid(key)}",
               [{"op": "add", "path": "/fields/System.State", "value": t["name"]}], patch=True)
    return {"key": key, "changed": True, "from": cur, "status": t["name"]}


@mcp.tool()
async def jira_add_comment(key: str, body: str) -> dict:
    """Add a comment (discussion entry) to a work item."""
    w = await azdo("GET", f"/_apis/wit/workitems/{wid(key)}?fields=System.TeamProject")
    p = quote(w["fields"]["System.TeamProject"])
    r = await azdo("POST", f"/{p}/_apis/wit/workItems/{wid(key)}/comments?api-version=7.1-preview.4", {"text": to_html(body)})
    return {"key": key, "commentId": str(r["id"])}


@mcp.tool()
async def jira_list_comments(key: str) -> list[dict]:
    """Comments on a work item, as plain text."""
    w = await azdo("GET", f"/_apis/wit/workitems/{wid(key)}?fields=System.TeamProject")
    p = quote(w["fields"]["System.TeamProject"])
    r = await azdo("GET", f"/{p}/_apis/wit/workItems/{wid(key)}/comments?api-version=7.1-preview.4&$top=200")
    return [{"id": str(c["id"]), "author": (c.get("createdBy") or {}).get("displayName"), "created": c.get("createdDate"),
             "body": to_text(c.get("text"))} for c in r.get("comments", [])]


@mcp.tool()
async def jira_update_issue(key: str, due_date: str = "", add_labels: list[str] | None = None) -> dict:
    """Update the due date and/or add tags."""
    ops = []
    if due_date:
        ops.append({"op": "add", "path": f"/fields/{DUE_FIELD}", "value": due_date})
    if add_labels:
        w = await azdo("GET", f"/_apis/wit/workitems/{wid(key)}?fields=System.Tags")
        tags = tags_of(w["fields"].get("System.Tags"))
        ops.append({"op": "add", "path": "/fields/System.Tags",
                    "value": "; ".join(tags + [t for t in add_labels if t not in tags])})
    if ops:
        await azdo("PATCH", f"/_apis/wit/workitems/{wid(key)}", ops, patch=True)
    return {"key": key, "updated": True}


if __name__ == "__main__":
    mcp.run("stdio")
