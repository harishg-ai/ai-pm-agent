"""HTTP API + static UI + background jobs (meeting polling, deadline checks)."""
import asyncio
import json
import logging
import re
import secrets
from contextlib import asynccontextmanager
from datetime import datetime, timezone

from fastapi import Body, Depends, FastAPI, File, Form, HTTPException, Request, Response, UploadFile
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from . import alerts, connectors, mcp_hub, pipeline, review
from .auth import check_project, current_user, hash_password, login, logout, project_ids_for, require_role
from .config import ROOT, settings
from .db import all_, dumps, init_db, loads, one, run, tx
from .transcribe import transcribe_audio

log = logging.getLogger("pm-agent")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logging.getLogger("httpx").setLevel(logging.WARNING)

PM = ("pm", "admin")
_processing: set[int] = set()
_tasks: set[asyncio.Task] = set()  # asyncio keeps only weak refs to tasks; hold them so none is collected mid-run


def _spawn(coro) -> asyncio.Task:
    t = asyncio.create_task(coro)
    _tasks.add(t)

    def done(task: asyncio.Task):
        _tasks.discard(task)
        if not task.cancelled() and task.exception():
            log.error("background job failed", exc_info=task.exception())
    t.add_done_callback(done)
    return t


# ---------------------------------------------------------------- background jobs

async def process_in_background(meeting_id: int):
    if meeting_id in _processing:
        return
    _processing.add(meeting_id)
    try:
        r = await pipeline.process_meeting(meeting_id)
        log.info("meeting %s processed: %s", meeting_id, r)
        if r.get("ok"):
            m = one("SELECT project_id, title FROM meetings WHERE id=?", meeting_id)
            for u in review.project_people(m["project_id"], ("pm",)):
                review.notify_user(u["id"], m["project_id"], "drafts_ready", f"Drafts ready for review: {m['title']}")
    finally:
        _processing.discard(meeting_id)


async def poll_once() -> list[int]:
    new = await pipeline.ingest_new_meetings()
    for mid in new:
        if one("SELECT status FROM meetings WHERE id=?", mid)["status"] == "ingested":
            _spawn(process_in_background(mid))
    return new


async def _meeting_loop():
    while True:
        try:
            await poll_once()
        except Exception as e:  # noqa: BLE001
            log.warning("meeting poll failed: %s", e)
        await asyncio.sleep(settings.poll_seconds)


async def _deadline_loop():
    await asyncio.sleep(5)
    while True:
        for p in all_("SELECT id FROM projects"):
            try:
                await connectors.sync_all(p["id"])
                pipeline.scan_code_mismatches(p["id"])
                await alerts.check_deadlines(p["id"])
            except Exception as e:  # noqa: BLE001
                log.warning("deadline check failed for project %s: %s", p["id"], e)
        await asyncio.sleep(settings.deadline_check_seconds)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    init_db()
    settings.uploads_dir.mkdir(parents=True, exist_ok=True)
    for m in all_("SELECT id FROM meetings WHERE status='processing'"):  # interrupted by a restart
        run("UPDATE meetings SET status='ingested' WHERE id=?", m["id"])
    tasks = [asyncio.create_task(_meeting_loop()), asyncio.create_task(_deadline_loop())] if settings.background_jobs else []
    yield
    for t in tasks:
        t.cancel()
    await mcp_hub.close_all()


app = FastAPI(title="AI Project Manager Agent", lifespan=lifespan)


@app.exception_handler(review.ReviewError)
async def _review_error(_req: Request, e: review.ReviewError):
    return JSONResponse({"detail": str(e)}, status_code=400)


@app.get("/api/health")
def api_health():
    return {"ok": True}


# ---------------------------------------------------------------- auth

@app.post("/api/login")
def api_login(response: Response, email: str = Body(...), password: str = Body(...)):
    token = login(email, password)
    if not token:
        raise HTTPException(401, "Wrong email or password")
    response.set_cookie("pm_session", token, httponly=True, samesite="lax", max_age=7 * 86400)
    return {"ok": True}


@app.post("/api/logout")
def api_logout(response: Response, user: dict = Depends(current_user)):
    logout(user["token"])
    response.delete_cookie("pm_session")
    return {"ok": True}


