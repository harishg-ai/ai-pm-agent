"""Start-up step for a hosted demo (e.g. Render), whose disk is wiped on every restart.

Creates the project, team and sign-ins (all with DEMO_PASSWORD) and links the PM to the Jira account in .env.
It does not touch Jira issues: their current statuses stay as they are. The app's background job then pulls
Jira and GitHub in on its first run.

    uv run python -m scripts.boot
"""
import asyncio
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from app import mcp_hub  # noqa: E402
from app.config import settings  # noqa: E402
from app.db import run  # noqa: E402
from scripts.seed_test_env import KEY, seed_local  # noqa: E402


async def link_pm_to_jira():
    users = await mcp_hub.call("jira", "jira_list_project_users", {"project_key": KEY})
    me = next((u for u in users if (u.get("email") or "").lower() == settings.jira_email.lower()), users[0] if users else None)
    if me:
        run("UPDATE users SET jira_account_id=? WHERE role='pm'", me["accountId"])
    await mcp_hub.close_all()
    print("boot: PM linked to Jira" if me else "boot: no Jira user found for the PM")


if __name__ == "__main__":
    password = os.getenv("DEMO_PASSWORD", "")
    if len(password) < 10:
        sys.exit("Set DEMO_PASSWORD (10+ characters): the shared sign-in for the hosted demo")
    seed_local(password)
    # lengths only, never values: makes a mis-pasted secret visible in the host's logs
    print("boot: config lengths", {k: len(os.getenv(k, "")) for k in
          ("JIRA_BASE_URL", "JIRA_EMAIL", "JIRA_API_TOKEN", "JIRA_PROJECT_KEY", "GITHUB_TOKEN", "LLM_API_KEY")})
    if settings.tracker == "jira" and settings.jira_base_url:
        import hashlib
        import httpx
        r = httpx.get(settings.jira_base_url + "/rest/api/3/myself", auth=(settings.jira_email, settings.jira_api_token),
                      headers={"Accept": "application/json"}, timeout=20)
        fp = hashlib.sha256(settings.jira_api_token.encode()).hexdigest()[:10]
        print(f"boot: Jira /myself -> {r.status_code}; token fingerprint {fp}; "
              f"seraph={r.headers.get('x-seraph-loginreason')} auth-error={r.headers.get('www-authenticate', '')[:60]}")
        try:
            asyncio.run(link_pm_to_jira())
        except Exception as e:  # the app still starts; Jira shows its own sync error
            print(f"boot: Jira link skipped ({e})")
