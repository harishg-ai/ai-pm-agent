"""Review queue and Jira write-back.

Nothing is written to Jira or sent to anyone without a recorded approval. Every write is idempotent, so a retry
after a failure never creates duplicates:
  * issues the agent creates carry the label pm-agent-d<draft uid>; before creating we search for that label
  * comments carry the marker [pm-agent d<draft uid>]; before commenting we look for it
  * transitions are skipped when the issue is already in the target status
"""
from . import connectors, mcp_hub
from .config import settings
from .db import all_, dumps, loads, one, run, tx

EDITABLE = {
    "minutes": {"summary", "decisions"},
    "action_item": {"description", "owner_name", "owner_user_id", "due_date", "existing_issue_key"},
    "raid": {"type", "title", "description", "severity", "owner_name", "status", "update_of_existing_id"},
    "change_request": {"request", "quote", "impact"},
    "status_change": {"issue_key", "proposed_status"},
    "code_mismatch": {"comment"},
}


class ReviewError(ValueError):
    pass


def get_draft(draft_id: int) -> dict:
    d = one("SELECT * FROM drafts WHERE id=?", draft_id)
    if not d:
        raise ReviewError("Draft not found")
    for k in ("payload", "original", "source_lines", "evidence", "warnings", "apply_result"):
        d[k] = loads(d[k], None if k == "apply_result" else [])
    return d


def edit(draft_id: int, changes: dict, user: dict) -> dict:
    d = get_draft(draft_id)
    if d["status"] in ("approved", "rejected"):
        raise ReviewError("Draft already decided")
    allowed = EDITABLE[d["kind"]]
    new = dict(d["payload"])
    for k, v in changes.items():
        if k not in allowed:
            raise ReviewError(f"Field '{k}' cannot be edited on a {d['kind']} draft")
        new[k] = v
    if d["kind"] == "action_item" and "owner_name" in changes:
        u = one("SELECT id, jira_account_id FROM users WHERE lower(name)=lower(?)", changes["owner_name"] or "")
        new["owner_user_id"] = u["id"] if u else None
        new["owner_jira_account_id"] = u["jira_account_id"] if u else None
    if d["kind"] == "status_change" and "issue_key" in changes:
        i = one("SELECT status FROM jira_cache WHERE project_id=? AND key=?", d["project_id"], changes["issue_key"])
        if not i:
            raise ReviewError(f"{changes['issue_key']} is not an issue in this project's Jira")
        new["current_status"] = i["status"]
    # drop warnings the PM has just resolved (owner / date filled in by hand)
    warnings = [w for w in d["warnings"]
                if not (new.get("owner_name") and w.startswith("Owner missing"))
                and not (new.get("due_date") and (w.startswith("Due date missing") or w.startswith("Deadline ")))]
    with tx() as c:
        c.execute("UPDATE drafts SET payload=?, warnings=?, status='edited', needs_decision=0 WHERE id=?",
                  (dumps(new), dumps(warnings), draft_id))
        c.execute("INSERT INTO history(draft_id,action,original,final,actor_user_id) VALUES (?,?,?,?,?)",
                  (draft_id, "edited", dumps(d["original"]), dumps(new), user["id"]))
    return get_draft(draft_id)


def reject(draft_id: int, user: dict, note: str = "") -> dict:
    d = get_draft(draft_id)
    if d["status"] in ("approved", "rejected"):
        raise ReviewError("Draft already decided")
    with tx() as c:
        c.execute("UPDATE drafts SET status='rejected', decided_by=?, decided_at=datetime('now') WHERE id=?", (user["id"], draft_id))
        c.execute("INSERT INTO history(draft_id,action,original,final,actor_user_id,note) VALUES (?,?,?,?,?,?)",
                  (draft_id, "rejected", dumps(d["original"]), dumps(d["payload"]), user["id"], note))
    return get_draft(draft_id)


async def approve(draft_id: int, user: dict) -> dict:
    d = get_draft(draft_id)
    if d["status"] == "rejected":
        raise ReviewError("Draft was rejected")
    if d["status"] != "approved":
        if d["kind"] in ("status_change", "code_mismatch") and not d["payload"].get("issue_key"):
            raise ReviewError("Choose the Jira issue this applies to before approving")
        with tx() as c:
            c.execute("UPDATE drafts SET status='approved', decided_by=?, decided_at=datetime('now'), apply_status='pending' WHERE id=?",
                      (user["id"], draft_id))
            c.execute("INSERT INTO history(draft_id,action,original,final,actor_user_id,note) VALUES (?,?,?,?,?,?)",
                      (draft_id, "approved", dumps(d["original"]), dumps(d["payload"]), user["id"],
                       "approved as written" if d["payload"] == d["original"] else "approved with edits"))
    return await apply(draft_id, user)


