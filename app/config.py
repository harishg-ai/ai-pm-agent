"""Settings, read from environment / .env. See .env.example."""
import os
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env")
# values pasted into a hosting dashboard often carry a stray newline or space, which silently breaks API sign-ins
for _k, _v in list(os.environ.items()):
    if _v != _v.strip():
        os.environ[_k] = _v.strip()


def _f(name: str, default: float) -> float:
    v = os.getenv(name)
    return float(v) if v not in (None, "") else default


LLM_PROVIDER = os.getenv("LLM_PROVIDER", "anthropic")  # anthropic | openai-compatible
_local = LLM_PROVIDER == "openai-compatible"


class Settings:
    port = int(os.getenv("PORT", "8000"))
    db_path = Path(os.getenv("DB_PATH", ROOT / "data" / "pm-agent.db"))
    uploads_dir = Path(os.getenv("UPLOADS_DIR", ROOT / "data" / "uploads"))

    # --- AI provider (replaceable) ---
    llm_provider = LLM_PROVIDER
    llm_model = os.getenv("LLM_MODEL", "llama3.1" if _local else "claude-opus-5-5")
    llm_effort = os.getenv("LLM_EFFORT", "medium")
    llm_base_url = os.getenv("LLM_BASE_URL", "http://localhost:11434/v1")
    llm_api_key = os.getenv("LLM_API_KEY", "")
    # USD per 1M tokens, for the visible-cost feature (defaults: Claude Opus 5.5 list price; 0 for self-hosted)
    llm_input_price = _f("LLM_INPUT_PRICE_PER_M", 0 if _local else 4.0)
    llm_output_price = _f("LLM_OUTPUT_PRICE_PER_M", 0 if _local else 20.0)

    # --- Connectors ---
    # Work tracker: "jira" (Jira Cloud) or "azure-devops" (Azure DevOps Boards). Both serve the same tool contract.
    tracker = os.getenv("TRACKER", "jira").lower()
    azdo_org_url = os.getenv("AZDO_ORG_URL", "").rstrip("/")
    azdo_pat = os.getenv("AZDO_PAT", "")
    jira_base_url = os.getenv("JIRA_BASE_URL", "").rstrip("/")
    jira_email = os.getenv("JIRA_EMAIL", "")
    jira_api_token = os.getenv("JIRA_API_TOKEN", "")
    jira_issue_type = os.getenv("JIRA_ISSUE_TYPE", "Task")
    github_token = os.getenv("GITHUB_TOKEN", "")
    ms_tenant_id = os.getenv("MS_TENANT_ID", "")
    ms_client_id = os.getenv("MS_CLIENT_ID", "")
    ms_client_secret = os.getenv("MS_CLIENT_SECRET", "")
    ms_organizer_user_id = os.getenv("MS_ORGANIZER_USER_ID", "")
    teams_webhook_url = os.getenv("TEAMS_WEBHOOK_URL", "")
    deepgram_api_key = os.getenv("DEEPGRAM_API_KEY", "")

    # --- Behaviour ---
    poll_seconds = int(os.getenv("POLL_SECONDS", "60"))
    deadline_check_seconds = int(os.getenv("DEADLINE_CHECK_SECONDS", "300"))
    match_threshold = _f("MATCH_CONFIDENCE_THRESHOLD", 0.7)
    background_jobs = os.getenv("BACKGROUND_JOBS", "1") == "1"


settings = Settings()
