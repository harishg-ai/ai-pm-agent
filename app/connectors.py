"""Live sync of Jira and GitHub state into local caches, through the MCP connectors; GitHub evidence helpers."""
import re
from datetime import datetime, timezone

from . import mcp_hub
from .db import all_, dumps, loads, one, run, tx

# Jira keys (CPR-12) and Azure Boards mentions (AB#12, the form Azure DevOps uses to link commits and PRs)
JIRA_KEY_RE = re.compile(r"\b([A-Z][A-Z0-9]{1,9}-\d+|AB#\d+)\b")


def jira_keys_in(*texts: str | None) -> list[str]:
    return sorted({k for t in texts if t for k in JIRA_KEY_RE.findall(t)})


def _mark(project_id: int, system: str, error: str | None):
    run("INSERT OR REPLACE INTO sync_state(project_id,system,synced_at,error) VALUES (?,?,?,?)",
        project_id, system, datetime.now(timezone.utc).isoformat(timespec="seconds"), error)


async def sync_jira(project_id: int) -> list[dict]:
    p = one("SELECT * FROM projects WHERE id=?", project_id)
    if not p or not p["jira_project_key"]:
        return []
    try:
        issues = await mcp_hub.call("jira", "jira_list_issues", {"project_key": p["jira_project_key"], "max_results": 300})
    except Exception as e:
        _mark(project_id, "jira", str(e)[:300])
        raise
    with tx() as c:
        c.execute("DELETE FROM jira_cache WHERE project_id=?", (project_id,))
        for i in issues:
            a = i.get("assignee") or {}
            c.execute("""INSERT INTO jira_cache(project_id,key,summary,status,status_category,assignee,assignee_id,due_date,updated,labels)
                         VALUES (?,?,?,?,?,?,?,?,?,?)""",
                      (project_id, i["key"], i["summary"], i["status"], i["statusCategory"], a.get("displayName"),
                       a.get("accountId"), i.get("dueDate"), i.get("updated"), dumps(i.get("labels", []))))
    _mark(project_id, "jira", None)
    return issues


async def sync_github(project_id: int) -> list[dict]:
    p = one("SELECT * FROM projects WHERE id=?", project_id)
    if not p or not p["github_repo"]:
        return []
    repo = p["github_repo"]
    try:
        prs = await mcp_hub.call("github", "github_list_pull_requests", {"repo": repo, "state": "all"})
        commits = await mcp_hub.call("github", "github_list_commits", {"repo": repo})
        issues = await mcp_hub.call("github", "github_list_issues", {"repo": repo})
    except Exception as e:
        _mark(project_id, "github", str(e)[:300])
        raise
    rows = (
        [("pr", f"#{x['number']}", x["title"], x["author"], x["state"], x["url"], x["updated_at"],
          jira_keys_in(x["title"], x.get("branch"), x.get("body"))) for x in prs]
        + [("commit", x["sha"], x["message"], x["author"], "committed", x["url"], x["date"], jira_keys_in(x["message"]))
           for x in commits]
        + [("issue", f"issue#{x['number']}", x["title"], x["author"], x["state"], x["url"], x["updated_at"],
            jira_keys_in(x["title"])) for x in issues]
    )
    with tx() as c:
        c.execute("DELETE FROM code_activity WHERE project_id=?", (project_id,))
        for kind, ref, title, author, state, url, updated, keys in rows:
            c.execute("""INSERT OR REPLACE INTO code_activity(project_id,repo,kind,ref,title,author,state,url,jira_keys,updated_at)
                         VALUES (?,?,?,?,?,?,?,?,?,?)""", (project_id, repo, kind, ref, title, author, state, url, dumps(keys), updated))
    _mark(project_id, "github", None)
    return rows


async def sync_all(project_id: int) -> dict:
    out = {}
    for name, fn in (("jira", sync_jira), ("github", sync_github)):
        try:
            out[name] = len(await fn(project_id))
        except Exception as e:  # noqa: BLE001
            out[name] = f"error: {e}"
    return out


def jira_issues(project_id: int) -> list[dict]:
    return all_("SELECT * FROM jira_cache WHERE project_id=? ORDER BY key", project_id)


def code_activity(project_id: int) -> list[dict]:
    rows = all_("SELECT * FROM code_activity WHERE project_id=? ORDER BY updated_at DESC", project_id)
    for r in rows:
        r["jira_keys"] = loads(r["jira_keys"], [])
    return rows


def code_state(project_id: int, key: str) -> dict:
    """What GitHub says about the work behind one Jira key."""
    ev = [a for a in code_activity(project_id) if key in a["jira_keys"]]
    prs = [e for e in ev if e["kind"] == "pr"]
    return {
        "evidence": [{"kind": e["kind"], "ref": e["ref"], "title": e["title"], "state": e["state"], "url": e["url"],
                      "author": e["author"]} for e in ev],
        "merged": any(p["state"] == "merged" for p in prs),
        "open_pr": any(p["state"] == "open" for p in prs),
        "commits": sum(1 for e in ev if e["kind"] == "commit"),
    }


async def notify_teams(title: str, text: str, people: list[str] | None = None) -> dict:
    try:
        return await mcp_hub.call("meetings", "teams_send_notification", {"title": title, "text": text, "people": people or []})
    except Exception as e:  # noqa: BLE001
        return {"delivered": False, "reason": str(e)}
