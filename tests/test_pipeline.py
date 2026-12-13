"""The checks that stand between the AI's output and the review queue, using canned AI output (no AI call)."""
import asyncio

from app import pipeline
from app.db import all_, loads, one, run
from app.schemas import MeetingExtraction

TRANSCRIPT = [
    "Priya Shah: Let's go round.",
    "Sam Lee: The login API is done, the PR was merged yesterday.",
    "Alex Kim: Password reset is done as well.",
    "Priya Shah: Alex, please write the accessibility test plan by Friday.",
    "Alex Kim: Will do.",
    "Priya Shah: Somebody should check the email provider limits.",
    "Jordan Blake: Could we also add an invoices page for customers?",
]


def make_meeting(pid):
    mid = run("INSERT INTO meetings(project_id,source,external_id,title,started_at,status) VALUES (?,?,?,?,?,?)",
              pid, "upload", "upload:t1", "Customer Portal sync", "2026-12-09T15:00:00Z", "ingested")
    for i, t in enumerate(TRANSCRIPT, 1):
        sp, text = t.split(": ", 1)
        run("INSERT INTO transcript_lines(meeting_id,idx,speaker,text) VALUES (?,?,?,?)", mid, i, sp, text)
    return one("SELECT * FROM meetings WHERE id=?", mid), all_("SELECT * FROM transcript_lines WHERE meeting_id=? ORDER BY idx", mid)


def extraction(**over):
    base = {
        "summary": "Status round; login and password reset reported done.", "summary_lines": [1, 2, 3],
        "decisions": [{"text": "Launch internally first", "source_lines": [99]}],  # bogus line: must be dropped
        "action_items": [
            {"description": "Write the accessibility test plan", "owner_name": "Alex Kim", "due_phrase": "by Friday",
             "existing_issue_key": None, "source_lines": [4, 5]},
            # AI guessed an owner and date that nobody said
            {"description": "Check email provider limits", "owner_name": "Sam Lee", "due_phrase": "next week",
             "existing_issue_key": None, "source_lines": [6]},
            {"description": "Hallucinated task", "owner_name": None, "due_phrase": None, "existing_issue_key": None, "source_lines": []},
        ],
        "raid": [],
        "change_requests": [{"request": "Invoices page", "quote": "add invoice pages please", "impact": "unknown", "source_lines": [7]}],
        "status_updates": [
            {"statement": "Login API done", "issue_key": "CPR-1", "alternative_keys": [], "proposed_status": "Done",
             "match_confidence": 0.8, "reasoning": "names match", "source_lines": [2]},
            {"statement": "Password reset done", "issue_key": "CPR-2", "alternative_keys": [], "proposed_status": "Done",
             "match_confidence": 0.85, "reasoning": "names match", "source_lines": [3]},
            {"statement": "Something about billing", "issue_key": "CPR-99", "alternative_keys": ["CPR-3"], "proposed_status": "In Progress",
             "match_confidence": 0.9, "reasoning": "?", "source_lines": [7]},
        ],
    }
    base.update(over)
    return MeetingExtraction.model_validate(base)


def drafts(mid):
    rows = all_("SELECT * FROM drafts WHERE meeting_id=? ORDER BY id", mid)
    for d in rows:
        d["payload"], d["warnings"] = loads(d["payload"]), loads(d["warnings"])
    return rows


def test_unsourced_items_are_dropped_and_guesses_marked_missing(project):
    m, lines = make_meeting(project["id"])
    stats = pipeline.build_drafts(one("SELECT * FROM projects WHERE id=?", project["id"]), m, lines, extraction())
    ds = drafts(m["id"])
    assert stats["dropped_no_source"] == 2  # the bogus decision and the hallucinated task
    assert not any("Hallucinated" in d["title"] for d in ds)
    minutes = next(d for d in ds if d["kind"] == "minutes")
    assert minutes["payload"]["decisions"] == []

    plan = next(d for d in ds if d["kind"] == "action_item" and "accessibility" in d["title"])
    assert plan["payload"]["owner_name"] == "Alex Kim"
    assert plan["payload"]["due_date"] == "2026-12-11"  # Friday after Wed 9 Dec
    assert plan["payload"]["owner_jira_account_id"] == "acc-alex"

    email = next(d for d in ds if d["kind"] == "action_item" and "email" in d["title"])
    assert email["payload"]["owner_name"] is None and email["payload"]["due_date"] is None
    assert any("not said" in w for w in email["warnings"])


