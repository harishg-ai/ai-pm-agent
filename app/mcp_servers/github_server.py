"""MCP server for GitHub, read-only (the agent never writes to GitHub). Env: GITHUB_TOKEN"""
import os
import re

import httpx
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

mcp = MCPServer("pm-agent-github", version="1.0.0")
REPO_RE = re.compile(r"^[\w.-]+/[\w.-]+$")


async def gh(path: str):
    headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "pm-agent"}
    if os.getenv("GITHUB_TOKEN"):
        headers["Authorization"] = f"Bearer {os.getenv('GITHUB_TOKEN')}"
    async with httpx.AsyncClient(timeout=30) as h:
        r = await h.get("https://api.github.com" + path, headers=headers)
    if r.status_code >= 400:
        raise ToolError(f"GitHub GET {path} -> {r.status_code}: {r.text[:300]}")
    return r.json()


def _repo(repo: str) -> str:
    if not REPO_RE.match(repo):
        raise ToolError("repo must be owner/name")
    return repo


@mcp.tool()
async def github_list_pull_requests(repo: str, state: str = "all", max_results: int = 100) -> list[dict]:
    """Pull requests in a repository, most recently updated first. state: open|closed|all."""
    prs = await gh(f"/repos/{_repo(repo)}/pulls?state={state}&sort=updated&direction=desc&per_page={min(max_results, 100)}")
    return [{
        "number": p["number"], "title": p["title"], "body": (p.get("body") or "")[:500], "branch": p["head"]["ref"],
        "state": "merged" if p.get("merged_at") else p["state"], "draft": p.get("draft"),
        "author": (p.get("user") or {}).get("login"), "url": p["html_url"], "updated_at": p["updated_at"],
        "merged_at": p.get("merged_at"), "created_at": p["created_at"],
    } for p in prs]


@mcp.tool()
async def github_list_commits(repo: str, since: str = "", branch: str = "", max_results: int = 100) -> list[dict]:
    """Recent commits on the default branch (or the given branch)."""
    q = f"per_page={min(max_results, 100)}" + (f"&since={since}" if since else "") + (f"&sha={branch}" if branch else "")
    commits = await gh(f"/repos/{_repo(repo)}/commits?{q}")
    return [{
        "sha": c["sha"][:10], "message": c["commit"]["message"].split("\n")[0],
        "author": (c.get("author") or {}).get("login") or c["commit"]["author"]["name"],
        "date": c["commit"]["author"]["date"], "url": c["html_url"],
    } for c in commits]


@mcp.tool()
async def github_list_issues(repo: str, state: str = "all") -> list[dict]:
    """GitHub issues (pull requests excluded)."""
    issues = await gh(f"/repos/{_repo(repo)}/issues?state={state}&per_page=100")
    return [{
        "number": i["number"], "title": i["title"], "state": i["state"], "author": (i.get("user") or {}).get("login"),
        "assignee": (i.get("assignee") or {}).get("login"), "url": i["html_url"], "updated_at": i["updated_at"],
    } for i in issues if "pull_request" not in i]


@mcp.tool()
async def github_get_pull_request(repo: str, number: int) -> dict:
    """One pull request."""
    p = await gh(f"/repos/{_repo(repo)}/pulls/{number}")
    return {"number": p["number"], "title": p["title"], "state": "merged" if p.get("merged") else p["state"],
            "author": (p.get("user") or {}).get("login"), "url": p["html_url"], "merged_at": p.get("merged_at")}


if __name__ == "__main__":
    mcp.run("stdio")
