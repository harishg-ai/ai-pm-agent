"""MCP server for meeting sources and Teams notifications.

* Microsoft Teams via Graph (app-only): transcripts, attendees, meeting times.
  Env: MS_TENANT_ID, MS_CLIENT_ID, MS_CLIENT_SECRET, MS_ORGANIZER_USER_ID. Needs application permissions
  OnlineMeetings.Read.All + OnlineMeetingTranscript.Read.All and an application access policy for that user.
* Uploaded / imported meetings (transcript file, recorded audio transcribed by Deepgram, Granola / Wispr Flow
  exports). The app stores each as a JSON file in UPLOADS_DIR.
* Notifications to Teams via a Workflows / incoming webhook (TEAMS_WEBHOOK_URL).

meetings_list returns metadata only, so the caller applies privacy rules BEFORE any transcript is fetched.
"""
import json
import os
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

mcp = MCPServer("pm-agent-meetings", version="1.0.0")
E = os.environ
_token: dict = {"v": None, "exp": 0.0}


def teams_configured() -> bool:
    return all(E.get(k) for k in ("MS_TENANT_ID", "MS_CLIENT_ID", "MS_CLIENT_SECRET", "MS_ORGANIZER_USER_ID"))


async def graph_token() -> str:
    if _token["v"] and _token["exp"] > time.time() + 60:
        return _token["v"]
    async with httpx.AsyncClient(timeout=30) as h:
        r = await h.post(f"https://login.microsoftonline.com/{E['MS_TENANT_ID']}/oauth2/v2.0/token", data={
            "client_id": E["MS_CLIENT_ID"], "client_secret": E["MS_CLIENT_SECRET"],
            "scope": "https://graph.microsoft.com/.default", "grant_type": "client_credentials"})
    j = r.json()
    if r.status_code >= 400:
        raise ToolError(f"Graph token: {j.get('error_description', r.status_code)}")
    _token.update(v=j["access_token"], exp=time.time() + j["expires_in"])
    return j["access_token"]


async def graph(path: str, accept: str = "application/json"):
    async with httpx.AsyncClient(timeout=60) as h:
        r = await h.get("https://graph.microsoft.com/v1.0" + path,
                        headers={"Authorization": f"Bearer {await graph_token()}", "Accept": accept})
    if r.status_code >= 400:
        raise ToolError(f"Graph GET {path} -> {r.status_code}: {r.text[:300]}")
    return r.json() if accept == "application/json" else r.text


def uploads() -> list[dict]:
    d = Path(E.get("UPLOADS_DIR", ""))
    if not d.is_dir():
        return []
    out = []
    for f in sorted(d.glob("*.json")):
        try:
            out.append(json.loads(f.read_text(encoding="utf-8")))
        except (OSError, ValueError):
            pass
    return out


@mcp.tool()
async def meetings_list(since: str = "") -> dict:
    """Meetings with a transcript available, from Teams and from uploaded/imported sources. Metadata only."""
    out, errors = [], []
    for u in uploads():
        src = u.get("source", "upload")
        out.append({"source": src, "external_id": f"{src}:{u['id']}", "id": u["id"], "title": u["title"],
                    "started_at": u["started_at"], "series_id": u.get("series_id"), "attendees": u.get("attendees", []),
                    "project_id": u.get("project_id")})
    if teams_configured():
        try:
            uid = E["MS_ORGANIZER_USER_ID"]
            start = since or (datetime.now(timezone.utc) - timedelta(days=14)).strftime("%Y-%m-%dT%H:%M:%SZ")
            t = await graph(f"/users/{uid}/onlineMeetings/getAllTranscripts(meetingOrganizerUserId='{uid}',startDateTime={start})")
            for tr in t.get("value", []):
                m: dict = {}
                try:
                    m = await graph(f"/users/{uid}/onlineMeetings/{tr['meetingId']}")
                except ToolError as e:
                    errors.append(str(e))
                parts = m.get("participants") or {}
                people = [parts.get("organizer")] + (parts.get("attendees") or [])
                out.append({
                    "source": "teams", "external_id": f"teams:{tr['meetingId']}:{tr['id']}",
                    "id": f"{tr['meetingId']}|{tr['id']}", "title": m.get("subject") or "Teams meeting",
                    "started_at": m.get("startDateTime") or tr.get("createdDateTime"),
                    "series_id": m.get("joinWebUrl"),  # occurrences of a recurring Teams meeting share one join link
                    "attendees": [p.get("upn") or ((p.get("identity") or {}).get("user") or {}).get("displayName")
                                  for p in people if p],
                })
        except Exception as e:  # noqa: BLE001 - report, don't fail the whole listing
            errors.append(f"teams: {e}")
    return {"meetings": out, "teams_configured": teams_configured(), "errors": errors}


@mcp.tool()
async def meetings_get_transcript(source: str, id: str) -> dict:
    """Fetch the transcript of one meeting: raw content plus its format (or pre-split segments)."""
    if source == "teams":
        meeting_id, transcript_id = id.split("|")
        vtt = await graph(f"/users/{E['MS_ORGANIZER_USER_ID']}/onlineMeetings/{meeting_id}/transcripts/{transcript_id}"
                          "/content?$format=text/vtt", accept="text/vtt")
        return {"format": "vtt", "content": vtt, "segments": None}
    u = next((x for x in uploads() if x["id"] == id), None)
    if not u:
        raise ToolError(f"No uploaded meeting {id}")
    return {"format": u.get("format", "auto"), "content": u.get("content", ""), "segments": u.get("segments")}


@mcp.tool()
async def teams_send_notification(title: str, text: str, people: list[str] | None = None) -> dict:
    """Post a notification card to the project's Teams channel (Workflows webhook), naming the people affected."""
    url = E.get("TEAMS_WEBHOOK_URL")
    if not url:
        return {"delivered": False, "reason": "TEAMS_WEBHOOK_URL not set"}
    body = [{"type": "TextBlock", "text": title, "weight": "Bolder", "wrap": True},
            {"type": "TextBlock", "text": text, "wrap": True}]
    if people:
        body.append({"type": "TextBlock", "text": "For: " + ", ".join(people), "isSubtle": True, "wrap": True})
    card = {"type": "AdaptiveCard", "$schema": "http://adaptivecards.io/schemas/adaptive-card.json", "version": "1.4", "body": body}
    async with httpx.AsyncClient(timeout=30) as h:
        r = await h.post(url, json={"type": "message", "attachments": [
            {"contentType": "application/vnd.microsoft.card.adaptive", "content": card}]})
    if r.status_code >= 400:
        raise ToolError(f"Teams webhook -> {r.status_code}: {r.text[:200]}")
    return {"delivered": True}


if __name__ == "__main__":
    mcp.run("stdio")
