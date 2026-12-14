"""MCP client hub. Each connector runs as an MCP server over stdio; this module keeps one session per server
alive (owned by its own asyncio task, so the stdio context is opened and closed in the same task) and exposes
`await call(server, tool, args)`.

To swap in an off-the-shelf MCP server (Atlassian's, GitHub's), change its command here and the tool names
in connectors.py.
"""
import asyncio
import json
import os
import sys
from typing import Any

from mcp import ClientSession, StdioServerParameters, stdio_client

from .config import ROOT, settings


def _server_env(name: str) -> dict[str, str]:
    base = {k: os.environ[k] for k in ("PATH", "SYSTEMROOT", "TEMP", "TMP", "USERPROFILE", "APPDATA", "LOCALAPPDATA")
            if k in os.environ}
    s = settings
    extra = {
        "jira": ({"AZDO_ORG_URL": s.azdo_org_url, "AZDO_PAT": s.azdo_pat} if s.tracker == "azure-devops" else
                 {"JIRA_BASE_URL": s.jira_base_url, "JIRA_EMAIL": s.jira_email, "JIRA_API_TOKEN": s.jira_api_token}),
        "github": {"GITHUB_TOKEN": s.github_token},
        "meetings": {"UPLOADS_DIR": str(s.uploads_dir), "MS_TENANT_ID": s.ms_tenant_id, "MS_CLIENT_ID": s.ms_client_id,
                     "MS_CLIENT_SECRET": s.ms_client_secret, "MS_ORGANIZER_USER_ID": s.ms_organizer_user_id,
                     "TEAMS_WEBHOOK_URL": s.teams_webhook_url},
    }[name]
    return {**base, **extra}


def _module(name: str) -> str:
    """The "jira" connector is the work tracker; TRACKER=azure-devops serves the same tools from Azure Boards."""
    if name == "jira" and settings.tracker == "azure-devops":
        return "azure_devops_server"
    return f"{name}_server"


class _Conn:
    def __init__(self, name: str):
        self.name = name
        self.queue: asyncio.Queue = asyncio.Queue()
        self.ready = asyncio.get_running_loop().create_future()
        self.task = asyncio.create_task(self._run())

    async def _run(self):
        params = StdioServerParameters(command=sys.executable, args=["-m", f"app.mcp_servers.{_module(self.name)}"],
                                       env=_server_env(self.name), cwd=str(ROOT))
        try:
            async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
                await session.initialize()
                self.ready.set_result(True)
                while True:
                    item = await self.queue.get()
                    if item is None:
                        return
                    fn, fut = item
                    try:
                        fut.set_result(await fn(session))
                    except Exception as e:  # noqa: BLE001
                        if not fut.done():
                            fut.set_exception(e)
        except Exception as e:  # noqa: BLE001
            if not self.ready.done():
                self.ready.set_exception(e)
        finally:
            _conns.pop(self.name, None)

    async def submit(self, fn):
        await self.ready
        fut = asyncio.get_running_loop().create_future()
        await self.queue.put((fn, fut))
        return await fut


_conns: dict[str, _Conn] = {}


def _conn(name: str) -> _Conn:
    c = _conns.get(name)
    if c is None or c.task.done():
        c = _conns[name] = _Conn(name)
    return c


class ToolError(RuntimeError):
    pass


async def call(server: str, tool: str, args: dict | None = None, timeout: float = 120) -> Any:
    async def do(session: ClientSession):
        return await session.call_tool(tool, args or {})

    r = await asyncio.wait_for(_conn(server).submit(do), timeout)
    text = "".join(getattr(c, "text", "") for c in (r.content or []))
    if getattr(r, "is_error", False) or getattr(r, "isError", False):
        raise ToolError(text or f"{server}.{tool} failed")
    sc = getattr(r, "structured_content", None) or getattr(r, "structuredContent", None)
    if sc is not None:
        # tools returning lists are wrapped as {"result": [...]}
        return sc["result"] if isinstance(sc, dict) and set(sc) == {"result"} else sc
    return json.loads(text) if text else None


async def list_tools(server: str) -> list[str]:
    async def do(session: ClientSession):
        return await session.list_tools()
    r = await _conn(server).submit(do)
    return [t.name for t in r.tools]


async def close_all():
    for c in list(_conns.values()):
        await c.queue.put(None)
    await asyncio.gather(*(c.task for c in list(_conns.values())), return_exceptions=True)
