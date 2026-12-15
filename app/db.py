"""SQLite storage. One short-lived connection per operation (WAL mode) keeps this safe across threads."""
import json
import sqlite3
from contextlib import contextmanager
from typing import Any

from .config import settings

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
  id INTEGER PRIMARY KEY,
  email TEXT UNIQUE NOT NULL,
  name TEXT NOT NULL,
  role TEXT NOT NULL CHECK (role IN ('admin','pm','member','sponsor')),
  password_hash TEXT NOT NULL,
  jira_account_id TEXT,
  github_login TEXT,
  aliases TEXT DEFAULT ''            -- other names people use for them in meetings, comma separated
);
CREATE TABLE IF NOT EXISTS sessions (token TEXT PRIMARY KEY, user_id INTEGER NOT NULL, expires_at REAL NOT NULL);

CREATE TABLE IF NOT EXISTS projects (
  id INTEGER PRIMARY KEY,
  name TEXT NOT NULL,
  agreed_scope TEXT NOT NULL DEFAULT '',   -- one deliverable per line
  jira_project_key TEXT,
  github_repo TEXT,                        -- owner/name
  meeting_keywords TEXT DEFAULT '',        -- meeting titles containing any of these link to the project
  start_date TEXT,
  target_date TEXT,
  created_at TEXT DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS project_members (
  project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
  user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  PRIMARY KEY (project_id, user_id)
);

CREATE TABLE IF NOT EXISTS private_rules (
  id INTEGER PRIMARY KEY,
  kind TEXT NOT NULL CHECK (kind IN ('meeting','series','title')),
  value TEXT NOT NULL,
  created_by INTEGER,
  created_at TEXT DEFAULT (datetime('now')),
  UNIQUE(kind, value)
);
-- Private meetings we skipped: only the id is kept, so we never look at them again. No title, no transcript.
CREATE TABLE IF NOT EXISTS skipped_meetings (external_id TEXT PRIMARY KEY, at TEXT DEFAULT (datetime('now')));

CREATE TABLE IF NOT EXISTS meetings (
  id INTEGER PRIMARY KEY,
  project_id INTEGER REFERENCES projects(id),
  source TEXT NOT NULL,
  external_id TEXT UNIQUE NOT NULL,
  series_id TEXT,
  title TEXT NOT NULL,
  started_at TEXT NOT NULL,
  attendees TEXT DEFAULT '[]',
  status TEXT NOT NULL DEFAULT 'ingested',   -- ingested|processing|drafted|failed|unlinked
  error TEXT,
  available_at TEXT DEFAULT (datetime('now')),
  drafted_at TEXT,
  processing_seconds REAL
);
CREATE TABLE IF NOT EXISTS transcript_lines (
  id INTEGER PRIMARY KEY,
  meeting_id INTEGER NOT NULL REFERENCES meetings(id) ON DELETE CASCADE,
  idx INTEGER NOT NULL,
  speaker TEXT,
  ts TEXT,
  text TEXT NOT NULL,
  UNIQUE(meeting_id, idx)
);

CREATE TABLE IF NOT EXISTS drafts (
  id INTEGER PRIMARY KEY,
  uid TEXT,                    -- random; names this draft in Jira, where ids would repeat after a database reset
  project_id INTEGER NOT NULL REFERENCES projects(id),
  meeting_id INTEGER REFERENCES meetings(id),
  kind TEXT NOT NULL,          -- minutes|action_item|raid|change_request|status_change|code_mismatch
  title TEXT NOT NULL,
  payload TEXT NOT NULL,       -- current proposal (JSON), edited in place by the PM
  original TEXT NOT NULL,      -- the agent's first proposal (JSON), never changed
  confidence REAL,
  needs_decision INTEGER DEFAULT 0,
  source_lines TEXT NOT NULL DEFAULT '[]',
  evidence TEXT DEFAULT '[]',
  warnings TEXT DEFAULT '[]',
  status TEXT NOT NULL DEFAULT 'waiting',    -- waiting|approved|edited|rejected
  apply_status TEXT DEFAULT 'none',          -- none|pending|applied|failed|skipped
  apply_error TEXT,
  apply_result TEXT,
  created_at TEXT DEFAULT (datetime('now')),
  decided_by INTEGER,
  decided_at TEXT
);
CREATE TABLE IF NOT EXISTS history (
  id INTEGER PRIMARY KEY,
  draft_id INTEGER NOT NULL REFERENCES drafts(id),
  action TEXT NOT NULL,        -- created|edited|approved|rejected|applied|apply_failed|retried
  original TEXT,
  final TEXT,
  actor_user_id INTEGER,
  note TEXT,
  at TEXT DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS minutes (id INTEGER PRIMARY KEY, project_id INTEGER, meeting_id INTEGER, draft_id INTEGER,
  summary TEXT, decisions TEXT, created_at TEXT DEFAULT (datetime('now')));
CREATE TABLE IF NOT EXISTS action_items (
  id INTEGER PRIMARY KEY, project_id INTEGER NOT NULL, meeting_id INTEGER, draft_id INTEGER,
  description TEXT NOT NULL, owner_user_id INTEGER, owner_name TEXT, due_date TEXT,
  status TEXT NOT NULL DEFAULT 'open', jira_key TEXT, source_lines TEXT DEFAULT '[]',
  alerted_at TEXT, updated_at TEXT DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS raid (
  id INTEGER PRIMARY KEY, project_id INTEGER NOT NULL, type TEXT NOT NULL, title TEXT NOT NULL,
  description TEXT, severity TEXT, owner_name TEXT, status TEXT DEFAULT 'open', jira_key TEXT,
  source_lines TEXT DEFAULT '[]', updated_at TEXT DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS change_requests (
  id INTEGER PRIMARY KEY, project_id INTEGER NOT NULL, meeting_id INTEGER, draft_id INTEGER,
  request TEXT, quote TEXT, impact TEXT, status TEXT DEFAULT 'proposed', jira_key TEXT,
  created_at TEXT DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS code_activity (
  id INTEGER PRIMARY KEY, project_id INTEGER NOT NULL, repo TEXT, kind TEXT, ref TEXT, title TEXT,
  author TEXT, state TEXT, url TEXT, jira_keys TEXT DEFAULT '[]', updated_at TEXT,
  UNIQUE(project_id, kind, ref)
);
CREATE TABLE IF NOT EXISTS jira_cache (
  project_id INTEGER NOT NULL, key TEXT NOT NULL, summary TEXT, status TEXT, status_category TEXT,
  assignee TEXT, assignee_id TEXT, due_date TEXT, updated TEXT, labels TEXT DEFAULT '[]',
  PRIMARY KEY (project_id, key)
);
CREATE TABLE IF NOT EXISTS sync_state (project_id INTEGER, system TEXT, synced_at TEXT, error TEXT, PRIMARY KEY(project_id, system));

CREATE TABLE IF NOT EXISTS notifications (
  id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL, project_id INTEGER, kind TEXT, message TEXT,
  created_at TEXT DEFAULT (datetime('now')), read_at TEXT, delivered_via TEXT
);
CREATE TABLE IF NOT EXISTS llm_usage (
  id INTEGER PRIMARY KEY, project_id INTEGER, meeting_id INTEGER, purpose TEXT, provider TEXT, model TEXT,
  input_tokens INTEGER, output_tokens INTEGER, cost_usd REAL, attempts INTEGER, ok INTEGER,
  at TEXT DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS forecasts (id INTEGER PRIMARY KEY, project_id INTEGER, computed_at TEXT DEFAULT (datetime('now')), data TEXT);
"""


def connect() -> sqlite3.Connection:
    settings.db_path.parent.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(settings.db_path, timeout=30)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA foreign_keys = ON")
    return c


def init_db() -> None:
    with connect() as c:
        c.execute("PRAGMA journal_mode = WAL")
        c.executescript(SCHEMA)
        if "uid" not in {r["name"] for r in c.execute("PRAGMA table_info(drafts)")}:  # database from before uid
            c.execute("ALTER TABLE drafts ADD COLUMN uid TEXT")


def one(sql: str, *params: Any) -> dict | None:
    with connect() as c:
        r = c.execute(sql, params).fetchone()
        return dict(r) if r else None


def all_(sql: str, *params: Any) -> list[dict]:
    with connect() as c:
        return [dict(r) for r in c.execute(sql, params).fetchall()]


def run(sql: str, *params: Any) -> int:
    """Execute a write. Returns lastrowid."""
    c = connect()
    try:
        cur = c.execute(sql, params)
        c.commit()
        return cur.lastrowid
    finally:
        c.close()


@contextmanager
def tx():
    c = connect()
    try:
        yield c
        c.commit()
    except Exception:
        c.rollback()
        raise
    finally:
        c.close()


def loads(v: Any, default: Any = None) -> Any:
    if v is None:
        return default
    try:
        return json.loads(v)
    except (TypeError, ValueError):
        return default


dumps = lambda v: json.dumps(v, ensure_ascii=False)  # noqa: E731
