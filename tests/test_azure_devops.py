"""Azure DevOps Boards connector: serves the same tool contract as the Jira connector, against a faked REST API."""
import asyncio
import json

import httpx
import pytest

from app import connectors, mcp_hub
from app.config import settings
from app.mcp_servers import azure_devops_server as az

STATES = {"value": [{"name": "New", "category": "Proposed"}, {"name": "Active", "category": "InProgress"},
                    {"name": "Resolved", "category": "Resolved"}, {"name": "Closed", "category": "Completed"}]}


def item(i, title, state, tags="", assignee=None, due=None):
    f = {"System.Id": i, "System.Title": title, "System.State": state, "System.Tags": tags,
         "System.WorkItemType": "Task", "System.TeamProject": "Portal", "System.ChangedDate": "2026-12-10T09:00:00Z",
         "System.Description": "<div>Line one<br>Line &amp; two</div>"}
    if assignee:
        f["System.AssignedTo"] = {"displayName": assignee, "uniqueName": f"{assignee.lower()}@corp.test"}
    if due:
        f["Microsoft.VSTS.Scheduling.DueDate"] = due + "T00:00:00Z"
    return {"id": i, "fields": f}


class FakeAzdo:
    def __init__(self):
        self.items = {7: item(7, "Search API", "Active", "backend", "Sam", "2026-12-20"),
                      9: item(9, "Login page", "Closed")}
        self.comments: dict[int, list] = {}
        self.requests = []

    def __call__(self, req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content) if req.content else None
        path = req.url.path
        self.requests.append((req.method, path, body))
        assert req.headers["authorization"].startswith("Basic ")
        if path.endswith("/_apis/wit/wiql"):
            q = body["query"]
            ids = [i for i, w in self.items.items()
                   if ("CONTAINS" not in q or q.split("CONTAINS '")[1].rstrip("'").split("'")[0]
                       in w["fields"]["System.Tags"])]
            return httpx.Response(200, json={"workItems": [{"id": i} for i in sorted(ids, reverse=True)]})
        if path.endswith("/workitemsbatch"):
            return httpx.Response(200, json={"value": [self.items[i] for i in body["ids"] if i in self.items]})
        if "/workitemtypes/" in path:
            return httpx.Response(200, json=STATES)
        if "/comments" in path:
            wid = int(path.split("/workItems/")[1].split("/")[0])
            if req.method == "POST":
                c = {"id": len(self.comments.get(wid, [])) + 100, "text": body["text"], "createdBy": {"displayName": "Agent"},
                     "createdDate": "2026-12-13T10:00:00Z"}
                self.comments.setdefault(wid, []).append(c)
                return httpx.Response(200, json=c)
            return httpx.Response(200, json={"comments": self.comments.get(wid, [])})
        if "/workitems/$" in path and req.method == "POST":
            assert req.headers["content-type"] == "application/json-patch+json"
            new_id = max(self.items) + 1
            vals = {op["path"].removeprefix("/fields/"): op["value"] for op in body}
            w = item(new_id, vals["System.Title"], "New", vals.get("System.Tags", ""))
            w["fields"].update(vals)
            self.items[new_id] = w
            return httpx.Response(200, json=w)
        if "/_apis/wit/workitems/" in path:
            wid = int(path.rsplit("/", 1)[1])
            if req.method == "PATCH":
                for op in body:
                    self.items[wid]["fields"][op["path"].removeprefix("/fields/")] = op["value"]
            return httpx.Response(200, json=self.items[wid])
        if path.endswith("/teams"):
            return httpx.Response(200, json={"value": [{"id": "t1"}]})
        if path.endswith("/members"):
            return httpx.Response(200, json={"value": [
                {"identity": {"displayName": "Sam", "uniqueName": "sam@corp.test"}},
                {"identity": {"displayName": "Portal Team", "uniqueName": "[Portal]\\Team", "isContainer": True}}]})
        return httpx.Response(404, text=f"unexpected {req.method} {path}")


