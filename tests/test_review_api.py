"""Approval-first write-back, idempotent retries, change history and role enforcement, through the HTTP API."""
import pytest
from fastapi.testclient import TestClient

from app import pipeline
from app.db import all_, one, run
from app.main import app

from .test_pipeline import extraction, make_meeting


@pytest.fixture()
def drafted(project):
    m, lines = make_meeting(project["id"])
    pipeline.build_drafts(one("SELECT * FROM projects WHERE id=?", project["id"]), m, lines, extraction())
    return m


def client_as(email):
    c = TestClient(app)
    c.__enter__()
    assert c.post("/api/login", json={"email": email, "password": "pw"}).status_code == 200
    return c


def draft_id(mid, kind, contains=""):
    return next(d["id"] for d in all_("SELECT * FROM drafts WHERE meeting_id=? AND kind=?", mid, kind) if contains in d["title"])


def label(did):
    return "pm-agent-d" + one("SELECT uid FROM drafts WHERE id=?", did)["uid"]


def test_nothing_is_written_before_approval(project, drafted, hub):
    assert not [c for c in hub.calls if c[0] == "jira"]


def test_approve_creates_jira_issue_and_tells_the_owner(project, drafted, hub):
    pm = client_as("pm@t.test")
    did = draft_id(drafted["id"], "action_item", "accessibility")
    d = pm.post(f"/api/drafts/{did}/approve").json()
    assert d["apply_status"] == "applied"
    key = d["apply_result"]["key"]
    issue = hub.issues[key]
    assert issue["assignee_account_id"] == "acc-alex" and issue["due_date"] == "2026-12-11"
    assert label(did) in issue["labels"]
    assert "L4 Priya Shah" in issue["description"]  # points back to the meeting lines
    assert one("SELECT * FROM notifications WHERE user_id=?", project["users"]["alex"])
    actions = [h["action"] for h in all_("SELECT action FROM history WHERE draft_id=? ORDER BY id", did)]
    assert actions == ["created", "approved", "applied"]


def test_failed_write_can_be_retried_without_duplicates(project, drafted, hub):
    pm = client_as("pm@t.test")
    did = draft_id(drafted["id"], "change_request")
    # Jira creates the issue but the response is lost: the retry must find it, not create a second one
    hub.fail_next.add("lose_create_response")
    d = pm.post(f"/api/drafts/{did}/approve").json()
    assert d["apply_status"] == "failed" and "timeout" in d["apply_error"]
    d = pm.post(f"/api/drafts/{did}/retry").json()
    assert d["apply_status"] == "applied"
    d2 = pm.post(f"/api/drafts/{did}/retry").json()  # retry again: still one issue
    assert d2["apply_status"] == "applied"
    assert sum(1 for i in hub.issues.values() if label(did) in i["labels"]) == 1


def test_a_reused_draft_id_does_not_match_an_older_jira_issue(project, drafted, hub):
    """After the hosted demo's database is wiped, draft ids start again while the old issues are still in Jira."""
    pm = client_as("pm@t.test")
    did = draft_id(drafted["id"], "change_request")
    hub.issues["CPR-13"] = {"labels": ["pm-agent", f"pm-agent-d{did}"], "status": "To Do"}
    result = pm.post(f"/api/drafts/{did}/approve").json()["apply_result"]
    assert result["created"] and result["key"] != "CPR-13"


def test_a_reused_draft_id_still_posts_its_comment(project, drafted, hub):
    pm = client_as("pm@t.test")
    did = draft_id(drafted["id"], "status_change")
    key = one("SELECT json_extract(payload,'$.issue_key') k FROM drafts WHERE id=?", did)["k"]
    hub.comments[key] = [{"body": f"older comment [pm-agent d{did}]"}]
    pm.post(f"/api/drafts/{did}/approve")
    assert len(hub.comments[key]) == 2


def test_drafts_from_before_uid_keep_their_old_label(project, drafted, hub):
    pm = client_as("pm@t.test")
    did = draft_id(drafted["id"], "change_request")
    run("UPDATE drafts SET uid=NULL WHERE id=?", did)
    hub.issues["CPR-13"] = {"labels": ["pm-agent", f"pm-agent-d{did}"], "status": "To Do"}
    assert pm.post(f"/api/drafts/{did}/approve").json()["apply_result"]["key"] == "CPR-13"


def test_rewriting_an_applied_draft_does_not_notify_twice(project, drafted, hub):
    pm = client_as("pm@t.test")
    did = draft_id(drafted["id"], "change_request")
    assert pm.post(f"/api/drafts/{did}/approve").json()["apply_status"] == "applied"
    sent = all_("SELECT count(*) n FROM notifications")[0]["n"]
    run("UPDATE drafts SET apply_status='failed' WHERE id=?", did)  # e.g. a write we could not confirm
    assert pm.post(f"/api/drafts/{did}/retry").json()["apply_status"] == "applied"
    assert all_("SELECT count(*) n FROM notifications")[0]["n"] == sent
    assert sum(1 for i in hub.issues.values() if label(did) in i["labels"]) == 1