async def approve_many(ids: list[int], user: dict) -> list[dict]:
    out = []
    for i in ids:
        try:
            out.append({"id": i, "ok": True, "draft": await approve(i, user)})
        except Exception as e:  # noqa: BLE001
            out.append({"id": i, "ok": False, "error": str(e)})
    return out


async def apply(draft_id: int, user: dict | None, retry: bool = False) -> dict:
    """Write an approved draft to Jira / the project record. Safe to call again after a failure."""
    d = get_draft(draft_id)
    if d["status"] != "approved":
        raise ReviewError("Only approved drafts are applied")
    if d["apply_status"] == "applied":
        return d
    project = one("SELECT * FROM projects WHERE id=?", d["project_id"])
    if retry:
        run("INSERT INTO history(draft_id,action,actor_user_id,note) VALUES (?,?,?,?)", draft_id, "retried",
            user["id"] if user else None, "retry after failed write")
    try:
        result = await APPLIERS[d["kind"]](d, project)
        # people are told once per draft, even if the Jira write is retried later
        already_notified = one("SELECT 1 FROM history WHERE draft_id=? AND action='applied'", draft_id)
        with tx() as c:
            c.execute("UPDATE drafts SET apply_status='applied', apply_error=NULL, apply_result=? WHERE id=?", (dumps(result), draft_id))
            c.execute("INSERT INTO history(draft_id,action,final,actor_user_id,note) VALUES (?,?,?,?,?)",
                      (draft_id, "applied", dumps(d["payload"]), user["id"] if user else None, dumps(result)))
        if not already_notified:
            await _notify_after_apply(d, project, result)
    except Exception as e:  # noqa: BLE001
        with tx() as c:
            c.execute("UPDATE drafts SET apply_status='failed', apply_error=? WHERE id=?", (str(e)[:1000], draft_id))
            c.execute("INSERT INTO history(draft_id,action,actor_user_id,note) VALUES (?,?,?,?)",
                      (draft_id, "apply_failed", user["id"] if user else None, str(e)[:1000]))
    return get_draft(draft_id)


# ---------------------------------------------------------------- Jira helpers (idempotent)

def _ref(d: dict):
    return d["uid"] or d["id"]  # drafts made before uid existed are already in Jira under their id


def _label(d: dict) -> str:
    return f"pm-agent-d{_ref(d)}"


def _marker(d: dict) -> str:
    return f"[pm-agent d{_ref(d)}]"


def _quote_block(d: dict) -> str:
    lines = all_(f"SELECT idx,speaker,text FROM transcript_lines WHERE meeting_id=? AND idx IN ({','.join('?' * len(d['source_lines']))})",
                 d["meeting_id"], *d["source_lines"]) if d["meeting_id"] and d["source_lines"] else []
    m = one("SELECT title, started_at FROM meetings WHERE id=?", d["meeting_id"]) if d["meeting_id"] else None
    head = f"Source: {m['title']} ({m['started_at'][:10]})\n" if m else ""
    return head + "\n".join(f'L{l["idx"]} {l["speaker"] or "Unknown"}: "{l["text"]}"' for l in lines)


async def _create_issue_once(d: dict, project: dict, summary: str, description: str, labels: list[str],
                             assignee: str | None = None, due: str | None = None) -> dict:
    existing = await mcp_hub.call("jira", "jira_search", {"jql": f'labels = "{_label(d)}"', "max_results": 1})
    if existing:
        return {"key": existing[0]["key"], "created": False, "note": "already created by an earlier attempt"}
    r = await mcp_hub.call("jira", "jira_create_issue", {
        "project_key": project["jira_project_key"], "summary": summary,
        "description": f"{description}\n\n{_quote_block(d)}\n\nCreated by the PM agent after approval. {_marker(d)}",
        "issue_type": settings.jira_issue_type, "assignee_account_id": assignee or "", "due_date": due or "",
        "labels": ["pm-agent", _label(d), *labels]})
    return {"key": r["key"], "url": r.get("url"), "created": True}