@app.get("/api/me")
def api_me(user: dict = Depends(current_user)):
    ids = project_ids_for(user)
    projects = all_(f"SELECT id,name,jira_project_key,github_repo FROM projects WHERE id IN ({','.join('?' * len(ids)) or 'NULL'})", *ids)
    unread = one("SELECT COUNT(*) n FROM notifications WHERE user_id=? AND read_at IS NULL", user["id"])["n"]
    return {"user": {k: user[k] for k in ("id", "email", "name", "role")}, "projects": projects, "unread": unread}


# ---------------------------------------------------------------- views per role

def _proj(user: dict, pid: int) -> dict:
    check_project(user, pid)
    p = one("SELECT * FROM projects WHERE id=?", pid)
    if not p:
        raise HTTPException(404, "Project not found")
    return p


@app.get("/api/projects/{pid}/overview")
def api_overview(pid: int, user: dict = Depends(current_user)):
    """Progress + forecast: every role can see this (the sponsor view)."""
    p = _proj(user, pid)
    fc = alerts.latest_forecast(pid) or alerts.compute_forecast(pid)
    out = {"project": {k: p[k] for k in ("id", "name", "jira_project_key", "github_repo", "target_date", "agreed_scope")},
           "forecast": fc,
           "recent_decisions": [{"meeting": r["title"], "date": r["started_at"][:10], "decisions": loads(r["decisions"], [])}
                                for r in all_("""SELECT m.title, m.started_at, mi.decisions FROM minutes mi JOIN meetings m ON m.id=mi.meeting_id
                                                 WHERE mi.project_id=? ORDER BY mi.id DESC LIMIT 5""", pid)],
           "open_change_requests": one("SELECT COUNT(*) n FROM change_requests WHERE project_id=? AND status='proposed'", pid)["n"],
           "high_risks": all_("SELECT type,title,severity,status,jira_key FROM raid WHERE project_id=? AND status!='closed' AND severity='high'", pid),
           "sync": all_("SELECT system,synced_at,error FROM sync_state WHERE project_id=?", pid)}
    if user["role"] in PM:
        out["waiting_drafts"] = one("SELECT COUNT(*) n FROM drafts WHERE project_id=? AND status IN ('waiting','edited')", pid)["n"]
        out["failed_writes"] = one("SELECT COUNT(*) n FROM drafts WHERE project_id=? AND apply_status='failed'", pid)["n"]
    return out


@app.get("/api/projects/{pid}/my-items")
def api_my_items(pid: int, user: dict = Depends(current_user)):
    """Team member view: their own action items and Jira issues."""
    _proj(user, pid)
    items = all_("SELECT * FROM action_items WHERE project_id=? AND owner_user_id=? ORDER BY status, due_date", pid, user["id"])
    issues = all_("SELECT * FROM jira_cache WHERE project_id=? AND assignee_id=? ORDER BY status_category, due_date", pid,
                  user.get("jira_account_id") or "-")
    tracked = {i["jira_key"] for i in items}
    return {"action_items": items, "jira_issues": [i for i in issues if i["key"] not in tracked]}


@app.post("/api/projects/{pid}/my-items/status")
async def api_my_item_status(pid: int, key: str = Body(...), status: str = Body(...), user: dict = Depends(current_user)):
    """One-tap status update by the person who owns the work (their own change, so it goes straight to Jira)."""
    _proj(user, pid)
    if status not in ("To Do", "In Progress", "Done"):
        raise HTTPException(400, "status must be To Do, In Progress or Done")
    owns = one("SELECT 1 FROM action_items WHERE project_id=? AND jira_key=? AND owner_user_id=?", pid, key, user["id"]) or \
        one("SELECT 1 FROM jira_cache WHERE project_id=? AND key=? AND assignee_id=?", pid, key, user.get("jira_account_id") or "-")
    if not owns:
        raise HTTPException(403, "You can only update your own items")
    r = await mcp_hub.call("jira", "jira_transition_issue", {"key": key, "to_status": status})
    run("UPDATE action_items SET status=?, updated_at=datetime('now') WHERE project_id=? AND jira_key=?",
        "done" if status == "Done" else "open", pid, key)
    run("UPDATE jira_cache SET status=?, status_category=? WHERE project_id=? AND key=?", r.get("status", status),
        {"Done": "done", "In Progress": "indeterminate"}.get(status, "new"), pid, key)
    return r


