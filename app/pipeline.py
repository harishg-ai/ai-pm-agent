"""Meeting in -> drafts out.

ingest_new_meetings(): list meetings from the meeting MCP server (metadata only), drop private ones before any
                       transcript is fetched, link the rest to a project, fetch + store the transcript.
process_meeting():     sync Jira + GitHub live, ask the AI for minutes / actions / RAID / scope changes / status
                       changes, then check every item in code before it becomes a draft:
                         - no valid transcript source lines -> dropped (never shown)
                         - owner not actually said -> marked missing
                         - deadline phrase not in the source lines or not resolvable -> marked missing
                         - Jira keys must exist; GitHub evidence adjusts match confidence; low confidence -> PM decides
                         - said "done" but the PR is still open -> flagged
"""
import re
import secrets
import time
from datetime import date, datetime, timezone

from . import connectors, mcp_hub
from .config import settings
from .dates import resolve_due
from .db import all_, dumps, loads, one, run, tx
from .llm import ExtractionFailed, extract
from .schemas import MeetingExtraction
from .transcript import parse_transcript, render_numbered


# ---------------------------------------------------------------- privacy + ingest

def is_private(m: dict) -> bool:
    rules = all_("SELECT kind, value FROM private_rules")
    for r in rules:
        v = r["value"].lower()
        if r["kind"] == "meeting" and m["external_id"].lower() == v:
            return True
        if r["kind"] == "series" and m.get("series_id") and m["series_id"].lower() == v:
            return True
        if r["kind"] == "title" and v in (m.get("title") or "").lower():
            return True
    return False


def link_project(m: dict) -> int | None:
    if m.get("project_id"):
        return int(m["project_id"])
    title = (m.get("title") or "").lower()
    for p in all_("SELECT id, meeting_keywords, name FROM projects"):
        kws = [k.strip().lower() for k in (p["meeting_keywords"] or "").split(",") if k.strip()] or [p["name"].lower()]
        if any(k in title for k in kws):
            return p["id"]
    return None


async def ingest_new_meetings() -> list[int]:
    listing = await mcp_hub.call("meetings", "meetings_list", {})
    new_ids = []
    for m in listing["meetings"]:
        if one("SELECT 1 FROM meetings WHERE external_id=?", m["external_id"]) or \
           one("SELECT 1 FROM skipped_meetings WHERE external_id=?", m["external_id"]):
            continue
        if is_private(m):
            # never read, never stored: keep only the id so we don't look at it again
            run("INSERT OR IGNORE INTO skipped_meetings(external_id) VALUES (?)", m["external_id"])
            continue
        mid = await ingest_one(m)
        if mid:
            new_ids.append(mid)
    return new_ids


async def ingest_one(m: dict) -> int | None:
    project_id = link_project(m)
    mid = run("""INSERT INTO meetings(project_id,source,external_id,series_id,title,started_at,attendees,status)
                 VALUES (?,?,?,?,?,?,?,?)""", project_id, m["source"], m["external_id"], m.get("series_id"), m["title"],
              m["started_at"], dumps(m.get("attendees") or []), "ingested" if project_id else "unlinked")
    if project_id:
        await fetch_transcript(mid)
    return mid


async def fetch_transcript(meeting_id: int):
    m = one("SELECT * FROM meetings WHERE id=?", meeting_id)
    if one("SELECT 1 FROM transcript_lines WHERE meeting_id=?", meeting_id):
        return
    source, ext_id = m["source"], m["external_id"].split(":", 1)[1]
    if source == "teams":
        meeting_part, transcript_part = ext_id.split(":")
        ext_id = f"{meeting_part}|{transcript_part}"
    t = await mcp_hub.call("meetings", "meetings_get_transcript", {"source": source, "id": ext_id})
    lines = parse_transcript(t.get("content") or "", t.get("format") or "auto", t.get("segments"))
    with tx() as c:
        for l in lines:
            c.execute("INSERT INTO transcript_lines(meeting_id,idx,speaker,ts,text) VALUES (?,?,?,?,?)",
                      (meeting_id, l["idx"], l["speaker"], l["ts"], l["text"]))
        c.execute("UPDATE meetings SET available_at=datetime('now') WHERE id=?", (meeting_id,))


# ---------------------------------------------------------------- prompt

