"""Deadline alerts and the delivery forecast. Runs on a timer, independent of meetings."""
from datetime import date, datetime, timedelta, timezone

from . import connectors
from .db import all_, dumps, loads, one, run
from .review import notify_user, project_people


def _d(s: str | None) -> date | None:
    try:
        return date.fromisoformat(s[:10]) if s else None
    except ValueError:
        return None


def compute_forecast(project_id: int, today: date | None = None) -> dict:
    today = today or datetime.now(timezone.utc).date()
    p = one("SELECT * FROM projects WHERE id=?", project_id)
    issues = [i for i in connectors.jira_issues(project_id) if "change-request" not in (loads(i["labels"], []))]
    total = len(issues)
    done = [i for i in issues if i["status_category"] == "done"]
    in_progress = [i for i in issues if i["status_category"] == "indeterminate"]
    window = 14
    recent_done = [i for i in done if (_d(i["updated"]) or date.min) >= today - timedelta(days=window)]
    rate = len(recent_done) / window  # issues per day
    remaining = total - len(done)
    overdue_jira = [i for i in issues if i["status_category"] != "done" and _d(i["due_date"]) and _d(i["due_date"]) < today]
    overdue_actions = all_("SELECT * FROM action_items WHERE project_id=? AND status='open' AND due_date < ?", project_id, today.isoformat())
    projected = None
    if remaining == 0:
        projected = today
    elif rate > 0:
        projected = today + timedelta(days=round(remaining / rate))
    target = _d(p.get("target_date")) if p else None
    if remaining == 0:
        health = "done"
    elif not projected:
        health = "unknown"
    elif target and projected > target:
        health = "late"
    elif target and (projected > target - timedelta(days=7) or overdue_jira or overdue_actions):
        health = "at_risk"
    else:
        health = "on_track" if not (overdue_jira or overdue_actions) else "at_risk"
    data = {
        "as_of": today.isoformat(), "total": total, "done": len(done), "in_progress": len(in_progress),
        "percent_complete": round(100 * len(done) / total) if total else 0,
        "throughput_per_week": round(rate * 7, 1), "remaining": remaining,
        "projected_finish": projected.isoformat() if projected else None,
        "target_date": target.isoformat() if target else None, "health": health,
        "overdue": [{"key": i["key"], "summary": i["summary"], "due": i["due_date"], "assignee": i["assignee"]} for i in overdue_jira]
                   + [{"key": a["jira_key"], "summary": a["description"], "due": a["due_date"], "assignee": a["owner_name"]}
                      for a in overdue_actions if not any(a["jira_key"] == i["key"] for i in overdue_jira)],
    }
    run("INSERT INTO forecasts(project_id,data) VALUES (?,?)", project_id, dumps(data))
    return data


def latest_forecast(project_id: int) -> dict | None:
    r = one("SELECT data FROM forecasts WHERE project_id=? ORDER BY id DESC LIMIT 1", project_id)
    return loads(r["data"]) if r else None


async def check_deadlines(project_id: int, today: date | None = None) -> list[str]:
    """Alert the owner and the PM as soon as an open item passes its due date, then update the forecast."""
    today = today or datetime.now(timezone.utc).date()
    p = one("SELECT * FROM projects WHERE id=?", project_id)
    alerts = []
    # keep action items in step with Jira
    for a in all_("SELECT a.id, j.status_category FROM action_items a JOIN jira_cache j ON j.key=a.jira_key AND j.project_id=a.project_id "
                  "WHERE a.project_id=?", project_id):
        run("UPDATE action_items SET status=? WHERE id=?", "done" if a["status_category"] == "done" else "open", a["id"])
    pms = project_people(project_id, ("pm",))

    for a in all_("SELECT * FROM action_items WHERE project_id=? AND status='open' AND due_date < ? AND alerted_at IS NULL",
                  project_id, today.isoformat()):
        msg = f"Overdue: '{a['description']}' was due {a['due_date']}" + (f" ({a['jira_key']})" if a["jira_key"] else "") + \
              f". Owner: {a['owner_name'] or 'MISSING'}"
        alerts.append(msg)
        targets = {u["id"]: u for u in pms}
        if a["owner_user_id"]:
            u = one("SELECT * FROM users WHERE id=?", a["owner_user_id"])
            if u:
                targets[u["id"]] = u
        teams = await connectors.notify_teams(f"[{p['name']}] Deadline missed", msg, [u["name"] for u in targets.values()])
        for u in targets.values():
            notify_user(u["id"], project_id, "overdue", msg, "app+teams" if teams.get("delivered") else "app")
        run("UPDATE action_items SET alerted_at=datetime('now') WHERE id=?", a["id"])

    tracked = {r["jira_key"] for r in all_("SELECT jira_key FROM action_items WHERE project_id=? AND jira_key IS NOT NULL", project_id)}
    for i in connectors.jira_issues(project_id):
        due = _d(i["due_date"])
        if i["status_category"] == "done" or not due or due >= today or i["key"] in tracked:
            continue
        tag = f"overdue:{i['key']}:{i['due_date']}"
        if one("SELECT 1 FROM notifications WHERE project_id=? AND kind=? LIMIT 1", project_id, tag):
            continue
        msg = f"Overdue: {i['key']} '{i['summary']}' was due {i['due_date']} and is still '{i['status']}'. Assignee: {i['assignee'] or 'none'}"
        alerts.append(msg)
        targets = {u["id"]: u for u in pms}
        for u in all_("SELECT * FROM users WHERE jira_account_id=?", i["assignee_id"] or "-"):
            targets[u["id"]] = u
        teams = await connectors.notify_teams(f"[{p['name']}] Deadline missed", msg, [u["name"] for u in targets.values()])
        for u in targets.values():
            notify_user(u["id"], project_id, tag, msg, "app+teams" if teams.get("delivered") else "app")
    compute_forecast(project_id, today)
    return alerts