@app.get("/api/projects/{pid}/drafts")
def api_drafts(pid: int, status: str = "open", user: dict = Depends(require_role(*PM))):
    _proj(user, pid)
    where = {"open": "d.status IN ('waiting','edited')", "failed": "d.apply_status='failed'", "all": "1=1",
             "done": "d.status IN ('approved','rejected')"}.get(status, "1=1")
    rows = all_(f"""SELECT d.*, m.title meeting_title, m.started_at meeting_date FROM drafts d LEFT JOIN meetings m ON m.id=d.meeting_id
                    WHERE d.project_id=? AND {where} ORDER BY d.meeting_id DESC, CASE d.kind WHEN 'minutes' THEN 0 WHEN 'action_item' THEN 1
                    WHEN 'status_change' THEN 2 WHEN 'code_mismatch' THEN 3 WHEN 'change_request' THEN 4 ELSE 5 END, d.id""", pid)
    for d in rows:
        for k in ("payload", "original", "source_lines", "evidence", "warnings", "apply_result"):
            d[k] = loads(d[k], None if k == "apply_result" else [])
        d["sources"] = all_(f"SELECT idx,speaker,ts,text FROM transcript_lines WHERE meeting_id=? AND idx IN ({','.join('?' * len(d['source_lines'])) or 'NULL'}) ORDER BY idx",
                            d["meeting_id"], *d["source_lines"]) if d["meeting_id"] else []
    return rows


def _draft_for(user: dict, draft_id: int) -> dict:
    d = one("SELECT project_id FROM drafts WHERE id=?", draft_id)
    if not d:
        raise HTTPException(404, "Draft not found")
    check_project(user, d["project_id"])
    return d


@app.post("/api/drafts/{draft_id}/edit")
def api_edit(draft_id: int, changes: dict = Body(...), user: dict = Depends(require_role(*PM))):
    _draft_for(user, draft_id)
    return review.edit(draft_id, changes, user)


@app.post("/api/drafts/{draft_id}/approve")
async def api_approve(draft_id: int, user: dict = Depends(require_role(*PM))):
    _draft_for(user, draft_id)
    return await review.approve(draft_id, user)


@app.post("/api/drafts/{draft_id}/reject")
def api_reject(draft_id: int, note: str = Body("", embed=True), user: dict = Depends(require_role(*PM))):
    _draft_for(user, draft_id)
    return review.reject(draft_id, user, note)


@app.post("/api/drafts/{draft_id}/retry")
async def api_retry(draft_id: int, user: dict = Depends(require_role(*PM))):
    _draft_for(user, draft_id)
    return await review.apply(draft_id, user, retry=True)


@app.post("/api/drafts/approve-many")
async def api_approve_many(ids: list[int] = Body(..., embed=True), user: dict = Depends(require_role(*PM))):
    for i in ids:
        _draft_for(user, i)
    return await review.approve_many(ids, user)


@app.get("/api/projects/{pid}/raid")
def api_raid(pid: int, user: dict = Depends(require_role(*PM))):
    _proj(user, pid)
    return all_("SELECT * FROM raid WHERE project_id=? ORDER BY status='closed', CASE severity WHEN 'high' THEN 0 WHEN 'medium' THEN 1 ELSE 2 END", pid)


@app.get("/api/projects/{pid}/change-requests")
def api_crs(pid: int, user: dict = Depends(require_role(*PM))):
    _proj(user, pid)
    return all_("SELECT * FROM change_requests WHERE project_id=? ORDER BY id DESC", pid)


@app.get("/api/projects/{pid}/action-items")
def api_actions(pid: int, user: dict = Depends(require_role(*PM))):
    _proj(user, pid)
    return all_("SELECT * FROM action_items WHERE project_id=? ORDER BY status, due_date", pid)