SYSTEM = """You are the project manager's assistant for an enterprise project. You read a meeting transcript and
propose updates to the project record. A human project manager reviews every proposal, so be precise, not exhaustive.

Rules:
- Every item must cite the transcript line numbers (the N in [LN]) that support it. No line, no item.
- Never guess. If an owner or a deadline was not actually said, return null for it. "Someone should..." has no owner.
  A speaker who says "I'll do X" owns X. For deadlines return the exact words used (e.g. "by Friday") in due_phrase.
- Action items are tasks someone agreed to do. Do not turn every topic into an action item.
- Decisions are things the group agreed that change what will be done.
- RAID: risks (might go wrong), issues (already going wrong), assumptions, dependencies (relying on others).
  If something said is about an EXISTING RAID entry, set update_of_existing_id instead of creating a new one.
- Change requests: anything requested that is NOT in the agreed scope listed below. Quote the exact words.
  Work that is already in scope is not a change request.
- Status updates: when someone reports progress on work, match it to an existing Jira issue. Use the GitHub
  activity listed per issue as evidence. Give an honest match_confidence; if no issue fits, issue_key is null.
- If an action item is clearly the same work as an existing Jira issue, set existing_issue_key.
- Apply the project manager's past corrections listed below."""


def _corrections(project_id: int) -> str:
    rows = all_("""SELECT d.kind, h.original, h.final FROM history h JOIN drafts d ON d.id=h.draft_id
                   WHERE d.project_id=? AND h.action='edited' ORDER BY h.id DESC LIMIT 12""", project_id)
    out = []
    for r in rows:
        o, f = loads(r["original"], {}), loads(r["final"], {})
        changes = [f"{k}: {o.get(k)!r} -> {f.get(k)!r}" for k in f if o.get(k) != f.get(k) and k not in ("source_lines",)]
        if changes:
            out.append(f"- {r['kind']}: " + "; ".join(changes)[:300])
    rej = all_("""SELECT d.kind, d.title FROM drafts d WHERE d.project_id=? AND d.status='rejected'
                  ORDER BY d.id DESC LIMIT 8""", project_id)
    out += [f"- rejected {r['kind']}: {r['title'][:120]}" for r in rej]
    return "\n".join(out) or "(none yet)"


def build_prompt(project: dict, meeting: dict, lines: list[dict]) -> str:
    pid = project["id"]
    members = all_("""SELECT u.name, u.aliases, u.role FROM users u JOIN project_members pm ON pm.user_id=u.id
                      WHERE pm.project_id=?""", pid)
    issues = connectors.jira_issues(pid)
    activity = connectors.code_activity(pid)
    by_key: dict[str, list[str]] = {}
    for a in activity:
        for k in a["jira_keys"]:
            by_key.setdefault(k, []).append(f"{a['kind']} {a['ref']} [{a['state']}] {a['title'][:80]}")
    issue_txt = "\n".join(
        f"- {i['key']} [{i['status']}] {i['summary']} (assignee: {i['assignee'] or 'none'}, due: {i['due_date'] or 'none'})"
        + "".join(f"\n    github: {e}" for e in by_key.get(i["key"], [])[:4]) for i in issues) or "(no Jira issues)"
    raid = all_("SELECT id,type,title,status,severity FROM raid WHERE project_id=? AND status!='closed'", pid)
    raid_txt = "\n".join(f"- id={r['id']} {r['type']} [{r['severity']}, {r['status']}] {r['title']}" for r in raid) or "(empty)"
    unlinked_prs = [a for a in activity if a["kind"] == "pr" and not a["jira_keys"]][:15]
    return f"""PROJECT: {project['name']}
MEETING: {meeting['title']} on {meeting['started_at'][:10]} ({_weekday(meeting)})

AGREED SCOPE:
{project['agreed_scope'] or '(not recorded)'}

TEAM (name / other names / role):
{chr(10).join(f"- {m['name']} / {m['aliases'] or '-'} / {m['role']}" for m in members) or '(none)'}

OPEN JIRA ISSUES WITH GITHUB ACTIVITY:
{issue_txt}

PULL REQUESTS NOT LINKED TO A JIRA KEY:
{chr(10).join(f"- {a['ref']} [{a['state']}] {a['title']}" for a in unlinked_prs) or '(none)'}

EXISTING RAID LOG:
{raid_txt}

PROJECT MANAGER'S PAST CORRECTIONS (learn from these):
{_corrections(pid)}

TRANSCRIPT:
{render_numbered(lines)}"""


def _weekday(meeting: dict) -> str:
    try:
        return _meeting_day(meeting).strftime("%A")
    except ValueError:
        return "?"


def _meeting_day(meeting: dict) -> date:
    return datetime.fromisoformat(meeting["started_at"].replace("Z", "+00:00")).date()