async def _comment_once(d: dict, key: str, body: str) -> dict:
    marker = _marker(d)
    comments = await mcp_hub.call("jira", "jira_list_comments", {"key": key})
    if any(marker in (c.get("body") or "") for c in comments):
        return {"key": key, "comment": "already posted"}
    r = await mcp_hub.call("jira", "jira_add_comment", {"key": key, "body": f"{body}\n\n{_quote_block(d)}\n{marker}"})
    return {"key": key, "comment_id": r.get("commentId")}


def _require_jira(project: dict):
    if not project.get("jira_project_key"):
        raise ReviewError("This project has no linked Jira project")


# ---------------------------------------------------------------- appliers per draft kind

async def _apply_minutes(d, project):
    p = d["payload"]
    if not one("SELECT 1 FROM minutes WHERE draft_id=?", d["id"]):
        run("INSERT INTO minutes(project_id,meeting_id,draft_id,summary,decisions) VALUES (?,?,?,?,?)",
            d["project_id"], d["meeting_id"], d["id"], p["summary"], dumps(p.get("decisions", [])))
    return {"recorded": "minutes"}


async def _apply_action(d, project):
    _require_jira(project)
    p = d["payload"]
    desc = f"Action item: {p['description']}\nOwner: {p.get('owner_name') or 'MISSING'}\nDue: {p.get('due_date') or 'MISSING'}"
    if p.get("existing_issue_key"):
        res = await _comment_once(d, p["existing_issue_key"], desc)
        if p.get("due_date"):
            await mcp_hub.call("jira", "jira_update_issue", {"key": p["existing_issue_key"], "due_date": p["due_date"]})
        key = p["existing_issue_key"]
    else:
        res = await _create_issue_once(d, project, p["description"], desc, ["action-item"],
                                       p.get("owner_jira_account_id"), p.get("due_date"))
        key = res["key"]
    if not one("SELECT 1 FROM action_items WHERE draft_id=?", d["id"]):
        run("""INSERT INTO action_items(project_id,meeting_id,draft_id,description,owner_user_id,owner_name,due_date,jira_key,source_lines)
               VALUES (?,?,?,?,?,?,?,?,?)""", d["project_id"], d["meeting_id"], d["id"], p["description"], p.get("owner_user_id"),
            p.get("owner_name"), p.get("due_date"), key, dumps(d["source_lines"]))
    return res


async def _apply_raid(d, project):
    p = d["payload"]
    if p.get("update_of_existing_id"):
        r = one("SELECT * FROM raid WHERE id=? AND project_id=?", p["update_of_existing_id"], d["project_id"])
        if not r:
            raise ReviewError("RAID entry to update no longer exists")
        run("UPDATE raid SET description=?, severity=?, status=?, owner_name=COALESCE(?,owner_name), updated_at=datetime('now') WHERE id=?",
            p["description"], p["severity"], p["status"], p.get("owner_name"), r["id"])
        res = {"raid_id": r["id"], "updated": True}
        if r["jira_key"]:
            res |= await _comment_once(d, r["jira_key"], f"RAID update ({p['type']}, {p['severity']}, {p['status']}): {p['description']}")
        return res
    _require_jira(project)
    res = await _create_issue_once(d, project, f"[{p['type'].capitalize()}] {p['title']}",
                                   f"{p['type'].capitalize()} - severity {p['severity']}\n{p['description']}\nOwner: {p.get('owner_name') or 'MISSING'}",
                                   ["raid", f"raid-{p['type']}"])
    if not one("SELECT 1 FROM raid WHERE jira_key=? AND project_id=?", res["key"], d["project_id"]):
        rid = run("""INSERT INTO raid(project_id,type,title,description,severity,owner_name,status,jira_key,source_lines)
                     VALUES (?,?,?,?,?,?,?,?,?)""", d["project_id"], p["type"], p["title"], p["description"], p["severity"],
                  p.get("owner_name"), p["status"], res["key"], dumps(d["source_lines"]))
        res["raid_id"] = rid
    return res


async def _apply_change_request(d, project):
    _require_jira(project)
    p = d["payload"]
    res = await _create_issue_once(d, project, f"[Change request] {p['request']}",
                                   f"Requested in a meeting; not in the agreed scope. Needs approval before work starts.\n"
                                   f"Quote: \"{p['quote']}\"\nLikely impact: {p['impact']}", ["change-request"])
    if not one("SELECT 1 FROM change_requests WHERE draft_id=?", d["id"]):
        run("INSERT INTO change_requests(project_id,meeting_id,draft_id,request,quote,impact,jira_key) VALUES (?,?,?,?,?,?,?)",
            d["project_id"], d["meeting_id"], d["id"], p["request"], p["quote"], p["impact"], res["key"])
    return res