@app.get("/api/projects/{pid}/minutes")
def api_minutes(pid: int, user: dict = Depends(current_user)):
    _proj(user, pid)
    rows = all_("""SELECT mi.*, m.title, m.started_at FROM minutes mi JOIN meetings m ON m.id=mi.meeting_id
                   WHERE mi.project_id=? ORDER BY m.started_at DESC""", pid)
    for r in rows:
        r["decisions"] = loads(r["decisions"], [])
    return rows


@app.get("/api/projects/{pid}/code")
def api_code(pid: int, user: dict = Depends(require_role(*PM))):
    _proj(user, pid)
    return {"jira": connectors.jira_issues(pid), "activity": connectors.code_activity(pid)[:100]}


@app.get("/api/projects/{pid}/history")
def api_history(pid: int, user: dict = Depends(require_role(*PM))):
    _proj(user, pid)
    rows = all_("""SELECT h.*, d.kind, d.title, u.name actor FROM history h JOIN drafts d ON d.id=h.draft_id
                   LEFT JOIN users u ON u.id=h.actor_user_id WHERE d.project_id=? ORDER BY h.id DESC LIMIT 300""", pid)
    for r in rows:
        r["original"], r["final"] = loads(r["original"]), loads(r["final"])
    return rows


@app.get("/api/projects/{pid}/metrics")
def api_metrics(pid: int, user: dict = Depends(require_role(*PM))):
    """Cost per meeting and per project; how much the PM trusts the drafts; time from meeting to record."""
    _proj(user, pid)
    per_meeting = all_("""SELECT m.id, m.title, m.started_at, m.status, m.processing_seconds, m.available_at, m.drafted_at,
                                 COALESCE(SUM(u.cost_usd),0) cost_usd, COALESCE(SUM(u.input_tokens),0) input_tokens,
                                 COALESCE(SUM(u.output_tokens),0) output_tokens,
                                 (SELECT MAX(d.decided_at) FROM drafts d WHERE d.meeting_id=m.id) last_decision,
                                 (SELECT COUNT(*) FROM drafts d WHERE d.meeting_id=m.id AND d.status IN ('waiting','edited')) waiting
                          FROM meetings m LEFT JOIN llm_usage u ON u.meeting_id=m.id WHERE m.project_id=? GROUP BY m.id ORDER BY m.started_at DESC""", pid)
    for m in per_meeting:
        m["minutes_to_record"] = None
        if m["last_decision"] and not m["waiting"]:
            m["minutes_to_record"] = round((_ts(m["last_decision"]) - _ts(m["available_at"])) / 60, 1)
    decided = all_("SELECT status, payload, original FROM drafts WHERE project_id=? AND status IN ('approved','rejected')", pid)
    approved = [d for d in decided if d["status"] == "approved"]
    as_written = [d for d in approved if loads(d["payload"]) == loads(d["original"])]
    total = one("SELECT COALESCE(SUM(cost_usd),0) c, COALESCE(SUM(input_tokens),0) i, COALESCE(SUM(output_tokens),0) o FROM llm_usage WHERE project_id=?", pid)
    return {"project_cost_usd": round(total["c"], 4), "input_tokens": total["i"], "output_tokens": total["o"],
            "decided": len(decided), "approved": len(approved), "approved_without_edits": len(as_written),
            "approved_without_edits_pct": round(100 * len(as_written) / len(approved)) if approved else None,
            "meetings": per_meeting}


def _ts(s: str) -> float:
    return datetime.fromisoformat(s.replace("Z", "+00:00").replace(" ", "T")).replace(tzinfo=timezone.utc).timestamp()


# ---------------------------------------------------------------- meetings

@app.get("/api/projects/{pid}/meetings")
def api_meetings(pid: int, user: dict = Depends(require_role(*PM))):
    _proj(user, pid)
    return all_("""SELECT m.*, (SELECT COUNT(*) FROM drafts d WHERE d.meeting_id=m.id AND d.status IN ('waiting','edited')) waiting
                   FROM meetings m WHERE m.project_id=? ORDER BY m.started_at DESC""", pid)


@app.get("/api/meetings/unlinked")
def api_unlinked(user: dict = Depends(require_role(*PM))):
    return all_("SELECT id,title,source,started_at FROM meetings WHERE project_id IS NULL ORDER BY started_at DESC")