# ---------------------------------------------------------------- post-processing checks


def _words(s: str) -> str:
    return " ".join(re.sub(r"[^a-z0-9' ]+", " ", (s or "").lower()).split())


def valid_lines(cited: list[int], by_idx: dict[int, dict]) -> list[int]:
    return sorted({int(n) for n in cited if int(n) in by_idx})


def _source_text(lines: list[int], by_idx: dict[int, dict]) -> str:
    return " ".join(by_idx[n]["text"] for n in lines)


def _name_forms(u: dict) -> list[str]:
    forms = {u["name"].lower(), u["name"].split()[0].lower()}
    forms |= {a.strip().lower() for a in (u.get("aliases") or "").split(",") if a.strip()}
    return [f for f in forms if f]


def match_member(name: str | None, members: list[dict]) -> dict | None:
    if not name:
        return None
    n = name.lower().strip()
    for u in members:
        if n in _name_forms(u) or u["name"].lower().startswith(n):
            return u
    return None


def verify_owner(owner: str | None, lines: list[int], by_idx: dict, members: list[dict]) -> tuple[str | None, dict | None, str | None]:
    """The owner must be said in the cited lines (named, or the speaker committing themselves)."""
    if not owner:
        return None, None, None
    member = match_member(owner, members)
    forms = _name_forms(member) if member else [owner.lower(), owner.split()[0].lower()]
    text = _words(_source_text(lines, by_idx))
    named = any(re.search(rf"\b{re.escape(f)}\b", text) for f in forms)
    speakers = {(by_idx[n].get("speaker") or "").lower() for n in lines}
    self_assigned = any(any(f == s or s.startswith(f) for f in forms) for s in speakers) and \
        re.search(r"\b(i'll|i will|i can|i'm going to|i am going to|let me|i'll take|on me|i've got)\b", text)
    if named or self_assigned:
        return (member["name"] if member else owner), member, None
    return None, None, f"AI suggested owner '{owner}', but that was not said in the cited lines; marked missing"


def verify_due(phrase: str | None, lines: list[int], by_idx: dict, meeting_day: date) -> tuple[str | None, str | None]:
    if not phrase:
        return None, None
    text = _words(_source_text(lines, by_idx))
    core = _words(re.sub(r"^(by|before|on|until)\s+", "", phrase.strip(), flags=re.I))
    if core and core not in text:
        return None, f"AI suggested deadline '{phrase}', but those words are not in the cited lines; marked missing"
    d = resolve_due(phrase, meeting_day)
    if not d:
        return None, f"Deadline '{phrase}' was said but is not a specific date; marked missing"
    return d.isoformat(), None


def best_quote(quote: str, lines: list[int], by_idx: dict) -> str:
    q = _words(quote)
    for n in lines:
        if q and q in _words(by_idx[n]["text"]):
            return quote
    # the AI paraphrased: show the real words instead
    return " / ".join(f"{by_idx[n].get('speaker') or 'Unknown'}: {by_idx[n]['text']}" for n in lines[:2])


DONE_WORDS = re.compile(r"\b(done|finished|complete|completed|merged|shipped|live|deployed|wrapped up)\b", re.I)


# ---------------------------------------------------------------- drafts