async def _apply_status(d, project):
    p = d["payload"]
    key, target = p["issue_key"], p["proposed_status"]
    res: dict = {"key": key}
    try:
        res |= await mcp_hub.call("jira", "jira_transition_issue", {"key": key, "to_status": target})
    except mcp_hub.ToolError as e:
        if target.lower() != "blocked":
            raise
        await mcp_hub.call("jira", "jira_update_issue", {"key": key, "add_labels": ["blocked"]})
        res |= {"changed": False, "note": f"no 'Blocked' status in this workflow; labelled 'blocked' instead ({e})"[:300]}
    ev = "\n".join(f"- GitHub {e['kind']} {e['ref']} [{e['state']}] {e['title']} {e.get('url') or ''}" for e in d["evidence"])
    res["comment"] = (await _comment_once(d, key, f"Status set to {target} after the project manager approved it.\n"
                                                  f"Said in the meeting: {p['statement']}" + (f"\nGitHub evidence:\n{ev}" if ev else "")))
    run("UPDATE action_items SET status=? WHERE jira_key=? AND project_id=?", "done" if target == "Done" else "open", key, d["project_id"])
    return res


async def _apply_mismatch(d, project):
    p = d["payload"]
    ev = "\n".join(f"- GitHub {e['kind']} {e['ref']} [{e['state']}] {e.get('url') or ''}" for e in d["evidence"])
    return await _comment_once(d, p["issue_key"], f"{p['comment']}\n{ev}")


APPLIERS = {"minutes": _apply_minutes, "action_item": _apply_action, "raid": _apply_raid,
            "change_request": _apply_change_request, "status_change": _apply_status, "code_mismatch": _apply_mismatch}


# ---------------------------------------------------------------- tell the people affected

def notify_user(user_id: int, project_id: int, kind: str, message: str, via: str = "app"):
    run("INSERT INTO notifications(user_id,project_id,kind,message,delivered_via) VALUES (?,?,?,?,?)",
        user_id, project_id, kind, message, via)


def project_people(project_id: int, roles: tuple[str, ...]) -> list[dict]:
    return all_(f"""SELECT u.* FROM users u JOIN project_members pm ON pm.user_id=u.id
                    WHERE pm.project_id=? AND u.role IN ({','.join('?' * len(roles))})""", project_id, *roles)


async def _notify_after_apply(d: dict, project: dict, result: dict):
    p, pid = d["payload"], d["project_id"]
    key = result.get("key")
    people: list[dict] = []
    if d["kind"] == "action_item":
        msg = f"New action item for you: {p['description']}" + (f" (due {p['due_date']})" if p.get("due_date") else "") + (f" - {key}" if key else "")
        if p.get("owner_user_id"):
            people = [one("SELECT * FROM users WHERE id=?", p["owner_user_id"])]
    elif d["kind"] == "status_change":
        msg = f"{key} moved to {p['proposed_status']} (approved from meeting notes)"
        i = one("SELECT assignee_id FROM jira_cache WHERE project_id=? AND key=?", pid, key)
        if i and i["assignee_id"]:
            people = all_("SELECT * FROM users WHERE jira_account_id=?", i["assignee_id"])
    elif d["kind"] == "change_request":
        msg = f"Possible change request logged: {p['request']} ({key})"
        people = project_people(pid, ("sponsor", "pm"))
    elif d["kind"] == "raid":
        msg = f"RAID log: {d['title']}" + (f" ({key})" if key else "")
        people = project_people(pid, ("pm",))
    elif d["kind"] == "minutes":
        msg = f"Minutes approved: {d['title'].removeprefix('Minutes: ')}"
        people = project_people(pid, ("member", "pm", "sponsor"))
    else:
        msg = f"{d['title']}"
        people = project_people(pid, ("pm",))
    people = [u for u in people if u]
    teams = await connectors.notify_teams(f"[{project['name']}] {d['kind'].replace('_', ' ')}", msg, [u["name"] for u in people])
    via = "app+teams" if teams.get("delivered") else "app"
    for u in people:
        notify_user(u["id"], pid, d["kind"], msg, via)