@app.post("/api/meetings/{mid}/link")
async def api_link(mid: int, project_id: int = Body(..., embed=True), user: dict = Depends(require_role(*PM))):
    check_project(user, project_id)
    run("UPDATE meetings SET project_id=?, status='ingested' WHERE id=?", project_id, mid)
    _spawn(process_in_background(mid))
    return {"ok": True}


@app.get("/api/meetings/{mid}/transcript")
def api_transcript(mid: int, user: dict = Depends(require_role(*PM))):
    m = one("SELECT * FROM meetings WHERE id=?", mid)
    if not m:
        raise HTTPException(404, "Meeting not found")
    if m["project_id"]:
        check_project(user, m["project_id"])
    return {"meeting": m, "lines": all_("SELECT idx,speaker,ts,text FROM transcript_lines WHERE meeting_id=? ORDER BY idx", mid)}


@app.post("/api/meetings/{mid}/process")
async def api_process(mid: int, user: dict = Depends(require_role(*PM))):
    m = one("SELECT project_id FROM meetings WHERE id=?", mid)
    if not m or not m["project_id"]:
        raise HTTPException(400, "Link the meeting to a project first")
    check_project(user, m["project_id"])
    if one("SELECT 1 FROM drafts WHERE meeting_id=? AND status IN ('approved','rejected')", mid):
        raise HTTPException(400, "Drafts from this meeting have already been decided")
    with tx() as c:  # replace undecided drafts from an earlier run
        ids = [r[0] for r in c.execute("SELECT id FROM drafts WHERE meeting_id=?", (mid,)).fetchall()]
        c.executemany("DELETE FROM history WHERE draft_id=?", [(i,) for i in ids])
        c.execute("DELETE FROM drafts WHERE meeting_id=?", (mid,))
    return await pipeline.process_meeting(mid)


@app.post("/api/meetings/{mid}/private")
def api_mark_private(mid: int, scope: str = Body("meeting", embed=True), user: dict = Depends(require_role(*PM))):
    """Mark a meeting (or its whole recurring series) private: purge everything we stored about it."""
    m = one("SELECT * FROM meetings WHERE id=?", mid)
    if not m:
        raise HTTPException(404, "Meeting not found")
    if m["project_id"]:
        check_project(user, m["project_id"])
    if one("SELECT 1 FROM drafts WHERE meeting_id=? AND apply_status='applied'", mid):
        raise HTTPException(400, "Updates from this meeting were already written to Jira; remove them there first")
    with tx() as c:
        c.execute("INSERT OR IGNORE INTO private_rules(kind,value,created_by) VALUES ('meeting',?,?)", (m["external_id"], user["id"]))
        if scope == "series" and m["series_id"]:
            c.execute("INSERT OR IGNORE INTO private_rules(kind,value,created_by) VALUES ('series',?,?)", (m["series_id"], user["id"]))
        ids = [r[0] for r in c.execute("SELECT id FROM drafts WHERE meeting_id=?", (mid,)).fetchall()]
        c.executemany("DELETE FROM history WHERE draft_id=?", [(i,) for i in ids])
        c.execute("DELETE FROM drafts WHERE meeting_id=?", (mid,))
        c.execute("DELETE FROM llm_usage WHERE meeting_id=?", (mid,))
        c.execute("DELETE FROM transcript_lines WHERE meeting_id=?", (mid,))
        c.execute("DELETE FROM meetings WHERE id=?", (mid,))
        c.execute("INSERT OR IGNORE INTO skipped_meetings(external_id) VALUES (?)", (m["external_id"],))
    if m["source"] != "teams":
        f = settings.uploads_dir / f"{m['external_id'].split(':', 1)[1]}.json"
        f.unlink(missing_ok=True)
    return {"ok": True}


@app.get("/api/private-rules")
def api_private_rules(user: dict = Depends(require_role(*PM))):
    return all_("SELECT p.*, u.name created_by_name FROM private_rules p LEFT JOIN users u ON u.id=p.created_by ORDER BY p.id DESC")