def test_change_request_quote_is_the_real_words(project):
    m, lines = make_meeting(project["id"])
    pipeline.build_drafts(one("SELECT * FROM projects WHERE id=?", project["id"]), m, lines, extraction())
    cr = next(d for d in drafts(m["id"]) if d["kind"] == "change_request")
    assert "Could we also add an invoices page" in cr["payload"]["quote"]


def test_github_evidence_adjusts_confidence_and_flags_mismatch(project):
    m, lines = make_meeting(project["id"])
    pipeline.build_drafts(one("SELECT * FROM projects WHERE id=?", project["id"]), m, lines, extraction())
    ds = drafts(m["id"])
    login = next(d for d in ds if d["kind"] == "status_change" and d["payload"]["issue_key"] == "CPR-1")
    reset = next(d for d in ds if d["kind"] == "status_change" and d["payload"]["issue_key"] == "CPR-2")
    assert login["confidence"] > 0.8 and not login["needs_decision"]  # merged PR raises confidence
    assert reset["confidence"] < 0.7 and reset["needs_decision"]  # open PR lowers it below the threshold
    assert any("still open" in w for w in reset["warnings"])
    assert any(d["kind"] == "code_mismatch" and d["payload"]["issue_key"] == "CPR-2" for d in ds)
    unknown = next(d for d in ds if d["kind"] == "status_change" and d["payload"]["issue_key"] is None)
    assert unknown["needs_decision"] and unknown["payload"]["alternatives"] == ["CPR-3"]


def test_code_mismatch_scan_without_a_meeting(project):
    run("UPDATE jira_cache SET status='Done', status_category='done' WHERE key='CPR-2'")
    run("UPDATE jira_cache SET status='To Do', status_category='new' WHERE key='CPR-1'")
    assert pipeline.scan_code_mismatches(project["id"]) == 2
    assert pipeline.scan_code_mismatches(project["id"]) == 0  # no duplicates while one is waiting
    run("UPDATE drafts SET status='approved' WHERE kind='code_mismatch'")
    assert pipeline.scan_code_mismatches(project["id"]) == 0  # nor after the PM has decided on them


def test_private_meetings_are_never_fetched(project, hub):
    run("INSERT INTO private_rules(kind,value) VALUES ('title','1:1')")
    hub.meetings = [
        {"source": "upload", "external_id": "upload:a", "id": "a", "title": "Priya / Sam 1:1", "started_at": "2026-12-09T10:00:00Z"},
        {"source": "upload", "external_id": "upload:b", "id": "b", "title": "Customer Portal sync", "started_at": "2026-12-09T15:00:00Z"},
    ]
    hub.transcripts = {"b": {"format": "auto", "content": "Sam Lee: Hello.", "segments": None}}
    new = asyncio.run(pipeline.ingest_new_meetings())
    assert len(new) == 1
    fetched = [a["id"] for s, t, a in hub.calls if t == "meetings_get_transcript"]
    assert fetched == ["b"]
    assert one("SELECT 1 FROM meetings WHERE external_id='upload:a'") is None
    assert one("SELECT 1 FROM skipped_meetings WHERE external_id='upload:a'")
    # second poll does not look at it again
    asyncio.run(pipeline.ingest_new_meetings())
    assert [a["id"] for s, t, a in hub.calls if t == "meetings_get_transcript"] == ["b"]