def create_draft(c, project_id: int, meeting_id: int | None, kind: str, title: str, payload: dict, *,
                 confidence: float | None = None, needs_decision: bool = False, source_lines=(), evidence=(), warnings=()):
    cur = c.execute("""INSERT INTO drafts(uid,project_id,meeting_id,kind,title,payload,original,confidence,needs_decision,
                                         source_lines,evidence,warnings) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (secrets.token_hex(8), project_id, meeting_id, kind, title[:300], dumps(payload), dumps(payload), confidence,
                     int(needs_decision), dumps(list(source_lines)), dumps(list(evidence)), dumps(list(warnings))))
    c.execute("INSERT INTO history(draft_id,action,original,final,note) VALUES (?,?,?,?,?)",
              (cur.lastrowid, "created", dumps(payload), dumps(payload), "proposed by agent"))
    return cur.lastrowid


def build_drafts(project: dict, meeting: dict, lines: list[dict], ex: MeetingExtraction) -> dict:
    """Turn checked AI output into drafts. Pure apart from DB writes; also used by the eval harness."""
    pid, mid = project["id"], meeting["id"]
    by_idx = {l["idx"]: l for l in lines}
    members = all_("""SELECT u.* FROM users u JOIN project_members pm ON pm.user_id=u.id WHERE pm.project_id=?""", pid)
    issues = {i["key"]: i for i in connectors.jira_issues(pid)}
    raid_ids = {r["id"] for r in all_("SELECT id FROM raid WHERE project_id=?", pid)}
    day = _meeting_day(meeting)
    stats = {"dropped_no_source": 0, "drafts": 0}

    with tx() as c:
        # Minutes: summary + decisions
        decisions = []
        for d in ex.decisions:
            sl = valid_lines(d.source_lines, by_idx)
            if sl:
                decisions.append({"text": d.text, "source_lines": sl})
            else:
                stats["dropped_no_source"] += 1
        summary_lines = valid_lines(ex.summary_lines, by_idx) or sorted({n for d in decisions for n in d["source_lines"]})
        if summary_lines:
            create_draft(c, pid, mid, "minutes", f"Minutes: {meeting['title']}",
                         {"summary": ex.summary, "decisions": decisions}, confidence=None, source_lines=summary_lines)
            stats["drafts"] += 1

        # Action items
        for a in ex.action_items:
            sl = valid_lines(a.source_lines, by_idx)
            if not sl:
                stats["dropped_no_source"] += 1
                continue
            warnings = []
            owner, member, w = verify_owner(a.owner_name, sl, by_idx, members)
            if w:
                warnings.append(w)
            due, w = verify_due(a.due_phrase, sl, by_idx, day)
            if w:
                warnings.append(w)
            key = a.existing_issue_key if a.existing_issue_key in issues else None
            if a.existing_issue_key and not key:
                warnings.append(f"AI linked {a.existing_issue_key}, which is not in Jira; ignored")
            if not owner:
                warnings.append("Owner missing: not stated in the meeting")
            if not due:
                warnings.append("Due date missing: not stated in the meeting")
            payload = {"description": a.description, "owner_name": owner, "owner_user_id": member["id"] if member else None,
                       "owner_jira_account_id": member["jira_account_id"] if member else None,
                       "due_date": due, "due_phrase": a.due_phrase if due else None, "existing_issue_key": key}
            create_draft(c, pid, mid, "action_item", a.description, payload, source_lines=sl, warnings=warnings,
                         evidence=connectors.code_state(pid, key)["evidence"] if key else [])
            stats["drafts"] += 1

        # RAID
        for r in ex.raid:
            sl = valid_lines(r.source_lines, by_idx)
            if not sl:
                stats["dropped_no_source"] += 1
                continue
            upd = r.update_of_existing_id if r.update_of_existing_id in raid_ids else None
            payload = {"type": r.type, "title": r.title, "description": r.description, "severity": r.severity,
                       "owner_name": r.owner_name, "status": r.proposed_status, "update_of_existing_id": upd}
            label = f"{'Update' if upd else 'New'} {r.type}: {r.title}"
            create_draft(c, pid, mid, "raid", label, payload, source_lines=sl)
            stats["drafts"] += 1

        # Change requests
        for cr in ex.change_requests:
            sl = valid_lines(cr.source_lines, by_idx)
            if not sl:
                stats["dropped_no_source"] += 1
                continue
            payload = {"request": cr.request, "quote": best_quote(cr.quote, sl, by_idx), "impact": cr.impact}
            create_draft(c, pid, mid, "change_request", f"Possible change request: {cr.request}", payload, source_lines=sl)
            stats["drafts"] += 1

        # Status changes on existing Jira work, with GitHub evidence
        for s in ex.status_updates:
            sl = valid_lines(s.source_lines, by_idx)
            if not sl:
                stats["dropped_no_source"] += 1
                continue
            warnings = []
            key = s.issue_key if s.issue_key in issues else None
            alts = [k for k in s.alternative_keys if k in issues and k != key][:3]
            conf = max(0.0, min(1.0, float(s.match_confidence)))
            evidence, state = [], None
            if key:
                state = connectors.code_state(pid, key)
                evidence = state["evidence"]
                if s.proposed_status == "Done":
                    if state["merged"]:
                        conf = min(1.0, conf + 0.15)
                    elif state["open_pr"]:
                        conf = max(0.0, conf - 0.25)
                        warnings.append(f"Reported as done, but {key}'s pull request is still open in GitHub")
                    elif not evidence:
                        warnings.append(f"No GitHub activity references {key}")
                current = issues[key]["status"]
                if (current or "").lower() == s.proposed_status.lower():
                    continue  # nothing would change
            else:
                warnings.append("Could not match this to a Jira issue with confidence; please choose one")
                conf = min(conf, 0.4)
            needs = key is None or conf < settings.match_threshold
            payload = {"issue_key": key, "alternatives": alts, "proposed_status": s.proposed_status,
                       "current_status": issues[key]["status"] if key else None, "statement": s.statement,
                       "reasoning": s.reasoning}
            title = f"{key or '?'}: {issues[key]['summary'] if key else s.statement} -> {s.proposed_status}"
            create_draft(c, pid, mid, "status_change", title, payload, confidence=round(conf, 2), needs_decision=needs,
                         source_lines=sl, evidence=evidence, warnings=warnings)
            stats["drafts"] += 1
            if key and state and s.proposed_status == "Done" and state["open_pr"] and not state["merged"]:
                _mismatch_draft(c, pid, mid, key, issues[key]["summary"], "said_done_pr_open",
                                f"Said done in '{meeting['title']}', but the pull request is still open.", evidence, sl)
                stats["drafts"] += 1
    return stats


def _mismatch_draft(c, pid, mid, key, summary, kind, text, evidence, source_lines=()):
    # one open flag per issue and mismatch; a background flag the PM already decided is not raised again
    exists = c.execute("""SELECT 1 FROM drafts WHERE project_id=? AND kind='code_mismatch'
                          AND json_extract(payload,'$.issue_key')=? AND json_extract(payload,'$.mismatch')=?
                          AND (status IN ('waiting','edited') OR (? AND meeting_id IS NULL))""",
                       (pid, key, kind, mid is None)).fetchone()
    if exists:
        return None
    return create_draft(c, pid, mid, "code_mismatch", f"{key}: {summary} - meeting and GitHub disagree" if mid else
                        f"{key}: {summary} - Jira and GitHub disagree",
                        {"issue_key": key, "mismatch": kind, "detail": text,
                         "comment": f"PM agent check: {text}"}, evidence=evidence, source_lines=source_lines)


def scan_code_mismatches(project_id: int) -> int:
    """Independent of meetings: Jira says Done but the PR is open, or the PR merged while Jira still says To Do."""
    n = 0
    with tx() as c:
        for i in connectors.jira_issues(project_id):
            st = connectors.code_state(project_id, i["key"])
            if i["status_category"] == "done" and st["open_pr"] and not st["merged"]:
                n += bool(_mismatch_draft(c, project_id, None, i["key"], i["summary"], "jira_done_pr_open",
                                          f"Jira says '{i['status']}' but its pull request is still open.", st["evidence"]))
            elif i["status_category"] == "new" and st["merged"]:
                n += bool(_mismatch_draft(c, project_id, None, i["key"], i["summary"], "pr_merged_jira_todo",
                                          f"The pull request was merged but Jira still says '{i['status']}'.", st["evidence"]))
    return n


# ---------------------------------------------------------------- orchestration

async def process_meeting(meeting_id: int) -> dict:
    m = one("SELECT * FROM meetings WHERE id=?", meeting_id)
    if not m or not m["project_id"]:
        raise ValueError("Meeting is not linked to a project")
    project = one("SELECT * FROM projects WHERE id=?", m["project_id"])
    run("UPDATE meetings SET status='processing', error=NULL WHERE id=?", meeting_id)
    t0 = time.monotonic()
    try:
        await fetch_transcript(meeting_id)
        lines = all_("SELECT idx,speaker,ts,text FROM transcript_lines WHERE meeting_id=? ORDER BY idx", meeting_id)
        if not lines:
            raise ValueError("Transcript is empty")
        sync = await connectors.sync_all(project["id"])  # live Jira + GitHub state before drafting
        ex, usage = await extract(system=SYSTEM, user=build_prompt(project, m, lines), schema=MeetingExtraction,
                                  purpose="meeting_extraction", project_id=project["id"], meeting_id=meeting_id)
        stats = build_drafts(project, m, lines, ex)
        stats["mismatches"] = scan_code_mismatches(project["id"])
        secs = round(time.monotonic() - t0, 1)
        run("UPDATE meetings SET status='drafted', drafted_at=datetime('now'), processing_seconds=? WHERE id=?", secs, meeting_id)
        return {"ok": True, "seconds": secs, "cost_usd": round(usage.cost, 4), "sync": sync, **stats}
    except (ExtractionFailed, Exception) as e:  # noqa: BLE001
        run("UPDATE meetings SET status='failed', error=? WHERE id=?", str(e)[:1000], meeting_id)
        return {"ok": False, "error": str(e)}


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")