@app.post("/api/private-rules")
def api_add_private_rule(kind: str = Body(...), value: str = Body(...), user: dict = Depends(require_role(*PM))):
    if kind not in ("meeting", "series", "title") or not value.strip():
        raise HTTPException(400, "kind must be meeting, series or title")
    run("INSERT OR IGNORE INTO private_rules(kind,value,created_by) VALUES (?,?,?)", kind, value.strip(), user["id"])
    return {"ok": True}


@app.delete("/api/private-rules/{rid}")
def api_del_private_rule(rid: int, user: dict = Depends(require_role(*PM))):
    run("DELETE FROM private_rules WHERE id=?", rid)
    return {"ok": True}


@app.post("/api/projects/{pid}/meetings/upload")
async def api_upload(pid: int, title: str = Form(...), started_at: str = Form(...), attendees: str = Form(""),
                     series_id: str = Form(""), source: str = Form("upload"), transcript: str = Form(""),
                     file: UploadFile | None = File(None), user: dict = Depends(require_role(*PM))):
    """Other meeting sources: an uploaded transcript, a recorded / uploaded audio file, or a Granola / Wispr Flow export.
    The file lands in the uploads folder and comes in through the meetings MCP server like any other meeting."""
    _proj(user, pid)
    if source not in ("upload", "recording", "granola", "wispr"):
        raise HTTPException(400, "Unknown source")
    content, segments, fmt = transcript, None, "auto"
    if file is not None and file.filename:
        data = await file.read()
        if (file.content_type or "").startswith(("audio/", "video/")) or re.search(r"\.(mp3|wav|m4a|webm|ogg|mp4)$", file.filename, re.I):
            segments = await transcribe_audio(data, file.content_type or "audio/webm")
        else:
            content = data.decode("utf-8", errors="replace")
            if file.filename.lower().endswith(".json"):
                try:
                    j = json.loads(content)
                    segments = j.get("segments") or None
                    content = j.get("transcript") or j.get("content") or j.get("text") or content
                except ValueError:
                    pass
            fmt = "vtt" if file.filename.lower().endswith(".vtt") else "srt" if file.filename.lower().endswith(".srt") else "auto"
    if not content.strip() and not segments:
        raise HTTPException(400, "Provide a transcript, a transcript file or an audio file")
    for r in all_("SELECT kind,value FROM private_rules"):
        if r["kind"] == "title" and r["value"].lower() in title.lower():
            raise HTTPException(400, "This meeting matches a private rule; it was not stored")
    uid = f"{datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S')}-{secrets.token_hex(3)}"
    settings.uploads_dir.mkdir(parents=True, exist_ok=True)
    (settings.uploads_dir / f"{uid}.json").write_text(json.dumps({
        "id": uid, "source": source, "title": title, "started_at": started_at, "project_id": pid,
        "attendees": [a.strip() for a in attendees.split(",") if a.strip()], "series_id": series_id or None,
        "format": fmt, "content": content, "segments": segments,
        "uploaded_at": datetime.now(timezone.utc).isoformat()}), encoding="utf-8")
    new = await poll_once()
    return {"ok": True, "meeting_ids": new}


@app.post("/api/poll")
async def api_poll(user: dict = Depends(require_role(*PM))):
    return {"new_meetings": await poll_once()}


@app.post("/api/projects/{pid}/sync")
async def api_sync(pid: int, user: dict = Depends(require_role(*PM))):
    _proj(user, pid)
    out = await connectors.sync_all(pid)
    out["mismatch_drafts"] = pipeline.scan_code_mismatches(pid)
    out["alerts"] = await alerts.check_deadlines(pid)
    return out


# ---------------------------------------------------------------- notifications

@app.get("/api/notifications")
def api_notifications(user: dict = Depends(current_user)):
    return all_("SELECT * FROM notifications WHERE user_id=? ORDER BY id DESC LIMIT 100", user["id"])


@app.post("/api/notifications/read")
def api_notifications_read(user: dict = Depends(current_user)):
    run("UPDATE notifications SET read_at=datetime('now') WHERE user_id=? AND read_at IS NULL", user["id"])
    return {"ok": True}


# ---------------------------------------------------------------- admin

ADMIN = require_role("admin")