@pytest.fixture
def fake(monkeypatch):
    f = FakeAzdo()
    monkeypatch.setattr(az, "ORG", "https://dev.azure.com/acme")
    monkeypatch.setattr(az, "transport", httpx.MockTransport(f))
    az._states.clear()
    return f


def run(coro):
    return asyncio.run(coro)


def test_lists_work_items_in_the_jira_shape(fake):
    issues = run(az.jira_list_issues("Portal"))
    assert [i["key"] for i in issues] == ["AB#9", "AB#7"]
    sam = issues[1]
    assert sam == {"key": "AB#7", "summary": "Search API", "status": "Active", "statusCategory": "indeterminate",
                   "assignee": {"accountId": "sam@corp.test", "displayName": "Sam"}, "dueDate": "2026-12-20",
                   "updated": "2026-12-10T09:00:00Z", "labels": ["backend"], "type": "Task",
                   "description": "Line one\nLine & two"}
    assert issues[0]["statusCategory"] == "done"


def test_create_is_idempotent_through_the_tag_search(fake):
    assert run(az.jira_search('labels = "pm-agent-d5"')) == []
    r = run(az.jira_create_issue("Portal", "Ship search", "Why\n<b>now</b>", "Task", "sam@corp.test", "2026-12-24",
                                 ["pm-agent", "pm-agent-d5"]))
    assert r["key"] == "AB#10" and r["url"] == "https://dev.azure.com/acme/Portal/_workitems/edit/10"
    f = fake.items[10]["fields"]
    assert f["System.Description"] == "Why<br>&lt;b&gt;now&lt;/b&gt;"
    assert f["System.AssignedTo"] == "sam@corp.test" and f["Microsoft.VSTS.Scheduling.DueDate"] == "2026-12-24"
    assert [i["key"] for i in run(az.jira_search('labels = "pm-agent-d5"'))] == ["AB#10"]


def test_transition_by_name_or_category(fake):
    assert run(az.jira_transition_issue("AB#7", "Active"))["changed"] is False
    r = run(az.jira_transition_issue("AB#7", "Done"))  # Jira-style category name -> the Completed state
    assert r == {"key": "AB#7", "changed": True, "from": "Active", "status": "Closed"}
    with pytest.raises(Exception, match="Available: New, Active"):
        run(az.jira_transition_issue("AB#7", "Blocked"))


def test_comments_round_trip_keeps_the_idempotency_marker(fake):
    run(az.jira_add_comment("AB#7", "Moved to done\n[pm-agent d5]"))
    assert any("[pm-agent d5]" in c["body"] for c in run(az.jira_list_comments("AB#7")))


def test_update_adds_tags_without_dropping_existing(fake):
    run(az.jira_update_issue("AB#7", add_labels=["blocked", "backend"]))
    assert fake.items[7]["fields"]["System.Tags"] == "backend; blocked"


def test_project_users_skip_groups(fake):
    assert run(az.jira_list_project_users("Portal")) == [
        {"accountId": "sam@corp.test", "displayName": "Sam", "email": "sam@corp.test"}]


def test_github_mentions_of_azure_boards_items_are_linked():
    assert connectors.jira_keys_in("Fix search paging AB#7", "feature/CPR-3") == ["AB#7", "CPR-3"]


def test_tracker_setting_picks_the_server(monkeypatch):
    assert mcp_hub._module("jira") == ("azure_devops_server" if settings.tracker == "azure-devops" else "jira_server")
    monkeypatch.setattr(settings, "tracker", "azure-devops")
    assert mcp_hub._module("jira") == "azure_devops_server"
    assert set(mcp_hub._server_env("jira")) >= {"AZDO_ORG_URL", "AZDO_PAT"}
    assert mcp_hub._module("github") == "github_server"


def test_both_trackers_offer_the_same_tools():
    from app.mcp_servers import jira_server
    names = lambda m: {n for n in dir(m) if n.startswith("jira_")}  # noqa: E731
    assert names(az) == names(jira_server)