def test_edit_then_approve_keeps_original_and_final(project, drafted, hub):
    pm = client_as("pm@t.test")
    did = draft_id(drafted["id"], "action_item", "email")
    r = pm.post(f"/api/drafts/{did}/edit", json={"owner_name": "Sam Lee", "due_date": "2026-12-18"})
    assert r.status_code == 200 and r.json()["payload"]["owner_jira_account_id"] == "acc-sam"
    assert not any(w.startswith(("Owner missing", "Due date missing")) for w in r.json()["warnings"])  # resolved by the edit
    pm.post(f"/api/drafts/{did}/approve")
    h = all_("SELECT * FROM history WHERE draft_id=? AND action='edited'", did)[0]
    assert '"owner_name": null' in h["original"] and '"Sam Lee"' in h["final"]
    m = pm.get(f"/api/projects/{project['id']}/metrics").json()
    assert m["approved"] == 1 and m["approved_without_edits"] == 0


def test_uncertain_status_needs_an_issue_before_approval(project, drafted, hub):
    pm = client_as("pm@t.test")
    did = next(d["id"] for d in all_("SELECT * FROM drafts WHERE meeting_id=? AND kind='status_change'", drafted["id"])
               if '"issue_key": null' in d["payload"])
    assert pm.post(f"/api/drafts/{did}/approve").status_code == 400
    assert pm.post(f"/api/drafts/{did}/edit", json={"issue_key": "CPR-3"}).status_code == 200
    d = pm.post(f"/api/drafts/{did}/approve").json()
    assert d["apply_status"] == "applied" and hub.issues["CPR-3"]["status"] == "In Progress"


def test_approve_many(project, drafted, hub):
    pm = client_as("pm@t.test")
    ids = [d["id"] for d in all_("SELECT id FROM drafts WHERE meeting_id=? AND kind IN ('minutes','change_request')", drafted["id"])]
    r = pm.post("/api/drafts/approve-many", json={"ids": ids}).json()
    assert all(x["ok"] and x["draft"]["apply_status"] == "applied" for x in r)
    assert one("SELECT COUNT(*) n FROM minutes")["n"] == 1


def test_roles_are_enforced(project, drafted, hub):
    did = draft_id(drafted["id"], "minutes")
    member, sponsor = client_as("sam@t.test"), client_as("jo@t.test")
    assert member.post(f"/api/drafts/{did}/approve").status_code == 403
    assert sponsor.get(f"/api/projects/{project['id']}/drafts").status_code == 403
    assert sponsor.get(f"/api/projects/{project['id']}/overview").status_code == 200
    assert TestClient(app).get(f"/api/projects/{project['id']}/overview").status_code == 401


def test_member_updates_only_their_own_items(project, hub):
    sam = client_as("sam@t.test")
    assert sam.post(f"/api/projects/{project['id']}/my-items/status", json={"key": "CPR-1", "status": "Done"}).status_code == 200
    assert sam.post(f"/api/projects/{project['id']}/my-items/status", json={"key": "CPR-2", "status": "Done"}).status_code == 403


def test_every_view_loads_for_each_role(project, drafted, hub):
    pid = project["id"]
    pm_views = ["drafts?status=open", "drafts?status=failed", "drafts?status=done", "drafts?status=all", "raid", "change-requests",
                "action-items", "minutes", "code", "history", "metrics", "meetings", "overview", "my-items"]
    pm = client_as("pm@t.test")
    for v in pm_views:
        r = pm.get(f"/api/projects/{pid}/{v}")
        assert r.status_code == 200, (v, r.text)
    assert pm.get(f"/api/meetings/{drafted['id']}/transcript").status_code == 200
    for path in ("/api/me", "/api/notifications", "/api/private-rules", "/api/meetings/unlinked"):
        assert pm.get(path).status_code == 200, path
    for email, ok in (("sam@t.test", {"overview", "my-items", "minutes"}), ("jo@t.test", {"overview", "my-items", "minutes"})):
        c = client_as(email)
        for v in pm_views:
            assert (c.get(f"/api/projects/{pid}/{v}").status_code == 200) == (v in ok), (email, v)


def test_marking_private_purges_the_meeting(project, drafted, hub):
    pm = client_as("pm@t.test")
    assert pm.post(f"/api/meetings/{drafted['id']}/private", json={"scope": "meeting"}).status_code == 200
    assert one("SELECT 1 FROM transcript_lines WHERE meeting_id=?", drafted["id"]) is None
    assert one("SELECT 1 FROM drafts WHERE meeting_id=?", drafted["id"]) is None
    assert one("SELECT 1 FROM private_rules WHERE value='upload:t1'")