@app.get("/api/admin/status")
async def api_admin_status(user: dict = Depends(ADMIN)):
    status = {}
    tracker_ok = bool(settings.azdo_org_url and settings.azdo_pat) if settings.tracker == "azure-devops" \
        else bool(settings.jira_base_url and settings.jira_api_token)
    for name, configured in (("jira", tracker_ok),
                             ("github", bool(settings.github_token)),
                             ("meetings", True)):
        try:
            tools = await mcp_hub.list_tools(name)
            status[name] = {"connected": True, "configured": configured, "tools": tools}
        except Exception as e:  # noqa: BLE001
            status[name] = {"connected": False, "configured": configured, "error": str(e)}
    status["meetings"]["teams_configured"] = bool(settings.ms_tenant_id and settings.ms_client_id and settings.ms_organizer_user_id)
    status["meetings"]["teams_webhook"] = bool(settings.teams_webhook_url)
    status["meetings"]["audio_transcription"] = bool(settings.deepgram_api_key)
    status["jira"]["tracker"] = settings.tracker
    status["llm"] = {"provider": settings.llm_provider, "model": settings.llm_model}
    status["sync"] = all_("SELECT s.*, p.name FROM sync_state s JOIN projects p ON p.id=s.project_id")
    return status


@app.get("/api/admin/users")
def api_users(user: dict = Depends(ADMIN)):
    return all_("SELECT id,email,name,role,jira_account_id,github_login,aliases FROM users ORDER BY role, name")


@app.post("/api/admin/users")
def api_create_user(email: str = Body(...), name: str = Body(...), role: str = Body(...), password: str = Body(...),
                    jira_account_id: str = Body(""), github_login: str = Body(""), aliases: str = Body(""),
                    user: dict = Depends(ADMIN)):
    if role not in ("admin", "pm", "member", "sponsor"):
        raise HTTPException(400, "Bad role")
    run("""INSERT INTO users(email,name,role,password_hash,jira_account_id,github_login,aliases) VALUES (?,?,?,?,?,?,?)
           ON CONFLICT(email) DO UPDATE SET name=excluded.name, role=excluded.role, password_hash=excluded.password_hash,
           jira_account_id=excluded.jira_account_id, github_login=excluded.github_login, aliases=excluded.aliases""",
        email, name, role, hash_password(password), jira_account_id or None, github_login or None, aliases)
    return {"ok": True}


@app.get("/api/admin/projects")
def api_admin_projects(user: dict = Depends(ADMIN)):
    ps = all_("SELECT * FROM projects")
    for p in ps:
        p["members"] = all_("SELECT u.id,u.name,u.role FROM users u JOIN project_members pm ON pm.user_id=u.id WHERE pm.project_id=?", p["id"])
    return ps


@app.post("/api/admin/projects")
def api_save_project(body: dict = Body(...), user: dict = Depends(ADMIN)):
    fields = ("name", "agreed_scope", "jira_project_key", "github_repo", "meeting_keywords", "start_date", "target_date")
    vals = [body.get(f) or None for f in fields]
    if not body.get("name"):
        raise HTTPException(400, "name is required")
    if body.get("id"):
        run(f"UPDATE projects SET {', '.join(f + '=?' for f in fields)} WHERE id=?", *vals, body["id"])
        pid = body["id"]
    else:
        pid = run(f"INSERT INTO projects({','.join(fields)}) VALUES ({','.join('?' * len(fields))})", *vals)
    if "member_ids" in body:
        with tx() as c:
            c.execute("DELETE FROM project_members WHERE project_id=?", (pid,))
            c.executemany("INSERT INTO project_members(project_id,user_id) VALUES (?,?)", [(pid, int(u)) for u in body["member_ids"]])
    return {"id": pid}


@app.get("/api/admin/jira-users")
async def api_jira_users(project_key: str, user: dict = Depends(ADMIN)):
    return await mcp_hub.call("jira", "jira_list_project_users", {"project_key": project_key})


# ---------------------------------------------------------------- UI

app.mount("/static", StaticFiles(directory=ROOT / "public"), name="static")


@app.get("/")
def index():
    return FileResponse(ROOT / "public" / "index.html")


def run_server():
    import uvicorn
    uvicorn.run("app.main:app", host="127.0.0.1", port=settings.port)


if __name__ == "__main__":
    run_server()
